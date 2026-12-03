from urllib.parse import quote, urlsplit

import requests

import settings


def _user_data(subject, suffix=''):
    client_id = getattr(settings, 'KEYCLOAK_SERVICE_CLIENT_ID', '')
    secret = getattr(settings, 'KEYCLOAK_SERVICE_CLIENT_SECRET', '')
    issuer = settings.OIDC_ISSUER
    base, separator, realm = issuer.rpartition('/realms/')
    if (not client_id or not secret or not separator or not realm or '/' in realm
            or urlsplit(issuer).scheme != 'https'
            or not subject or subject in ('.', '..')):
        return None
    try:
        token = requests.post(
            issuer + '/protocol/openid-connect/token',
            data={'grant_type': 'client_credentials'}, auth=(client_id, secret),
            timeout=5, allow_redirects=False,
        )
        if token.status_code != 200:
            return None
        access_token = token.json()['access_token']
        if not isinstance(access_token, str) or not access_token:
            return None
        response = requests.get(
            f'{base}/admin/realms/{realm}/users/{quote(subject, safe="")}{suffix}',
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=5, allow_redirects=False,
        )
        if response.status_code != 200:
            return None
        return response.json()
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None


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
    if not isinstance(roles, list) or not all(
        isinstance(role, dict) and isinstance(role.get('name'), str)
        and role.get('clientRole') is True and role.get('containerId') == client_uuid
        for role in roles
    ):
        return None
    return membership_classification({role['name'] for role in roles})


def user_profile(subject):
    """Read a user by Keycloak ID. Return None when the profile is unavailable."""
    user = _user_data(subject)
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
