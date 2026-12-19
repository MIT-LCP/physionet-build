import datetime

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from console.views import CREDENTIAL_SEARCH_LIMIT
from physionet.utility import QuerySetChain
from user.models import CredentialApplication, LegacyCredential, User
from user.test_views import TestMixin


class TestQuerySetChain(TestCase):
    def setUp(self):
        self.first = User.objects.filter(username__in=['admin', 'rgmark']).order_by('username')
        self.second = User.objects.filter(username__in=['tompollard', 'george']).order_by('username')
        self.expected = list(self.first) + list(self.second)
        self.assertEqual(len(self.expected), 4)
        # Fresh querysets, so slicing the chain queries the database
        self.chain = QuerySetChain(self.first.all(), self.second.all())

    def test_count_and_len(self):
        self.assertEqual(self.chain.count(), 4)
        self.assertEqual(len(self.chain), 4)

    def test_slices_cover_each_queryset(self):
        for start in range(5):
            for stop in range(start, 6):
                with self.subTest(start=start, stop=stop):
                    self.assertEqual(self.chain[start:stop], self.expected[start:stop])
        self.assertEqual(self.chain[:], self.expected)

    def test_slices_query_only_the_rows_they_cover(self):
        self.chain.count()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.chain[0:2], self.expected[0:2])
        self.assertEqual(len(queries), 1)

    def test_indexes(self):
        self.assertEqual(self.chain[2], self.expected[2])
        self.assertEqual(self.chain[-1], self.expected[-1])
        with self.assertRaises(IndexError):
            self.chain[4]
        with self.assertRaises(ValueError):
            self.chain[::2]


class TestCredentialApplicationLists(TestMixin):
    def setUp(self):
        super().setUp()
        self.client.login(username='admin', password='Tester11!')
        self.url = reverse('credential_applications', args=['successful'])
        self.responder = User.objects.get(username='admin')
        self.created = 0

    def add_applications(self, count, status=CredentialApplication.Status.ACCEPTED, name='Bench'):
        """Create `count` users, each with one application of the given status."""
        now = timezone.now()
        applications = []
        for _ in range(count):
            self.created += 1
            index = self.created
            user = User.objects.create_user(
                email=f'listuser{index}@example.com', password='Tester11!', username=f'listuser{index}',
                first_names=name, last_name=f'User{index}')
            applications.append(CredentialApplication.objects.create(
                user=user, slug=f'listapplication{index}', first_names=name, last_name=f'User{index}',
                researcher_category=0, status=status, responder=self.responder,
                decision_datetime=now - datetime.timedelta(minutes=index)))
        return applications

    def count_queries(self, method, url, data=None):
        with CaptureQueriesContext(connection) as queries:
            response = getattr(self.client, method)(url, data or {})
        self.assertEqual(response.status_code, 200)
        return response, len(queries)

    def test_page_queries_do_not_grow_with_applications(self):
        self.add_applications(60)
        self.count_queries('get', self.url)
        _, expected = self.count_queries('get', self.url)

        self.add_applications(60)
        response, queries = self.count_queries('get', self.url)
        self.assertEqual(queries, expected)
        page = response.context['applications']
        self.assertEqual(len(page.object_list), 50)
        self.assertEqual(page.paginator.count,
                         CredentialApplication.objects.filter(status=CredentialApplication.Status.ACCEPTED).count()
                         + LegacyCredential.objects.filter(migrated=True,
                                                           migrated_user__is_credentialed=True).count())

    def test_page_with_legacy_credentials_adds_one_query(self):
        self.add_applications(60)
        _, first_page = self.count_queries('get', self.url)
        response, last_page = self.count_queries('get', self.url, {'page': 2})
        self.assertTrue(response.context['applications'].object_list[-1].is_legacy())
        # The last page also lists the legacy credentials
        self.assertEqual(last_page, first_page + 1)

    def test_legacy_credentials_follow_the_applications(self):
        self.add_applications(3)
        accepted = CredentialApplication.objects.filter(status=CredentialApplication.Status.ACCEPTED).count()
        legacy = list(LegacyCredential.objects.filter(
            migrated=True, migrated_user__is_credentialed=True).order_by('-migration_date'))
        self.assertTrue(legacy, 'The demo data should include a migrated legacy credential')

        response = self.client.get(self.url)
        listed = list(response.context['applications'].object_list)
        self.assertEqual([item.is_legacy() for item in listed], [False] * accepted + [True] * len(legacy))
        self.assertEqual(listed[accepted:], legacy)

    def test_search_is_limited_and_its_queries_do_not_grow(self):
        self.add_applications(2, name='Searchable')
        _, expected = self.count_queries('post', self.url, {'search': 'Searchable'})

        self.add_applications(CREDENTIAL_SEARCH_LIMIT + 10, name='Searchable')
        response, queries = self.count_queries('post', self.url, {'search': 'Searchable'})
        self.assertEqual(queries, expected)
        self.assertEqual(len(response.context['applications']), CREDENTIAL_SEARCH_LIMIT)
        self.assertContains(response, f'Showing the first {CREDENTIAL_SEARCH_LIMIT} matches')
        self.assertTemplateUsed(response, 'console/credential_successful_user_list.html')

    def test_search_within_the_limit_shows_every_match(self):
        self.add_applications(3, name='Findable')
        response = self.client.post(self.url, {'search': 'findable'})
        self.assertEqual(len(response.context['applications']), 3)
        self.assertNotContains(response, 'Showing the first')

    def test_empty_search_shows_the_first_page(self):
        self.add_applications(60)
        response = self.client.post(self.url, {'search': ''})
        self.assertEqual(len(response.context['applications'].object_list), 50)

    def test_unsuccessful_search_includes_revoked_applications(self):
        revoked, = self.add_applications(1, status=CredentialApplication.Status.REVOKED, name='Revokable')
        response = self.client.post(reverse('credential_applications', args=['unsuccessful']),
                                    {'search': 'Revokable'})
        self.assertEqual(list(response.context['u_applications']), [revoked])

    def test_search_lists_newest_decisions_first(self):
        applications = self.add_applications(3, name='Ordered')
        response = self.client.post(self.url, {'search': 'Ordered'})
        # add_applications gives later applications earlier decision dates
        self.assertEqual(list(response.context['applications']), applications)

    def test_pending_search_uses_the_pending_list(self):
        pending, = self.add_applications(1, status=CredentialApplication.Status.PENDING, name='Waiting')
        response = self.client.post(reverse('credential_applications', args=['pending']), {'search': 'Waiting'})
        self.assertEqual(list(response.context['p_applications']), [pending])
        self.assertTemplateUsed(response, 'console/credential_pending_user_list.html')

    def test_search_with_unknown_status_is_not_found(self):
        response = self.client.post(reverse('credential_applications', args=['other']), {'search': 'admin'})
        self.assertEqual(response.status_code, 404)
