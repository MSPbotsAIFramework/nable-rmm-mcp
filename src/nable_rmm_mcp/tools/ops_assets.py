"""Op table: asset, license and site-installer services (N-sight RMM service API, GET /api/?service=<name>)."""


def _p(name, typ, req, desc, enum=None):
    return {'py': name, 'wire': name, 'loc': 'query', 'req': req, 'type': typ,
            'item': None, 'enum': enum, 'csv': False, 'desc': desc}


def _op(service, cls, summary, params):
    return {'name': 'nable_rmm_' + service, 'method': 'GET', 'path': '/api/' + service, 'cls': cls,
            'summary': summary, 'params': params, 'body': None, 'oid': service}


_ASSETID = 'The assetid must be a valid asset id. Find it with list_device_asset_details.'

OPS_ASSETS = [
    _op('list_all_hardware', 'read', 'List all hardware for the given asset.',
        [_p('assetid', 'integer', True, _ASSETID)]),
    _op('list_all_software', 'read', 'List software by type for the specified asset.',
        [_p('assetid', 'integer', True, _ASSETID)]),
    _op('list_licensed_software', 'read', 'List licensed software for a specified asset.',
        [_p('assetid', 'integer', True, 'The id of the asset. Find it with list_device_asset_details.')]),
    _op('list_device_asset_details', 'restricted_read',
        'Returns a Windows/OS product key in plain text (productkey), plus serial number, user, IP and MAC '
        'addresses, custom fields, and the hardware and software lists of the device identified by deviceid.',
        [_p('deviceid', 'integer', True, 'The deviceid must be a valid device id.')]),
    _op('list_license_groups', 'read', 'List all software license groups for the account.', []),
    _op('list_license_group_items', 'read', 'List software in a software license group.',
        [_p('license_group_id', 'integer', True,
            'The license group id. Find it with list_license_groups.')]),
    _op('list_client_license_count', 'read', 'List all client license counts.',
        [_p('clientid', 'integer', True, 'The clientid must be a valid id. Find it with list_clients.')]),
    _op('get_site_installation_package', 'restricted_read',
        'Creates and downloads a site installation package (installer file, not XML) for a site (the answer is the installer file itself, not XML); '
        'the installer is site-specific, so handle it as sensitive. Windows, Mac and Linux supported. Uses the latest '
        'General Availability agent unless beta=true (Release Candidate agent).',
        [_p('endcustomerid', 'integer', True, 'Unique identifier of client. endcustomerid = clientid from list_clients.'),
         _p('siteid', 'integer', True, 'Site Id. Find it with list_sites.'),
         _p('os', 'string', True, 'The operating system intended for the site installation package.',
            ['windows', 'mac', 'linux']),
         _p('type', 'string', True, 'The type of installer to download.', ['remote_worker', 'group_policy']),
         _p('mode', 'string', False, 'Mode.', ['authenticate', 'downloadgp', 'downloadrwbuild']),
         _p('beta', 'boolean', False, 'Download the current beta (RC) agent version if set to true.')]),
]

SECRET_TOOLS = {'nable_rmm_list_device_asset_details'}
EFFECTS = {}
