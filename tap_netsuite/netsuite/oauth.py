"""OAuth 2.0 authorization-code token refresh for NetSuite REST/SuiteQL."""
import base64
import time

import requests
import singer

from .exceptions import SymonException

LOGGER = singer.get_logger()

TOKEN_PATH = '/services/rest/auth/oauth2/v1/token'

DEFAULT_TOKEN_TTL_SECONDS = 3600
EXPIRY_SKEW_SECONDS = 360

SANDBOX_ACCOUNT_SUFFIX = '_SB1'


def resolve_account_id(account, is_sandbox=False):
    """Return the account ID, including the sandbox suffix."""
    if account is None:
        return None
    if is_sandbox is True and not account.upper().endswith(SANDBOX_ACCOUNT_SUFFIX):
        return account + SANDBOX_ACCOUNT_SUFFIX
    return account


def account_host(account_id):
    """Return the REST hostname account component."""
    return account_id.lower().replace('_', '-')


def service_base_url(account_id):
    return f'https://{account_host(account_id)}.suitetalk.api.netsuite.com'


def token_error(response):
    """Convert a token error to a user-facing exception."""
    try:
        body = response.json()
    except ValueError:
        body = {}

    error = body.get('error', '')
    description = body.get('error_description', '')
    LOGGER.error('NetSuite token request failed (%s): %s %s', response.status_code, error, description)
    reported = f' NetSuite reported: {description}' if description else ''

    if error == 'invalid_client':
        return SymonException(
            'The NetSuite client ID or client secret does not match the integration record. '
            'Update the credentials in NetSuite and on this connection, then try again.' + reported,
            'netSuite.NetSuiteInvalidOAuthClient'
        )

    if error == 'invalid_grant':
        return SymonException(
            "This connection's NetSuite authorization is no longer valid (for example the refresh "
            'token expired, was revoked, or was replaced). Reconnect the NetSuite connection and '
            'try again.' + reported,
            'netSuite.NetSuiteInvalidOAuthGrant'
        )

    if error in ('invalid_scope', 'insufficient_scope'):
        return SymonException(
            'The NetSuite integration record does not grant REST web services access. Enable '
            'the REST Web Services scope on the integration record and try again.',
            'netSuite.NetSuiteInsufficientScope'
        )

    return SymonException(
        'Could not authenticate with NetSuite using OAuth 2.0. Please check the integration '
        'configuration and try again.',
        'netSuite.NetSuiteOAuthFailed'
    )


def apply_refreshed_oauth_tokens(oauth_config, access_token, refresh_token):
    """Update the shared OAuth config dict after token refresh (same object passed into NetSuite)."""
    if oauth_config is not None:
        oauth_config['ns_access_token'] = access_token
        oauth_config['ns_refresh_token'] = refresh_token


def oauth_token_manager(account,
                        client_id,
                        client_secret,
                        refresh_token=None,
                        access_token=None,
                        is_sandbox=False,
                        oauth_config=None,
                        on_tokens_refreshed=None,
                        session=None):
    """Create the shared OAuth token manager (single source for SuiteQL REST credentials)."""

    def tokens_refreshed(access, refresh):
        apply_refreshed_oauth_tokens(oauth_config, access, refresh)
        if on_tokens_refreshed:
            on_tokens_refreshed(access, refresh)

    return NetSuiteOAuthAuthorizationCodeTokenManager(
        account_id=resolve_account_id(account, is_sandbox),
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        access_token=access_token,
        session=session,
        on_tokens_refreshed=tokens_refreshed,
    )


class NetSuiteOAuthAuthorizationCodeTokenManager:
    """Refresh OAuth 2.0 authorization-code access tokens during long imports."""

    def __init__(self,
                 account_id,
                 client_id,
                 client_secret,
                 refresh_token=None,
                 access_token=None,
                 session=None,
                 on_tokens_refreshed=None):
        self.account_id = account_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.session = session or requests.Session()
        self.on_tokens_refreshed = on_tokens_refreshed

        self._access_token = access_token
        if access_token:
            self._expires_at = time.time() + DEFAULT_TOKEN_TTL_SECONDS - EXPIRY_SKEW_SECONDS
        else:
            self._expires_at = 0

    @property
    def token_url(self):
        return f'{service_base_url(self.account_id)}{TOKEN_PATH}'

    def access_token(self):
        if self._access_token is None or time.time() >= self._expires_at:
            self._refresh()
        return self._access_token

    def invalidate(self):
        self._access_token = None
        self._expires_at = 0

    def _refresh(self):
        if not self.refresh_token:
            raise SymonException(
                'The NetSuite connection is missing a refresh token. Please reconnect and try again.',
                'netSuite.NetSuiteMissingRefreshToken'
            )

        try:
            credentials = f'{self.client_id}:{self.client_secret}'.encode('utf-8')
            response = self.session.post(
                self.token_url,
                data={
                    'grant_type': 'refresh_token',
                    'refresh_token': self.refresh_token
                },
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'Authorization': f'Basic {base64.b64encode(credentials).decode("ascii")}'
                },
                timeout=60
            )
        except requests.exceptions.ConnectionError as e:
            message = str(e)
            if 'Name or service not known' in message or 'nodename nor servname provided, or not known' in message:
                raise SymonException(
                    'The account ID provided is incorrect. Please check the account ID and try again.',
                    'netSuite.NetSuiteInvalidAccountID'
                ) from e
            raise SymonException(
                'Could not refresh the NetSuite OAuth access token.',
                'netSuite.NetSuiteOAuthFailed'
            ) from e

        if response.status_code != 200:
            raise token_error(response)

        body = response.json()
        self._access_token = body.get('access_token')
        if not self._access_token:
            raise SymonException(
                'NetSuite did not return an access token while refreshing.',
                'netSuite.NetSuiteOAuthFailed'
            )

        rotated = body.get('refresh_token')
        if rotated:
            self.refresh_token = rotated

        if self.on_tokens_refreshed:
            try:
                self.on_tokens_refreshed(self._access_token, self.refresh_token)
            except Exception:
                LOGGER.warning('OAuth token refresh callback failed', exc_info=True)

        expires_in = body.get('expires_in', DEFAULT_TOKEN_TTL_SECONDS)
        try:
            expires_in = int(expires_in)
        except (TypeError, ValueError):
            expires_in = DEFAULT_TOKEN_TTL_SECONDS

        self._expires_at = time.time() + max(expires_in - EXPIRY_SKEW_SECONDS, 0)
