import csv
from unittest.mock import patch
from datetime import date, datetime
from io import StringIO

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from console.usage import usage_metrics, usage_sections
from project.models import AccessLog, CitingWork, CitingWorksRefresh, PublishedProject
from user.models import CredentialApplication, User


from console.metrics_test_utils import MetricsTestCase


class TestUsageMetrics(MetricsTestCase):
    def setUp(self):
        super().setUp()
        # Keep aggregation tests independent of the separately tested availability bounds.
        bounds = patch('console.views.usage_record_dates', return_value={'first': None, 'last': None})
        bounds.start()
        self.addCleanup(bounds.stop)

    def test_unique_viewers_and_dataset_versions_are_deduplicated(self):
        metrics = self.metrics()
        overview = self.overview(metrics)
        self.assertEqual(overview['Unique registered dataset viewers'], 2)
        self.assertEqual(overview['Datasets accessed (versions combined)'], 1)
        self.assertEqual(metrics['Most accessed datasets'], [
            {'label': self.dataset.slug, 'count': 2, 'percentage': 100.0},
        ])

    def test_latest_approved_credential_and_missing_demographics(self):
        metrics = self.metrics()
        countries = {row['label']: row for row in metrics['Dataset viewers by country']}
        self.assertEqual(countries['United States of America']['count'], 1)
        self.assertEqual(countries['No approved credential application']['percentage'], 50)
        self.assertEqual(countries['United States of America']['available_percentage'], 100)
        self.assertIsNone(countries['No approved credential application']['available_percentage'])
        categories = {row['label']: row['count'] for row in metrics['Dataset viewers by researcher category']}
        self.assertEqual(categories, {'Industry Researcher': 1, 'No approved credential application': 1})
        self.assertEqual(self.overview(metrics)['Viewers with an approved credential application'], 1)

    def test_course_use_is_declared_in_latest_approved_credential(self):
        rows = {row['label']: row['count'] for row in self.metrics()['Declared course use']}
        self.assertEqual(rows, {'I am taking a course using the data': 1, 'No approved credential application': 1})

    def test_excludes_other_content_types_and_orphaned_logs(self):
        self.create_log(self.active, self.coauthor, self.when)
        AccessLog.objects.create(
            user=self.coauthor, content_type=ContentType.objects.get_for_model(PublishedProject), object_id=99999999,
        )
        self.assertEqual(self.overview(self.metrics())['Unique registered dataset viewers'], 2)

    def test_excludes_software_access(self):
        software = PublishedProject.objects.filter(resource_type_id=1).first()
        self.assertIsNotNone(software)
        self.create_log(software, self.coauthor, self.when)
        self.assertEqual(self.overview(self.metrics())['Unique registered dataset viewers'], 2)

    def test_empty_date_range_is_safe(self):
        metrics = self.metrics(date(2010, 1, 1), date(2010, 12, 31))
        self.assertTrue(all(count == 0 for count in self.overview(metrics).values()))
        for title, rows in metrics.items():
            if title != 'Overview':
                self.assertEqual(rows, [])

    def test_date_boundaries_count_sessions_started_in_range(self):
        AccessLog.objects.all().delete()
        start = timezone.make_aware(datetime(2020, 1, 1))
        end = timezone.make_aware(datetime(2021, 1, 1))
        # A session still active in the range but started before it is excluded.
        self.create_log(self.dataset, self.viewer, start - timezone.timedelta(minutes=1), start)
        self.create_log(self.dataset, self.admin, start)
        self.create_log(self.dataset, self.other, end - timezone.timedelta(microseconds=1))
        self.create_log(self.dataset, self.coauthor, end)
        self.assertEqual(self.overview(self.metrics())['Unique registered dataset viewers'], 2)

    def test_query_count_does_not_grow_with_number_of_viewers(self):
        # Warm the ContentType cache before comparing query counts.
        self.metrics()
        with CaptureQueriesContext(connection) as before:
            self.metrics()
        self.create_log(self.dataset, self.coauthor, self.when)
        with CaptureQueriesContext(connection) as after:
            self.metrics()
        self.assertEqual(len(before), len(after))
        self.assertLess(len(after), 65)

    def test_version_viewers_are_deduplicated_within_each_version(self):
        rows = {row['label']: row['count'] for row in self.metrics()['Registered viewers by dataset version']}
        self.assertEqual(rows, {
            f'{self.dataset.slug} / {self.dataset.version}': 1,
            f'{self.version.slug} / {self.version.version}': 2,
        })

    def test_institution_names_are_normalized_without_guessing_aliases(self):
        CredentialApplication.objects.filter(user=self.viewer).update(organization_name='  Example   University ')
        CredentialApplication.objects.create(
            user=self.other, slug='usage-other-cred', country='BR', researcher_category=0,
            status=CredentialApplication.Status.ACCEPTED, organization_name='example university',
        )
        overview = self.overview(self.metrics())
        self.assertEqual(overview['Distinct declared institution names among viewers'], 1)
        CredentialApplication.objects.filter(user=self.other).update(organization_name='EU')
        overview = self.overview(self.metrics())
        self.assertEqual(overview['Distinct declared institution names among viewers'], 2)

    def test_new_and_existing_accounts_are_relative_to_selected_dates(self):
        User.objects.filter(pk=self.viewer.pk).update(join_date=date(2020, 1, 1))
        User.objects.filter(pk=self.other.pk).update(join_date=date(2019, 12, 31))
        self.create_request(self.viewer)
        self.create_request(self.other)
        for title in ('Dataset viewers by account age',):
            rows = self.metrics()[title]
            self.assertEqual([row['count'] for row in rows], [1, 1])
            self.assertEqual([row['percentage'] for row in rows], [50, 50])

    def test_accounts_created_after_historical_period_are_not_labeled_new(self):
        User.objects.filter(pk__in=[self.viewer.pk, self.other.pk]).update(join_date=date(2021, 1, 1))
        rows = self.metrics()['Dataset viewers by account age']
        self.assertEqual([row['count'] for row in rows], [0, 0, 2])
        self.assertEqual(rows[-1]['label'], 'Not available (account created after selected dates)')

    def test_page_export_and_navigation_order(self):
        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        url = reverse('usage_stats')
        page = self.client.get(url, params)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Download CSV')
        self.assertContains(page, 'not confirmed downloads or research use')
        html = page.content.decode()
        self.assertLess(html.index('id="nav_submission_stats"'), html.index('id="nav_usage_stats"'))
        self.assertLess(html.index('id="nav_usage_stats"'), html.index('id="nav_downloads"'))
        self.assertContains(page, 'value="2020-01-01"')

        response = self.client.get(url, {**params, 'export': 'csv'})
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="usage-stats.csv"')
        rows = list(csv.DictReader(StringIO(response.content.decode())))
        expected = [
            (section['title'], row['label'], str(row['count']),
             '' if row['percentage'] is None else str(row['percentage']))
            for section in usage_sections(
                usage_metrics(date(2020, 1, 1), date(2020, 12, 31)), 'usage')
            for row in sorted(section['rows'], key=lambda row: not row.get('information_available', True))
        ]
        self.assertEqual([(row['Section'], row['Metric'], row['Count'], row['Percentage']) for row in rows], expected)
        self.assertTrue(all(row['Start date'] == params['start_date'] for row in rows))
        self.assertNotIn(self.viewer.email, response.content.decode())

    def test_invalid_dates_rejected_for_page_and_export(self):
        self.client.force_login(self.admin)
        for params in (
            {'start_date': 'not-a-date'},
            {'start_date': '2020-12-31', 'end_date': '2020-01-01'},
            {'end_date': '9999-12-31'},
        ):
            for export in ('', 'csv'):
                with self.subTest(params=params, export=export):
                    response = self.client.get(reverse('usage_stats'), {**params, 'export': export})
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn('Content-Disposition', response)

    def test_access_and_export_require_stats_permission(self):
        for user in (None, self.other):
            self.client.logout()
            if user:
                self.client.force_login(user)
            for params in ({}, {'export': 'csv'}):
                with self.subTest(user=user, params=params):
                    self.assertEqual(self.client.get(reverse('usage_stats'), params).status_code, 403)

    def test_usage_tables_paginate_independently_and_export_all_rows(self):
        from unittest.mock import patch
        sections = [
            {'key': key, 'title': title, 'description': '', 'rows': [
                {'label': f'{prefix}-{index}', 'count': index + 1, 'percentage': None}
                for index in range(count)
            ]}
            for key, title, prefix, count in (
                ('top_datasets', 'Most accessed datasets', 'dataset', 20),
                ('country', 'Dataset viewers by country', 'country', 7),
                ('versions', 'Registered viewers by dataset version', 'version', 11),
            )
        ]
        self.client.force_login(self.admin)
        url = reverse('usage_stats')
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        with patch('console.views.usage_metrics', return_value=sections):
            first = self.client.get(url, params)
            self.assertEqual([len(s['rows']) for s in first.context['sections']], [7, 10, 10])
            self.assertEqual(first.context['sections'][-1]['title'], 'Most accessed datasets')
            second = self.client.get(url, {**params, 'country_page': 2, 'version_page': 2, 'dataset_page': 4})
            countries, versions, datasets = second.context['sections']
            self.assertEqual([r['label'] for r in datasets['rows']], [f'dataset-{i}' for i in range(10)])
            self.assertNotIn('page', datasets)
            self.assertNotIn('next_url', datasets)
            self.assertEqual([r['label'] for r in countries['rows']], ['country-5', 'country-6'])
            self.assertEqual([r['label'] for r in versions['rows']], [f'version-{i}' for i in range(10)])
            self.assertNotIn('page', versions)
            self.assertNotIn('next_url', versions)
            self.assertContains(second, 'id="viewers-by-country"')
            self.assertContains(second, 'id="viewers-by-version"')
            self.assertContains(second, 'Top 10 datasets by unique registered viewers')
            last = self.client.get(url, {**params, 'version_page': 3, 'country_page': 'invalid'})
            self.assertEqual([len(s['rows']) for s in last.context['sections']], [5, 10, 10])
            exported = self.client.get(url, {**params, 'country_page': 2, 'version_page': 3, 'export': 'csv'})
            rows = list(csv.DictReader(StringIO(exported.content.decode())))
            self.assertEqual(len(rows), 38)
            self.assertEqual(sum(row['Section'] == 'Dataset viewers by country' for row in rows), 7)
            self.assertEqual(sum(row['Section'] == 'Registered viewers by dataset version' for row in rows), 11)
            self.assertEqual(sum(row['Section'] == 'Most accessed datasets' for row in rows), 20)

    def test_viewer_demographics_separate_missing_information_and_show_both_denominators(self):
        CredentialApplication.objects.create(
            user=self.other, slug='usage-missing', status=CredentialApplication.Status.ACCEPTED,
            country='ZZ', researcher_category=99,
        )
        self.create_log(self.dataset, self.coauthor, self.when)
        sections = {s['title']: s for s in usage_metrics(date(2020, 1, 1), date(2020, 12, 31))}
        for name in ('Dataset viewers by country', 'Dataset viewers by researcher category'):
            section = sections[name]
            self.assertEqual(section['coverage_count'], 1)
            self.assertEqual(section['coverage_total'], 3)
            self.assertEqual(section['coverage_percentage'], 33.33)
            rows = {row['label']: row for row in section['rows']}
            self.assertEqual(rows['No approved credential application']['count'], 1)
            self.assertEqual(rows['Information missing or unrecognized']['count'], 1)
            self.assertEqual(sum(row['count'] for row in rows.values()), 3)
            for label in ('No approved credential application', 'Information missing or unrecognized'):
                self.assertEqual(rows[label]['percentage'], 33.33)
                self.assertIsNone(rows[label]['available_percentage'])
        country = {row['label']: row for row in sections['Dataset viewers by country']['rows']}
        self.assertEqual(country['United States of America']['available_percentage'], 100.0)
        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        page = self.client.get(reverse('usage_stats'), params)
        self.assertContains(page, 'With information (%)')
        self.assertContains(page, 'Information missing or unrecognized')
        exported = self.client.get(reverse('usage_stats'), {**params, 'export': 'csv'})
        country_rows = [row for row in csv.DictReader(StringIO(exported.content.decode()))
                        if row['Section'] == 'Dataset viewers by country']
        missing = next(row for row in country_rows if row['Metric'] == 'Information missing or unrecognized')
        self.assertEqual(missing['Percentage among viewers with information'], '')
        self.assertEqual(missing['Viewers with information'], '1')
        self.assertEqual(missing['Total viewers'], '3')
        self.assertEqual(missing['Coverage (%)'], '33.33')

    def test_no_known_viewer_information_has_no_conditional_percentage(self):
        from console.usage import _demographics, _viewer_demographic
        empty = _viewer_demographic(_demographics(User.objects.none()), 'credential_country', {'US': 'US'}, 'Country')
        self.assertEqual(empty['rows'], [])
        self.assertIsNone(empty['coverage_percentage'])
        missing = _viewer_demographic(
            _demographics(User.objects.filter(pk=self.other.pk)), 'credential_country', {'US': 'US'}, 'Country')
        self.assertEqual(missing['coverage_percentage'], 0.0)
        self.assertIsNone(missing['rows'][0]['available_percentage'])

    def test_usage_screen_hides_course_use_and_empty_percentage_columns_but_csv_keeps_course(self):
        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        page = self.client.get(reverse('usage_stats'), params)
        self.assertNotContains(page, 'Declared course use')
        self.assertContains(page, 'aria-label="How Usage is calculated"')
        self.assertNotContains(page, '<summary>Definitions and limitations</summary>')
        sections = {section['title']: section for section in page.context['sections']}
        self.assertFalse(sections['Overview']['show_percentage'])
        self.assertFalse(sections['Registered viewers by dataset version']['show_percentage'])
        self.assertEqual(sections['Dataset viewers by country']['label_header'], 'Country')
        self.assertEqual(sections['Dataset viewers by researcher category']['label_header'], 'Researcher category')
        versions = sections['Registered viewers by dataset version']['rows']
        self.assertEqual([row['count'] for row in versions], [2, 1])
        exported = self.client.get(reverse('usage_stats'), {**params, 'export': 'csv'})
        self.assertContains(exported, 'Declared course use')

    def test_usage_country_summary_keeps_missing_groups_separate_and_csv_complete(self):
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit
        country_rows = [
            {'label': f'Country {i}', 'count': 12 - i, 'percentage': round(100 * (12 - i) / 83, 2),
             'available_percentage': round(100 * (12 - i) / 78, 2), 'information_available': True}
            for i in range(12)
        ]
        unavailable = {'label': 'No approved credential application', 'count': 5, 'percentage': 6.02,
                       'available_percentage': None, 'information_available': False}
        sections = [
            {'key': 'country', 'title': 'Dataset viewers by country', 'population': 'viewers', 'description': '',
             'rows': [unavailable, *country_rows],
             'coverage_count': 78, 'coverage_total': 83, 'coverage_percentage': 93.98},
            {'key': 'versions', 'title': 'Registered viewers by dataset version', 'description': '', 'rows': [
                {'label': f'dataset / {i}', 'count': 25 - i, 'percentage': None} for i in range(25)]},
        ]
        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        url = reverse('usage_stats')
        with patch('console.views.usage_metrics', return_value=sections):
            page = self.client.get(url, params)
            countries, versions = page.context['sections']
            self.assertEqual(len(countries['rows']), 11)
            self.assertEqual(countries['rows'][-1], {
                'label': 'Other countries (2)', 'count': 3, 'percentage': 3.61, 'available_percentage': 3.85})
            self.assertEqual(sum(row['count'] for row in countries['rows']), 78)
            chart = countries['period_chart']
            self.assertEqual(chart['labels'], [f'Country {i}' for i in range(10)] + ['Other countries (2)'])
            self.assertEqual(sum(chart['series'][0]['values']), 78)
            # The chart line uses the same approved-application denominator as the country table.
            self.assertNotContains(page, '78 / 83 registered viewers')
            self.assertContains(page, 'Each viewer is counted once over the whole period. Country information '
                                      'available for\n        78 / 78 viewers with an approved application')
            self.assertContains(page, 'title="Includes all rows, including those not shown in the chart"')
            self.assertEqual(countries['unavailable_rows'], [])
            self.assertEqual(countries['without_approval']['total'], 5)
            self.assertEqual(countries['approved_group_total'], 78)
            self.assertEqual(len(versions['rows']), 10)
            self.assertNotIn('page', versions)
            self.assertNotContains(page, 'aria-label="Dataset viewers by country information coverage"')
            self.assertContains(page, 'id="viewers-without-approved-application"')
            full = self.client.get(url, {**params, 'show_all_countries': 1})
            all_countries, all_versions = full.context['sections']
            self.assertEqual(all_countries['page'].paginator.count, 12)
            # The chart keeps the period totals while the table is paginated.
            self.assertEqual(all_countries['period_chart'], chart)
            self.assertEqual(len(all_versions['rows']), 10)
            self.assertNotIn('page', all_versions)
            collapsed_query = parse_qs(urlsplit(all_countries['toggle_url']).query)
            self.assertNotIn('show_all_countries', collapsed_query)
            exported = self.client.get(url, {**params, 'export': 'csv'})
            rows = list(csv.DictReader(StringIO(exported.content.decode())))
            self.assertEqual(len(rows), 38)
            self.assertFalse(any(row['Metric'].startswith('Other countries') for row in rows))
            self.assertTrue(any(row['Metric'] == 'No approved credential application' for row in rows))

    def test_category_period_chart_shows_viewers_with_information_and_exports_period_totals(self):
        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        page = self.client.get(reverse('usage_stats'), params)
        category = next(section for section in page.context['sections'] if section['key'] == 'category')
        self.assertEqual(category['period_chart']['labels'], ['Industry Researcher'])
        self.assertEqual(category['period_chart']['series'][0]['values'], [1])
        self.assertContains(page, 'Total for the selected period')
        self.assertContains(page, 'id="usage-category-period"')
        # Card titles share the metrics heading style used on the users page.
        self.assertContains(page, '<div class="metrics-headings"')

        exported = self.client.get(reverse('usage_stats'), {**params, 'export': 'category-period'})
        self.assertEqual(exported['Content-Disposition'], 'attachment; filename="usage-category-period-stats.csv"')
        rows = {row['Metric']: row['Count'] for row in csv.DictReader(StringIO(exported.content.decode()))}
        self.assertEqual(rows, {'Industry Researcher': '1', 'No approved credential application': '1'})

    def test_dataset_period_charts_rank_the_top_10_and_export_period_totals(self):
        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        page = self.client.get(reverse('usage_stats'), params)
        by_key = {section['key']: section for section in page.context['sections']}
        datasets = by_key['top_datasets']['period_chart']
        self.assertEqual(datasets['labels'], [self.dataset.slug])
        self.assertEqual(datasets['series'][0]['values'], [2])
        versions = by_key['versions']
        self.assertEqual(versions['period_chart']['labels'], [row['label'] for row in versions['rows']])
        self.assertContains(page, "the bars don't add up to the total number of viewers")

        exported = self.client.get(reverse('usage_stats'), {**params, 'export': 'top_datasets-period'})
        rows = {row['Metric']: row['Count'] for row in csv.DictReader(StringIO(exported.content.decode()))}
        self.assertEqual(rows, {self.dataset.slug: '2'})

    def test_usage_overview_includes_approved_viewer_percentage_without_extra_column(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('usage_stats'), {'start_date': '2020-01-01', 'end_date': '2020-12-31'})
        overview = next(section for section in response.context['sections'] if section['title'] == 'Overview')
        approved = next(row for row in overview['rows']
                        if row['label'] == 'Viewers with an approved credential application')
        self.assertEqual(approved['count'], 1)
        self.assertEqual(approved['percentage'], 50.0)
        self.assertFalse(overview['show_percentage'])
        self.assertContains(response, '50.00% of all viewers')

    def test_viewers_by_resource_type_and_access_policy(self):
        software = PublishedProject.objects.filter(resource_type_id=1).first()
        self.create_log(software, self.coauthor, self.when)
        self.create_log(software, self.viewer, self.when)
        credentialed = PublishedProject.objects.filter(resource_type_id=0).exclude(
            core_project=self.dataset.core_project).first()
        PublishedProject.objects.filter(pk=self.dataset.pk).update(access_policy=0)
        PublishedProject.objects.filter(pk=self.version.pk).update(access_policy=0)
        PublishedProject.objects.filter(pk=credentialed.pk).update(access_policy=2)
        self.create_log(credentialed, self.viewer, self.when)

        metrics = self.metrics()
        # Every viewer is counted once per resource type, out of all three project viewers.
        self.assertEqual(metrics['What kinds of resources do people view?'], [
            {'label': 'Datasets', 'count': 2, 'percentage': 66.67},
            {'label': 'Software', 'count': 2, 'percentage': 66.67},
        ])
        self.assertEqual(metrics['Are the datasets people view open, restricted or credentialed?'], [
            {'label': 'Open', 'count': 2, 'percentage': 100.0},
            {'label': 'Credentialed', 'count': 1, 'percentage': 50.0},
        ])

    def test_citations_by_kind_and_most_cited_datasets(self):
        other = PublishedProject.objects.filter(resource_type_id=0).exclude(
            core_project=self.dataset.core_project).first()
        for index, (project, published, cites_dataset, cites_publication) in enumerate([
            (self.dataset, date(2020, 3, 1), True, False),
            (self.dataset, date(2020, 4, 1), True, True),
            (self.dataset, date(2020, 5, 1), False, True),
            (other, date(2020, 6, 1), True, False),
            # Outside the selected dates, or without a date: not counted.
            (self.dataset, date(2019, 12, 31), True, False),
            (self.dataset, None, True, False),
        ]):
            CitingWork.objects.create(
                core_project=project.core_project, openalex_id=f'W{index}', title=f'Work {index}',
                publication_date=published, cites_dataset=cites_dataset, cites_publication=cites_publication)
        CitingWorksRefresh.objects.create(core_project=self.dataset.core_project, refresh_datetime=self.when,
                                          fetch_datetime=self.when)

        metrics = self.metrics()
        self.assertEqual(metrics['Do papers cite the dataset or its original publication?'], [
            {'label': 'The dataset only', 'count': 2, 'percentage': 50.0},
            {'label': 'The original publication only', 'count': 1, 'percentage': 25.0},
            {'label': 'Both the dataset and the publication', 'count': 1, 'percentage': 25.0},
        ])
        self.assertEqual(metrics['Which datasets are cited most?'], [
            {'label': self.dataset.slug, 'count': 3, 'percentage': None},
            {'label': other.slug, 'count': 1, 'percentage': None},
        ])

        self.client.force_login(self.admin)
        params = {'start_date': '2020-01-01', 'end_date': '2020-12-31'}
        page = self.client.get(reverse('usage_stats'), params)
        self.assertContains(page, 'id="usage-citation_kinds-period"')
        self.assertContains(page, 'Citations have been retrieved from OpenAlex for 1 / ')
        html = page.content.decode()
        # Citations come after the viewer sections.
        self.assertLess(html.index('Dataset viewers by account age'), html.index('Which datasets are cited most?'))
        exported = self.client.get(reverse('usage_stats'), {**params, 'export': 'cited_datasets-period'})
        self.assertEqual(exported['Content-Disposition'],
                         'attachment; filename="usage-cited_datasets-period-stats.csv"')
        rows = {row['Metric']: row['Count'] for row in csv.DictReader(StringIO(exported.content.decode()))}
        self.assertEqual(rows, {self.dataset.slug: '3', other.slug: '1'})
