from urllib.parse import quote, urlsplit

import requests

import settings


def user_profile(subject):
    """Read a user by Keycloak ID. Return None when the profile is unavailable."""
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
            f'{base}/admin/realms/{realm}/users/{quote(subject, safe="")}',
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=5, allow_redirects=False,
        )
        if response.status_code != 200:
            return None
        user = response.json()
        if not isinstance(user, dict) or user.get('id') != subject:
            return None
    except (requests.RequestException, ValueError, KeyError, TypeError):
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
