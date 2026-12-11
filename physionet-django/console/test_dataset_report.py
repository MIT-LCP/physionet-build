import csv
from datetime import date, datetime
from io import StringIO

from django.urls import reverse
from django.utils import timezone

from console.dataset_report import dataset_report
from console.metrics_test_utils import MetricsTestCase
from project.enums import AccessPolicy
from project.models import DataAccessRequest, DUASignature, PublishedProject
from user.models import User


class DatasetReportTestCase(MetricsTestCase):
    def setUp(self):
        super().setUp()
        # The demo data may already grant access to these versions; count only what each test creates.
        DUASignature.objects.filter(project__in=[self.dataset, self.version]).delete()
        DataAccessRequest.objects.filter(project__in=[self.dataset, self.version]).delete()
        # Access is granted by signing the data use agreement, as for credentialed datasets.
        PublishedProject.objects.filter(pk__in=[self.dataset.pk, self.version.pk]).update(
            access_policy=AccessPolicy.CREDENTIALED)
        self.params = {'dataset': self.dataset.slug, 'start_date': '2020-01-01', 'end_date': '2020-12-31'}

    def sign(self, user, project, when=None):
        signature = DUASignature.objects.create(project=project, user=user)
        DUASignature.objects.filter(pk=signature.pk).update(sign_datetime=when or self.when)


class TestDatasetReport(DatasetReportTestCase):
    def report(self):
        return dataset_report([self.dataset, self.version], date(2020, 1, 1), date(2020, 12, 31))

    def overview(self, report):
        return {row['label']: row['count'] for row in report['sections'][0]['rows']}

    def test_grants_count_signatures_and_approved_requests_within_the_dates(self):
        self.sign(self.viewer, self.dataset)
        self.sign(self.viewer, self.version)
        self.create_request(self.other, project=self.version)
        self.create_request(self.coauthor, status=DataAccessRequest.REJECT_REQUEST_VALUE)
        self.sign(self.coauthor, self.dataset, timezone.make_aware(datetime(2019, 12, 31)))
        report = self.report()
        self.assertEqual(self.overview(report)['Unique users granted access'], 2)
        june = dict(zip(report['trend']['headers'], report['trend']['rows'][5]))
        self.assertEqual(june['Access grants'], 3)
        self.assertEqual(june['Unique users granted access'], 2)

    def test_site_visits_separate_granted_users_and_versions(self):
        self.sign(self.viewer, self.dataset)
        self.create_log(self.dataset, self.viewer, self.when)
        self.create_log(self.version, self.coauthor, self.when)
        report = self.report()
        overview = self.overview(report)
        # The shared fixture also logs the viewer on both versions and the other user on the test version.
        self.assertEqual(overview['Users granted access who opened the dataset page (site)'], 1)
        self.assertEqual(overview['Registered users who opened the dataset page (site)'], 3)
        visits = next(section for section in report['sections'] if section['key'] == 'version_visits')
        self.assertEqual({row['label']: row['count'] for row in visits['rows']},
                         {self.dataset.version: 1, self.version.version: 3})

    def test_new_and_existing_accounts_among_users_granted_access(self):
        User.objects.filter(pk=self.viewer.pk).update(join_date=date(2020, 3, 1))
        User.objects.filter(pk=self.other.pk).update(join_date=date(2019, 3, 1))
        self.sign(self.viewer, self.dataset)
        self.sign(self.other, self.dataset)
        ages = next(section for section in self.report()['sections'] if section['key'] == 'account_age')
        self.assertEqual([row['count'] for row in ages['rows']], [1, 1])

    def test_page_charts_and_csv_for_sharing_hide_small_counts(self):
        self.sign(self.viewer, self.dataset)
        self.sign(self.other, self.version)
        self.client.force_login(self.admin)
        url = reverse('dataset_report_stats')
        page = self.client.get(url, self.params)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Who was granted access to a dataset, and how did they use it?')
        for key in ('country', 'sector', 'category', 'account_age', 'version_visits', 'version_downloads'):
            self.assertContains(page, f'data-metrics-chart="dataset-{key}-period"')
        rows = {row['Metric']: row['Count'] for row in csv.DictReader(StringIO(
            self.client.get(url, {**self.params, 'export': 'csv'}).content.decode()))}
        self.assertEqual(rows['Unique users granted access'], '2')
        shared = {row['Metric']: row['Count'] for row in csv.DictReader(StringIO(
            self.client.get(url, {**self.params, 'export': 'csv-shared'}).content.decode()))}
        self.assertEqual(shared['Unique users granted access'], '<5')
        self.assertEqual(self.client.get(url, {**self.params, 'export': 'monthly'}).status_code, 200)

    def test_open_datasets_show_only_site_visits_and_aws_downloads(self):
        PublishedProject.objects.filter(pk__in=[self.dataset.pk, self.version.pk]).update(
            access_policy=AccessPolicy.OPEN)
        self.client.force_login(self.admin)
        url = reverse('dataset_report_stats')
        page = self.client.get(url, self.params)
        self.assertTrue(page.context['open_access'])
        self.assertEqual([section['key'] for section in page.context['sections']],
                         ['overview', 'version_visits', 'version_downloads'])
        self.assertNotIn('Unique users granted access',
                         [row['label'] for row in page.context['sections'][0]['rows']])
        self.assertIsNone(page.context['report'])
        self.assertContains(page, 'This dataset is open access')
        exported = self.client.get(url, {**self.params, 'export': 'csv'}).content.decode()
        self.assertNotIn('granted access', exported)

    def test_dates_without_activity_show_a_message_instead_of_empty_sections(self):
        self.client.force_login(self.admin)
        url = reverse('dataset_report_stats')
        page = self.client.get(url, {**self.params, 'start_date': '2021-01-01', 'end_date': '2021-12-31'})
        self.assertFalse(page.context['has_activity'])
        self.assertContains(page, 'No access grants, site visits or AWS downloads were recorded')
        self.assertNotContains(page, 'data-metrics-chart=')
        self.assertNotContains(page, 'Download CSV for sharing')
        active = self.client.get(url, self.params)
        self.assertTrue(active.context['has_activity'])
        self.assertNotContains(active, 'No access grants, site visits or AWS downloads were recorded')

    def test_form_without_a_dataset_shows_only_the_form_and_bad_dates_are_rejected(self):
        self.client.force_login(self.admin)
        url = reverse('dataset_report_stats')
        empty = self.client.get(url)
        self.assertEqual(empty.status_code, 200)
        self.assertNotIn('sections', empty.context)
        bad = self.client.get(url, {**self.params, 'start_date': '2020-12-31', 'end_date': '2020-01-01'})
        self.assertEqual(bad.status_code, 400)

    def test_page_requires_stats_permission(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse('dataset_report_stats'), self.params).status_code, 403)


class TestPublishedProjectUsage(DatasetReportTestCase):
    """The usage page that the authors of a published project see."""

    def test_authors_see_the_versions_they_authored_with_small_counts_hidden(self):
        self.sign(self.viewer, self.dataset)
        self.sign(self.other, self.version)
        url = reverse('published_project_usage', args=[self.dataset.slug])
        self.client.force_login(self.viewer)
        page = self.client.get(url, {'start_date': '2020-01-01', 'end_date': '2020-12-31'})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['versions'], [self.dataset.version, self.version.version])
        report = page.context['report']
        self.assertEqual({row['label']: row['count'] for row in report['totals']}['Unique users granted access'], 2)
        country = report['breakdowns'][0]
        self.assertTrue(all(count == '<5' for _, count in country['rows']))
        self.assertEqual(country['chart']['labels'], [])
        self.assertNotContains(page, self.other.email)
        # A co-author of one version sees only that version.
        self.client.force_login(self.coauthor)
        self.assertEqual(self.client.get(url).context['versions'], [self.dataset.version])

    def test_breakdowns_show_groups_of_five_or_more(self):
        for index in range(5):
            user = User.objects.create_user(f'usage-signer-{index}@example.com', 'password', f'usage-signer-{index}',
                                            is_active=True)
            self.sign(user, self.dataset)
        self.client.force_login(self.viewer)
        page = self.client.get(reverse('published_project_usage', args=[self.dataset.slug]),
                               {'start_date': '2020-01-01', 'end_date': '2020-12-31'})
        ages = next(item for item in page.context['report']['breakdowns'] if item['id'] == 'project-usage-account_age')
        self.assertIn(5, [count for _, count in ages['rows']])
        self.assertEqual(sum(ages['chart']['series'][0]['values']), 5)

    def test_open_projects_show_only_site_visits_and_aws_downloads(self):
        PublishedProject.objects.filter(pk__in=[self.dataset.pk, self.version.pk]).update(
            access_policy=AccessPolicy.OPEN)
        self.client.force_login(self.viewer)
        page = self.client.get(reverse('published_project_usage', args=[self.dataset.slug]),
                               {'start_date': '2020-01-01', 'end_date': '2020-12-31'})
        report = page.context['report']
        self.assertEqual(report['breakdowns'], [])
        self.assertIsNone(report['trend'])
        self.assertNotIn('Unique users granted access', [row['label'] for row in report['totals']])
        self.assertContains(page, 'This project is open access')

    def test_dates_without_activity_show_a_message(self):
        self.client.force_login(self.viewer)
        page = self.client.get(reverse('published_project_usage', args=[self.dataset.slug]),
                               {'start_date': '2021-01-01', 'end_date': '2021-12-31'})
        self.assertFalse(page.context['report']['has_activity'])
        self.assertContains(page, 'No access grants, site visits or AWS downloads were recorded')
        self.assertNotContains(page, 'data-metrics-chart=')

    def test_other_users_cannot_see_the_page_but_stats_staff_can(self):
        url = reverse('published_project_usage', args=[self.dataset.slug])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_invalid_dates_are_rejected(self):
        self.client.force_login(self.viewer)
        page = self.client.get(reverse('published_project_usage', args=[self.dataset.slug]),
                               {'start_date': '2020-12-31', 'end_date': '2020-01-01'})
        self.assertEqual(page.status_code, 400)
