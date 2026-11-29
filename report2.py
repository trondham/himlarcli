#!/usr/bin/env python
"""
Reports for the NREC cloud.

The 'project' action reports one project: its metadata, the users that
hold a role in it, and the resources it is running. Without
'--verbose' the resources are reported as counts per region, with it
every zone, volume, image and instance is listed in a table of its
own.

The human readable output is rendered with rich, and lives in the
output functions below rather than in himlarcli, so that the library
stays free of presentation. '--format json' prints the whole report as
a single json object instead, for when the output is consumed by
something other than a terminal.
"""

import json
import re
import sys
from functools import lru_cache

from himlarcli import tests
tests.is_virtual_env()

from rich import box
from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from himlarcli.cinder import Cinder
from himlarcli.designate import Designate
from himlarcli.glance import Glance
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

# Width used when stdout is not a terminal. Rich falls back to 80
# columns when it cannot ask the terminal for a size, which wraps the
# wider resource tables into something unreadable as soon as the output
# is piped or redirected.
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

console = Console(highlight=False,
                  width=None if sys.stdout.isatty() else REDIRECT_WIDTH)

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
    project = kc.get_project_by_name(project_name=options.project)
    if not project:
        himutils.fatal(f'no project found with name {options.project}')
    report = collect_project(project)
    if options.format == 'json':
        print(json.dumps(report, indent=2))
        return
    output_project(report)

#---------------------------------------------------------------------
# Data collection
#---------------------------------------------------------------------
def collect_project(project):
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
        instances = nova_client(region).get_project_instances(
            project_id=project.id)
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
        found = nova_client(region).get_project_instances(project_id=project.id)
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
