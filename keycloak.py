from concurrent.futures import ThreadPoolExecutor
from functools import partial
from urllib.parse import quote, urlsplit

import requests

import settings


class KeycloakSyncError(Exception):
    pass


def _service_session():
    client_id = getattr(settings, 'KEYCLOAK_SERVICE_CLIENT_ID', '')
    secret = getattr(settings, 'KEYCLOAK_SERVICE_CLIENT_SECRET', '')
    issuer = settings.OIDC_ISSUER
    base, separator, realm = issuer.rpartition('/realms/')
    if (not client_id or not secret or not separator or not realm or '/' in realm
            or urlsplit(issuer).scheme != 'https'):
        raise KeycloakSyncError('Keycloak service configuration or linked identity is missing.')
    try:
        token = requests.post(
            issuer + '/protocol/openid-connect/token',
            data={'grant_type': 'client_credentials'}, auth=(client_id, secret),
            timeout=5, allow_redirects=False,
        )
        if token.status_code != 200:
            raise KeycloakSyncError(f'Keycloak service authentication failed (HTTP {token.status_code}).')
        access_token = token.json()['access_token']
        if not isinstance(access_token, str) or not access_token:
            raise ValueError
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise KeycloakSyncError('Keycloak service authentication was unavailable.') from None

    return f'{base}/admin/realms/{realm}', {'Authorization': f'Bearer {access_token}'}


def _user_api(subject, service_session=None):
    if not subject or subject in ('.', '..'):
        raise KeycloakSyncError('Linked Keycloak identity is missing.')
    realm_url, headers = service_session or _service_session()
    root = f'{realm_url}/users/{quote(subject, safe="")}'

    def request(method, suffix, operation, **kwargs):
        return _admin_request(method, root + suffix, headers, operation, **kwargs)

    return request


def _admin_request(method, url, headers, operation, **kwargs):
    try:
        response = method(url, headers=headers, timeout=5, allow_redirects=False, **kwargs)
        expected = 200 if method is requests.get else 204
        if response.status_code != expected:
            raise KeycloakSyncError(f'{operation} failed (HTTP {response.status_code}).')
        return response.json() if expected == 200 else None
    except (requests.RequestException, ValueError):
        raise KeycloakSyncError(f'{operation} was unavailable.') from None


def group_register_members(group_ids):
    """Return visible members per group, with None for an unreadable group."""
    if not any(group_ids):
        return dict.fromkeys(group_ids)
    try:
        realm_url, headers = _service_session()
    except KeycloakSyncError:
        return dict.fromkeys(group_ids)

    def read(group_id):
        if not group_id or group_id in ('.', '..'):
            return None
        url = f'{realm_url}/groups/{quote(group_id, safe="")}/members'
        members = {}
        for offset in range(0, 1000, 100):
            try:
                page = _admin_request(requests.get, url, headers, 'Reading office group membership',
                                      params={'first': offset, 'max': 100, 'briefRepresentation': 'true'})
            except KeycloakSyncError:
                return None
            if not isinstance(page, list) or not all(
                isinstance(user, dict) and isinstance(user.get('id'), str) for user in page
            ):
                return None
            members.update((user['id'], user.get('username') or '') for user in page)
            if len(page) < 100:
                return members
        return None

    return {group_id: read(group_id) for group_id in group_ids}


def _user_data(subject, suffix=''):
    try:
        return _user_api(subject)(requests.get, suffix, 'Keycloak user lookup')
    except KeycloakSyncError:
        return None


def sync_membership_groups(subject, active, remote, revoke_director):
    from uuid import UUID

    try:
        members, remotes, directors = (
            str(UUID(group)) for group in (settings.KEYCLOAK_MEMBERS_GROUP_UUID,
                                          settings.KEYCLOAK_REMOTE_GROUP_UUID,
                                          settings.KEYCLOAK_DIRECTORS_GROUP_UUID)
        )
        client = str(UUID(settings.KEYCLOAK_OIDC_CLIENT_UUID))
    except (ValueError, AttributeError, TypeError):
        raise KeycloakSyncError('Configure the three membership group UUIDs and the OIDC client UUID.') from None
    if len({members, remotes, directors}) != 3:
        raise KeycloakSyncError('Membership group UUIDs must be distinct.')

    request = _user_api(subject)
    errors = []
    desired = (remotes if remote else members) if active else None

    # Try every removal even when an earlier call fails.
    for group, name in ((directors, 'Directors'), (remotes, 'Remote Members'), (members, 'Members')):
        if group == desired or (group == directors and not revoke_director):
            continue
        try:
            request(requests.delete, f'/groups/{group}', f'Removing {name}')
        except KeycloakSyncError as error:
            errors.append(str(error))

    role_path = f'/role-mappings/clients/{client}'
    if revoke_director:
        try:
            direct = request(requests.get, role_path, 'Reading direct client roles')
            if not _valid_roles(direct, client):
                raise KeycloakSyncError('Keycloak returned invalid direct client roles.')
            director_roles = [role for role in direct if role['name'] == 'director']
            if director_roles:
                request(requests.delete, role_path, 'Removing the direct director role', json=director_roles)
        except KeycloakSyncError as error:
            errors.append(str(error))

    if desired:
        try:
            request(requests.put, f'/groups/{desired}', 'Assigning the membership group')
        except KeycloakSyncError as error:
            errors.append(str(error))

    try:
        effective = request(requests.get, role_path + '/composite', 'Verifying effective client roles')
        if not _valid_roles(effective, client):
            raise KeycloakSyncError('Keycloak returned invalid effective client roles.')
        names = {role['name'] for role in effective}
        if revoke_director and 'director' in names:
            errors.append('The director role is still effective. Check other Keycloak role assignments.')
        required = {'member', 'remote'} if active and remote else {'member'} if active else set()
        if names.intersection({'member', 'remote'}) != required:
            errors.append('Effective member or remote roles differ from the HackHub decision.')
    except KeycloakSyncError as error:
        errors.append(str(error))

    if errors:
        raise KeycloakSyncError(' '.join(errors))


def _valid_roles(roles, client_uuid):
    return isinstance(roles, list) and all(
        isinstance(role, dict) and isinstance(role.get('name'), str)
        and role.get('clientRole') is True and role.get('containerId') == client_uuid
        for role in roles
    )


def membership_classification(roles):
    if 'remote' in roles:
        return 'remote'
    if 'member' in roles:
        return 'standard'
    return None


def user_classification(subject):
    client_uuid = settings.KEYCLOAK_OIDC_CLIENT_UUID
    if not client_uuid or client_uuid in ('.', '..'):
        return None
    roles = _user_data(subject, f'/role-mappings/clients/{quote(client_uuid, safe="")}/composite')
    if not _valid_roles(roles, client_uuid):
        return None
    return membership_classification({role['name'] for role in roles})


def user_profile(subject):
    """Read a user by Keycloak ID. Return None when the profile is unavailable."""
    return _profile(_user_data(subject), subject)


def register_keycloak_details(subjects):
    if not subjects:
        return {}
    try:
        service_session = _service_session()
    except KeycloakSyncError:
        return {}
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = executor.map(partial(_register_user, service_session=service_session), subjects)
        return dict(zip(subjects, results))


def _register_user(subject, service_session):
    try:
        request = _user_api(subject, service_session)
    except KeycloakSyncError:
        return None, None, None

    def get(path):
        try:
            return request(requests.get, path, 'Keycloak register lookup')
        except KeycloakSyncError:
            return None

    profile = _profile(get(''), subject)
    client = settings.KEYCLOAK_OIDC_CLIENT_UUID.strip()
    roles = get(f'/role-mappings/clients/{quote(client, safe="")}/composite') if client else None
    role_names = {role['name'] for role in roles} if _valid_roles(roles, client) else None
    groups = get('/groups')
    group_ids = ({group['id'] for group in groups} if isinstance(groups, list) and all(
        isinstance(group, dict) and isinstance(group.get('id'), str) for group in groups
    ) else None)
    return profile, role_names, group_ids


def _profile(user, subject):
    if not isinstance(user, dict) or user.get('id') != subject:
        return None
    attributes = user.get('attributes')

    def attribute(name):
        values = attributes.get(name) if isinstance(attributes, dict) else None
        return next((value for value in values if isinstance(value, str)), '') if isinstance(values, list) else ''

    return {
        'username': user.get('username') or '',
        'legal_name': ' '.join(value for name in ('firstName', 'lastName')
                               if isinstance(value := user.get(name), str) and value),
        'email': user.get('email') or '',
        'postal_address': attribute('postal_address'),
        'payment_reference': attribute('payment_reference'),
    }


def complete_application_profile(profile):
    return bool(profile) and all(
        isinstance(profile.get(field), str) and profile[field].strip()
        for field in ('username', 'legal_name', 'email', 'postal_address')
    )
