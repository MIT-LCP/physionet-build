"""
Tests for ORCID account linking, login, sign-up and activation, and the User
ORCID helpers, including the OAuth state check.
"""
import importlib.util
import re
from smtplib import SMTPException
from unittest import skipIf
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import NoReverseMatch, resolve, reverse
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
import requests
import requests_mock
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError

from physionet.urls import urlpatterns as root_urlpatterns
from user import forms, views
from user.models import LinkedAccount, Orcid
from user.providers import LINK, LOGIN, OrcidProvider, ProviderError
from user.test_linked_accounts import assert_linked_account_matches, make_linked_orcid

User = get_user_model()

ORCID_SETTINGS = {
    'ORCID_CLIENT_ID': 'APP-TEST',
    'ORCID_CLIENT_SECRET': 'test-secret',
    'ORCID_REDIRECT_URI': 'http://testserver/authorcid/',
    'ORCID_LOGIN_REDIRECT_URI': 'http://testserver/authorcid_login/',
    'ORCID_SCOPE': '/read-limited',
    'ORCID_AUTH_URL': 'https://sandbox.orcid.org/oauth/authorize',
    'ORCID_TOKEN_URL': 'https://sandbox.orcid.org/oauth/token',
}

ORCID_TOKEN = {
    'orcid': '0000-0002-1825-0097',
    'name': 'Test User',
    'access_token': 'c4548597-e368-4acb-bd06-1d8bcf13de46',
    'refresh_token': '3c68e7a9-7418-4d8d-bf31-1afcd2b7c742',
    'token_type': 'bearer',
    'scope': '/read-limited',
    'expires_at': 2242899965.166591,
}

OTHER_ORCID_ID = '0000-0001-5109-3700'
NEW_ACCESS_TOKEN = 'a1b2c3d4-e5f6-a7b8-c9d0-e1f2a3b4c5d6'

# With ORCID_LOGIN_ENABLED on, the view also requires a signed id_token (ORCID sends one for the openid scope).
LOGIN_TOKEN = dict(ORCID_TOKEN, id_token='test-id-token')

ORCID_LOGIN_URL_NAMES = {'auth_orcid_login', 'orcid_init_login', 'orcid_register', 'orcid_activate_user'}


def orcid_login_urlpatterns():
    """
    Return the ORCID login routes from user/urls.py. That file only adds them
    when ORCID_LOGIN_ENABLED is set at startup, so run it again with the
    setting on, as a separate module (the imported user.urls is unchanged).
    """
    with override_settings(ORCID_LOGIN_ENABLED=True):
        spec = importlib.util.find_spec('user.urls')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    patterns = [p for p in module.urlpatterns if getattr(p, 'name', None) in ORCID_LOGIN_URL_NAMES]
    if len(patterns) != len(ORCID_LOGIN_URL_NAMES):
        raise RuntimeError('The ORCID login routes in user/urls.py have changed')
    return patterns


# URL configuration for OrcidLoginTests: the ORCID login routes plus the site's own.
urlpatterns = orcid_login_urlpatterns() + root_urlpatterns


def create_other_user_linked_account(username, orcid_id):
    """
    Give another user a LinkedAccount row with this iD, but no Orcid row. The
    "already linked" checks before saving refuse it; with those checks patched
    to miss it, it stands in for another user linking the same iD at the same
    moment, so only the database refuses it.
    """
    other = User.objects.create_user(username=username, email=f'{username}@example.com', password='testpass123')
    return LinkedAccount.objects.create(
        user=other, provider=LinkedAccount.Provider.ORCID, external_id=orcid_id, linked_at=timezone.now(),
    )


@override_settings(ORCID_LOGIN_ENABLED=False, **ORCID_SETTINGS)
class OrcidLinkStateTests(TestCase):
    """The ORCID link callback only accepts a code with the state it issued."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='orcidtest', email='orcidtest@example.com', password='testpass123',
        )
        self.user.is_active = True
        self.user.save()
        self.client.force_login(self.user)

    def start_link(self):
        response = self.client.post(reverse('edit_orcid'), {'request_orcid': '1'})
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlparse(response.url).query)['state'][0]

    def test_start_link_stores_state(self):
        state = self.start_link()
        self.assertEqual(self.client.session[OrcidProvider.STATE_KEYS[LINK]], state)

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_callback_without_session_state_is_rejected(self, mock_fetch):
        response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': 'anything'})

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        mock_fetch.assert_not_called()
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_callback_with_wrong_state_is_rejected(self, mock_fetch):
        self.start_link()
        response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': 'wrong'})

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        mock_fetch.assert_not_called()
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any('Invalid ORCID linking request' in m for m in messages))

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_callback_without_state_is_rejected(self, mock_fetch):
        self.start_link()
        response = self.client.get(reverse('auth_orcid'), {'code': 'abc123'})

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        mock_fetch.assert_not_called()

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_callback_without_code_is_rejected(self, mock_fetch):
        state = self.start_link()
        response = self.client.get(reverse('auth_orcid'), {'state': state})

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        mock_fetch.assert_not_called()

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_callback_with_matching_state_links_account(self, mock_fetch):
        mock_fetch.return_value = dict(ORCID_TOKEN)
        state = self.start_link()
        response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        mock_fetch.assert_called_once()
        self.assertEqual(Orcid.objects.get(user=self.user).orcid_id, ORCID_TOKEN['orcid'])
        self.assertNotIn(OrcidProvider.STATE_KEYS[LINK], self.client.session)

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_state_cannot_be_reused(self, mock_fetch):
        mock_fetch.return_value = dict(ORCID_TOKEN)
        state = self.start_link()
        self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})
        self.client.get(reverse('auth_orcid'), {'code': 'def456', 'state': state})

        mock_fetch.assert_called_once()


@override_settings(ORCID_LOGIN_ENABLED=True, **ORCID_SETTINGS)
class OrcidLoginStateTests(TestCase):
    """
    The ORCID login URLs are only registered when ORCID_LOGIN_ENABLED is set
    at startup, so these tests call the views directly.
    """

    def setUp(self):
        self.factory = RequestFactory()

    def make_request(self, path, params=None, session=None):
        request = self.factory.get(path, params or {})
        SessionMiddleware(lambda r: None).process_request(request)
        for key, value in (session or {}).items():
            request.session[key] = value
        request.user = AnonymousUser()
        request._messages = FallbackStorage(request)
        return request

    def test_init_login_sends_and_stores_state(self):
        request = self.make_request('/orcid_init_login')
        response = views.orcid_init_login(request)

        self.assertEqual(response.status_code, 302)
        state = parse_qs(urlparse(response.url).query)['state'][0]
        self.assertTrue(state)
        self.assertEqual(request.session[OrcidProvider.STATE_KEYS[LOGIN]], state)

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_login_callback_with_wrong_state_is_rejected(self, mock_fetch):
        request = self.make_request(
            '/authorcid_login/', {'code': 'abc123', 'state': 'wrong'},
            session={OrcidProvider.STATE_KEYS[LOGIN]: 'expected'},
        )
        response = views.auth_orcid_login(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('login'))
        mock_fetch.assert_not_called()

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_login_callback_without_session_state_is_rejected(self, mock_fetch):
        request = self.make_request('/authorcid_login/', {'code': 'abc123', 'state': 'anything'})
        views.auth_orcid_login(request)

        mock_fetch.assert_not_called()

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_login_callback_with_matching_state_exchanges_code(self, mock_fetch):
        mock_fetch.side_effect = InvalidGrantError()
        request = self.make_request(
            '/authorcid_login/', {'code': 'abc123', 'state': 'expected'},
            session={OrcidProvider.STATE_KEYS[LOGIN]: 'expected'},
        )
        views.auth_orcid_login(request)

        mock_fetch.assert_called_once()
        self.assertNotIn(OrcidProvider.STATE_KEYS[LOGIN], request.session)


@override_settings(ORCID_LOGIN_ENABLED=False, ORCID_DOMAIN='https://sandbox.orcid.org', **ORCID_SETTINGS)
class OrcidLinkTests(TestCase):
    """Linking and unlinking an ORCID account from the user's settings page."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='orcidlink', email='orcidlink@example.com', password='testpass123',
        )
        self.user.is_active = True
        self.user.save()
        self.client.force_login(self.user)

    def start_link(self):
        response = self.client.post(reverse('edit_orcid'), {'request_orcid': '1'})
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlparse(response.url).query)['state'][0]

    def link(self, token):
        """
        Run the link flow with ORCID's token endpoint mocked to return `token`,
        so the view's own token validation still runs.
        """
        state = self.start_link()
        with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(token)) as mock_fetch_token:
            response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})
        mock_fetch_token.assert_called_once()
        return response

    def link_with_check_missed(self, token):
        """
        Run link(token) with the check before saving answering "not in use", as if
        another user linked the iD just after it. The check after the database
        refuses the save runs for real.
        """
        real_check = views.held_by_another_user

        def check(*args):
            return False if mock_check.call_count == 1 else real_check(*args)

        with patch('user.views.held_by_another_user', side_effect=check) as mock_check:
            response = self.link(token)
        self.assertEqual(mock_check.call_count, 2)
        return response

    def create_other_user_link(self):
        other = User.objects.create_user(
            username='orcidother', email='orcidother@example.com', password='testpass123',
        )
        return make_linked_orcid(
            other, orcid_id=ORCID_TOKEN['orcid'], name='Other User', access_token=NEW_ACCESS_TOKEN,
        )

    def assert_link_refused(self, response):
        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['This ORCID account is already in use by another account!'])

    def test_settings_page_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse('edit_orcid'))

        self.assertRedirects(
            response, f"{settings.LOGIN_URL}?next={reverse('edit_orcid')}", fetch_redirect_response=False,
        )

    def test_settings_page_without_link(self):
        response = self.client.get(reverse('edit_orcid'))

        self.assertContains(response, 'No ORCID iD linked.')
        self.assertContains(response, 'name="request_orcid"')
        self.assertNotContains(response, 'name="remove_orcid"')

    def test_settings_page_with_link(self):
        make_linked_orcid(self.user, orcid_id=ORCID_TOKEN['orcid'])
        response = self.client.get(reverse('edit_orcid'))

        self.assertContains(response, f"{settings.ORCID_DOMAIN}/{ORCID_TOKEN['orcid']}")
        self.assertContains(response, 'name="remove_orcid"')
        self.assertNotContains(response, 'No ORCID iD linked.')
        self.assertNotContains(response, 'name="request_orcid"')

    def test_settings_page_reads_linked_accounts(self):
        # Linked only in the new table: a new row left without an old one, e.g.
        # after an old row was deleted outside the views.
        LinkedAccount.objects.create(
            user=self.user, provider=LinkedAccount.Provider.ORCID, external_id=ORCID_TOKEN['orcid'],
            linked_at=timezone.now(),
        )

        response = self.client.get(reverse('edit_orcid'))

        self.assertContains(response, f"{settings.ORCID_DOMAIN}/{ORCID_TOKEN['orcid']}")
        self.assertContains(response, 'name="remove_orcid"')
        self.assertNotContains(response, 'name="request_orcid"')

        response = self.client.post(reverse('edit_orcid'), {'remove_orcid': '1'})

        self.assertContains(response, 'No ORCID iD linked.')
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, [])
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())

    def test_settings_page_with_empty_id(self):
        # An old row with an empty iD can't be copied to the new table, so it
        # doesn't count as linked.
        Orcid.objects.create(user=self.user, orcid_id='')

        response = self.client.get(reverse('edit_orcid'))

        self.assertContains(response, 'No ORCID iD linked.')
        self.assertContains(response, 'name="request_orcid"')
        self.assertNotContains(response, 'name="remove_orcid"')

    @patch('user.providers.OAuth2Session.fetch_token')
    def test_callback_requires_login(self, mock_fetch_token):
        self.client.logout()
        orcid_count = Orcid.objects.count()
        response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': 'anything'})

        self.assertEqual(response.status_code, 302)
        url = urlparse(response.url)
        self.assertEqual(url.path, settings.LOGIN_URL)
        self.assertEqual(parse_qs(url.query)['next'], [f"{reverse('auth_orcid')}?code=abc123&state=anything"])
        mock_fetch_token.assert_not_called()
        self.assertEqual(Orcid.objects.count(), orcid_count)

    # Two scopes, so the view's split(',') of ORCID_SCOPE is checked too.
    @override_settings(ORCID_SCOPE='/read-limited,/activities/update')
    def test_link_redirects_to_orcid(self):
        response = self.client.post(reverse('edit_orcid'), {'request_orcid': '1'})

        self.assertEqual(response.status_code, 302)
        url = urlparse(response.url)
        query = parse_qs(url.query)
        self.assertEqual(f'{url.scheme}://{url.netloc}{url.path}', ORCID_SETTINGS['ORCID_AUTH_URL'])
        self.assertEqual(query['response_type'], ['code'])
        self.assertEqual(query['client_id'], [ORCID_SETTINGS['ORCID_CLIENT_ID']])
        self.assertEqual(query['redirect_uri'], [ORCID_SETTINGS['ORCID_REDIRECT_URI']])
        self.assertEqual(query['scope'], ['/read-limited /activities/update'])

    def test_link_saves_id_name_and_tokens(self):
        response = self.link(ORCID_TOKEN)

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        orcid = Orcid.objects.get(user=self.user)
        self.assertEqual(orcid.orcid_id, ORCID_TOKEN['orcid'])
        self.assertEqual(orcid.name, ORCID_TOKEN['name'])
        self.assertEqual(orcid.access_token, ORCID_TOKEN['access_token'])
        self.assertEqual(orcid.refresh_token, ORCID_TOKEN['refresh_token'])
        self.assertEqual(orcid.token_type, ORCID_TOKEN['token_type'])
        self.assertEqual(orcid.token_scope, ORCID_TOKEN['scope'])
        # expires_at is a float; SQLite and PostgreSQL round-trip the DecimalField differently.
        self.assertAlmostEqual(float(orcid.token_expiration), ORCID_TOKEN['expires_at'], places=3)

    def test_link_same_id_again_updates_the_row(self):
        self.link(ORCID_TOKEN)
        first = Orcid.objects.get(user=self.user)

        self.link(dict(ORCID_TOKEN, name='New Name', access_token=NEW_ACCESS_TOKEN))

        orcid = Orcid.objects.get(user=self.user)
        self.assertEqual(orcid.pk, first.pk)
        self.assertEqual(orcid.orcid_id, ORCID_TOKEN['orcid'])
        self.assertEqual(orcid.name, 'New Name')
        self.assertEqual(orcid.access_token, NEW_ACCESS_TOKEN)

    def test_link_different_id_updates_the_row(self):
        self.link(ORCID_TOKEN)
        first = Orcid.objects.get(user=self.user)

        self.link(dict(ORCID_TOKEN, orcid=OTHER_ORCID_ID, access_token=NEW_ACCESS_TOKEN))

        orcid = Orcid.objects.get(user=self.user)
        self.assertEqual(orcid.pk, first.pk)
        self.assertEqual(orcid.orcid_id, OTHER_ORCID_ID)
        self.assertEqual(orcid.access_token, NEW_ACCESS_TOKEN)
        self.assertFalse(Orcid.objects.filter(orcid_id=ORCID_TOKEN['orcid']).exists())

    def test_link_malformed_id_saves_nothing(self):
        # A malformed iD still raises ValidationError (a server error), but the row
        # is validated before it is saved, so nothing is left behind.
        with self.assertLogs('django.request', 'ERROR'):
            with self.assertRaises(ValidationError):
                self.link(dict(ORCID_TOKEN, orcid='not-an-orcid-id'))

        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())

    def test_link_copies_the_link_to_linked_accounts(self):
        self.link(ORCID_TOKEN)

        assert_linked_account_matches(self, self.user, LinkedAccount.Provider.ORCID)
        linked = LinkedAccount.objects.get(user=self.user, provider=LinkedAccount.Provider.ORCID)
        self.assertEqual(linked.external_id, ORCID_TOKEN['orcid'])
        # The tokens stay in the Orcid table only.
        self.assertEqual(Orcid.objects.get(user=self.user).access_token, ORCID_TOKEN['access_token'])

    def test_link_different_id_updates_linked_account(self):
        self.link(ORCID_TOKEN)
        first = LinkedAccount.objects.get(user=self.user, provider=LinkedAccount.Provider.ORCID)

        self.link(dict(ORCID_TOKEN, orcid=OTHER_ORCID_ID, name='New Name', access_token=NEW_ACCESS_TOKEN))

        assert_linked_account_matches(self, self.user, LinkedAccount.Provider.ORCID)
        linked = LinkedAccount.objects.get(user=self.user, provider=LinkedAccount.Provider.ORCID)
        self.assertEqual(linked.pk, first.pk)
        self.assertEqual(linked.external_id, OTHER_ORCID_ID)
        self.assertEqual(linked.provider_data, {'name': 'New Name'})

    def test_link_clash_at_save_is_refused(self):
        other_linked = create_other_user_linked_account('orcidother', ORCID_TOKEN['orcid'])

        response = self.link_with_check_missed(ORCID_TOKEN)

        # The Orcid row saved before the refusal is rolled back.
        self.assert_link_refused(response)
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())
        self.assertEqual(
            list(LinkedAccount.objects.filter(external_id=ORCID_TOKEN['orcid']).values_list('pk', flat=True)),
            [other_linked.pk],
        )

    def test_link_clash_at_save_keeps_own_link(self):
        own_link = make_linked_orcid(self.user, orcid_id=OTHER_ORCID_ID, name='Own Name')
        create_other_user_linked_account('orcidother', ORCID_TOKEN['orcid'])

        response = self.link_with_check_missed(ORCID_TOKEN)

        self.assert_link_refused(response)
        own_link.refresh_from_db()
        self.assertEqual(own_link.orcid_id, OTHER_ORCID_ID)
        self.assertEqual(own_link.name, 'Own Name')
        assert_linked_account_matches(self, self.user, LinkedAccount.Provider.ORCID)

    def test_link_empty_id_saves_nothing(self):
        # An empty iD passes full_clean() (the field may be blank) but can't be
        # copied to LinkedAccount, so neither row is saved.
        with self.assertLogs('user.views', 'ERROR') as logs:
            response = self.link(dict(ORCID_TOKEN, orcid=''))
        self.assertIn('ORCID account save failed', logs.output[0])

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['Failed to save ORCID account.'])
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())

    def test_link_other_database_error_saves_nothing(self):
        # An IntegrityError that is not a clash with another user's link is not
        # hidden behind the "in use" message.
        with patch('user.views.sync_user', side_effect=IntegrityError('test error')):
            with self.assertLogs('django.request', 'ERROR'):
                with self.assertRaises(IntegrityError):
                    self.link(ORCID_TOKEN)

        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())

    def test_link_own_id_again_other_database_error_keeps_own_link(self):
        # The user's own rows hold the iD, which is not a clash with another user.
        make_linked_orcid(self.user, orcid_id=ORCID_TOKEN['orcid'], name='Own Name')

        with patch('user.views.sync_user', side_effect=IntegrityError('test error')):
            with self.assertLogs('django.request', 'ERROR'):
                with self.assertRaises(IntegrityError):
                    self.link(dict(ORCID_TOKEN, name='New Name'))

        self.assertEqual(Orcid.objects.get(user=self.user).name, 'Own Name')
        assert_linked_account_matches(self, self.user, LinkedAccount.Provider.ORCID)

    def test_link_id_of_another_user_is_refused(self):
        other_link = self.create_other_user_link()

        response = self.link(ORCID_TOKEN)

        self.assert_link_refused(response)
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        other_link.refresh_from_db()
        self.assertEqual(other_link.name, 'Other User')
        self.assertEqual(other_link.access_token, NEW_ACCESS_TOKEN)

    def test_link_id_of_another_user_keeps_own_link(self):
        own_link = make_linked_orcid(self.user, orcid_id=OTHER_ORCID_ID, name='Own Name')
        other_link = self.create_other_user_link()

        response = self.link(ORCID_TOKEN)

        self.assert_link_refused(response)
        own_link.refresh_from_db()
        self.assertEqual(own_link.orcid_id, OTHER_ORCID_ID)
        self.assertEqual(own_link.name, 'Own Name')
        other_link.refresh_from_db()
        self.assertEqual(other_link.name, 'Other User')
        self.assertEqual(other_link.access_token, NEW_ACCESS_TOKEN)

    def test_link_id_in_linked_accounts_of_another_user_is_refused_before_saving(self):
        own_link = make_linked_orcid(self.user, orcid_id=OTHER_ORCID_ID, name='Own Name')
        create_other_user_linked_account('orcidother', ORCID_TOKEN['orcid'])

        with patch('user.views.sync_user', wraps=views.sync_user) as mock_sync_user:
            response = self.link(ORCID_TOKEN)

        self.assert_link_refused(response)
        mock_sync_user.assert_not_called()
        own_link.refresh_from_db()
        self.assertEqual(own_link.orcid_id, OTHER_ORCID_ID)
        self.assertEqual(own_link.name, 'Own Name')
        assert_linked_account_matches(self, self.user, LinkedAccount.Provider.ORCID)

    def test_link_id_in_old_table_of_another_user_is_refused(self):
        # Another user's old row that was never copied to the new table.
        other = User.objects.create_user(
            username='orcidother', email='orcidother@example.com', password='testpass123',
        )
        Orcid.objects.create(user=other, orcid_id=ORCID_TOKEN['orcid'])

        response = self.link(ORCID_TOKEN)

        self.assert_link_refused(response)
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())

    def test_expired_code_links_nothing(self):
        state = self.start_link()
        with patch('user.providers.OAuth2Session.fetch_token', side_effect=InvalidGrantError()) as mock_fetch_token:
            response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        mock_fetch_token.assert_called_once()
        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['Invalid Grant Error: authorization code may be expired or invalid.'])
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())

    def assert_retry_message(self, response):
        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['ORCID did not respond as expected. Please try again in a few minutes.'])
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())

    def test_error_page_from_orcid_links_nothing(self):
        """ORCID (or a proxy) sends an error page instead of a token: no 500, and the reply is logged."""
        state = self.start_link()
        with requests_mock.Mocker() as mocker, self.assertLogs('user.providers', 'ERROR') as logs:
            mocker.post(settings.ORCID_TOKEN_URL, status_code=502, text='<html>Bad Gateway</html>',
                        headers={'Content-Type': 'text/html'})
            response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assert_retry_message(response)
        self.assertIn('MissingTokenError', logs.output[0])
        self.assertIn('HTTP 502 (text/html)', logs.output[0])
        self.assertIn('Bad Gateway', logs.output[0])

    def test_reply_that_may_hold_a_token_is_not_logged(self):
        state = self.start_link()
        with requests_mock.Mocker() as mocker, self.assertLogs('user.providers', 'ERROR') as logs:
            mocker.post(settings.ORCID_TOKEN_URL, json={'refresh_token': 'secret-refresh-token'})
            self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assertNotIn('secret-refresh-token', logs.output[0])

    def test_reply_that_may_hold_a_token_in_another_case_is_not_logged(self):
        state = self.start_link()
        with requests_mock.Mocker() as mocker, self.assertLogs('user.providers', 'ERROR') as logs:
            mocker.post(settings.ORCID_TOKEN_URL, status_code=500, text='Access_TOKEN=secret-value')
            self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assertNotIn('secret-value', logs.output[0])
        self.assertIn('HTTP 500', logs.output[0])

    def test_token_request_has_a_timeout(self):
        state = self.start_link()
        with patch('user.providers.OAuth2Session.fetch_token', side_effect=requests.Timeout()) as mock_fetch_token:
            with self.assertLogs('user.providers', 'ERROR'):
                response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assertEqual(mock_fetch_token.call_args.kwargs['timeout'], 10)
        self.assert_retry_message(response)

    def test_orcid_unreachable_links_nothing(self):
        state = self.start_link()
        with patch('user.providers.OAuth2Session.fetch_token', side_effect=requests.ConnectionError()):
            with self.assertLogs('user.providers', 'ERROR') as logs:
                response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assert_retry_message(response)
        self.assertIn('No reply from ORCID', logs.output[0])

    def test_malformed_access_token_links_nothing(self):
        with self.assertLogs('user.providers', 'ERROR'):
            response = self.link(dict(ORCID_TOKEN, access_token='not-a-token'))

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['Validation Error: ORCID token validation failed.'])
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())

    def test_provider_error_in_link_callback_shows_its_message(self):
        state = self.start_link()
        with patch('user.providers.OrcidProvider.exchange_code', side_effect=ProviderError('made-up message')):
            response = self.client.get(reverse('auth_orcid'), {'code': 'abc123', 'state': state})

        self.assertRedirects(response, reverse('edit_orcid'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['made-up message'])
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())

    def test_unlink_deletes_the_row(self):
        make_linked_orcid(self.user, orcid_id=OTHER_ORCID_ID)
        other_link = self.create_other_user_link()

        response = self.client.post(reverse('edit_orcid'), {'remove_orcid': '1'})

        self.assertContains(response, 'No ORCID iD linked.')
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, [])
        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertTrue(Orcid.objects.filter(pk=other_link.pk).exists())

    def test_unlink_with_nothing_linked_shows_an_error(self):
        orcid_count = Orcid.objects.count()

        response = self.client.post(reverse('edit_orcid'), {'remove_orcid': '1'})

        self.assertContains(response, 'No ORCID iD linked.')
        self.assertContains(response, 'Object Does Not Exist Error: tried to unlink an object which does not exist.')
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['Object Does Not Exist Error: tried to unlink an object which does not exist.'])
        self.assertEqual(Orcid.objects.count(), orcid_count)

    def test_unlink_deletes_linked_account(self):
        make_linked_orcid(self.user, orcid_id=OTHER_ORCID_ID)
        other_link = self.create_other_user_link()

        self.client.post(reverse('edit_orcid'), {'remove_orcid': '1'})

        self.assertFalse(Orcid.objects.filter(user=self.user).exists())
        self.assertFalse(LinkedAccount.objects.filter(user=self.user).exists())
        assert_linked_account_matches(self, other_link.user, LinkedAccount.Provider.ORCID)


@override_settings(
    ROOT_URLCONF=__name__,
    ORCID_LOGIN_ENABLED=True,
    AUTHENTICATION_BACKENDS=settings.AUTHENTICATION_BACKENDS + ['user.backends.OrcidAuthBackend'],
    **ORCID_SETTINGS,
)
class OrcidLoginTests(TestCase):
    """
    Logging in, signing up and activating with ORCID. The login routes and backend are only
    registered when ORCID_LOGIN_ENABLED is set at startup, so this class adds them.
    """

    def start_login(self, client=None):
        client = client or self.client
        response = client.get(reverse('orcid_init_login'))
        self.assertEqual(response.status_code, 302)
        return parse_qs(urlparse(response.url).query)['state'][0]

    def login(self, token, client=None):
        """
        Run the login flow with ORCID's token endpoint mocked to return `token`. The
        id_token signature check is mocked too, as it fetches ORCID's public keys;
        the view's access token validation still runs.
        """
        client = client or self.client
        state = self.start_login(client)
        with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(token)) as mock_fetch_token:
            with patch('user.validators.validate_orcid_id_token') as mock_validate_id_token:
                response = client.get(reverse('auth_orcid_login'), {'code': 'abc123', 'state': state})
        mock_fetch_token.assert_called_once()
        mock_validate_id_token.assert_called_once_with(token['id_token'])
        return response

    def create_linked_user(self, is_active):
        user = User.objects.create_user(
            username='orcidlogin', email='orcidlogin@example.com', password='testpass123', is_active=is_active,
        )
        make_linked_orcid(user, orcid_id=ORCID_TOKEN['orcid'])
        return user

    def activation_url(self, user, token):
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        return reverse('orcid_activate_user', kwargs={'uidb64': uidb64, 'token': token})

    def assert_sent_to_login(self, response):
        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['Please log in with ORCID before creating an account.'])

    def assert_register_refused(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'user/orcid_register.html')
        errors = response.context['form'].non_field_errors()
        self.assertEqual(errors, ['This ORCID iD is already linked to an account.'])
        self.assertContains(response, 'This ORCID iD is already linked to an account.')

    def test_init_login_redirects_to_orcid(self):
        response = self.client.get(reverse('orcid_init_login'))

        self.assertEqual(response.status_code, 302)
        url = urlparse(response.url)
        query = parse_qs(url.query)
        self.assertEqual(f'{url.scheme}://{url.netloc}{url.path}', ORCID_SETTINGS['ORCID_AUTH_URL'])
        self.assertEqual(query['response_type'], ['code'])
        self.assertEqual(query['client_id'], [ORCID_SETTINGS['ORCID_CLIENT_ID']])
        self.assertEqual(query['redirect_uri'], [ORCID_SETTINGS['ORCID_LOGIN_REDIRECT_URI']])
        self.assertEqual(query['scope'], [ORCID_SETTINGS['ORCID_SCOPE']])
        self.assertEqual(query['state'], [self.client.session[OrcidProvider.STATE_KEYS[LOGIN]]])

    # Two scopes: ORCID expects them joined by a space.
    @override_settings(ORCID_SCOPE='/read-limited,/activities/update')
    def test_init_login_sends_two_scopes(self):
        response = self.client.get(reverse('orcid_init_login'))

        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response.url).query)
        self.assertEqual(query['redirect_uri'], [ORCID_SETTINGS['ORCID_LOGIN_REDIRECT_URI']])
        self.assertEqual(query['scope'], ['/read-limited /activities/update'])
        self.assertEqual(query['state'], [self.client.session[OrcidProvider.STATE_KEYS[LOGIN]]])

    def test_known_id_logs_the_user_in(self):
        user = self.create_linked_user(is_active=True)

        response = self.login(LOGIN_TOKEN)

        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        # The user id is only stored if authenticate() returned this user; the backend
        # is the one auth_orcid_login passes to login().
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))
        self.assertEqual(self.client.session[BACKEND_SESSION_KEY], 'user.backends.OrcidAuthBackend')
        # The login also holds on the next request, which needs that backend to be listed.
        response = self.client.get(reverse('edit_orcid'))
        self.assertEqual(response.status_code, 200)

    def test_inactive_user_is_not_logged_in(self):
        user = self.create_linked_user(is_active=False)

        response = self.login(LOGIN_TOKEN)

        # This page is also what any user gets if OrcidAuthBackend is not listed;
        # test_known_id_logs_the_user_in covers that.
        self.assertTemplateUsed(response, 'user/register_done.html')
        self.assertContains(response, user.email)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_unknown_id_goes_to_sign_up(self):
        user_count = User.objects.count()

        response = self.login(LOGIN_TOKEN)

        self.assertRedirects(response, reverse('orcid_register'), fetch_redirect_response=False)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertEqual(User.objects.count(), user_count)
        self.assertFalse(Orcid.objects.filter(orcid_id=LOGIN_TOKEN['orcid']).exists())
        # Records current behavior: the whole token response, including the access,
        # refresh and id tokens, is kept in the session for the sign-up form. A later
        # change that keeps less will change this; update the test then.
        self.assertEqual(self.client.session['orcid_token'], LOGIN_TOKEN)

    def test_id_in_linked_accounts_logs_the_user_in(self):
        user = User.objects.create_user(
            username='orcidlogin', email='orcidlogin@example.com', password='testpass123', is_active=True,
        )
        LinkedAccount.objects.create(
            user=user, provider=LinkedAccount.Provider.ORCID, external_id=LOGIN_TOKEN['orcid'],
            linked_at=timezone.now(),
        )

        response = self.login(LOGIN_TOKEN)

        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))

    def test_id_only_in_old_table_goes_to_sign_up(self):
        # A link not yet copied to the new table is not used to log in.
        user = User.objects.create_user(
            username='orcidlogin', email='orcidlogin@example.com', password='testpass123', is_active=True,
        )
        Orcid.objects.create(user=user, orcid_id=LOGIN_TOKEN['orcid'])

        response = self.login(LOGIN_TOKEN)

        self.assertRedirects(response, reverse('orcid_register'), fetch_redirect_response=False)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_invalid_id_token_does_not_log_in(self):
        self.create_linked_user(is_active=True)
        state = self.start_login()
        with patch('user.providers.OAuth2Session.fetch_token', return_value=dict(LOGIN_TOKEN)):
            with patch(
                'user.validators.validate_orcid_id_token', side_effect=ValidationError('bad signature'),
            ) as mock_validate_id_token:
                with self.assertLogs('user.providers', 'ERROR'):
                    response = self.client.get(reverse('auth_orcid_login'), {'code': 'abc123', 'state': state})

        mock_validate_id_token.assert_called_once_with(LOGIN_TOKEN['id_token'])
        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['Validation Error: ORCID token validation failed.'])
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertNotIn('orcid_token', self.client.session)

    def test_provider_error_in_login_callback_shows_its_message(self):
        self.create_linked_user(is_active=True)
        state = self.start_login()
        with patch('user.providers.OrcidProvider.exchange_code', side_effect=ProviderError('made-up message')):
            response = self.client.get(reverse('auth_orcid_login'), {'code': 'abc123', 'state': state})

        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['made-up message'])
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_error_page_from_orcid_does_not_log_in(self):
        self.create_linked_user(is_active=True)
        state = self.start_login()
        with requests_mock.Mocker() as mocker, self.assertLogs('user.providers', 'ERROR'):
            mocker.post(settings.ORCID_TOKEN_URL, status_code=503, text='Service Unavailable')
            response = self.client.get(reverse('auth_orcid_login'), {'code': 'abc123', 'state': state})

        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['ORCID did not respond as expected. Please try again in a few minutes.'])
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_register_page_shows_the_form(self):
        self.login(LOGIN_TOKEN)

        response = self.client.get(reverse('orcid_register'))

        self.assertTemplateUsed(response, 'user/orcid_register.html')
        self.assertContains(response, 'name="email"')
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="first_names"')

    def test_register_creates_user_and_link(self):
        self.login(LOGIN_TOKEN)

        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
            'privacy_policy': 'on',
        })

        self.assertTemplateUsed(response, 'user/register_done.html')
        user = User.objects.get(email='orcidnew@example.com')
        self.assertEqual(user.username, 'orcidnew')
        self.assertFalse(user.is_active)
        self.assertEqual(user.profile.first_names, 'Orcid')
        self.assertEqual(user.profile.last_name, 'New')
        orcid = Orcid.objects.get(user=user)
        self.assertEqual(orcid.orcid_id, LOGIN_TOKEN['orcid'])
        self.assertEqual(orcid.access_token, LOGIN_TOKEN['access_token'])
        self.assertEqual(orcid.refresh_token, LOGIN_TOKEN['refresh_token'])
        self.assertEqual(orcid.token_type, LOGIN_TOKEN['token_type'])
        self.assertEqual(orcid.token_scope, LOGIN_TOKEN['scope'])
        self.assertAlmostEqual(float(orcid.token_expiration), LOGIN_TOKEN['expires_at'], places=3)

        # One activation email, whose link opens the ORCID activation page for this user.
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])
        link_match = re.search(r'(/orcid_activate/\S+)', mail.outbox[0].body)
        self.assertIsNotNone(link_match)
        match = resolve(link_match.group(1))
        self.assertEqual(match.func, views.activate_orcid_user)
        self.assertEqual(force_str(urlsafe_base64_decode(match.kwargs['uidb64'])), str(user.pk))
        self.assertTrue(default_token_generator.check_token(user, match.kwargs['token']))

    def test_register_without_token_redirects_to_login(self):
        response = self.client.get(reverse('orcid_register'))

        self.assert_sent_to_login(response)

    def test_register_without_token_creates_nothing(self):
        orcid_count = Orcid.objects.count()

        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
            'privacy_policy': 'on',
        })

        self.assert_sent_to_login(response)
        self.assertFalse(User.objects.filter(email='orcidnew@example.com').exists())
        self.assertFalse(User.objects.filter(username='orcidnew').exists())
        self.assertEqual(Orcid.objects.count(), orcid_count)
        self.assertEqual(len(mail.outbox), 0)

    def test_register_twice_creates_one_account(self):
        self.login(LOGIN_TOKEN)
        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
            'privacy_policy': 'on',
        })
        self.assertTemplateUsed(response, 'user/register_done.html')
        self.assertNotIn('orcid_token', self.client.session)

        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidagain@example.com', 'username': 'orcidagain', 'first_names': 'Orcid', 'last_name': 'Again',
            'privacy_policy': 'on',
        })

        self.assert_sent_to_login(response)
        self.assertFalse(User.objects.filter(email='orcidagain@example.com').exists())
        self.assertFalse(User.objects.filter(username='orcidagain').exists())
        self.assertEqual(Orcid.objects.filter(orcid_id=LOGIN_TOKEN['orcid']).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_register_invalid_form_keeps_token(self):
        self.login(LOGIN_TOKEN)

        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'first_names': 'Orcid', 'last_name': 'New', 'privacy_policy': 'on',
        })

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'user/orcid_register.html')
        self.assertIn('username', response.context['form'].errors)
        self.assertEqual(self.client.session['orcid_token'], LOGIN_TOKEN)
        self.assertFalse(User.objects.filter(email='orcidnew@example.com').exists())

    def test_register_when_logged_in_goes_to_projects(self):
        user = User.objects.create_user(
            username='orcidloggedin', email='orcidloggedin@example.com', password='testpass123', is_active=True,
        )
        self.client.force_login(user)

        response = self.client.get(reverse('orcid_register'))

        self.assertRedirects(response, reverse('project_home'), fetch_redirect_response=False)

    def test_register_id_already_linked_is_refused(self):
        # Two browsers sign in with the same ORCID iD before either signs up. The first
        # sign-up links the iD, so the second is refused.
        other_client = self.client_class()
        self.login(LOGIN_TOKEN)
        self.login(LOGIN_TOKEN, client=other_client)
        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
            'privacy_policy': 'on',
        })
        self.assertTemplateUsed(response, 'user/register_done.html')

        response = other_client.post(reverse('orcid_register'), {
            'email': 'orcidagain@example.com', 'username': 'orcidagain', 'first_names': 'Orcid', 'last_name': 'Again',
            'privacy_policy': 'on',
        })

        self.assert_register_refused(response)
        self.assertFalse(User.objects.filter(email='orcidagain@example.com').exists())
        self.assertFalse(User.objects.filter(username='orcidagain').exists())
        self.assertEqual(Orcid.objects.filter(orcid_id=LOGIN_TOKEN['orcid']).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_register_after_email_failure_is_refused(self):
        # The activation email fails after the account is saved. The server error means
        # the session isn't saved, so the token is still there, but signing up again
        # with it is refused.
        self.login(LOGIN_TOKEN)
        with patch('django.core.mail.backends.locmem.EmailBackend.send_messages', side_effect=SMTPException):
            with self.assertLogs('django.request', 'ERROR'):
                with self.assertRaises(SMTPException):
                    self.client.post(reverse('orcid_register'), {
                        'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid',
                        'last_name': 'New', 'privacy_policy': 'on',
                    })

        self.assertFalse(User.objects.get(email='orcidnew@example.com').is_active)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.client.session['orcid_token'], LOGIN_TOKEN)

        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidagain@example.com', 'username': 'orcidagain', 'first_names': 'Orcid', 'last_name': 'Again',
            'privacy_policy': 'on',
        })

        self.assert_register_refused(response)
        self.assertFalse(User.objects.filter(email='orcidagain@example.com').exists())
        self.assertFalse(User.objects.filter(username='orcidagain').exists())
        self.assertEqual(Orcid.objects.filter(orcid_id=LOGIN_TOKEN['orcid']).count(), 1)

    def test_register_copies_the_link_to_linked_accounts(self):
        self.login(LOGIN_TOKEN)

        self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
            'privacy_policy': 'on',
        })

        user = User.objects.get(email='orcidnew@example.com')
        assert_linked_account_matches(self, user, LinkedAccount.Provider.ORCID)
        linked = LinkedAccount.objects.get(user=user, provider=LinkedAccount.Provider.ORCID)
        self.assertEqual(linked.external_id, LOGIN_TOKEN['orcid'])

    def test_register_clash_at_save_is_refused(self):
        # The other link is made after the ORCID login, which would otherwise log in
        # as the other user.
        self.login(LOGIN_TOKEN)
        other_linked = create_other_user_linked_account('orcidother', LOGIN_TOKEN['orcid'])

        # The form's check misses the other link, as if it was made just after; the
        # view's own check after the database refuses the save runs for real.
        with patch('user.forms.held_by_another_user', return_value=False):
            response = self.client.post(reverse('orcid_register'), {
                'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
                'privacy_policy': 'on',
            })

        # The user and Orcid row saved before the refusal are rolled back.
        self.assert_register_refused(response)
        self.assertFalse(User.objects.filter(email='orcidnew@example.com').exists())
        self.assertFalse(User.objects.filter(username='orcidnew').exists())
        self.assertFalse(Orcid.objects.filter(orcid_id=LOGIN_TOKEN['orcid']).exists())
        self.assertEqual(
            list(LinkedAccount.objects.filter(external_id=LOGIN_TOKEN['orcid']).values_list('pk', flat=True)),
            [other_linked.pk],
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.client.session['orcid_token'], LOGIN_TOKEN)

    def test_register_id_in_linked_accounts_is_refused_before_saving(self):
        # Another user links the iD after the ORCID login, before the sign-up.
        self.login(LOGIN_TOKEN)
        create_other_user_linked_account('orcidother', LOGIN_TOKEN['orcid'])

        with patch('user.forms.sync_user', wraps=forms.sync_user) as mock_sync_user:
            response = self.client.post(reverse('orcid_register'), {
                'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
                'privacy_policy': 'on',
            })

        self.assert_register_refused(response)
        mock_sync_user.assert_not_called()
        self.assertFalse(User.objects.filter(username='orcidnew').exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_register_id_in_old_table_is_refused(self):
        # Another user's old row that was never copied to the new table.
        other = User.objects.create_user(
            username='orcidother', email='orcidother@example.com', password='testpass123',
        )
        Orcid.objects.create(user=other, orcid_id=LOGIN_TOKEN['orcid'])
        self.login(LOGIN_TOKEN)

        response = self.client.post(reverse('orcid_register'), {
            'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid', 'last_name': 'New',
            'privacy_policy': 'on',
        })

        self.assert_register_refused(response)
        self.assertFalse(User.objects.filter(username='orcidnew').exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_register_other_database_error_creates_nothing(self):
        # An IntegrityError that is not a clash with another user's link is not
        # hidden behind the form error.
        self.login(LOGIN_TOKEN)
        with patch('user.forms.sync_user', side_effect=IntegrityError('test error')):
            with self.assertLogs('django.request', 'ERROR'):
                with self.assertRaises(IntegrityError):
                    self.client.post(reverse('orcid_register'), {
                        'email': 'orcidnew@example.com', 'username': 'orcidnew', 'first_names': 'Orcid',
                        'last_name': 'New', 'privacy_policy': 'on',
                    })

        self.assertFalse(User.objects.filter(username='orcidnew').exists())
        self.assertFalse(Orcid.objects.filter(orcid_id=LOGIN_TOKEN['orcid']).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_activation_with_valid_link(self):
        user = self.create_linked_user(is_active=False)
        self.assertFalse(user.associated_emails.get(is_primary_email=True).is_verified)
        token = default_token_generator.make_token(user)

        with self.assertLogs('user.views', 'INFO'):
            response = self.client.get(self.activation_url(user, token))

        self.assertRedirects(response, reverse('orcid_init_login'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['The account has been activated.'])
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        email = user.associated_emails.get(is_primary_email=True)
        self.assertTrue(email.is_verified)
        self.assertIsNotNone(email.verification_date)

    def test_activation_with_invalid_link(self):
        user = self.create_linked_user(is_active=False)

        # The token has the shape the URL pattern accepts, so the view's own check rejects it.
        response = self.client.get(self.activation_url(user, 'abc-0123456789abcdef0123'))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'user/activate_user_complete.html')
        self.assertEqual(response.context['title'], 'Invalid Activation Link')
        self.assertFalse(response.context['isvalid'])
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertFalse(user.associated_emails.get(is_primary_email=True).is_verified)

    def test_activation_of_active_user(self):
        user = self.create_linked_user(is_active=True)
        # The view returns before checking the token, so the token's validity doesn't matter.
        token = default_token_generator.make_token(user)

        response = self.client.get(self.activation_url(user, token))

        self.assertRedirects(response, reverse('login'), fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ['The account is active.'])

    @override_settings(ORCID_LOGIN_ENABLED=False)
    @patch('user.providers.OAuth2Session.fetch_token')
    def test_login_views_redirect_home_when_disabled(self, mock_fetch_token):
        # The routes are still in this class's URL configuration, so each view's own
        # check of ORCID_LOGIN_ENABLED is what refuses the request.
        user = self.create_linked_user(is_active=False)
        urls = [
            reverse('orcid_init_login'),
            reverse('auth_orcid_login') + '?code=abc123&state=anything',
            reverse('orcid_register'),
            self.activation_url(user, default_token_generator.make_token(user)),
        ]

        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertRedirects(response, reverse('home'), fetch_redirect_response=False)

        self.assertNotIn(OrcidProvider.STATE_KEYS[LOGIN], self.client.session)
        mock_fetch_token.assert_not_called()
        user.refresh_from_db()
        self.assertFalse(user.is_active)


@skipIf(settings.ORCID_LOGIN_ENABLED, 'ORCID login is enabled at startup in this environment')
class OrcidLoginDisabledTests(TestCase):
    """With ORCID_LOGIN_ENABLED off at startup, the ORCID login pages don't exist."""

    ACTIVATE_KWARGS = {'uidb64': 'MQ', 'token': 'abc-0123456789abcdef0123'}

    def test_login_urls_not_registered(self):
        for name in sorted(ORCID_LOGIN_URL_NAMES):
            # The activation route needs its arguments, or reverse() fails even when it exists.
            kwargs = self.ACTIVATE_KWARGS if name == 'orcid_activate_user' else None
            with self.subTest(name=name):
                with self.assertRaises(NoReverseMatch):
                    reverse(name, kwargs=kwargs)

    def test_login_paths_not_found(self):
        paths = [
            '/orcid_init_login',
            '/authorcid_login/',
            '/orcid_register/',
            f"/orcid_activate/{self.ACTIVATE_KWARGS['uidb64']}/{self.ACTIVATE_KWARGS['token']}/",
        ]

        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)


class OrcidUserHelperTests(TestCase):
    """User.has_orcid(), User.get_orcid_id() and User.get_orcid_profile_url()."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='orcidhelper', email='orcidhelper@example.com', password='testpass123',
        )

    def fresh_user(self):
        # Read the user again so the answers come from the database, not
        # linked accounts cached on an earlier instance.
        return User.objects.get(pk=self.user.pk)

    def test_helpers_without_link(self):
        user = self.fresh_user()

        self.assertFalse(user.has_orcid())
        self.assertIsNone(user.get_orcid_id())
        self.assertIsNone(user.get_orcid_profile_url())

    def test_helpers_with_link(self):
        make_linked_orcid(self.user, orcid_id=ORCID_TOKEN['orcid'])
        user = self.fresh_user()

        self.assertTrue(user.has_orcid())
        self.assertEqual(user.get_orcid_id(), ORCID_TOKEN['orcid'])
        self.assertEqual(user.get_orcid_profile_url(), f"{settings.ORCID_DOMAIN}/{ORCID_TOKEN['orcid']}")

    def test_helpers_ignore_an_empty_id(self):
        # An old row with an empty iD (which auth_orcid could leave before it
        # validated the iD first) can't be copied to the new table, so it
        # doesn't count as linked.
        Orcid.objects.create(user=self.user, orcid_id='')
        user = self.fresh_user()

        self.assertFalse(user.has_orcid())
        self.assertIsNone(user.get_orcid_id())
        self.assertIsNone(user.get_orcid_profile_url())

    def test_helpers_read_the_linked_account(self):
        with self.subTest('old row only'):
            old_only = User.objects.create_user(
                username='orcidoldonly', email='orcidoldonly@example.com', password='testpass123',
            )
            Orcid.objects.create(user=old_only, orcid_id=ORCID_TOKEN['orcid'])
            user = User.objects.get(pk=old_only.pk)

            self.assertFalse(user.has_orcid())
            self.assertIsNone(user.get_orcid_id())

        with self.subTest('new row only'):
            new_only = User.objects.create_user(
                username='orcidnewonly', email='orcidnewonly@example.com', password='testpass123',
            )
            LinkedAccount.objects.create(
                user=new_only, provider=LinkedAccount.Provider.ORCID, external_id=OTHER_ORCID_ID,
                linked_at=timezone.now(),
            )
            user = User.objects.get(pk=new_only.pk)

            self.assertTrue(user.has_orcid())
            self.assertEqual(user.get_orcid_id(), OTHER_ORCID_ID)

    def test_helpers_ignore_other_providers(self):
        LinkedAccount.objects.create(
            user=self.user, provider=LinkedAccount.Provider.KHDP, external_id='khdp-helper-uuid',
            linked_at=timezone.now(),
        )
        user = self.fresh_user()

        self.assertFalse(user.has_orcid())
        self.assertIsNone(user.get_orcid_id())

    def test_helpers_use_prefetched_rows(self):
        make_linked_orcid(self.user, orcid_id=ORCID_TOKEN['orcid'])
        user = User.objects.prefetch_related('linked_accounts').get(pk=self.user.pk)

        with self.assertNumQueries(0):
            self.assertTrue(user.has_orcid())
            self.assertEqual(user.get_orcid_id(), ORCID_TOKEN['orcid'])
