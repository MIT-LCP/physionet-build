"""
Tests for the sign-in provider classes in user/providers.py.
"""
from unittest.mock import ANY, patch
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import ValidationError
from django.test import RequestFactory, SimpleTestCase, override_settings
import requests
import requests_mock
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError

from user.models import LinkedAccount
from user.providers import AUTH_PROVIDERS, LINK, LOGIN, OrcidProvider, ProviderError
from user.test_orcid import LOGIN_TOKEN, ORCID_SETTINGS, ORCID_TOKEN

STATE_KEYS = {LINK: 'orcid_link_state', LOGIN: 'orcid_login_state'}
REDIRECT_URIS = {LINK: ORCID_SETTINGS['ORCID_REDIRECT_URI'], LOGIN: ORCID_SETTINGS['ORCID_LOGIN_REDIRECT_URI']}
INVALID_REQUEST_MESSAGES = {
    LINK: 'Invalid ORCID linking request. Please try linking your account again.',
    LOGIN: 'Invalid ORCID login request. Please try logging in again.',
}
RETRY_MESSAGE = 'ORCID did not respond as expected. Please try again in a few minutes.'
VALIDATION_MESSAGE = 'Validation Error: ORCID token validation failed.'


@override_settings(
    ORCID_LOGIN_ENABLED=False, ORCID_DOMAIN='https://sandbox.orcid.org', **ORCID_SETTINGS,
)
class OrcidProviderTests(SimpleTestCase):
    """The ORCID provider, called directly with a request and a real session."""

    def setUp(self):
        self.provider = AUTH_PROVIDERS['orcid']

    def make_request(self, params=None, session=None):
        request = RequestFactory().get('/', params or {})
        SessionMiddleware(lambda r: None).process_request(request)
        for key, value in (session or {}).items():
            request.session[key] = value
        return request

    def callback_request(self, purpose, state='expected', code='abc123'):
        """A request coming back from ORCID, with the state saved for `purpose`."""
        params = {'state': state}
        if code is not None:
            params['code'] = code
        return self.make_request(params, session={STATE_KEYS[purpose]: 'expected'})

    def assert_refused(self, request, purpose, message):
        with self.assertRaises(ProviderError) as cm:
            self.provider.exchange_code(request, purpose)
        self.assertEqual(str(cm.exception), message)

    def test_registry(self):
        self.assertIsInstance(self.provider, OrcidProvider)
        self.assertEqual(self.provider.name, LinkedAccount.Provider.ORCID.value)
        self.assertEqual(self.provider.name, 'orcid')
        self.assertEqual(self.provider.display_name, LinkedAccount.Provider.ORCID.label)

    def test_is_configured(self):
        self.assertTrue(self.provider.is_configured())
        with self.settings(ORCID_CLIENT_ID=False):
            self.assertFalse(self.provider.is_configured())

    def test_supports_login(self):
        self.assertFalse(self.provider.supports_login)
        with self.settings(ORCID_LOGIN_ENABLED=True):
            self.assertTrue(self.provider.supports_login)

    @override_settings(ORCID_SCOPE='/read-limited,/activities/update')
    def test_link_authorization_url(self):
        request = self.make_request()
        url = self.provider.authorization_url(request, LINK)

        parsed = urlparse(url)
        self.assertEqual(f'{parsed.scheme}://{parsed.netloc}{parsed.path}', settings.ORCID_AUTH_URL)
        query = parse_qs(parsed.query)
        self.assertEqual(query['response_type'], ['code'])
        self.assertEqual(query['client_id'], [settings.ORCID_CLIENT_ID])
        self.assertEqual(query['redirect_uri'], [settings.ORCID_REDIRECT_URI])
        self.assertEqual(query['scope'], ['/read-limited /activities/update'])
        self.assertEqual(request.session['orcid_link_state'], query['state'][0])
        self.assertNotIn('orcid_login_state', request.session)

    def test_login_authorization_url(self):
        request = self.make_request(session={'orcid_link_state': 'link-state'})
        url = self.provider.authorization_url(request, LOGIN)

        query = parse_qs(urlparse(url).query)
        self.assertEqual(query['redirect_uri'], [settings.ORCID_LOGIN_REDIRECT_URI])
        self.assertEqual(query['scope'], ['/read-limited'])
        self.assertEqual(request.session['orcid_login_state'], query['state'][0])
        self.assertEqual(request.session['orcid_link_state'], 'link-state')

    def test_exchange_code(self):
        for purpose in (LINK, LOGIN):
            with self.subTest(purpose=purpose):
                request = self.callback_request(purpose)
                with patch('user.providers.OAuth2Session.fetch_token', autospec=True,
                           return_value=dict(ORCID_TOKEN)) as mock_fetch_token:
                    token = self.provider.exchange_code(request, purpose)

                self.assertEqual(token, ORCID_TOKEN)
                mock_fetch_token.assert_called_once_with(
                    ANY, settings.ORCID_TOKEN_URL, code='abc123', include_client_id=True,
                    client_secret=settings.ORCID_CLIENT_SECRET, timeout=10,
                )
                oauth_session = mock_fetch_token.call_args.args[0]
                self.assertEqual(oauth_session.redirect_uri, REDIRECT_URIS[purpose])
                self.assertNotIn(STATE_KEYS[purpose], request.session)

    def test_bad_request_is_refused(self):
        for purpose, other in ((LINK, LOGIN), (LOGIN, LINK)):
            cases = {
                'no saved state': self.make_request({'state': 'expected', 'code': 'abc123'}),
                'wrong state': self.callback_request(purpose, state='wrong'),
                'no code': self.callback_request(purpose, code=None),
                'state of the other purpose': self.make_request(
                    {'state': 'expected', 'code': 'abc123'}, session={STATE_KEYS[other]: 'expected'},
                ),
            }
            for case, request in cases.items():
                with self.subTest(purpose=purpose, case=case):
                    with patch('user.providers.OAuth2Session.fetch_token') as mock_fetch_token:
                        self.assert_refused(request, purpose, INVALID_REQUEST_MESSAGES[purpose])

                    mock_fetch_token.assert_not_called()
                    self.assertNotIn(STATE_KEYS[purpose], request.session)

    def test_expired_code_is_refused(self):
        request = self.callback_request(LINK)
        with patch('user.providers.OAuth2Session.fetch_token', side_effect=InvalidGrantError()):
            self.assert_refused(
                request, LINK, 'Invalid Grant Error: authorization code may be expired or invalid.',
            )

    def test_unexpected_reply_is_refused_and_logged(self):
        """ORCID sends an error page instead of a token, or can't be reached: the reply is described in the log."""
        replies = {
            'error page': (
                {'status_code': 502, 'text': '<html>Bad Gateway</html>', 'headers': {'Content-Type': 'text/html'}},
                ['MissingTokenError', 'HTTP 502 (text/html)', 'Bad Gateway'], [],
            ),
            'reply with a token': (
                {'json': {'refresh_token': 'secret-refresh-token'}}, ['HTTP 200'], ['secret-refresh-token'],
            ),
            'reply with a token in another case': (
                {'status_code': 500, 'text': 'Access_TOKEN=secret-value'}, ['HTTP 500'], ['secret-value'],
            ),
        }
        for case, (reply, logged, not_logged) in replies.items():
            with self.subTest(case=case):
                request = self.callback_request(LINK)
                with requests_mock.Mocker() as mocker, self.assertLogs('user.providers', 'ERROR') as logs:
                    mocker.post(settings.ORCID_TOKEN_URL, **reply)
                    self.assert_refused(request, LINK, RETRY_MESSAGE)

                self.assertEqual(len(logs.output), 1)
                for text in logged:
                    self.assertIn(text, logs.output[0])
                for text in not_logged:
                    self.assertNotIn(text, logs.output[0])

        with self.subTest(case='no reply'):
            request = self.callback_request(LINK)
            with patch('user.providers.OAuth2Session.fetch_token', side_effect=requests.ConnectionError()):
                with self.assertLogs('user.providers', 'ERROR') as logs:
                    self.assert_refused(request, LINK, RETRY_MESSAGE)

            self.assertIn('No reply from ORCID.', logs.output[0])

    def test_malformed_access_token_is_refused(self):
        request = self.callback_request(LINK)
        with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(ORCID_TOKEN, access_token='bad')):
            with self.assertLogs('user.providers', 'ERROR') as logs:
                self.assert_refused(request, LINK, VALIDATION_MESSAGE)

        self.assertIn('ORCID token is not in expected format.', logs.output[0])

    def test_id_token_is_checked_when_login_is_on(self):
        with self.subTest(login='on'), self.settings(ORCID_LOGIN_ENABLED=True):
            request = self.callback_request(LINK)
            with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(LOGIN_TOKEN)), \
                    patch('user.validators.validate_orcid_id_token') as mock_validate_id_token:
                self.assertEqual(self.provider.exchange_code(request, LINK), LOGIN_TOKEN)

            mock_validate_id_token.assert_called_once_with(LOGIN_TOKEN['id_token'])

        with self.subTest(login='off'):
            request = self.callback_request(LINK)
            with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(LOGIN_TOKEN)), \
                    patch('user.validators.validate_orcid_id_token') as mock_validate_id_token:
                self.provider.exchange_code(request, LINK)

            mock_validate_id_token.assert_not_called()

        with self.subTest(login='on, check fails'), self.settings(ORCID_LOGIN_ENABLED=True):
            request = self.callback_request(LOGIN)
            with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(LOGIN_TOKEN)), \
                    patch('user.validators.validate_orcid_id_token', side_effect=ValidationError('bad signature')), \
                    self.assertLogs('user.providers', 'ERROR'):
                self.assert_refused(request, LOGIN, VALIDATION_MESSAGE)

    def test_fetch_identity(self):
        self.assertEqual(
            self.provider.fetch_identity(ORCID_TOKEN), (ORCID_TOKEN['orcid'], {'name': ORCID_TOKEN['name']}),
        )
        token = {key: value for key, value in ORCID_TOKEN.items() if key != 'name'}
        self.assertEqual(self.provider.fetch_identity(token), (ORCID_TOKEN['orcid'], {'name': ''}))

    def test_profile_url(self):
        self.assertEqual(
            self.provider.profile_url('0000-0002-1825-0097'), 'https://sandbox.orcid.org/0000-0002-1825-0097',
        )
