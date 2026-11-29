#!/usr/bin/env python
"""
Reports for the NREC cloud.

The 'project' action reports one project: its metadata, the users that
hold a role in it, and the resources it is running. Without
'--verbose' the resources are reported as counts per region, with it
every zone, volume, image and instance is listed in a table of its
own. '--telemetry' adds the project's aggregated cpu, memory, disk and
network use over a time period, drawn as charts, and can be limited to
some of those.

The human readable output is rendered with rich, and lives in the
output functions below rather than in himlarcli, so that the library
stays free of presentation. '--format json' prints the whole report as
a single json object instead, for when the output is consumed by
something other than a terminal.
"""

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from himlarcli import tests
tests.is_virtual_env()

from gnocchiclient import exceptions as gnocchi_exceptions
from rich import box
from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from himlarcli.cinder import Cinder
from himlarcli.designate import Designate
from himlarcli.glance import Glance
from himlarcli.gnocchi import Gnocchi
from himlarcli.keystone import Keystone
from himlarcli.nova import Nova
from himlarcli.parser import Parser
from himlarcli import utils as himutils

parser = Parser()
parser.set_autocomplete(True)
options = parser.parse_args()

kc = Keystone(options.config, debug=options.debug)
kc.set_domain(options.domain)
kc.set_dry_run(options.dry_run)
logger = kc.get_logger()
regions = himutils.get_regions(options, kc)

if not regions:
    himutils.fatal('no regions found with this name!')

# Width used when stdout is not a terminal and COLUMNS is not set.
REDIRECT_WIDTH = 200

# Width of the rule under a project name. Fixed rather than the full
# console width, so that the header stays the same tidy length whether
# the report goes to a wide terminal or to a file.
HEADER_WIDTH = 80

# Keystone role name -> label used in the metadata block. Only roles
# that someone actually holds are reported.
ROLE_LABELS = [('user', 'Users'),
               ('superuser', 'Superusers'),
               ('object', 'Object users')]

# The columns of each resource table, as (key, justification). The keys
# are the ones the collect_* functions below produce.
ZONE_COLUMNS = [('id', 'left'),
                ('name', 'left')]
VOLUME_COLUMNS = [('id', 'left'),
                  ('size', 'right'),
                  ('type', 'left'),
                  ('status', 'left'),
                  ('region', 'left')]
IMAGE_COLUMNS = [('id', 'left'),
                 ('name', 'left'),
                 ('created', 'left'),
                 ('size', 'right'),
                 ('type', 'left'),
                 ('owner', 'left'),
                 ('status', 'left'),
                 ('region', 'left')]
INSTANCE_COLUMNS = [('id', 'left'),
                    ('name', 'left'),
                    ('status', 'left'),
                    ('owner', 'left'),
                    ('ipv4', 'left'),
                    ('ipv6', 'left'),
                    ('region', 'left'),
                    ('flavor', 'left'),
                    ('image', 'left')]

# Telemetry. The nrec-telemetry archive policy keeps 10 minute points
# for 30 days, hourly points for a year and daily points for ten, and
# offers the 'mean' and 'rate:mean' aggregations.
TELEMETRY_DAYS = 30

# Number of time buckets every series is averaged into. Fixed rather
# than taken from the terminal, so that the collected data, and
# therefore --format json, does not depend on how wide the window is.
TELEMETRY_BUCKETS = 120

# 'cpu' is cumulative cpu time in nanoseconds, so the rate aggregation
# is what turns it into cpu time spent per collection interval, and
# dividing that by the interval gives cores busy. See get_series() for
# why the interval is not the granularity the points are read at.
CPU_METRIC = 'cpu'
CPU_AGGREGATION = 'rate:mean'

# 'vcpus' is the number of vcpus an instance's flavor gives it, sampled
# over time, so summed over the project's instances it is the ceiling
# its cpu use can reach - and unlike the flavors of the instances
# running now, it follows instances created and deleted in the period.
VCPUS_METRIC = 'vcpus'

# The three memory metrics are three different quantities, not
# fallbacks for one another: 'memory' is what the flavor allocated,
# 'memory.resident' is what the instance occupies on the hypervisor,
# and 'memory.usage' is what the guest reports using. The chart draws
# resident under an allocated ceiling and reports the guest figure in
# its summary, so that it means the same thing on every project rather
# than changing with whichever metric the instances happen to have.
MEMORY_RESIDENT_METRIC = 'memory.resident'
MEMORY_ALLOCATED_METRIC = 'memory'
MEMORY_USAGE_METRIC = 'memory.usage'

# The metrics that are plain gauges, as metric -> (unit, scale). They
# need no more than summing over the instances and a unit conversion:
# the memory metrics are reported in MiB.
GAUGE_AGGREGATION = 'mean'
GAUGE_METRICS = {VCPUS_METRIC: ('vcpus', 1.0),
                 MEMORY_RESIDENT_METRIC: ('GiB', 1 / 1024),
                 MEMORY_ALLOCATED_METRIC: ('GiB', 1 / 1024),
                 MEMORY_USAGE_METRIC: ('GiB', 1 / 1024)}

# disk.device.* and network.* are not on the instance resource:
# ceilometer keeps one gnocchi resource per disk and per network
# interface, so they are found by searching those resource types. All
# four are cumulative byte counters, so the rate aggregation divided by
# the granularity gives bytes per second.
DISK_RESOURCE_TYPE = 'instance_disk'
NETWORK_RESOURCE_TYPE = 'instance_network_interface'
RATE_AGGREGATION = 'rate:mean'
BYTE_METRICS = {
    'disk_read': ('disk', DISK_RESOURCE_TYPE, 'disk.device.read.bytes'),
    'disk_write': ('disk', DISK_RESOURCE_TYPE, 'disk.device.write.bytes'),
    'network_in': ('network', NETWORK_RESOURCE_TYPE,
                   'network.incoming.bytes'),
    'network_out': ('network', NETWORK_RESOURCE_TYPE,
                    'network.outgoing.bytes')}

# Byte rates are collected in B/s and converted when drawn, since which
# unit reads well depends on how busy the project is. Largest first.
BYTE_UNITS = ((1024 ** 3, 'GiB/s'), (1024 ** 2, 'MiB/s'),
              (1024, 'KiB/s'), (1, 'B/s'))

# Which collected series is drawn as a ceiling over which chart.
CHART_CEILINGS = {'cpu': 'vcpus', 'memory_resident': 'memory_allocated'}

# What a chart without a ceiling series compares its use against, as
# chart -> (label, telemetry field, scale). A snapshot of the flavors
# of the instances running now, so only a fallback.
CHART_SNAPSHOTS = {'cpu': ('allocated vcpus', 'allocated_vcpus', 1.0),
                   'memory_resident': ('allocated GiB',
                                       'allocated_memory_mib', 1 / 1024)}

# The charts the telemetry draws, in order, as group name -> charts of
# (title, series, style). The group names are what --telemetry takes,
# and the charts of a group share a y axis and a unit, so that the two
# directions of the same traffic can be compared by eye instead of each
# being scaled to its own peak.
TELEMETRY_CHARTS = (
    ('cpu', (('CPU', 'cpu', 'cyan'),)),
    ('memory', (('Memory', 'memory_resident', 'magenta'),)),
    ('disk', (('Disk read', 'disk_read', 'green'),
              ('Disk write', 'disk_write', 'green'))),
    ('network', (('Network in', 'network_in', 'blue'),
                 ('Network out', 'network_out', 'blue'))))
TELEMETRY_GROUPS = tuple(name for name, _charts in TELEMETRY_CHARTS)

# Chart geometry. The columns are drawn with the eighth-height block
# glyphs, so a row is worth eight steps of resolution.
CHART_HEIGHT = 8
CHART_MAX_WIDTH = 120
CHART_BLOCKS = ' ▁▂▃▄▅▆▇█'

# Glyph and style for a reference line drawn over a chart, such as the
# vcpus the project has allocated above its cpu use.
CHART_CEILING = '┄'
CEILING_STYLE = 'yellow'

# How far above the measured peak a ceiling may be and still be drawn,
# and have the chart scaled to it. A project using 2 of its 40
# allocated vcpus is the common case, and scaling that to the ceiling
# leaves the use as a flat sliver along the bottom with seven eighths
# of the chart given over to empty headroom. At 4 the ceiling appears
# once the peak reaches a quarter of it, which is where seeing the
# headroom is worth more than seeing the shape of the use.
CEILING_MAX_RATIO = 4.0

def make_console():
    """
    Build the console the report is printed on. Rich falls back to 80
    columns when it cannot ask the terminal for a size, which wraps the
    wider resource tables into something unreadable as soon as the
    output is piped or redirected, so give it a generous width in that
    case. An explicit COLUMNS still wins, so the width can be set for
    a pipe too.
    """
    if sys.stdout.isatty() or os.environ.get('COLUMNS'):
        return Console(highlight=False)
    return Console(highlight=False, width=REDIRECT_WIDTH)

console = make_console()

#---------------------------------------------------------------------
# Main functions
#---------------------------------------------------------------------
def action_project():
    """
    Report a single project. The report is collected in full before
    anything is printed, so that a failure half way through does not
    leave a half written table behind, and so that the json output is
    one object rather than a stream of fragments.
    """
    if options.format == 'csv':
        himutils.fatal('csv cannot represent a nested project report, '
                       'use --format json')
    if (options.start or options.end) and options.telemetry is None:
        himutils.fatal('--start and --end set the telemetry period, '
                       'add --telemetry to report it')
    # Before the project lookup, so that a misspelled group fails at
    # once rather than after the first round of api calls.
    groups = telemetry_groups() if options.telemetry is not None else []
    project = kc.get_project_by_name(project_name=options.project)
    if not project:
        himutils.fatal(f'no project found with name {options.project}')
    report = collect_project(project, groups)
    if options.format == 'json':
        print(json.dumps(report, indent=2))
        return
    output_project(report)

#---------------------------------------------------------------------
# Data collection
#---------------------------------------------------------------------
def collect_project(project, groups):
    """
    Collect everything the report shows for one project, as plain
    dicts and lists. Nothing here prints, so the same structure feeds
    both the rich output and --format json.
    """
    report = {'metadata': collect_metadata(project),
              'users': collect_users(project)}
    if options.verbose:
        report['zones'] = collect_zones(project)
        report['volumes'] = collect_volumes(project)
        report['images'] = collect_images(project)
        report['instances'] = collect_instances(project)
    else:
        report['counts'] = collect_counts(project)
    if groups:
        report['telemetry'] = collect_telemetry(project, telemetry_period(),
                                                groups)
    return report

def collect_metadata(project):
    """
    The project properties worth reporting. Most of them are optional
    keystone properties rather than real attributes, hence the getattr
    defaults.
    """
    return {'name': project.name,
            'id': project.id,
            'enabled': bool(project.enabled),
            'admin': getattr(project, 'admin', '(unknown)'),
            'contact': getattr(project, 'contact', '(none)'),
            'type': getattr(project, 'type', '(unknown)'),
            'org': getattr(project, 'org', '(none)'),
            'created': short_date(getattr(project, 'createdate', '(unknown)')),
            'enddate': getattr(project, 'enddate', '(none)'),
            'description': project.description or '(none)',
            'accesses': collect_accesses(project)}

def collect_accesses(project):
    """
    The access tags of a project, with the '_access' suffix stripped.
    A project tagged 'uio_access' grants access to uio resources.
    """
    accesses = []
    for tag in kc.list_project_tags(project.id):
        match = re.match(r'^(.+)_access$', tag)
        if match:
            accesses.append(match.group(1))
    return sorted(accesses)

def collect_users(project):
    """
    The users holding a role in the project, grouped by role name. The
    role assignments are on groups, one group per user, so the group
    name is the user. A disabled user has a group suffixed
    '-disabled', which is kept but marked.
    """
    users = {role: [] for role, _label in ROLE_LABELS}
    for assignment in kc.list_roles(project_name=project.name):
        role = assignment['role']
        if role not in users:
            logger.debug(f"=> unknown role {role} in project {project.name}")
            users[role] = []
        name = assignment['group'].replace('-group', '')
        users[role].append(name.replace('-disabled', ' (disabled)'))
    return {role: sorted(names) for role, names in users.items() if names}

def collect_counts(project):
    """
    Count the resources of the project without listing them. Zones are
    global, the rest are counted per region, so that the report shows
    where the resources are.
    """
    counts = {'zones': len(designate_client().list_project_zones(project.id))}
    for key in ('volumes', 'images', 'instances'):
        counts[key] = {}
    for region in sorted(regions):
        logger.debug(f'=> count resources in region {region}')
        volumes = cinder_client(region).get_volumes(
            search_opts={'project_id': project.id})
        images = glance_client(region).find_image(
            filters={'owner': project.id, 'visibility': 'private'})
        instances = project_instances(region, project.id)
        counts['volumes'][region] = len(volumes)
        counts['images'][region] = len(images)
        counts['instances'][region] = len(instances)
    return counts

def collect_zones(project):
    """The dns zones of the project. Designate is not region aware."""
    return [{'id': zone['id'], 'name': zone['name']}
            for zone in designate_client().list_project_zones(project.id)]

def collect_volumes(project):
    """The volumes of the project, in every selected region."""
    volumes = []
    for region in sorted(regions):
        logger.debug(f'=> list volumes in region {region}')
        found = cinder_client(region).get_volumes(
            detailed=True, search_opts={'project_id': project.id})
        for volume in found:
            volumes.append({'id': volume.id,
                            'size': f'{volume.size} GiB',
                            'type': volume.volume_type,
                            'status': volume.status,
                            'region': region})
    return volumes

def collect_images(project):
    """
    The private images owned by the project. Public and shared images
    are left out, since they are not the project's own resources.
    """
    images = []
    for region in sorted(regions):
        logger.debug(f'=> list images in region {region}')
        filters = {'owner': project.id, 'visibility': 'private'}
        for image in glance_client(region).find_image(filters=filters):
            size = image.size if isinstance(image.size, int) else None
            images.append({'id': image.id,
                           'name': image.name,
                           'created': short_date(image.created_at),
                           'size': f'{int(size / 1024)} KiB' if size else 'n/a',
                           'type': getattr(image, 'image_type', 'n/a'),
                           'owner': getattr(image, 'owner_user_name', 'n/a'),
                           'status': image.status,
                           'region': region})
    return images

def collect_instances(project):
    """The instances of the project, in every selected region."""
    instances = []
    for region in sorted(regions):
        logger.debug(f'=> list instances in region {region}')
        found = project_instances(region, project.id)
        for instance in found:
            ipv4, ipv6 = instance_addresses(instance)
            user = get_object('user', instance.user_id)
            image_name, image_status = image_of(region, image_id_of(instance))
            instances.append({'id': instance.id,
                              'name': instance.name,
                              'status': instance.status,
                              'owner': user.name if user else '(deleted user)',
                              'ipv4': ', '.join(ipv4) if ipv4 else '(none)',
                              'ipv6': ', '.join(ipv6) if ipv6 else '(none)',
                              'region': region,
                              'flavor': instance.flavor.get('original_name',
                                                            'unknown'),
                              'image': f'{image_name} [{image_status}]'})
    return instances

def telemetry_period():
    """
    Resolve --start and --end into the period to report, as a pair of
    timezone aware UTC datetimes. With neither given the period is the
    last TELEMETRY_DAYS days; with only --start it runs until now; with
    only --end it runs for TELEMETRY_DAYS up to that end.
    """
    now = datetime.now(timezone.utc)
    start = parse_timestamp(options.start, '--start')
    end = parse_timestamp(options.end, '--end')
    if not start and not end:
        start, end = now - timedelta(days=TELEMETRY_DAYS), now
    elif not end:
        end = now
    elif not start:
        start = end - timedelta(days=TELEMETRY_DAYS)
    if start >= end:
        himutils.fatal(f'the telemetry period starts at {fmt_time(start)} '
                       f'and ends at {fmt_time(end)}, which is not a period')
    return start, end

def telemetry_groups():
    """
    Which chart groups --telemetry asks for. Given no list, or 'all',
    it is every group. The groups come back in the order they are
    drawn, so that '-t network,cpu' still reports cpu first.
    """
    value = options.telemetry
    if value in (None, 'all'):
        return list(TELEMETRY_GROUPS)
    chosen = set()
    for item in value.split(','):
        item = item.strip().lower()
        if not item:
            continue
        if item == 'all':
            return list(TELEMETRY_GROUPS)
        if item not in TELEMETRY_GROUPS:
            himutils.fatal(f'unknown telemetry group {item}, use '
                           f"{', '.join(TELEMETRY_GROUPS)} or all")
        chosen.add(item)
    if not chosen:
        himutils.fatal('--telemetry was given no group, use '
                       f"{', '.join(TELEMETRY_GROUPS)} or all")
    return [name for name in TELEMETRY_GROUPS if name in chosen]

def collect_telemetry(project, period, groups):
    """
    Collect the cpu and memory use of the project over the period,
    summed over the instances it is running.

    Each instance is read on its own and the series are summed here
    rather than asking gnocchi to aggregate, so that the report can say
    how many instances actually had measures. The series are averaged
    onto one grid of TELEMETRY_BUCKETS buckets first, so the sum is of
    comparable numbers rather than of whatever timestamps each instance
    happened to report at.
    """
    start, end = period
    instances = [(region, instance) for region in sorted(regions)
                 for instance in project_instances(region, project.id)]
    telemetry = {
        'start': fmt_time(start),
        'end': fmt_time(end),
        'groups': groups,
        'instances': len(instances),
        'allocated_vcpus': sum(int(instance.flavor.get('vcpus') or 0)
                               for _region, instance in instances),
        'allocated_memory_mib': sum(int(instance.flavor.get('ram') or 0)
                                    for _region, instance in instances)}
    if not instances:
        return telemetry
    # The metrics of the instance resource are only needed by the cpu
    # and memory groups, so the lookup per instance is skipped when
    # neither was asked for.
    names = {}
    if {'cpu', 'memory'}.intersection(groups):
        names = {instance.id: instance_metric_names(region, instance)
                 for region, instance in instances}
    if 'cpu' in groups:
        telemetry['cpu'] = collect_cpu(instances, names, period)
        telemetry['vcpus'] = collect_gauge(instances, names, VCPUS_METRIC,
                                           period)
    if 'memory' in groups:
        telemetry['memory_resident'] = collect_gauge(
            instances, names, MEMORY_RESIDENT_METRIC, period)
        telemetry['memory_allocated'] = collect_gauge(
            instances, names, MEMORY_ALLOCATED_METRIC, period)
        telemetry['memory_usage'] = collect_gauge(
            instances, names, MEMORY_USAGE_METRIC, period)
    telemetry.update(collect_byte_rates(project, instances, period, groups))
    return telemetry

def collect_cpu(instances, names, period):
    """
    The cpu use of the project over the period, as cores busy. The rate
    aggregation of 'cpu' is nanoseconds of cpu time per collection
    interval, so dividing by that interval gives cores.
    """
    series = []
    reporting = 0
    collected = 0
    for region, instance in instances:
        if CPU_METRIC not in names[instance.id]:
            logger.debug(f'=> no {CPU_METRIC} metric for {instance.name}')
            continue
        collected += 1
        interval, points = get_series(region, instance.id, CPU_METRIC,
                                      CPU_AGGREGATION, period)
        if not points:
            continue
        reporting += 1
        # A rate is negative across a counter reset, which is what a
        # rebuilt or migrated instance looks like. Report that as idle
        # rather than letting it cancel out another instance.
        cores = [(timestamp, max(value, 0.0) / (interval * 1e9))
                 for timestamp, value in points]
        series.append(bucket_series(cores, period))
    return {'metric': f'{CPU_METRIC} {CPU_AGGREGATION}',
            'unit': 'cores',
            'collected': collected,
            'reporting': reporting,
            'values': sum_series(series)}

def collect_gauge(instances, names, metric, period):
    """
    The project's total of one gauge metric over the period, summed
    over its instances.
    """
    unit, scale = GAUGE_METRICS[metric]
    series = []
    reporting = 0
    collected = 0
    for region, instance in instances:
        if metric not in names[instance.id]:
            logger.debug(f'=> no {metric} metric for {instance.name}')
            continue
        collected += 1
        _interval, points = get_series(region, instance.id, metric,
                                       GAUGE_AGGREGATION, period)
        if not points:
            continue
        reporting += 1
        series.append(bucket_series([(timestamp, value * scale)
                                     for timestamp, value in points], period))
    # 'collected' is how many instances have the metric at all, which
    # reads differently from 'reporting', how many had measures in the
    # period.
    return {'metric': metric,
            'unit': unit,
            'collected': collected,
            'reporting': reporting,
            'values': sum_series(series)}

def collect_byte_rates(project, instances, period, groups):
    """
    The disk and network byte rates of the project, in bytes per
    second, summed over every disk and interface of its instances.

    One search per resource type and region finds all of them, which is
    far cheaper than a lookup per instance, and the result is filtered
    to the project's own instances so that a resource left behind by a
    deleted one is not counted.
    """
    byte_metrics = {key: (resource_type, metric)
                    for key, (group, resource_type, metric)
                    in BYTE_METRICS.items() if group in groups}
    if not byte_metrics:
        return {}
    wanted = {}
    for region, instance in instances:
        wanted.setdefault(region, set()).add(instance.id)
    series = {key: [] for key in byte_metrics}
    owners = {key: set() for key in byte_metrics}
    found = {key: 0 for key in byte_metrics}
    resource_types = []
    for resource_type, _metric in byte_metrics.values():
        if resource_type not in resource_types:
            resource_types.append(resource_type)
    for region, instance_ids in sorted(wanted.items()):
        for resource_type in resource_types:
            for resource in search_resources(region, resource_type,
                                             project.id, instance_ids):
                for key, (owner_type, metric) in byte_metrics.items():
                    if owner_type != resource_type:
                        continue
                    if metric not in (resource.get('metrics') or {}):
                        continue
                    found[key] += 1
                    interval, points = get_series(region, resource['id'],
                                                  metric, RATE_AGGREGATION,
                                                  period)
                    if not points:
                        continue
                    owners[key].add(resource.get('instance_id'))
                    # A rate is negative across a counter reset, which
                    # is what a device detached and reattached, or an
                    # instance rebuilt, looks like.
                    series[key].append(bucket_series(
                        [(timestamp, max(value, 0.0) / interval)
                         for timestamp, value in points], period))
    # 'collected' counts the disks or interfaces that have the metric,
    # where a gauge series counts instances; either way it says whether
    # the metric is collected at all. 'reporting' counts instances in
    # both, so the charts read the same way.
    return {key: {'metric': metric,
                  'unit': 'B/s',
                  'collected': found[key],
                  'reporting': len(owners[key]),
                  'values': sum_series(series[key])}
            for key, (_owner_type, metric) in byte_metrics.items()}

def search_resources(region, resource_type, project_id, instance_ids):
    """
    The gnocchi resources of one type that belong to the project's
    instances in one region, with their metrics. project_id is a
    built-in attribute of every gnocchi resource, so one search finds
    them all.
    """
    client = gnocchi_client(region).get_client()
    try:
        resources = client.resource.search(
            resource_type=resource_type,
            query={'=': {'project_id': project_id}},
            details=True)
    except gnocchi_exceptions.ClientException as exc:
        logger.debug(f'=> cannot search {resource_type} in {region}: {exc}')
        return []
    logger.debug(f'=> {len(resources)} {resource_type} in {region}')
    return [resource for resource in resources
            if resource.get('instance_id') in instance_ids]

def instance_metric_names(region, instance):
    """
    The names of the metrics gnocchi holds for one instance. An
    instance that gnocchi has never seen has none, which is normal for
    one created minutes ago.
    """
    client = gnocchi_client(region).get_client()
    try:
        resource = client.resource.get(resource_type='instance',
                                       resource_id=instance.id)
    except gnocchi_exceptions.ClientException as exc:
        logger.debug(f'=> no gnocchi resource for {instance.name} '
                     f'in {region}: {exc}')
        return ()
    return tuple(resource.get('metrics', {}))

def get_series(region, resource_id, metric, aggregation, period):
    """
    Fetch one metric of one instance, as (interval, [(timestamp,
    value)]).

    Gnocchi answers with every granularity its archive policy keeps,
    mixed together - 10 minutes, an hour and a day for nrec-telemetry -
    so one of them is picked for the points: the coarsest that still
    holds a point per chart bucket. That keeps the response small
    without losing any resolution the report would have shown.

    'interval' is the finest granularity the policy keeps, which is
    what a rate has to be divided by, and not the granularity the
    points were read at. Gnocchi builds 'rate:mean' by differencing the
    samples as they arrive and then averaging those differences into
    each bucket, so a rate is the mean change per collection interval
    however coarsely it is read: the same number at ten minutes and at
    an hour, not six times larger. Measured on a real instance, six
    consecutive 600s points of 3.87e9 come back as a single 3600s point
    of 3.873e9 - their mean, not their sum.
    """
    start, end = period
    client = gnocchi_client(region).get_client()
    try:
        measures = client.metric.get_measures(metric=metric,
                                              resource_id=resource_id,
                                              aggregation=aggregation,
                                              start=start,
                                              stop=end)
    except gnocchi_exceptions.ClientException as exc:
        logger.debug(f'=> no {metric} {aggregation} for {resource_id} '
                     f'in {region}: {exc}')
        return None, []
    by_granularity = {}
    for timestamp, granularity, value in measures:
        by_granularity.setdefault(granularity, []).append((timestamp, value))
    if not by_granularity:
        return None, []
    finest = min(by_granularity)
    for granularity in sorted(by_granularity, reverse=True):
        if len(by_granularity[granularity]) >= TELEMETRY_BUCKETS:
            return finest, by_granularity[granularity]
    return finest, by_granularity[finest]

def bucket_series(points, period):
    """
    Average one instance's series into TELEMETRY_BUCKETS equal buckets
    spanning the period. A bucket with no measure in it is None rather
    than zero, so that a gap in the data is not reported as idle.
    """
    start, end = period
    span = (end - start).total_seconds()
    totals = [0.0] * TELEMETRY_BUCKETS
    counts = [0] * TELEMETRY_BUCKETS
    for timestamp, value in points:
        offset = (timestamp - start).total_seconds()
        if offset < 0 or offset >= span:
            continue
        index = int(offset / span * TELEMETRY_BUCKETS)
        totals[index] += value
        counts[index] += 1
    return [total / count if count else None
            for total, count in zip(totals, counts)]

def sum_series(series):
    """
    Sum the per instance series into one project series. A bucket is
    None only where no instance reported at all, so an instance that
    was not running for part of the period does not blank out the
    project total for that part.
    """
    if not series:
        return []
    totals = []
    for index in range(TELEMETRY_BUCKETS):
        values = [instance[index] for instance in series
                  if instance[index] is not None]
        totals.append(sum(values) if values else None)
    return totals

#---------------------------------------------------------------------
# Output functions
#---------------------------------------------------------------------
def output_project(report):
    """Print one project report: a header, its metadata, its resources."""
    output_header(report['metadata'])
    output_metadata(report)
    for key, title, columns in (('zones', 'Zones', ZONE_COLUMNS),
                                ('volumes', 'Volumes', VOLUME_COLUMNS),
                                ('images', 'Images', IMAGE_COLUMNS),
                                ('instances', 'Instances', INSTANCE_COLUMNS)):
        if key in report:
            output_resources(title, columns, report[key])
    if 'telemetry' in report:
        output_telemetry(report['telemetry'])
    console.print()

def output_header(metadata):
    """
    Print the project name as a rule across the terminal. A disabled
    project is called out, since every other line of the report looks
    the same whether the project is usable or not.
    """
    name = Text(metadata['name'], style='bold white')
    if not metadata['enabled']:
        name.append('  DISABLED', style='bold red')
    console.print()
    console.print(Rule(name, style='blue', align='left'), width=HEADER_WIDTH)

def output_metadata(report):
    """
    Print the project metadata, the users, and - unless the resources
    are listed in full below - the resource counts, as one block of
    aligned label/value lines.
    """
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column(justify='right', style='blue', no_wrap=True)
    table.add_column(justify='left', overflow='fold')

    metadata = report['metadata']
    for label, key in (('ID:', 'id'),
                       ('Admin:', 'admin'),
                       ('Contact:', 'contact'),
                       ('Type:', 'type'),
                       ('Organization:', 'org'),
                       ('Created:', 'created'),
                       ('Enddate:', 'enddate'),
                       ('Description:', 'description')):
        table.add_row(label, Text(str(metadata[key])))
    accesses = metadata['accesses']
    table.add_row('Accesses:',
                  Text(' '.join(accesses) if accesses else '(none)'))

    known_roles = [role for role, _label in ROLE_LABELS]
    labels = dict(ROLE_LABELS)
    # Known roles first, in ROLE_LABELS order, then any role keystone
    # has that this script does not know about, so that a new role is
    # reported rather than quietly dropped.
    for role in known_roles + [role for role in report['users']
                               if role not in known_roles]:
        if role in report['users']:
            label = labels.get(role, role.capitalize())
            table.add_row(Text(f'{label}:', style='bold red'),
                          Text('\n'.join(report['users'][role])))

    for key in ('zones', 'volumes', 'images', 'instances'):
        if key not in report.get('counts', {}):
            continue
        table.add_row(Text(f'{key.capitalize()}:', style='yellow'),
                      Text(format_count(report['counts'][key])))

    console.print(table)

def output_resources(title, columns, rows):
    """
    Print one resource type as a table. An empty resource list prints
    nothing at all, the way report.py does, so that a project with no
    images is not padded with an empty Images table.
    """
    if not rows:
        return
    table = Table(box=box.SIMPLE_HEAD,
                  title=f'{title} ({len(rows)})',
                  title_justify='left',
                  title_style='bold',
                  header_style='bold magenta',
                  pad_edge=False,
                  show_edge=False)
    for key, justify in columns:
        table.add_column(key.upper(), justify=justify, overflow='fold')
    for row in rows:
        table.add_row(*[Text(str(row[key])) for key, _justify in columns])
    console.print()
    console.print(table)

def output_telemetry(telemetry):
    """Print the telemetry period, then one chart per metric."""
    console.print()
    header = Text('Telemetry  ', style='bold')
    header.append(f"{telemetry['start']} to {telemetry['end']} UTC, "
                  f"{telemetry['instances']} instance(s)", style='dim')
    console.print(header)
    if not telemetry['instances']:
        console.print(Text('  the project runs no instances', style='dim'))
        return
    for name, group in TELEMETRY_CHARTS:
        if name not in telemetry['groups']:
            continue
        scale = chart_scale(telemetry, group)
        for title, key, style in group:
            output_chart(title, telemetry, key, style, scale)

def output_chart(title, telemetry, key, style, scale):
    """
    Draw one metric as a column chart of block glyphs, one column per
    time bucket. A bucket where nothing reported is left blank rather
    than drawn as zero, so a gap in the data does not look like an idle
    project.

    A chart with a ceiling - the vcpus or the memory the project had
    allocated - is drawn under it and scaled to it, so that the height
    of a column is the share of what the project had that was in use,
    but only while the two are within CEILING_MAX_RATIO of each other.
    The scale and the unit come from the chart's group, so that two
    charts of one group can be compared.
    """
    console.print()
    series = telemetry.get(key) or {}
    values = [None if value is None else value / scale['divisor']
              for value in series.get('values') or []]
    present = [value for value in values if value is not None]
    if not series.get('collected'):
        output_no_chart(title, telemetry, key,
                        f"{series.get('metric', key)} is not collected on "
                        "any of the project's instances")
        return
    if not present:
        output_no_chart(title, telemetry, key,
                        f"gnocchi has no {series['metric']} measures in "
                        'this period')
        return

    unit = scale['unit']
    top = scale['top']
    width = chart_width()
    ceiling = resample([None if value is None else value / scale['divisor']
                        for value in ceiling_values(telemetry, key)], width)
    marks = ceiling_cells(ceiling, top)
    columns = resample(values, width)
    bars = chart_rows(columns, top)
    # The legend is only earned if a ceiling mark lands somewhere no bar
    # already covers. A project using all it has reaches the top row and
    # keeps those cells, and then there is no dashed line to explain.
    drawn = any(bars[row][column] == CHART_BLOCKS[0]
                for row, cells in enumerate(marks) for column in cells)

    head = Text(f'{title}  ', style=f'bold {style}')
    # The long form first, the terse one when the terminal is too
    # narrow for it, since a wrapped heading is hard to scan past.
    subject = (f"project total in {unit}, from {series['metric']} on "
               f"{series['reporting']} of {telemetry['instances']} instances")
    if len(title) + 2 + len(subject) > console.width:
        subject = (f"{unit}, {series['metric']}, "
                   f"{series['reporting']}/{telemetry['instances']} instances")
    head.append(subject, style='dim')
    ceiling_metric = (telemetry.get(CHART_CEILINGS.get(key))
                      or {}).get('metric')
    legend = f'  {CHART_CEILING * 3} {ceiling_metric} allocated' \
        if drawn else ''
    # Only if it fits: the legend wrapping onto a line of its own reads
    # worse than leaving it out, since the ceiling is drawn in its own
    # colour anyway.
    if legend and len(title) + 2 + len(subject) + len(legend) <= console.width:
        head.append(legend, style=CEILING_STYLE)
    console.print(head)

    labels = [format_value(top), format_value(0)]
    gutter = max(len(label) for label in labels)
    for row, line in enumerate(bars):
        label = labels[0] if row == 0 else ''
        console.print(Text(f'{label:>{gutter}} ┤', style='dim')
                      + chart_line(line, marks[row], style))
    console.print(Text(f'{labels[1]:>{gutter}} ┼' + '─' * width,
                       style='dim'))
    console.print(Text(' ' * (gutter + 2)
                       + axis_labels(telemetry['start'], telemetry['end'],
                                     width),
                       style='dim'))

    average = sum(present) / len(present)
    summary = (f'min {format_value(min(present))}   '
               f'avg {format_value(average)}   '
               f'max {format_value(max(present))} {unit}')
    for clause in chart_clauses(telemetry, key, average):
        # Only while they fit: a wrapped summary line reads worse than
        # one without a note the chart already implies. Stop at the
        # first that does not, rather than reordering them.
        extra = f'   ·   {clause}'
        if gutter + 2 + len(summary) + len(extra) > console.width:
            break
        summary += extra
    console.print(Text(' ' * (gutter + 2) + summary, style='dim'))

def chart_scale(telemetry, group):
    """
    The y axis that the charts of one group share: the divisor that
    converts the collected values to the unit they are drawn in, that
    unit, and the top of the axis.

    The axis goes to the measured peak, or to the ceiling when the peak
    is within CEILING_MAX_RATIO of it, so that a chart is only given
    over to headroom when the project is using enough of what it has
    for the headroom to be the interesting part.

    A byte rate is collected in B/s and given whichever multiple of a
    byte puts the group's peak above 1, so that read and write stay
    comparable.
    """
    peak = 0.0
    ceiling_peak = 0.0
    unit = ''
    for _title, key, _style in group:
        series = telemetry.get(key) or {}
        unit = series.get('unit') or unit
        values = [value for value in (series.get('values') or [])
                  if value is not None]
        if values:
            peak = max(peak, max(values))
        ceiling = [value for value in ceiling_values(telemetry, key)
                   if value is not None]
        if ceiling:
            ceiling_peak = max(ceiling_peak, max(ceiling))
    peak = ceiling_peak if 0 < ceiling_peak <= peak * CEILING_MAX_RATIO \
        else peak
    if unit == 'B/s':
        for divisor, label in BYTE_UNITS:
            if peak >= divisor:
                return {'divisor': divisor, 'unit': label,
                        'top': peak / divisor}
    return {'divisor': 1, 'unit': unit, 'top': peak}

def ceiling_values(telemetry, key):
    """
    The series to draw as a ceiling over this chart, or an empty list
    for a chart that has none.
    """
    ceiling = telemetry.get(CHART_CEILINGS.get(key)) or {}
    if not ceiling.get('collected'):
        return []
    values = ceiling.get('values') or []
    return values if any(value is not None for value in values) else []

def ceiling_cells(ceiling, top):
    """
    Which columns of each chart row hold the ceiling, top row first.
    The ceiling is marked in the row its value falls in, so it sits
    just above a column that fills everything the project had.

    A ceiling above the top of the axis is left out rather than drawn
    along the top row, where it would claim a level it is not at. That
    is what happens to a chart the axis was not scaled to the ceiling
    for, and the summary line reports the proportion instead.
    """
    rows = [set() for _ in range(CHART_HEIGHT)]
    if not ceiling or top <= 0:
        return rows
    scale = (CHART_HEIGHT * 8) / top
    for column, value in enumerate(ceiling):
        if value is None or value <= 0 or value > top:
            continue
        eighths = max(1, round(value * scale))
        if eighths > CHART_HEIGHT * 8:
            continue
        rows[CHART_HEIGHT - 1 - (eighths - 1) // 8].add(column)
    return rows

def chart_line(line, marks, style):
    """
    Style one row of a chart: the bars in the metric's own colour, and
    the ceiling drawn into the cells of this row that no bar reaches.
    A bar that has grown up to the ceiling keeps the cell, since that
    is the project using everything it has.
    """
    text = Text()
    for column, char in enumerate(line):
        if char == CHART_BLOCKS[0] and column in marks:
            text.append(CHART_CEILING, style=CEILING_STYLE)
        else:
            text.append(char, style=style)
    return text

def output_no_chart(title, telemetry, key, reason):
    """
    Say why a chart was not drawn, and still report whatever the
    summary would have added, so that a missing metric does not hide a
    figure the report does have.
    """
    console.print(Text(f'{title}: {reason}', style='dim'))
    for clause in chart_clauses(telemetry, key, None):
        console.print(Text(f'  {clause}', style='dim'))

def chart_reference(telemetry, key):
    """
    What the project had allocated for this chart, to put the measured
    use in proportion. A ceiling series covers the whole period, so its
    mean is preferred over the flavors of the instances running now,
    which is only a snapshot of what the project holds today.
    """
    if key not in CHART_SNAPSHOTS:
        return None, 0.0
    label, field, field_scale = CHART_SNAPSHOTS[key]
    ceiling = [value for value in ceiling_values(telemetry, key)
               if value is not None]
    if ceiling:
        return label, sum(ceiling) / len(ceiling)
    return label, telemetry[field] * field_scale

def chart_clauses(telemetry, key, average):
    """
    The notes added to a chart's summary line, in the order they are
    worth keeping: how much of what the project had allocated was in
    use, and, for memory, what the guests themselves report using.

    The guest figure has no line of its own because it measures
    something else - memory in use as seen from inside the instance,
    where the chart shows what the hypervisor has committed to it - and
    because a third series inside the bars could not be drawn with
    these glyphs anyway.
    """
    clauses = []
    label, reference = chart_reference(telemetry, key)
    if reference > 0 and average is not None:
        clauses.append(f'avg {average / reference * 100:.0f}% of '
                       f'{format_value(reference)} {label}')
    if key == 'memory_resident':
        guest = telemetry.get('memory_usage') or {}
        values = [value for value in (guest.get('values') or [])
                  if value is not None]
        if values:
            clause = (f'guests report avg '
                      f"{format_value(sum(values) / len(values))} "
                      f"{guest['unit']} in use")
            # The guest figure is a total over fewer instances than the
            # chart whenever one of them does not collect it, so say so
            # rather than inviting a comparison of unequal totals.
            if guest['reporting'] < telemetry['instances']:
                clause += f" ({guest['reporting']} of {telemetry['instances']})"
            clauses.append(clause)
    return clauses

def chart_rows(columns, peak):
    """
    Render the columns as CHART_HEIGHT rows of block glyphs, top row
    first. A column is scaled to eighths of a row, and anything above
    zero is given at least one eighth, so a small but real value shows
    as a sliver instead of as nothing.
    """
    scale = (CHART_HEIGHT * 8) / peak if peak > 0 else 0
    rows = []
    for row in range(CHART_HEIGHT - 1, -1, -1):
        line = []
        for value in columns:
            if value is None:
                line.append(' ')
                continue
            total = max(1, round(value * scale)) if value > 0 else 0
            eighths = min(8, max(0, total - row * 8))
            line.append(CHART_BLOCKS[eighths])
        rows.append(''.join(line))
    return rows

def resample(values, width):
    """
    Squeeze the bucket series into `width` columns by averaging, for a
    terminal narrower than TELEMETRY_BUCKETS. A column is None only
    where every bucket in it is.
    """
    if width >= len(values):
        return values
    columns = []
    for index in range(width):
        chunk = values[int(index * len(values) / width):
                       int((index + 1) * len(values) / width)]
        present = [value for value in chunk if value is not None]
        columns.append(sum(present) / len(present) if present else None)
    return columns

def chart_width():
    """
    How many columns a chart gets: the console width less the y axis
    gutter, capped so that a very wide terminal does not stretch the
    series past the resolution it was collected at.
    """
    return max(20, min(CHART_MAX_WIDTH, TELEMETRY_BUCKETS, console.width - 10))

def axis_labels(start, end, width):
    """The period ends under the two ends of the x axis."""
    pad = width - len(start) - len(end)
    if pad < 2:
        return start
    return f'{start}{" " * pad}{end}'

def format_value(value):
    """
    Format a telemetry value for a label: two decimals while the
    numbers are small, none once they are large enough that the
    decimals are noise.
    """
    return f'{value:.0f}' if abs(value) >= 100 else f'{value:.2f}'

def format_count(count):
    """
    Format a resource count for the metadata block: a plain number for
    a global resource, or 'n (region)' per region for a regional one.
    """
    if not isinstance(count, dict):
        return str(count)
    return ', '.join(f'{value} ({region})'
                     for region, value in sorted(count.items()))

#---------------------------------------------------------------------
# Helper functions
#---------------------------------------------------------------------
@lru_cache(maxsize=None)
def designate_client():
    """The designate client. Designate is not region aware."""
    return himutils.get_client(Designate, options, logger)

@lru_cache(maxsize=None)
def cinder_client(region):
    """One cinder client per region, built on demand and reused."""
    return himutils.get_client(Cinder, options, logger, region)

@lru_cache(maxsize=None)
def glance_client(region):
    """One glance client per region, built on demand and reused."""
    return himutils.get_client(Glance, options, logger, region)

@lru_cache(maxsize=None)
def nova_client(region):
    """One nova client per region, built on demand and reused."""
    return himutils.get_client(Nova, options, logger, region)

@lru_cache(maxsize=None)
def gnocchi_client(region):
    """One gnocchi client per region, built on demand and reused."""
    return himutils.get_client(Gnocchi, options, logger, region)

@lru_cache(maxsize=None)
def project_instances(region, project_id):
    """
    The instances of one project in one region. Memoized because the
    counts, the instance table and the telemetry all need the same
    listing.
    """
    return nova_client(region).get_project_instances(project_id=project_id)

@lru_cache(maxsize=None)
def get_object(obj_type, obj_id):
    """
    Memoized keystone lookup by id. Many instances in a project share
    the same user, so the cache saves a round trip per instance.
    """
    return kc.get_by_id(obj_type, obj_id)

@lru_cache(maxsize=None)
def image_of(region, instance_image_id):
    """
    Return the (name, status) of an image by id, memoized because the
    instances of a project are usually built from a handful of images.
    """
    if not instance_image_id:
        return ('UNKNOWN', 'n/a')
    found = glance_client(region).find_image(filters={'id': instance_image_id},
                                            limit=1)
    if len(found) != 1:
        logger.debug(f'=> no image {instance_image_id} in region {region}')
        return ('UNKNOWN', 'n/a')
    return (found[0]['name'], found[0]['status'])

def image_id_of(instance):
    """
    Return the id of the image an instance was built from, or None. An
    instance booted from a volume has no image at all, and nova reports
    that as an empty string rather than as an empty dict.
    """
    if not isinstance(instance.image, dict):
        return None
    return instance.image.get('id')

def instance_addresses(instance):
    """
    Return the (ipv4, ipv6) addresses of an instance, as two lists.
    Both fixed and floating addresses are included, for every attached
    network.
    """
    ipv4 = []
    ipv6 = []
    for interfaces in instance.addresses.values():
        for interface in interfaces:
            if interface.get('version') == 4:
                ipv4.append(interface['addr'])
            elif interface.get('version') == 6:
                ipv6.append(interface['addr'])
    return ipv4, ipv6

def parse_timestamp(value, option):
    """
    Parse a --start or --end value as a UTC timestamp. A bare date is
    midnight UTC on that date.
    """
    if not value:
        return None
    for timeformat in ('%Y-%m-%d', '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S',
                       '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value, timeformat).replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
    himutils.fatal(f'{option} {value} is not a timestamp, use YYYY-MM-DD '
                   'or YYYY-MM-DDTHH:MM, in UTC')
    return None

def fmt_time(timestamp):
    """Format a period end for a header or an axis label."""
    return timestamp.strftime('%Y-%m-%d %H:%M')

def short_date(timestamp):
    """
    Shorten a timestamp for display, so that 2022-02-16T11:35:27Z and
    2022-02-16T11:35:27.000000 both become 2022-02-16. Anything that
    does not look like a timestamp is passed through untouched.
    """
    if not isinstance(timestamp, str):
        return timestamp
    return re.sub(r'T\d\d:\d\d:\d\d(\.\d+)?Z?$', '', timestamp)

#=====================================================================
# Main program
#=====================================================================
# Run local function with the same name as the action (Note: - => _)
action = locals().get('action_' + options.action.replace('-', '_'))
if not action:
    himutils.fatal(f'function action_{options.action}() not implemented')
action()
