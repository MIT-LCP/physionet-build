"""
Sign-in providers for linked accounts.

Each provider has one class that knows its sign-in round trip: the address
to send the user to, the state kept in the session, swapping the returned
code for a token, checking the token, and reading the account's identifier
from it. The views turn a ProviderError into a message for the user.
"""
import logging

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.crypto import constant_time_compare
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError, OAuth2Error
from requests_oauthlib import OAuth2Session

from user import validators
from user.models import LinkedAccount

logger = logging.getLogger(__name__)

# Why the user is sent to the provider
LINK = 'link'
LOGIN = 'login'


class ProviderError(Exception):
    """A sign-in round trip that failed; the text is the message for the user."""


class Provider:
    """The interface each provider implements."""
    # The LinkedAccount.Provider value and its label
    name = None
    display_name = None
    # The URL name of the settings page, and the messages the views show when
    # the account is linked to another user or can't be saved
    settings_url_name = None
    already_linked_message = None
    save_failed_message = None

    def is_configured(self):
        """Return whether the site has the settings this provider needs."""
        raise NotImplementedError

    @property
    def supports_login(self):
        """Whether users can log in with this provider."""
        raise NotImplementedError

    def authorization_url(self, request, purpose):
        """
        Return the provider address to send the user to for `purpose` (LINK or
        LOGIN), and save the state to check on the way back in the session.
        """
        raise NotImplementedError

    def exchange_code(self, request, purpose):
        """
        Check the request the provider sent the user back with, and return
        the checked token for its code.

        Raises ProviderError if the request or the token is refused.
        """
        raise NotImplementedError

    def fetch_identity(self, token):
        """Return the account's identifier and the provider_data to keep, from a token."""
        raise NotImplementedError

    def profile_url(self, external_id):
        """Return the address of the account's profile at the provider."""
        raise NotImplementedError


class OrcidProvider(Provider):
    """
    ORCID sign-in: linking, and login when ORCID_LOGIN_ENABLED is set.
    """
    name = LinkedAccount.Provider.ORCID.value
    display_name = LinkedAccount.Provider.ORCID.label
    settings_url_name = 'edit_orcid'
    already_linked_message = 'This ORCID account is already in use by another account!'
    save_failed_message = 'Failed to save ORCID account.'

    # The session key for the state, the redirect URI setting and the message
    # for a refused request, for each purpose.
    STATE_KEYS = {LINK: 'orcid_link_state', LOGIN: 'orcid_login_state'}
    REDIRECT_URI_SETTINGS = {LINK: 'ORCID_REDIRECT_URI', LOGIN: 'ORCID_LOGIN_REDIRECT_URI'}
    INVALID_REQUEST_MESSAGES = {
        LINK: 'Invalid ORCID linking request. Please try linking your account again.',
        LOGIN: 'Invalid ORCID login request. Please try logging in again.',
    }

    def is_configured(self):
        return bool(settings.ORCID_CLIENT_ID)

    @property
    def supports_login(self):
        return settings.ORCID_LOGIN_ENABLED

    def _session(self, purpose):
        return OAuth2Session(
            settings.ORCID_CLIENT_ID,
            redirect_uri=getattr(settings, self.REDIRECT_URI_SETTINGS[purpose]),
            scope=settings.ORCID_SCOPE.split(','),
        )

    def authorization_url(self, request, purpose):
        url, state = self._session(purpose).authorization_url(settings.ORCID_AUTH_URL)
        request.session[self.STATE_KEYS[purpose]] = state
        return url

    def exchange_code(self, request, purpose):
        # The state can only be used once, so it is removed even if the request is refused.
        expected_state = request.session.pop(self.STATE_KEYS[purpose], None)
        returned_state = request.GET.get('state')
        code = request.GET.get('code')
        if (not expected_state or not returned_state
                or not constant_time_compare(expected_state, returned_state) or not code):
            raise ProviderError(self.INVALID_REQUEST_MESSAGES[purpose])

        oauth_session = self._session(purpose)
        # Keep ORCID's reply, so an unexpected one can be logged.
        reply = {}

        def remember_reply(response):
            reply['response'] = response
            return response

        oauth_session.register_compliance_hook('access_token_response', remember_reply)

        try:
            token = oauth_session.fetch_token(
                settings.ORCID_TOKEN_URL,
                code=code,
                include_client_id=True,
                client_secret=settings.ORCID_CLIENT_SECRET,
                timeout=10,
            )
        except InvalidGrantError:
            raise ProviderError('Invalid Grant Error: authorization code may be expired or invalid.')
        except (OAuth2Error, requests.RequestException) as e:
            # For example, an error page instead of a token, or ORCID can't be reached.
            logger.error('ORCID token request failed: %r. %s', e, _describe_orcid_reply(reply.get('response')))
            raise ProviderError('ORCID did not respond as expected. Please try again in a few minutes.')

        try:
            validators.validate_orcid_token(token['access_token'])
            if settings.ORCID_LOGIN_ENABLED:
                validators.validate_orcid_id_token(token['id_token'])
        except ValidationError as e:
            logger.error(f'Validation Error: ORCID token validation failed. Error message: {e.message}')
            raise ProviderError('Validation Error: ORCID token validation failed.')

        return token

    def fetch_identity(self, token):
        # A missing name gives '', the old Orcid.name default.
        return token.get('orcid'), {'name': token.get('name') or ''}

    def profile_url(self, external_id):
        return f'{settings.ORCID_DOMAIN}/{external_id}'


def _describe_orcid_reply(response):
    """
    Describe ORCID's reply to a token request for the log: the status, content
    type and the start of the body. The body is left out if it might hold a token,
    in any letter case.
    """
    if response is None:
        return 'No reply from ORCID.'
    description = 'ORCID replied HTTP {} ({}).'.format(
        response.status_code, response.headers.get('Content-Type', 'no content type'))
    body = response.text
    if 'token' not in body.lower():
        description += ' Body: {!r}'.format(body[:300])
    return description


AUTH_PROVIDERS = {provider.name: provider for provider in (OrcidProvider(),)}
