import csv
from datetime import date, datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from console.user_metrics import USER_DATES_CACHE_KEY, last_login_summary, user_record_dates, user_trend
from user.models import User


class TestUserMetrics(TestCase):
    fixtures = ['demo-user.json']

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.get(email='admin@mit.edu')
        cls.admin.user_permissions.add(Permission.objects.get(codename='can_view_stats'))
        User.objects.update(join_date=date(2019, 6, 1))
        cls.existing = User.objects.count()
        for index, (joined, active, sso) in enumerate([
            (date(2020, 1, 5), True, False),
            (date(2020, 1, 31), False, False),
            (date(2020, 3, 1), True, True),
            (date(2020, 4, 1), True, False),
        ]):
            user = User.objects.create_user(f'joined-{index}@example.com', 'password', f'joined-{index}',
                                            is_active=active)
            User.objects.filter(pk=user.pk).update(join_date=joined, sso_id=f'sso-{index}' if sso else None)

    def setUp(self):
        cache.delete(USER_DATES_CACHE_KEY)

    def test_monthly_new_accounts_and_running_total(self):
        report, total_report = user_trend(date(2020, 1, 1), date(2020, 3, 31))
        self.assertEqual([row[:5] for row in report['rows']], [
            ['2020-01', 2, 1, 0, self.existing + 2],
            ['2020-02', 0, 0, 0, self.existing + 2],
            ['2020-03', 1, 1, 1, self.existing + 3],
        ])
        self.assertEqual(report['chart']['series'][0]['values'], [2, 0, 1])
        self.assertEqual(total_report['chart']['series'][0]['values'],
                         [self.existing + 2, self.existing + 2, self.existing + 3])

    def test_single_sign_on_series_is_charted_only_when_there_are_accounts(self):
        names = [series['name'] for series in user_trend(date(2020, 1, 1), date(2020, 2, 29))[0]['chart']['series']]
        self.assertEqual(names, ['New accounts', 'Activated accounts'])
        report, _ = user_trend(date(2020, 1, 1), date(2020, 3, 31))
        self.assertEqual(report['chart']['series'][2]['name'], 'Single sign-on accounts')
        self.assertEqual(report['chart']['series'][2]['values'], [0, 0, 1])

    def test_last_login_bands_cover_every_active_account(self):
        now = timezone.now()
        User.objects.update(last_login=None)
        User.objects.filter(email='joined-0@example.com').update(last_login=now - timedelta(days=3))
        User.objects.filter(email='joined-2@example.com').update(last_login=now + timedelta(minutes=5))
        User.objects.filter(email='joined-3@example.com').update(last_login=now - timedelta(days=400))
        User.objects.filter(pk=self.admin.pk).update(last_login=now - timedelta(days=2000))
        summary = last_login_summary(now)
        counts = {row[0]: row[1] for row in summary['rows']}
        self.assertEqual(counts['Within 30 days'], 2)
        self.assertEqual(counts['30 days to 1 year'], 0)
        self.assertEqual(counts['1–5 years'], 1)
        self.assertEqual(counts['5 years or more'], 1)
        self.assertEqual(summary['total'], User.objects.filter(is_active=True).count())
        # The chart labels carry the share, since the table is collapsed.
        for label, row in zip(summary['chart']['labels'], summary['rows']):
            self.assertEqual(label, f'{row[0]} ({row[2]}%)')

    def test_page_and_csv_exports(self):
        self.client.force_login(self.admin)
        url = reverse('user_stats')
        dates = {'start_date': '2020-01-01', 'end_date': '2020-03-31'}
        response = self.client.get(url, dates)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'New user accounts by month')
        self.assertContains(response, 'When did accounts last log in?')
        self.assertContains(response, 'data-chart-downloads-for="users-last-login"')
        # The date inputs carry the bounds and the CSV keeps the snapshot time, so the page doesn't repeat them.
        self.assertNotContains(response, 'Available records:')
        self.assertNotContains(response, 'Snapshot:')
        # The explanation of the two parts of the page is in the Users help text.
        self.assertNotContains(response, 'Current snapshot: active accounts by last login as of now.</p>')
        self.assertContains(response, 'Selected period: accounts by join date between the chosen dates.')
        rows = list(csv.reader(StringIO(self.client.get(url, {**dates, 'export': 'monthly'}).content.decode())))
        self.assertEqual(rows[1][:3], ['2020-01', '2', '1'])
        rows = list(csv.reader(StringIO(self.client.get(url, {**dates, 'export': 'total-monthly'}).content.decode())))
        self.assertEqual(rows[3][:2], ['2020-03', str(self.existing + 3)])
        rows = list(csv.reader(StringIO(self.client.get(url, {'export': 'last-login'}).content.decode())))
        self.assertEqual(rows[0], ['Snapshot', 'Last login', 'Accounts', 'Share (%)'])

    def test_invalid_dates_return_bad_request(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('user_stats'), {'start_date': '2020-03-01', 'end_date': '2020-01-01'})
        self.assertEqual(response.status_code, 400)

    def test_last_login_summary_runs_one_query(self):
        with self.assertNumQueries(1):
            last_login_summary()

    def test_last_login_csv_snapshot_uses_site_time(self):
        self.client.force_login(self.admin)
        rows = list(csv.reader(StringIO(
            self.client.get(reverse('user_stats'), {'export': 'last-login'}).content.decode())))
        snapshot = datetime.fromisoformat(rows[1][0])
        self.assertEqual(snapshot.utcoffset(), timezone.localtime(snapshot).utcoffset())

    def test_empty_record_dates_are_not_cached(self):
        with patch('console.user_metrics.User.objects.aggregate', return_value={'first': None, 'last': None}):
            self.assertIsNone(user_record_dates()['first'])
        self.assertIsNone(cache.get(USER_DATES_CACHE_KEY))
        self.assertIsNotNone(user_record_dates()['first'])

    def test_page_requires_stats_permission(self):
        self.client.force_login(User.objects.get(email='joined-0@example.com'))
        self.assertEqual(self.client.get(reverse('user_stats')).status_code, 403)
