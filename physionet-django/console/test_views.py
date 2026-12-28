import csv
import io
import datetime
import json
import logging
import os
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch


import requests_mock
from django.conf import settings
from background_task.models import Task
from background_task.tasks import tasks as bg_tasks
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.sites.models import Site
from django.core import mail
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from console.forms import CredentialReviewForm
from console.views import get_submission_stats, snapshot_files, submission_file_changes
from events.models import EventAgreement
from notification.models import NotificationType
from project.fields import SafeHTMLField
from project.modelcomponents.activeproject import ArchiveConflictError, ArchiveReason
from project.modelcomponents.coreproject import exists_project_slug
from project.models import (
    AccessPolicy,
    ActiveProject,
    AnonymousAccess,
    Author,
    DUASignature,
    ExternalReview,
    Funding,
    HoldLog,
    InternalNote,
    PublishedProject,
    Reference,
    ReviewerInvitation,
    RevisionType,
    SubmissionStatus,
    UploadAgreement,
    DepositTermsAcceptance,
    DepositTermsVersion,
    EditLog,
)
from project.utility import (
    COPYEDIT_CONTENT_FIELDS,
    copyedit_content_warnings,
    normalize_copyedit_html,
    normalize_copyedit_html_with_rules,
    normalize_project_content,
)
from project.views import submission_timeline_events
from user.models import AssociatedEmail, User
from physionet.models import FrontPageButton, Section, StaticPage
from user.test_views import TestMixin, prevent_request_warnings

LOGGER = logging.getLogger(__name__)


class TestSubmissionTimeline(TestCase):
    def test_hold_messages_are_ordered_with_revisions(self):
        created = timezone.now()
        project = SimpleNamespace(
            creation_datetime=created,
            submission_datetime=created + datetime.timedelta(minutes=1),
            author_comments='',
            editor_assignment_datetime=None,
            author_approval_datetime=None,
            archive_datetime=None,
        )
        revision_request = SimpleNamespace(
            is_resubmission=False,
            submission_datetime=created + datetime.timedelta(minutes=1),
            decision_datetime=created + datetime.timedelta(minutes=2),
            decision=1,
            revision_type=RevisionType.MAJOR,
            editor_comments='Please revise.',
            get_revision_type_display=lambda: 'Major revisions',
        )
        hold = SimpleNamespace(
            created_datetime=created + datetime.timedelta(minutes=3),
            message='We need to verify the data-use agreement.',
        )
        resubmission = SimpleNamespace(
            is_resubmission=True,
            submission_datetime=created + datetime.timedelta(minutes=4),
            decision_datetime=None,
            revision_type=None,
            author_comments='The agreement is attached.',
            get_revision_type_display=lambda: '',
        )

        events = submission_timeline_events(
            project, [revision_request, resubmission], [], [hold],
        )

        self.assertEqual(
            [event['kind'] for event in events],
            ['resubmission', 'hold', 'decision', 'submission', 'created'],
        )


class TestCopyeditHTMLNormalization(TestCase):
    def test_opt_in_field_normalizes_low_risk_rules_on_save(self):
        field = SafeHTMLField(normalize_copyedit=True)
        self.assertEqual(
            field.clean('<p><span>Saved&nbsp;text </span></p>', None),
            '<p>Saved text</p>',
        )

    def test_non_opt_in_field_does_not_apply_copyedit_rules(self):
        field = SafeHTMLField()
        self.assertEqual(
            field.clean('<p><span>Saved&nbsp;text </span></p>', None),
            '<p><span>Saved text </span></p>',
        )

    def test_applies_low_risk_normalization(self):
        self.assertEqual(
            normalize_copyedit_html('<p><span><em> First&nbsp;second </em></span> </p>'),
            '<p><em> First second </em></p>',
        )

    def test_reports_the_rules_that_normalized_content(self):
        normalized, rules = normalize_copyedit_html_with_rules(
            '<p><span>Text&nbsp; </span></p>')
        self.assertEqual(normalized, '<p>Text</p>')
        self.assertEqual(rules, (
            'replaced non-breaking spaces',
            'removed span wrappers',
            'trimmed trailing paragraph whitespace',
        ))

    def test_project_normalization_does_not_partially_update_content(self):
        project = SimpleNamespace(**{
            field: 'trigger failure' if field == 'background' else field
            for field in COPYEDIT_CONTENT_FIELDS
        })
        original_values = project.__dict__.copy()

        def normalize(value, include_medium):
            if value == 'trigger failure':
                raise RuntimeError('normalization failed')
            return 'normalized {}'.format(value), ('removed span wrappers',)

        with mock.patch(
                'project.utility.normalize_copyedit_html_with_rules',
                side_effect=normalize):
            with self.assertRaises(RuntimeError):
                normalize_project_content(project)

        self.assertEqual(project.__dict__, original_values)

    def test_removes_empty_inline_formatting_tags(self):
        self.assertEqual(
            normalize_copyedit_html(
                '<p><code></code><b> </b><i></i><em></em><u></u><strong></strong>Text</p>'
            ),
            '<p> Text</p>',
        )

    def test_preserves_word_separation_from_whitespace_only_formatting(self):
        for html, expected in (
                ('word<strong> </strong>word', 'word word'),
                ('<p>one<em> </em>two</p>', '<p>one two</p>')):
            with self.subTest(html=html):
                self.assertEqual(normalize_copyedit_html(html), expected)

    def test_preserves_inline_formatting_with_visible_content(self):
        html = '<p><code><br></code><strong><img src="image.png"></strong></p>'
        self.assertEqual(normalize_copyedit_html(html), html)

    def test_only_unwraps_spans_and_nbsp_inside_preformatted_content(self):
        html = '<pre><code></code><span><strong>&nbsp;text</strong></span></pre>'
        self.assertEqual(
            normalize_copyedit_html(html),
            '<pre><code></code><strong> text</strong></pre>',
        )

    def test_only_unwraps_spans_and_nbsp_inside_mathml(self):
        html = '<math><mtext><code></code><span><strong>&nbsp;text</strong></span></mtext></math>'
        self.assertEqual(
            normalize_copyedit_html(html),
            '<math><mtext><code></code><strong> text</strong></mtext></math>',
        )

    def test_does_not_consider_mathml_empty(self):
        html = '<p><strong><math><mspace width="1em"/></math></strong></p>'
        self.assertEqual(normalize_copyedit_html(html), html)

    def test_heading_cleanup_does_not_modify_protected_content(self):
        for html in (
                '<h3><math><mtext><strong>x</strong></mtext></math></h3>',
                '<h3><pre><strong>x</strong></pre></h3>'):
            with self.subTest(html=html):
                self.assertEqual(normalize_copyedit_html(html, include_medium=True), html)

    def test_excessively_nested_html_is_left_unchanged(self):
        html = '<span>' * 1200 + 'text' + '</span>' * 1200
        self.assertEqual(normalize_copyedit_html(html), html)
        self.assertEqual(copyedit_content_warnings(html), set())

    def test_does_not_move_spaces_outside_inline_formatting(self):
        html = '<p><em>one </em>two and<strong> three</strong></p>'
        self.assertEqual(normalize_copyedit_html(html), html)

    def test_only_removes_redundant_spans_from_preformatted_content(self):
        html = '<pre>    x = 1\n<span>keep&nbsp;this</span>\n</pre>'
        self.assertEqual(
            normalize_copyedit_html(html),
            '<pre>    x = 1\nkeep this\n</pre>',
        )

    def test_removes_spans_with_attributes(self):
        html = '<p><span lang="fr" title="Greeting">Bonjour</span></p>'
        self.assertEqual(normalize_copyedit_html(html), '<p>Bonjour</p>')

    def test_applies_medium_risk_rules_only_at_acceptance(self):
        html = '<h3><em><strong>Heading</strong></em></h3><ul><li><p>Item</p></li></ul>'
        self.assertEqual(normalize_copyedit_html(html), html)
        self.assertEqual(
            normalize_copyedit_html(html, include_medium=True),
            '<h3><em>Heading</em></h3><ul><li>Item</li></ul>',
        )

    def test_does_not_unwrap_multiple_paragraphs_in_table_cells(self):
        self.assertEqual(
            normalize_copyedit_html(
                '<table><tbody><tr><td><p>First</p><p>Second</p></td></tr></tbody></table>',
                include_medium=True,
            ),
            '<table><tbody><tr><td><p>First</p><p>Second</p></td></tr></tbody></table>',
        )

    def test_removes_single_paragraph_in_table_cell(self):
        self.assertEqual(
            normalize_copyedit_html(
                '<table><tbody><tr><td><p>Second</p></td></tr></tbody></table>',
                include_medium=True
            ),
            '<table><tbody><tr><td>Second</td></tr></tbody></table>',
        )

    def test_preserves_content_adjacent_to_paragraph_in_table_cell(self):
        html = '<table><tbody><tr><td>Label<p>Value</p></td></tr></tbody></table>'
        self.assertEqual(normalize_copyedit_html(html, include_medium=True), html)

    def test_preserves_empty_mathml_elements(self):
        html = (
            '<math><msubsup><mi>x</mi><none/><mi>2</mi></msubsup>'
            '<mprescripts/><mspace/><mtext><span>keep</span>&nbsp;text</mtext></math>'
        )
        self.assertEqual(
            normalize_copyedit_html(html),
            '<math><msubsup><mi>x</mi><none></none><mi>2</mi></msubsup>'
            '<mprescripts></mprescripts><mspace></mspace>'
            '<mtext>keep text</mtext></math>',
        )

    def test_preserves_mathml_with_semantic_empty_elements_in_paragraphs(self):
        self.assertEqual(
            normalize_copyedit_html('<p><math><mspace width="1em"/></math></p>'),
            '<p><math><mspace width="1em"/></math></p>',
        )

    def test_removes_empty_paragraphs_without_converting_divs(self):
        self.assertEqual(
            normalize_copyedit_html('<p></p><div>Paragraph<br></div><div><p>Second</p></div>'),
            '<div>Paragraph<br></div><div><p>Second</p></div>',
        )

    def test_does_not_rewrite_divs(self):
        self.assertEqual(
            normalize_copyedit_html('<div><blockquote>Quote</blockquote></div>'),
            '<div><blockquote>Quote</blockquote></div>',
        )

    def test_preserves_nonmatching_content_verbatim(self):
        html = '<!-- note --><p>Line<br/></p>'
        self.assertEqual(normalize_copyedit_html(html), html)

    def test_escapes_entities_once_after_normalization(self):
        self.assertEqual(
            normalize_copyedit_html('<p>x &lt;<span> y</span></p>'),
            '<p>x &lt; y</p>',
        )

    def test_reports_higher_risk_patterns_as_warnings(self):
        html = (
            '<div>Text</div><table><tbody><tr><td>\n<p><strong>One</strong></p>\n</td></tr>'
            '<tr><td>Two</td></tr></tbody></table>'
        )
        self.assertEqual(copyedit_content_warnings(html), {
            'contain div elements',
            'have a table whose first row appears to be a header',
        })


class TestCredentialReviewForm(TestCase):
    def test_reviewer_comments_max_length(self):
        form = CredentialReviewForm(data={'reviewer_comments': 'x' * 501})

        self.assertFalse(form.is_valid())
        self.assertIn('reviewer_comments', form.errors)


class TestSubmissionFileComparison(TestCase):
    def test_detects_added_removed_and_changed_files(self):
        changes = submission_file_changes(
            [
                {'path': 'changed.txt', 'size': 1, 'modified': 1},
                {'path': 'removed.txt', 'size': 1, 'modified': 1},
            ],
            [
                {'path': 'added.txt', 'size': 1, 'modified': 1},
                {'path': 'changed.txt', 'size': 2, 'modified': 1},
            ],
        )

        self.assertEqual(changes['added'], ['added.txt'])
        self.assertEqual(changes['removed'], ['removed.txt'])
        self.assertEqual(changes['changed'], ['changed.txt'])
        self.assertFalse(changes['is_limited'])

    def test_truncated_manifest_only_compares_shared_paths(self):
        changes = submission_file_changes(
            [
                {'path': 'changed.txt', 'size': 1, 'modified': 1},
                {'path': 'pushed-out.txt', 'size': 1, 'modified': 1},
            ],
            [
                {'path': 'changed.txt', 'size': 2, 'modified': 1},
                {'path': 'new-early.txt', 'size': 1, 'modified': 1},
            ],
            previous_truncated=True,
        )

        self.assertEqual(changes['added'], [])
        self.assertEqual(changes['removed'], [])
        self.assertEqual(changes['changed'], ['changed.txt'])
        self.assertTrue(changes['is_limited'])

    def test_none_snapshot_has_no_manifest(self):
        self.assertEqual(snapshot_files(None), (None, False))


class TestSubmissionStats(TestCase):
    def setUp(self):
        self.enterContext(timezone.override('America/New_York'))
        self.enterContext(patch(
            'django.utils.timezone.now',
            return_value=datetime.datetime(2025, 1, 15, 12, tzinfo=datetime.timezone.utc),
        ))
        self.client.login(username='admin', password='Tester11!')

    @staticmethod
    def bucket_count(stats):
        return sum(len(months) for months in stats.values())

    @staticmethod
    def current_month_bucket(stats):
        return next(iter(next(iter(stats.values())).values()))

    def test_period_control_accepts_valid_value(self):
        response = self.client.get(reverse('submission_stats'), {'months': 6})

        self.assertEqual(response.context['months'], 6)
        self.assertEqual(self.bucket_count(response.context['stats']), 6)

    def test_period_control_rejects_invalid_value(self):
        response = self.client.get(reverse('submission_stats'), {'months': 0})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context['period_form'].errors)
        # The page still shows the default window
        self.assertEqual(self.bucket_count(response.context['stats']), 18)

    def test_contributor_dates_without_months_use_the_default_window(self):
        response = self.client.get(reverse('submission_stats'),
                                   {'start_date': '2024-06-01', 'end_date': '2024-12-31'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['period_form'].errors)
        self.assertEqual(response.context['months'], 18)

    def test_months_set_the_monthly_charts_titles_and_csv(self):
        response = self.client.get(reverse('submission_stats'), {'months': 3})
        self.assertEqual(response.context['monthly_charts']['activity']['labels'],
                         ['2024-11', '2024-12', '2025-01'])
        self.assertEqual(response.context['monthly_charts']['start_date'], '2024-11-01')
        self.assertContains(response, 'Project activity by month (past 3 months)')
        self.assertContains(response, 'export=csv&amp;table=monthly&amp;months=3')
        # The yearly charts keep their 6-year window
        self.assertEqual(response.context['yearly_charts']['activity']['labels'],
                         [str(year) for year in range(2020, 2026)])

        export = self.client.get(reverse('submission_stats'),
                                 {'export': 'csv', 'table': 'monthly', 'months': 3})
        periods = [line.split(',')[0] for line in export.content.decode().splitlines()[1:]]
        self.assertEqual(periods, ['2024-11', '2024-12', '2025-01'])

    def test_yearly_stats_cover_six_years_beyond_the_monthly_window(self):
        published = PublishedProject.objects.filter(is_legacy=False).first()
        within_years = timezone.make_aware(datetime.datetime(2020, 1, 1))
        before_years = within_years - datetime.timedelta(microseconds=1)

        PublishedProject.objects.filter(pk=published.pk).update(publish_datetime=before_years)
        before = get_submission_stats(1)
        self.assertEqual(list(before.yearly), [2025, 2024, 2023, 2022, 2021, 2020])

        PublishedProject.objects.filter(pk=published.pk).update(publish_datetime=within_years)
        after = get_submission_stats(1)
        self.assertEqual(after.yearly[2020][3], before.yearly[2020][3] + 1)
        # Months outside the monthly window are counted only in the yearly table
        self.assertEqual(after.monthly, before.monthly)
        self.assertEqual(after.monthly_periods, {(2025, 'January'): '2025-01'})

    def test_yearly_stats_match_the_monthly_counts_of_the_same_months(self):
        stats = get_submission_stats(13)
        self.assertEqual(stats.yearly[2025], stats.monthly[2025]['January'])
        self.assertEqual(stats.yearly[2024], [sum(counts) for counts in zip(*stats.monthly[2024].values())])

    def test_stats_use_bounded_queries_without_selecting_snapshots(self):
        ContentType.objects.clear_cache()

        with CaptureQueriesContext(connection) as queries:
            stats = get_submission_stats(18).monthly

        self.assertEqual(self.bucket_count(stats), 18)
        self.assertLessEqual(len(queries), 6)
        sql = ' '.join(query['sql'].lower() for query in queries.captured_queries)
        self.assertNotIn('metadata_snapshot', sql)
        self.assertIn('creation_datetime', sql)
        self.assertIn('submission_datetime', sql)
        self.assertIn('decision_datetime', sql)

    def test_current_month_submission_and_rejection_are_counted(self):
        before = self.current_month_bucket(get_submission_stats(1).monthly)
        project = ActiveProject.objects.first()
        log = EditLog.objects.create(
            project=project,
            author_comments='',
            editor_comments='',
            decision=0,
            decision_datetime=timezone.now(),
        )
        EditLog.objects.filter(pk=log.pk).update(submission_datetime=timezone.now())

        after = self.current_month_bucket(get_submission_stats(1).monthly)

        self.assertEqual(after[1], before[1] + 1)
        self.assertEqual(after[4], before[4] + 1)

    def assert_monthly_increases(self, before, after, december, january):
        self.assertEqual(list(after), [2025, 2024])
        self.assertEqual(list(after[2025]), ['January'])
        self.assertEqual(list(after[2024]), ['December'])
        for year, month, expected in (
            (2024, 'December', december),
            (2025, 'January', january),
        ):
            self.assertEqual(
                [new - old for new, old in zip(after[year][month], before[year][month])],
                expected,
            )

    def test_window_boundaries_for_all_columns(self):
        window_start = timezone.make_aware(datetime.datetime(2024, 12, 1))
        window_end = timezone.make_aware(datetime.datetime(2025, 2, 1))
        before_start = window_start - datetime.timedelta(microseconds=1)
        active = ActiveProject.objects.first()
        published = PublishedProject.objects.filter(is_legacy=False).first()

        # Columns: created, submitted, resubmitted, published, rejected.
        counts = [2, 1, 1, 1, 2]
        zero = [0, 0, 0, 0, 0]
        for timestamp, december, january in (
            (before_start, zero, zero),
            (window_start, counts, zero),
            (window_end - datetime.timedelta(microseconds=1), zero, counts),
            (window_end, zero, zero),
        ):
            with self.subTest(timestamp=timestamp):
                ActiveProject.objects.filter(pk=active.pk).update(creation_datetime=before_start)
                PublishedProject.objects.filter(pk=published.pk).update(
                    creation_datetime=before_start, publish_datetime=before_start,
                )
                before = get_submission_stats(2).monthly

                ActiveProject.objects.filter(pk=active.pk).update(creation_datetime=timestamp)
                PublishedProject.objects.filter(pk=published.pk).update(
                    creation_datetime=timestamp, publish_datetime=timestamp,
                )
                for project, is_resubmission in ((active, False), (published, True)):
                    log = EditLog.objects.create(
                        project=project,
                        is_resubmission=is_resubmission,
                        decision=0,
                        decision_datetime=timestamp,
                        editor_comments='',
                    )
                    # submission_datetime uses auto_now_add.
                    EditLog.objects.filter(pk=log.pk).update(submission_datetime=timestamp)

                self.assert_monthly_increases(before, get_submission_stats(2).monthly, december, january)

    def test_columns_use_each_milestone_date_and_local_month(self):
        before_window = timezone.make_aware(datetime.datetime(2024, 11, 15))
        # January in UTC, but still December in the reporting timezone.
        december = datetime.datetime(2025, 1, 1, 2, tzinfo=datetime.timezone.utc)
        january = timezone.make_aware(datetime.datetime(2025, 1, 10))
        active = ActiveProject.objects.first()
        published = PublishedProject.objects.filter(is_legacy=False).first()
        ActiveProject.objects.filter(pk=active.pk).update(creation_datetime=before_window)
        PublishedProject.objects.filter(pk=published.pk).update(
            creation_datetime=before_window, publish_datetime=before_window,
        )
        before = get_submission_stats(2).monthly

        PublishedProject.objects.filter(pk=published.pk).update(publish_datetime=december)
        for project, submitted, is_resubmission, decision, decided in (
            (active, before_window, False, 0, january),
            (published, december, False, 2, january),
            (active, january, True, 1, january),
            (published, january, True, None, None),
        ):
            log = EditLog.objects.create(
                project=project,
                is_resubmission=is_resubmission,
                decision=decision,
                decision_datetime=decided,
                editor_comments='',
            )
            EditLog.objects.filter(pk=log.pk).update(submission_datetime=submitted)

        self.assert_monthly_increases(
            before, get_submission_stats(2).monthly,
            december=[0, 1, 0, 1, 0],
            january=[0, 0, 2, 0, 1],
        )


@override_settings(BLOCKED_REGIONS={'CN'})
class TestGeorestrictedAffiliationWarning(TestMixin):
    """Submission information warns about authors needing geographic review."""

    PROJECT_TITLE = 'MIT-BIH Arrhythmia Database'

    def setUp(self):
        super().setUp()
        self.project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        self.author = self.project.authors.order_by('display_order').first()
        self.author.affiliations.all().delete()
        self.client.login(username='admin', password='Tester11!')

    def submission_info(self):
        return self.client.get(
            reverse('submission_info', args=(self.project.slug,))
        )

    def test_warning_shown_for_author_with_only_restricted_affiliations(self):
        self.author.affiliations.create(name='Example University', country='CN')

        response = self.submission_info()

        self.assertContains(response, 'Georestriction review')
        self.assertEqual(
            response.context['georestricted_affiliation_author_names'],
            self.author.get_full_name(),
        )

    def test_warning_not_shown_when_author_has_nonrestricted_affiliation(self):
        self.author.affiliations.create(name='Example University', country='CN')
        self.author.affiliations.create(name='MIT', country='US')

        response = self.submission_info()

        self.assertNotContains(response, 'Georestriction review')

    def test_warning_not_shown_when_affiliation_country_is_missing(self):
        self.author.affiliations.create(name='Legacy Institution', country='')

        response = self.submission_info()

        self.assertNotContains(response, 'Georestriction review')

    def test_warning_shown_when_restricted_affiliation_has_blank_companion(self):
        self.author.affiliations.create(name='Example University', country='CN')
        self.author.affiliations.create(name='Legacy Institution', country='')

        response = self.submission_info()

        self.assertContains(response, 'Georestriction review')

    def test_warning_not_shown_when_author_has_no_affiliations(self):
        response = self.submission_info()

        self.assertNotContains(response, 'Georestriction review')


class TestUserManagement(TestMixin):
    def test_update_host_permission(self):
        self.client.login(username='admin', password='Tester11!')
        user = User.objects.get(username='rgmark')
        Group.objects.filter(name='host').delete()

        response = self.client.post(
            reverse('user_management', args=(user.username,)),
            {'host': 'on', 'update_permission_groups': ''},
        )

        self.assertRedirects(response, reverse('user_management', args=(user.username,)))
        self.assertTrue(user.groups.filter(name='host').exists())
        self.assertTrue(user.has_perm('events.add_event'))
        self.assertTrue(user.has_perm('events.view_event_menu'))

        response = self.client.post(
            reverse('user_management', args=(user.username,)),
            {'update_permission_groups': ''},
        )

        self.assertRedirects(response, reverse('user_management', args=(user.username,)))
        self.assertFalse(user.groups.filter(name='host').exists())

    def test_download_users_includes_newsletter_subscription(self):
        subscriber = User.objects.get(username='rgmark')
        subscribed_email = subscriber.associated_emails.get(is_primary_email=True)
        subscribed_email.subscribe_to_newsletter()

        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse('download_users'))
        self.assertEqual(response.status_code, 200)
        content = b''.join(response.streaming_content).decode()
        rows = {row['username']: row for row in csv.DictReader(io.StringIO(content))}

        self.assertEqual(rows['rgmark']['newsletter_email'], subscribed_email.email)
        self.assertNotEqual(rows['rgmark']['newsletter_subscribed_at'], '')
        self.assertEqual(rows['admin']['newsletter_email'], '')


class TestState(TestMixin):
    """
    Test that all objects are in their intended states, during and
    after review/publication state transitions.

    """

    PROJECT_TITLE = 'MIT-BIH Arrhythmia Database'
    PROJECT_SLUG = 'mitbih'
    EXAMPLE_FILE = 'subject-100/100.atr'
    AUTHOR = 'rgmark'
    AUTHOR_PASSWORD = 'Tester11!'
    EDITOR = 'admin'
    EDITOR_PASSWORD = 'Tester11!'

    def test_submission_metadata_snapshots(self):
        """Submission metadata remains available after a resubmission."""
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project.abstract = '<p>Initial abstract</p>'
        project.save()
        reference_order = max(
            (reference.order or 0 for reference in project.references.all()),
            default=0,
        )
        project.references.create(
            order=reference_order + 1,
            description='Initial reference',
        )

        project.submit(author_comments='Initial submission')

        project.abstract = '<p>Revised abstract</p>'
        project.save()
        project.references.create(
            order=reference_order + 2,
            description='Revised reference',
            doi='10.13026/C2XW26',
        )
        project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        project.save()
        project.resubmit(author_comments='Revised submission')

        edit_logs = list(project.edit_log_history())
        self.assertEqual(len(edit_logs), 2)
        self.assertEqual(
            {section['html_id']: section['body']
             for section in edit_logs[0].metadata_snapshot['sections']}['abstract'],
            '<p>Initial abstract</p>',
        )
        self.assertIn(
            'Initial reference',
            [reference['description']
             for reference in edit_logs[0].metadata_snapshot['references']],
        )
        self.assertEqual(
            {section['html_id']: section['body']
             for section in edit_logs[1].metadata_snapshot['sections']}['abstract'],
            '<p>Revised abstract</p>',
        )
        self.assertIn(
            'Revised reference',
            [reference['description']
             for reference in edit_logs[1].metadata_snapshot['references']],
        )
        self.assertIn('files', edit_logs[0].metadata_snapshot)
        self.assertIn('files', edit_logs[1].metadata_snapshot)
        self.assertFalse(edit_logs[0].metadata_snapshot['files']['truncated'])

        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse('submission_info', args=(project.slug,)))
        self.assertContains(response, 'Submitted Metadata')
        self.assertContains(response, 'Initial abstract')
        self.assertContains(response, 'Revised abstract')
        # A DOI entered separately from the citation is shown to editors
        self.assertContains(
            response, 'DOI: <a href="https://doi.org/10.13026/C2XW26">10.13026/C2XW26</a>', html=False)

    def test_assign_editor(self):
        """
        Assign an editor
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        editor = User.objects.get(username='amitupreti')

        # Add editor as a project author
        temp_author = project.authors.create(
            user=editor,
            display_order=project.authors.count() + 1,
        )
        temp_author.affiliations.create(name='MIT', country='US')

        # Submit project
        self.assertTrue(project.is_submittable())
        project.submit(author_comments='')
        self.assertIsNone(project.editor)
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_ASSIGNMENT)

        # Try to assign editor; this should fail
        self.client.login(username='admin', password='Tester11!')
        self.client.post(reverse('submitted_projects'), data={
            'assign_editor': '',
            'project': project.id,
            'editor': editor.id,
        })
        project.refresh_from_db()
        self.assertIsNone(project.editor)
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_ASSIGNMENT)

        # Remove author and try to assign again
        temp_author.delete()
        self.client.login(username='admin', password='Tester11!')
        self.client.post(reverse('submitted_projects'), data={
            'assign_editor': '',
            'project': project.id,
            'editor': editor.id,
        })
        project.refresh_from_db()
        self.assertEqual(project.editor, editor)
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT)

    def test_reassign_editor(self):
        """
        Assign an editor, then reassign it
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        editor1 = User.objects.get(username='cindyehlert')
        editor2 = User.objects.get(username='amitupreti')

        # Add editor2 as a project author
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        temp_author = project.authors.create(
            user=editor2,
            display_order=project.authors.count() + 1,
        )
        temp_author.affiliations.create(name='MIT', country='US')

        # Submit project
        self.assertTrue(project.is_submittable())
        project.submit(author_comments='')
        self.assertIsNone(project.editor)
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_ASSIGNMENT)

        # Assign editor1 as initial editor
        self.client.login(username='admin', password='Tester11!')
        self.client.post(reverse('submitted_projects'), data={
            'assign_editor': '',
            'project': project.id,
            'editor': editor1.id,
        })
        project.refresh_from_db()
        self.assertEqual(project.editor, editor1)
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT)

        # Try to reassign to editor2; this should fail
        self.client.login(username=editor1.username, password='Tester11!')
        self.client.post(
            reverse('submission_info', args=(project.slug,)),
            data={
                'reassign_editor': '',
                'editor': editor2.id,
            },
        )
        project.refresh_from_db()
        self.assertEqual(project.editor, editor1)

        # Remove author and try to reassign again
        temp_author.delete()
        mail.outbox.clear()
        self.client.login(username=editor1.username, password='Tester11!')
        self.client.post(
            reverse('submission_info', args=(project.slug,)),
            data={
                'reassign_editor': '',
                'editor': editor2.id,
            },
        )
        project.refresh_from_db()
        self.assertEqual(project.editor, editor2)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [editor2.email])
        self.assertIn(
            'assigned you the role of handling editor',
            ' '.join(mail.outbox[0].body.split()),
        )
        self.assertEqual(mail.outbox[1].to, [editor1.email])
        self.assertIn(
            'You have reassigned this project to {0} as handling editor'.format(
                editor2.get_full_name()),
            ' '.join(mail.outbox[1].body.split()),
        )

    def test_managing_editor_can_reassign_another_editors_project(self):
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        previous_editor = User.objects.get(username='admin')
        new_editor = User.objects.get(username='cindyehlert')
        managing_editor = User.objects.get(username='amitupreti')
        managing_editor.groups.add(Group.objects.get(name='Managing Editor'))
        project.editor = previous_editor
        project.save()

        self.client.login(username=managing_editor.username, password='Tester11!')
        url = reverse('submission_info', args=(project.slug,))
        response = self.client.get(url)
        self.assertContains(response, 'id="reassign-tab"')

        mail.outbox.clear()
        with self.assertLogs('console.views', level='INFO') as logs:
            self.client.post(url, data={
                'reassign_editor': '',
                'editor': new_editor.id,
            })
        project.refresh_from_db()
        self.assertEqual(project.editor, new_editor)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [new_editor.email])
        self.assertEqual(mail.outbox[1].to, [previous_editor.email])
        self.assertIn(
            '{0} has reassigned this project to {1} as handling editor'.format(
                managing_editor.get_full_name(), new_editor.get_full_name()),
            ' '.join(mail.outbox[1].body.split()),
        )
        self.assertIn(
            'reassigned from {0} to {1} by {2}'.format(
                previous_editor, new_editor, managing_editor),
            logs.output[0],
        )

    def test_managing_editor_cannot_reassign_unassigned_project(self):
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        new_editor = User.objects.get(username='cindyehlert')
        managing_editor = User.objects.get(username='amitupreti')
        managing_editor.groups.add(Group.objects.get(name='Managing Editor'))
        project.editor = None
        project.save()

        self.client.login(username=managing_editor.username, password='Tester11!')
        url = reverse('submission_info', args=(project.slug,))
        response = self.client.get(url)
        self.assertNotContains(response, 'id="reassign-tab"')

        self.client.post(url, data={
            'reassign_editor': '',
            'editor': new_editor.id,
        })
        project.refresh_from_db()
        self.assertIsNone(project.editor)

    def test_edit_reject(self):
        """
        Edit a project, rejecting it.
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project.submit(author_comments='')
        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save()
        self.client.login(username='admin', password='Tester11!')
        # Reject submission
        self.client.post(reverse(
            'edit_submission', args=(project.slug,)), data={
            'soundly_produced':0, 'well_described':0, 'open_format':1,
            'data_machine_readable':0, 'reusable':1, 'no_phi':0,
            'pn_suitable':1, 'editor_comments':'Just bad.', 'decision':0
            })
        self.assertTrue(ActiveProject.objects.filter(slug=project.slug,
                                                     submission_status=SubmissionStatus.ARCHIVED))
        self.assertFalse(ActiveProject.objects.filter(slug=project.slug,
                                                      submission_status=SubmissionStatus.NEEDS_DECISION))

    def test_edit_reject_rolls_back_when_archiving_conflicts(self):
        """A conflicting archive must not record a rejection or notify authors."""
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project.submit(author_comments='')
        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save()
        self.client.login(username='admin', password='Tester11!')
        mail.outbox.clear()

        with mock.patch.object(
                ActiveProject,
                'archive',
                side_effect=ArchiveConflictError('Project changed before it could be archived')):
            response = self.client.post(reverse(
                'edit_submission', args=(project.slug,)), data={
                'soundly_produced': 0, 'well_described': 0, 'open_format': 1,
                'data_machine_readable': 0, 'reusable': 1, 'no_phi': 0,
                'pn_suitable': 1, 'editor_comments': 'Just bad.', 'decision': 0,
            })

        self.assertRedirects(response, reverse('edit_submission', args=(project.slug,)),
                             fetch_redirect_response=False)
        project.refresh_from_db()
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_DECISION)
        self.assertIsNone(project.edit_logs.get().decision_datetime)
        self.assertEqual(mail.outbox, [])

    def test_edit(self):
        """
        Edit a project. Request resubmission, then accept.
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project.submit(author_comments='')
        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save()
        self.client.login(username='admin', password='Tester11!')
        # Revise with changes
        response = self.client.post(reverse(
            'edit_submission', args=(project.slug,)), data={
            'revision_type': RevisionType.MINOR,
            'soundly_produced':1, 'well_described':1, 'open_format':1,
            'data_machine_readable':0, 'reusable':1, 'no_phi':0,
            'pn_suitable':1, 'editor_comments':'Remove the phi.', 'decision':1
            })
        project = ActiveProject.objects.get(id=project.id)
        self.assertTrue(project.author_editable())
        self.assertIsNotNone(project.revision_deadline)
        # Resubmit
        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.post(reverse(
            'project_submission', args=(project.slug,)),
            data={'resubmit_project':''})
        # Accept. All quality control fields must be True
        self.client.login(username='admin', password='Tester11!')
        response = self.client.post(reverse(
            'edit_submission', args=(project.slug,)), data={
            'soundly_produced':1, 'well_described':1, 'open_format':1,
            'data_machine_readable':0, 'reusable':1, 'no_phi':0,
            'pn_suitable':1, 'editor_comments':'Good.', 'decision':2
            })
        self.assertMessage(response, 40)
        response = self.client.post(
            reverse('edit_submission', args=(project.slug,)),
            data={
                'soundly_produced': 1,
                'well_described': 1,
                'open_format': 1,
                'data_machine_readable': 1,
                'reusable': 1,
                'no_phi': 1,
                'pn_suitable': 1,
                'editor_comments': 'Good.',
                'decision': 2,
                'ethics_included': 1,
            },
        )
        project = ActiveProject.objects.get(id=project.id)
        self.assertTrue(project.copyeditable())

    @prevent_request_warnings
    def test_copyedit(self):
        """
        Copyedit a project
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project.submit(author_comments='')
        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save()
        self.client.login(username='admin', password='Tester11!')
        # Test that the editor cannot copyedit the content yet
        topic = project.topics.all().first()
        response = self.client.post(reverse(
            'edit_content_item', args=(project.slug,)), data={
            'item':'topic', 'remove_id':topic.id})
        self.assertEqual(response.status_code, 404)
        # Accept submission
        response = self.client.post(
            reverse('edit_submission', args=(project.slug,)),
            data={
                'soundly_produced': 1,
                'well_described': 1,
                'open_format': 1,
                'data_machine_readable': 1,
                'reusable': 1,
                'no_phi': 1,
                'pn_suitable': 1,
                'editor_comments': 'Good.',
                'decision': 2,
                'ethics_included': 1,
            },
        )
        # Copyedit project.
        # Remove a related item
        response = self.client.post(reverse(
            'edit_content_item', args=(project.slug,)), data={
            'item':'topic', 'remove_id':topic.id})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(project.topics.all().filter(id=topic.id))
        # Delete folders
        response = self.client.post(reverse(
            'copyedit_submission', args=(project.slug,)),
            data={'delete_items':'', 'subdir':'', 'items':['subject-100',
            'subject-101']})
        self.assertMessage(response, 25)
        self.assertFalse(os.path.isfile(os.path.join(project.file_root(),
            'subject-100')))
        # Complete copyedit
        response = self.client.post(reverse(
            'copyedit_submission', args=(project.slug,)),
            data={'complete_copyedit':'', 'made_changes':1,
            'changelog_summary':'Removed your things'})
        project = ActiveProject.objects.get(id=project.id)
        self.assertFalse(project.copyeditable())
        # Reopen copyedit
        response = self.client.post(reverse(
            'reopen_copyedit', args=(project.slug,)),
            data={'reopen_copyedit':''})
        project = ActiveProject.objects.get(id=project.id)
        self.assertTrue(project.copyeditable())

        # Erase a required field
        project.refresh_from_db()
        project.abstract = ''
        project.save()

        # "Complete copyedit" should fail because abstract is missing
        response = self.client.post(
            reverse('copyedit_submission', args=(project.slug,)), data={
                'complete_copyedit': '',
                'made_changes': 1,
                'changelog_summary': 'Removed abstract',
            })
        project.refresh_from_db()
        self.assertTrue(project.copyeditable())

        # Restore abstract
        project.refresh_from_db()
        project.abstract = '<p>Database of annotated ECGs</p>'
        project.save()

        # Recomplete copyedit
        response = self.client.post(reverse(
            'copyedit_submission', args=(project.slug,)),
            data={'complete_copyedit':'', 'made_changes':1,
            'changelog_summary':'Removed your things'})
        project = ActiveProject.objects.get(id=project.id)
        self.assertFalse(project.copyeditable())

    def deposit_terms_data(self):
        """
        Form data for agreeing to the current deposit terms, if they are
        turned on.
        """
        if not settings.DEPOSIT_TERMS_URL:
            return {}
        return {
            'accept_deposit_terms': 'on',
            'deposit_terms_version': DepositTermsVersion.current().id,
        }

    def test_approve_publish(self):
        """
        Author approves publication
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        def get_project():
            return ActiveProject.objects.get(id=project.id)

        # These submission-state steps do not alter metadata. Acceptance
        # backfills the medium-risk rules for content saved before the
        # save-time low-risk normalizer was introduced.
        ActiveProject.objects.filter(id=project.id).update(
            abstract='<p><span>Legacy&nbsp;abstract </span></p>',
            methods='<h3><em><strong>Legacy heading</strong></em></h3>',
        )
        project = get_project()
        timestamp = project.modified_datetime

        project.submit(author_comments='')
        self.assertEqual(get_project().modified_datetime, timestamp)

        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        self.assertEqual(get_project().modified_datetime, timestamp)

        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save()
        self.client.login(username='admin', password='Tester11!')
        # Accept submission
        response = self.client.post(
            reverse('edit_submission', args=(project.slug,)),
            data={
                'soundly_produced': 1,
                'well_described': 1,
                'open_format': 1,
                'data_machine_readable': 1,
                'reusable': 1,
                'no_phi': 1,
                'pn_suitable': 1,
                'editor_comments': 'Good.',
                'decision': 2,
                'auto_doi': 1,
                'ethics_included': 1,
            },
        )
        accepted_project = get_project()
        self.assertEqual(accepted_project.abstract, '<p>Legacy abstract</p>')
        self.assertEqual(
            accepted_project.methods,
            '<h3><em>Legacy heading</em></h3>',
        )
        self.assertEqual(
            accepted_project.copyedit_logs.get().changelog_summary,
            'Automatically normalized:\n'
            '- Abstract: replaced non-breaking spaces; removed span wrappers; '
            'trimmed trailing paragraph whitespace.\n'
            '- Methods: removed bold formatting from a heading.',
        )
        timestamp = accepted_project.modified_datetime

        # Complete copyedit
        response = self.client.post(
            reverse('copyedit_submission', args=(project.slug,)),
            data={
                'complete_copyedit': '',
                'made_changes': 0,
                'changelog_summary': (
                    'Automatically normalized:\r\n'
                    '- Abstract: replaced non-breaking spaces; removed span wrappers; '
                    'trimmed trailing paragraph whitespace.\r\n'
                    '- Methods: removed bold formatting from a heading.'
                ),
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            get_project().copyedit_logs.get().changelog_summary,
            'Automatically normalized:\n'
            '- Abstract: replaced non-breaking spaces; removed span wrappers; '
            'trimmed trailing paragraph whitespace.\n'
            '- Methods: removed bold formatting from a heading.',
        )
        self.assertEqual(get_project().modified_datetime, timestamp)

        # Approve publication
        self.assertFalse(ActiveProject.objects.get(id=project.id).is_publishable())
        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.post(reverse(
            'project_submission', args=(project.slug,)),
            data={'approve_publication': '', **self.deposit_terms_data()})
        self.assertEqual(get_project().modified_datetime, timestamp)

        # Wait for task to prepare project files
        self.assertFalse(get_project().is_publishable())
        self.assertBackgroundTasks(1)
        self.assertTrue(get_project().is_publishable())

        # Reopen copyedit
        self.client.login(username='admin', password='Tester11!')
        self.client.post(reverse(
            'reopen_copyedit', args=(project.slug,)
        ), data={
            'reopen_copyedit': '',
        })
        project.refresh_from_db()
        self.assertTrue(project.copyeditable())
        self.assertFalse(project.is_publishable())

        # Complete copyedit again
        self.client.post(reverse(
            'copyedit_submission', args=(project.slug,)
        ), data={
            'complete_copyedit': '',
            'made_changes': 1,
            'changelog_summary': 'blah blah',
        })
        self.assertBackgroundTasks(1)
        project.refresh_from_db()
        self.assertFalse(project.copyeditable())
        self.assertFalse(project.is_publishable())

        # Approve again
        self.client.login(username='rgmark', password='Tester11!')
        self.client.post(reverse(
            'project_submission', args=(project.slug,)
        ), data={
            'approve_publication': '',
            **self.deposit_terms_data(),
        })
        project.refresh_from_db()
        self.assertTrue(project.is_publishable())


    def test_publish(self):
        """
        Test publishing project
        """
        # Get the project ready to publish
        self.test_approve_publish()
        self.client.login(username='admin', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project_slug = project.slug
        custom_slug = 'mitbih'
        HoldLog.objects.create(
            project=project,
            message='The publication review was briefly on hold.',
        )

        # Add a funding source without changing the approved content.
        # New versions already carry funding over from the previous version.
        if not project.funding.exists():
            Funding.objects.bulk_create([Funding(
                content_type=ContentType.objects.get_for_model(ActiveProject),
                object_id=project.pk, funder_name='Wellcome Trust',
                funder_identifier='https://ror.org/029chgv08', award_number='123')])

        # Add a reference with a DOI, again without changing the
        # approved content. New versions carry it over.
        if not project.references.filter(doi='10.13026/C2XW26').exists():
            Reference.objects.bulk_create([Reference(
                content_type=ContentType.objects.get_for_model(ActiveProject),
                object_id=project.pk, description='A dataset with a DOI.',
                doi='10.13026/C2XW26', key='mimic2016', order=1000)])
        # Cite it by key. New versions carry the citation over.
        if '[@mimic2016]' not in project.background:
            ActiveProject.objects.filter(pk=project.pk).update(
                background=project.background + '<p>See also [@mimic2016].</p>')

        # The submitting author has accepted the upload agreement
        submitting_author = project.submitting_author()
        UploadAgreement.objects.update_or_create(
            author=submitting_author,
            defaults={'accepted': True, 'no_human_subjects': True},
        )
        agreement_id = submitting_author.upload_agreement.id

        # The project description includes links to internal files
        active_file_url = reverse('serve_active_project_file',
                                  args=(project.slug, 'RECORDS'))
        active_preview_url = reverse('display_active_project_file',
                                     args=(project.slug, 'RECORDS'))
        self.assertIn('href="{}"'.format(active_file_url),
                      project.usage_notes)
        self.assertIn('href="{}"'.format(active_preview_url),
                      project.usage_notes)

        # Try to publish with an already taken slug
        # (note that if the project is a new version,
        # publish_submission ignores the slug parameter)
        if not project.is_new_version:
            taken_slug = PublishedProject.objects.all().first().slug
            response = self.client.post(reverse(
                'publish_submission', args=(project.slug,)),
                data={'slug': taken_slug, 'doi': False, 'make_zip': 1, 'georestricted': False})
            self.assertTrue(bool(ActiveProject.objects.filter(
                slug=project_slug)))

        # Give the project a reviewer link, which should stop working
        # once the project is published
        anonymous_url, _ = project.generate_anonymous_access()

        # Publish with a valid custom slug
        response = self.client.post(reverse(
            'publish_submission', args=(project.slug,)),
            data={'slug': custom_slug, 'doi': False, 'make_zip': 1, 'georestricted': False})

        # Run background tasks
        self.assertBackgroundTasks(2)

        self.assertFalse(AnonymousAccess.objects.filter(url=anonymous_url).exists())
        response = self.client.get(reverse('anonymous_login', args=(anonymous_url,)))
        self.assertEqual(response.status_code, 404)

        self.assertTrue(bool(PublishedProject.objects.filter(slug=custom_slug)))
        self.assertFalse(bool(PublishedProject.objects.filter(slug=project_slug)))
        self.assertFalse(bool(ActiveProject.objects.filter(slug=project_slug)))

        project = PublishedProject.objects.get(slug=custom_slug,
                                               version=project.version)
        self.assertEqual(project.submission_slug, project_slug)
        self.assertTrue(project.hold_logs.filter(
            message='The publication review was briefly on hold.',
        ).exists())
        published_affiliation = project.authors.get(
            user__username='rgmark'
        ).affiliations.first()
        self.assertEqual(published_affiliation.country, 'US')

        # The upload agreement is kept, and moves to the published author
        agreement = UploadAgreement.objects.get(id=agreement_id)
        self.assertIsNone(agreement.author)
        self.assertEqual(agreement.published_author,
                         project.authors.get(is_submitting=True))
        self.assertTrue(agreement.accepted)
        response = self.client.get(reverse(
            'manage_published_project', args=(project.slug, project.version)))
        self.assertContains(response, 'Upload Agreement:')
        self.assertContains(response, agreement.selected_data_types()[0])
        self.assertContains(response, 'The publication review was briefly on hold.')

        self.assertEqual(
            [(f.funder_name, f.funder_identifier, f.award_number)
             for f in project.funding.all()],
            [('Wellcome Trust', 'https://ror.org/029chgv08', '123')])
        published_reference = project.references.get(description='A dataset with a DOI.')
        self.assertEqual(published_reference.doi, '10.13026/C2XW26')
        self.assertEqual(published_reference.url, 'https://doi.org/10.13026/C2XW26')
        # The key citation is published as it is written, and the
        # references in the order they are first cited
        self.assertEqual(published_reference.key, 'mimic2016')
        self.assertEqual(published_reference.order, 1)
        self.assertIn('<p>See also [@mimic2016].</p>', project.background)
        # Access the published project's page and its (open) files
        response = self.client.get(reverse('published_project',
            args=(project.slug, project.version)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<a href="https://doi.org/10.13026/C2XW26">')
        self.assertContains(response, 'class="citation-link" title="A dataset with a DOI.">@mimic2016</a>]')
        self.assertContains(response, '<code class="reference-key">@mimic2016</code>')
        response = self.client.get(reverse('serve_published_project_file', args=(
            project.slug, project.version, 'subject-100/100.atr')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('serve_published_project_zip', args=(
            project.slug, project.version)))
        self.assertEqual(response.status_code, 200)
        # Access the submission log as the author
        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.get(reverse('published_submission_history',
            args=(project.slug, project.version,)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'The publication review was briefly on hold.')

        # The internal links should now point to published files
        self.assertNotIn('href="{}"'.format(active_file_url),
                         project.usage_notes)
        self.assertNotIn('href="{}"'.format(active_preview_url),
                         project.usage_notes)
        published_file_url = reverse('serve_published_project_file',
                                     args=(project.slug, project.version,
                                           'RECORDS'))
        published_preview_url = reverse('display_published_project_file',
                                        args=(project.slug, project.version,
                                              'RECORDS'))
        self.assertIn('href="{}"'.format(published_file_url),
                      project.usage_notes)
        self.assertIn('href="{}"'.format(published_preview_url),
                      project.usage_notes)

    def test_published_project_shows_submitting_author_agreement(self):
        """
        Test that the published project page shows the submitting author's
        upload agreement, not one accepted by a previous submitting author.
        """
        self.test_approve_publish()
        self.client.login(username='admin', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        submitting_author = project.submitting_author()

        # A co-author accepted an agreement before the project was
        # transferred to the current submitting author, who then accepted
        # their own
        UploadAgreement.objects.filter(author=submitting_author).delete()
        previous_author = Author.objects.create(
            project=project, user=User.objects.get(username='aewj'),
            display_order=2,
            approval_datetime=submitting_author.approval_datetime)
        previous_author.affiliations.create(name='MIT')
        previous_agreement = UploadAgreement.objects.create(
            author=previous_author, accepted=True, derived_data=True)
        agreement = UploadAgreement.objects.create(
            author=submitting_author, accepted=True, no_human_subjects=True)

        self.client.post(reverse(
            'publish_submission', args=(project.slug,)),
            data={'slug': 'mitbih', 'doi': False, 'make_zip': 1, 'georestricted': False})
        self.assertBackgroundTasks(2)

        project = PublishedProject.objects.get(slug='mitbih')
        response = self.client.get(reverse(
            'manage_published_project', args=(project.slug, project.version)))
        self.assertContains(response, agreement.selected_data_types()[0])
        self.assertNotContains(
            response, previous_agreement.selected_data_types()[0])

    @override_settings(DEPOSIT_TERMS_URL='/about/deposit-terms/')
    def test_publish_with_deposit_terms(self):
        """
        The authors' agreements to the deposit terms move to the
        published project.
        """
        page = StaticPage.objects.create(title='Deposit Terms', url='/about/deposit-terms/')
        Section.objects.create(static_page=page, title='Terms', order=1,
                               content='<p>Publication is permanent.</p>')

        self.test_publish()

        # The author approved twice (before and after the copyedit was
        # reopened), and both agreements move to the published project
        project = PublishedProject.objects.get(slug='mitbih')
        acceptances = DepositTermsAcceptance.for_project(project)
        self.assertEqual(acceptances.count(), 2)
        self.assertEqual(DepositTermsAcceptance.objects.count(), 2)
        acceptance = acceptances.last()
        self.assertEqual(acceptance.stage, DepositTermsAcceptance.Stage.APPROVAL)
        self.assertEqual(acceptance.author_user.username, 'rgmark')

        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse(
            'manage_published_project', args=(project.slug, project.version)))
        self.assertContains(response, reverse('deposit_terms_version', args=(acceptance.terms_version_id,)))

    def test_publish_with_versions(self):
        """
        Test publishing a project with multiple versions.
        """

        versions = ['1.0', '2.5', '2.10', '0.9']

        # Publish the initial project version (from fixture data)
        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        project.version = versions[0]
        project.save()
        self.test_publish()
        project0 = PublishedProject.objects.get(slug=self.PROJECT_SLUG,
                                                version=versions[0])
        self.assertEqual(project0.version, versions[0])
        self.assertEqual(project0.version_order, 0)
        self.assertTrue(project0.is_latest_version)
        self.assertFalse(project0.has_other_versions)

        file_path0 = os.path.join(project0.file_root(), self.EXAMPLE_FILE)
        license_path0 = os.path.join(project0.file_root(), 'LICENSE.txt')
        sha256_path0 = os.path.join(project0.file_root(), 'SHA256SUMS.txt')
        self.assertTrue(os.path.isfile(file_path0))
        self.assertTrue(os.path.isfile(license_path0))
        self.assertTrue(os.path.isfile(sha256_path0))

        # Create new versions by copying the published version
        for version in versions[1:]:
            self.client.login(username=self.AUTHOR,
                              password=self.AUTHOR_PASSWORD)
            self.client.post(
                reverse('new_project_version', args=(self.PROJECT_SLUG,)),
                data={'version': version})

            # Create upload agreement for the new project version
            new_project = ActiveProject.objects.get(title=self.PROJECT_TITLE, version=version)
            submitting_author = new_project.authors.get(is_submitting=True)
            UploadAgreement.objects.create(
                author=submitting_author,
                accepted=True,
                no_human_subjects=True
            )

            self.test_publish()

        # Sort the list of version numbers
        sorted_versions = []
        for version in versions:
            sorted_versions.append([int(n) for n in version.split('.')])
        sorted_versions.sort()

        for (index, vnum) in enumerate(sorted_versions):
            version = '.'.join(str(n) for n in vnum)
            project = PublishedProject.objects.get(slug=self.PROJECT_SLUG,
                                                   version=version)
            self.assertEqual(project.version_order, index)
            if index == len(sorted_versions) - 1:
                self.assertTrue(project.is_latest_version)
            else:
                self.assertFalse(project.is_latest_version)
            self.assertTrue(project.has_other_versions)

            file_path = os.path.join(project.file_root(), self.EXAMPLE_FILE)
            license_path = os.path.join(project.file_root(), 'LICENSE.txt')
            sha256_path = os.path.join(project.file_root(), 'SHA256SUMS.txt')
            if version != versions[0]:
                self.assertTrue(os.path.samefile(file_path, file_path0))
                self.assertFalse(os.path.samefile(license_path, license_path0))
                self.assertFalse(os.path.samefile(sha256_path, sha256_path0))

    @requests_mock.Mocker()
    def test_publish_with_doi(self, mocker):
        """
        Test publishing a project while automatically assigning DOIs.
        """

        # Initial creation of draft DOIs
        # (console.utility.register_doi)
        mocker.post('https://api.datacite.example/dois', [
            {'text': json.dumps(
                {'data': {'attributes': {'doi': '10.0000/aaa'}}})},
            {'text': json.dumps(
                {'data': {'attributes': {'doi': '10.0000/bbb'}}})},
        ])

        # Checking status of DOIs when project is about to be
        # published (console.utility.get_doi_status)
        mocker.get('https://api.datacite.example/dois/10.0000/aaa', [
            {'text': json.dumps(
                {'data': {'attributes': {'state': 'draft'}}})},
        ])
        mocker.get('https://api.datacite.example/dois/10.0000/bbb', [
            {'text': json.dumps(
                {'data': {'attributes': {'state': 'draft'}}})},
        ])

        # Updating DOI state (console.utility.update_doi)
        mocker.put('https://api.datacite.example/dois/10.0000/aaa')
        mocker.put('https://api.datacite.example/dois/10.0000/bbb')

        with self.settings(
                DATACITE_API_URL='https://api.datacite.example/dois',
                DATACITE_USER='admin',
                DATACITE_PASSWORD='letmein',
                DATACITE_PREFIX='10.0000'):
            self.test_publish()

            project = PublishedProject.objects.get(slug='mitbih')
            self.assertEqual(project.doi, '10.0000/aaa')
            self.assertEqual(project.core_project.doi, '10.0000/bbb')

        self.assertEqual(mocker.call_count, 4)

    def schedule_publication(self, publish_datetime, slug='mitbih'):
        """
        Get the project ready to publish, and submit the publish form
        with a scheduled publication time.
        """
        self.test_approve_publish()
        self.client.login(username='admin', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        response = self.client.post(
            reverse('publish_submission', args=(project.slug,)),
            data={
                'slug': slug, 'make_zip': 1, 'georestricted': False,
                'publish_datetime': timezone.localtime(publish_datetime).strftime('%Y-%m-%dT%H:%M'),
            })
        project.refresh_from_db()
        return project, response

    def run_scheduled_tasks(self, project, expected_number_of_tasks):
        """
        Simulate the passing of time until the scheduled publication is
        due, then run the pending background tasks.
        """
        past = timezone.now() - datetime.timedelta(minutes=1)
        ActiveProject.objects.filter(
            id=project.id, scheduled_publish_datetime__isnull=False,
        ).update(scheduled_publish_datetime=past)
        Task.objects.update(run_at=past)
        self.assertBackgroundTasks(expected_number_of_tasks)

    def test_schedule_publication(self):
        """
        A project scheduled for publication is published when the
        scheduled time arrives.
        """
        publish_datetime = timezone.now() + datetime.timedelta(days=2)
        project, response = self.schedule_publication(publish_datetime)
        project_slug = project.slug
        self.assertRedirects(response, reverse('publish_submission', args=(project_slug,)))

        # The project is not yet published
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())
        self.assertEqual(project.scheduled_publish_slug, 'mitbih')
        self.assertTrue(project.scheduled_publish_make_zip)
        self.assertEqual(project.scheduled_publish_datetime.replace(second=0, microsecond=0),
                         publish_datetime.replace(second=0, microsecond=0))
        task = Task.objects.get()
        self.assertEqual(task.run_at, project.scheduled_publish_datetime)

        # Each author is told when the project will be published, and where
        scheduled_mails = [m for m in mail.outbox if 'scheduled for publication' in m.subject]
        self.assertEqual(
            sorted(to for m in scheduled_mails for to in m.to),
            sorted(email for email, _ in project.author_contact_info()))
        local_time = timezone.localtime(publish_datetime)
        self.assertIn(date_format(local_time, 'DATETIME_FORMAT'), scheduled_mails[0].body)
        self.assertIn(reverse('published_project', args=('mitbih', project.version)),
                      scheduled_mails[0].body)

        response = self.client.get(reverse('publish_submission', args=(project_slug,)))
        self.assertContains(response, 'Scheduled publication:')
        self.assertContains(response, 'Cancel scheduled publication')

        # The scheduled slug is reserved for this project
        self.assertTrue(exists_project_slug('mitbih'))
        response = self.client.get(
            reverse('publish_slug_available', args=(project_slug,)),
            data={'desired_slug': 'mitbih'})
        self.assertTrue(response.json()['available'])

        # Running the task early does nothing
        with override_settings(BACKGROUND_TASK_RUN_ASYNC=False):
            Task.objects.update(run_at=timezone.now())
            bg_tasks.run_next_task()
        self.assertTrue(ActiveProject.objects.filter(slug=project_slug).exists())

        # When the time arrives, the task publishes the project (and
        # queues the finalize and zip tasks)
        self.assertEqual(Task.objects.count(), 0)
        mail.outbox = []
        project.schedule_publication(publish_datetime, slug='mitbih', make_zip=True)
        self.run_scheduled_tasks(project, 1)
        self.assertFalse(ActiveProject.objects.filter(slug=project_slug).exists())
        published = PublishedProject.objects.get(slug='mitbih')
        self.assertEqual(published.submission_slug, project_slug)
        self.assertTrue(any('has been published' in m.subject for m in mail.outbox))

    def test_schedule_publication_in_past(self):
        """
        Publication cannot be scheduled for a time in the past.
        """
        project, response = self.schedule_publication(
            timezone.now() - datetime.timedelta(hours=1))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'must be in the future')
        self.assertIsNone(project.scheduled_publish_datetime)
        self.assertEqual(Task.objects.count(), 0)
        self.assertFalse(any('scheduled for publication' in m.subject for m in mail.outbox))

    def test_cancel_scheduled_publication(self):
        """
        A cancelled scheduled publication does not take place.
        """
        project, _ = self.schedule_publication(timezone.now() + datetime.timedelta(days=1))
        self.assertIsNotNone(project.scheduled_publish_datetime)

        response = self.client.post(
            reverse('publish_submission', args=(project.slug,)),
            data={'cancel_scheduled_publication': ''})
        self.assertRedirects(response, reverse('publish_submission', args=(project.slug,)))
        project.refresh_from_db()
        self.assertIsNone(project.scheduled_publish_datetime)
        self.assertFalse(exists_project_slug('mitbih'))

        self.run_scheduled_tasks(project, 1)
        self.assertTrue(ActiveProject.objects.filter(slug=project.slug).exists())
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())

    def test_reopen_copyedit_cancels_scheduled_publication(self):
        """
        Reopening the copyedit cancels a scheduled publication.
        """
        project, _ = self.schedule_publication(timezone.now() + datetime.timedelta(days=1))
        self.client.post(reverse('reopen_copyedit', args=(project.slug,)),
                         data={'reopen_copyedit': ''})
        project.refresh_from_db()
        self.assertEqual(project.submission_status, SubmissionStatus.NEEDS_COPYEDIT)
        self.assertIsNone(project.scheduled_publish_datetime)

        Task.objects.exclude(task_name='project.tasks.publish_scheduled_project').delete()
        self.run_scheduled_tasks(project, 1)
        self.assertTrue(ActiveProject.objects.filter(slug=project.slug).exists())

    def test_scheduled_publication_during_maintenance(self):
        """
        A scheduled publication that falls during system maintenance is
        deferred, however long the maintenance lasts, and published once
        it ends.
        """
        project, _ = self.schedule_publication(timezone.now() + datetime.timedelta(days=1))

        # Run the task more times than a failing task would be retried
        with override_settings(SYSTEM_MAINTENANCE_NO_UPLOAD=True):
            for _ in range(settings.MAX_ATTEMPTS + 1):
                self.run_scheduled_tasks(project, 1)
                project.refresh_from_db()
                self.assertIsNotNone(project.scheduled_publish_datetime)
                self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())
                # A new task is queued to try again later
                task = Task.objects.get()
                self.assertGreater(task.run_at, timezone.now())
                self.assertEqual(task.attempts, 0)

        self.assertTrue(exists_project_slug('mitbih'))

        # Once maintenance has ended, the project is published
        self.run_scheduled_tasks(project, 1)
        self.assertFalse(ActiveProject.objects.filter(id=project.id).exists())
        self.assertTrue(PublishedProject.objects.filter(slug='mitbih').exists())

    def test_scheduled_publication_on_hold(self):
        """
        A project placed on hold is not published at its scheduled time,
        and the editor is notified.
        """
        project, _ = self.schedule_publication(timezone.now() + datetime.timedelta(days=1))
        project.place_on_hold()

        mail.outbox = []
        self.run_scheduled_tasks(project, 1)
        project.refresh_from_db()
        self.assertIsNone(project.scheduled_publish_datetime)
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Scheduled publication failed', mail.outbox[0].subject)
        self.assertIn(project.editor.email, mail.outbox[0].to)
        self.assertIn('placed on hold', mail.outbox[0].body)

    def test_embargo_archived_project(self):
        self.client.login(username='tompollard', password='Tester11!')
        project = ActiveProject.objects.get(title='Demo software for parsing clinical notes')

        project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        project.save()
        url = reverse('submission_info', args=(project.slug,))
        self.client.post(url, {'archive_project': ''})
        project.refresh_from_db()
        self.assertEqual(project.submission_status, SubmissionStatus.ARCHIVED)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="embargo"')

        self.client.post(url, {'embargo_files': '', 'embargo_files_days': 30})
        project.refresh_from_db()
        self.assertIsNone(project.embargo_files_days)


class TestPublished(TestCase):
    """
    Test functions for managing published projects.
    """

    @requests_mock.Mocker()
    def test_register_doi(self, mocker):
        """
        Test registering new DOIs for a published project.
        """
        self.client.login(username='admin', password='Tester11!')

        project = PublishedProject.objects.get(slug='demowave',
                                               version='1.0.0')
        self.assertIsNone(project.doi)
        self.assertIsNone(project.core_project.doi)
        self.assertTrue(project.is_latest_version)

        site = Site.objects.get_current()
        site_url = 'https://' + site.domain
        published_url = site_url + reverse('published_project',
                                           args=(project.slug,
                                                 project.version))
        core_url = site_url + reverse('published_project_latest',
                                      args=(project.slug,))

        management_url = reverse('manage_published_project',
                                 args=(project.slug, project.version))

        with self.settings(
                DATACITE_API_URL='https://api.datacite.example/dois',
                DATACITE_USER='admin',
                DATACITE_PASSWORD='letmein',
                DATACITE_PREFIX='10.0000'):

            # Create new versioned DOI
            mocker.post('https://api.datacite.example/dois', [
                {'text': json.dumps(
                    {'data': {'attributes': {'doi': '10.0000/ccc'}}})},
            ])
            response = self.client.post(management_url, data={
                'create_doi_version': ''
            })
            self.assertEqual(response.status_code, 200)

            project.refresh_from_db()
            self.assertEqual(project.doi, '10.0000/ccc')

            payload = mocker.last_request.json()
            self.assertEqual(payload['data']['type'], 'dois')

            attributes = payload['data']['attributes']
            self.assertEqual(attributes['event'], 'publish')
            self.assertEqual(attributes['publicationYear'],
                             project.publish_datetime.year)
            self.assertEqual(attributes['url'], published_url)

            # Create new core DOI
            mocker.post('https://api.datacite.example/dois', [
                {'text': json.dumps(
                    {'data': {'attributes': {'doi': '10.0000/ddd'}}})},
            ])
            response = self.client.post(management_url, data={
                'create_doi_core': ''
            })
            self.assertEqual(response.status_code, 200)

            project.core_project.refresh_from_db()
            self.assertEqual(project.core_project.doi, '10.0000/ddd')

            payload = mocker.last_request.json()
            self.assertEqual(payload['data']['type'], 'dois')

            attributes = payload['data']['attributes']
            self.assertEqual(attributes['event'], 'publish')
            self.assertEqual(attributes['publicationYear'],
                             project.publish_datetime.year)
            self.assertEqual(attributes['url'], core_url)

    @requests_mock.Mocker()
    def test_update_doi(self, mocker):
        """
        Test updating existing DOIs for a published project.
        """
        self.client.login(username='admin', password='Tester11!')

        project = PublishedProject.objects.get(slug='demopsn',
                                               version='1.0')
        self.assertIsNotNone(project.doi)
        self.assertIsNotNone(project.core_project.doi)
        self.assertTrue(project.is_latest_version)

        doi = project.doi
        core_doi = project.core_project.doi

        site = Site.objects.get_current()
        site_url = 'https://' + site.domain
        published_url = site_url + reverse('published_project',
                                           args=(project.slug,
                                                 project.version))
        core_url = site_url + reverse('published_project_latest',
                                      args=(project.slug,))

        management_url = reverse('manage_published_project',
                                 args=(project.slug, project.version))

        with self.settings(
                DATACITE_API_URL='https://api.datacite.example/dois',
                DATACITE_USER='admin',
                DATACITE_PASSWORD='letmein',
                DATACITE_PREFIX='10.0000'):

            # Update versioned DOI
            mocker.put('https://api.datacite.example/dois/' + doi)
            response = self.client.post(management_url, data={
                'update_doi_version': ''
            })
            self.assertEqual(response.status_code, 200)

            project.refresh_from_db()
            self.assertEqual(project.doi, doi)

            payload = mocker.last_request.json()
            self.assertEqual(payload['data']['type'], 'dois')

            attributes = payload['data']['attributes']
            self.assertEqual(attributes['event'], 'publish')
            self.assertEqual(attributes['publicationYear'],
                             project.publish_datetime.year)
            self.assertEqual(attributes['url'], published_url)

            # Update core DOI
            mocker.put('https://api.datacite.example/dois/' + core_doi)
            response = self.client.post(management_url, data={
                'update_doi_core': ''
            })
            self.assertEqual(response.status_code, 200)

            project.core_project.refresh_from_db()
            self.assertEqual(project.core_project.doi, core_doi)

            payload = mocker.last_request.json()
            self.assertEqual(payload['data']['type'], 'dois')

            attributes = payload['data']['attributes']
            self.assertEqual(attributes['event'], 'publish')
            self.assertEqual(attributes['publicationYear'],
                             project.publish_datetime.year)
            self.assertEqual(attributes['url'], core_url)


class TestDeprecateAndDeleteFiles(TestMixin):
    """
    Test deprecating and deleting published project files.
    """

    def test_deprecate_files_sets_flag(self):
        """
        Deprecating files should set deprecated_files=True without
        removing files from disk.
        """
        self.client.login(username='admin', password='Tester11!')
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        self.assertFalse(project.deprecated_files)
        file_root = project.file_root()
        self.assertTrue(os.path.isdir(file_root))
        files_before = os.listdir(file_root)
        self.assertTrue(len(files_before) > 0)

        management_url = reverse('manage_published_project',
                                 args=(project.slug, project.version))
        response = self.client.post(management_url, data={
            'deprecate_files': '',
        })
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertTrue(project.deprecated_files)
        # Files should still exist on disk
        self.assertEqual(os.listdir(file_root), files_before)

    def test_delete_files_requires_deprecation(self):
        """
        Attempting to delete files on a non-deprecated project should
        have no effect.
        """
        self.client.login(username='admin', password='Tester11!')
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        self.assertFalse(project.deprecated_files)
        file_root = project.file_root()
        files_before = os.listdir(file_root)

        management_url = reverse('manage_published_project',
                                 args=(project.slug, project.version))
        response = self.client.post(management_url, data={
            'delete_files': '',
        })
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        # Files should still exist since project was not deprecated
        self.assertEqual(os.listdir(file_root), files_before)

    def test_delete_files_on_readonly_tree(self):
        """
        Deleting files on a deprecated project with read-only
        permissions (as set during publication) should succeed.
        """
        self.client.login(username='admin', password='Tester11!')
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        file_root = project.file_root()
        self.assertTrue(os.path.isdir(file_root))
        self.assertTrue(len(os.listdir(file_root)) > 0)

        # Deprecate first
        project.deprecate_files()
        project.refresh_from_db()
        self.assertTrue(project.deprecated_files)

        management_url = reverse('manage_published_project',
                                 args=(project.slug, project.version))
        response = self.client.post(management_url, data={
            'delete_files': '',
        })
        self.assertEqual(response.status_code, 200)
        # Directory should be empty now
        self.assertEqual(os.listdir(file_root), [])

    def test_delete_files_keeps_linked_files_readonly(self):
        """
        New versions hard-link unchanged files from the previous
        version, so deleting this version's files must not change the
        permissions of files shared with another published version.
        """
        import shutil
        import stat
        import tempfile

        from django.conf import settings

        self.client.login(username='admin', password='Tester11!')
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        file_root = project.file_root()
        source = next(
            os.path.join(directory, name)
            for directory, _, names in os.walk(file_root) for name in names
        )
        # Stand-in for another published version sharing the same inode
        other_version = tempfile.mkdtemp(dir=settings.MEDIA_ROOT)
        self.addCleanup(shutil.rmtree, other_version, ignore_errors=True)
        linked = os.path.join(other_version, os.path.basename(source))
        os.link(source, linked)
        os.chmod(linked, 0o444)

        project.deprecate_files()
        management_url = reverse('manage_published_project',
                                 args=(project.slug, project.version))
        self.client.post(management_url, data={'delete_files': ''})

        self.assertEqual(os.listdir(file_root), [])
        self.assertTrue(os.path.exists(linked))
        self.assertEqual(stat.S_IMODE(os.stat(linked).st_mode), 0o444)


class TestStaticPage(TestMixin):
    """ Test that all views are behaving as expected """

    def setUp(self):
        """ Login a test user and create a staticpage """

        super().setUp()
        self.client.login(username='admin', password='Tester11!')
        self.page_1 = StaticPage.objects.create(
            title="Testing Page 1", url="/about/page/testing/", nav_bar=True, nav_order=10)
        self.page_2 = StaticPage.objects.create(
            title="Testing Page 2", url="/about/page/testing/2/", nav_bar=True, nav_order=11)

    def test_static_page_add_get(self):
        """test the get verb"""

        response = self.client.get(reverse("static_page_add"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "console/static_page/add.html")

    def test_static_page_add_post_valid(self):
        """test the valid post verb"""

        static_page_count = StaticPage.objects.count()
        response = self.client.post(reverse("static_page_add"),
                                    {'title': "Testing Page", 'url': "/about/testing/",
                                    'nav_bar': False, 'nav_order': 50})
        self.assertRedirects(response, reverse("static_pages"), status_code=302)
        self.assertEqual(StaticPage.objects.count(), static_page_count + 1)

    def test_static_page_add_post_invalid(self):
        """test the invalid post verb"""

        response = self.client.post(reverse("static_page_add"),
                                    {'title': "Testing", 'url': "/testing/",
                                    'nav_bar': True, 'nav_order': 5})
        self.assertTemplateUsed(response, "console/static_page/add.html")

    def test_staticpage_button_ordering(self):
        """test the ordering post verb"""

        response = self.client.post(reverse("static_pages"), {'up': self.page_1.id, })
        self.assertRedirects(response, reverse("static_pages"), status_code=302)
        current_order = StaticPage.objects.get(id=self.page_1.id).nav_order
        self.assertEqual(current_order, self.page_1.nav_order - 1)

    def test_static_page_edit_get(self):
        """test the get verb"""

        response = self.client.get(reverse("static_page_edit",
                                           kwargs={'page_pk': self.page_1.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "console/static_page/edit.html")

    def test_static_page_edit_post_valid(self):
        """test the valid post verb"""

        response = self.client.post(
            reverse("static_page_edit", args=(self.page_1.pk,)),
            {'title': "Testing", 'url': "/about/testing/page/", 'nav_bar': True, 'nav_order': 5}, follow=True)
        self.assertRedirects(response, reverse("static_pages"), status_code=302)

    def test_static_page_edit_post_invalid(self):
        """test the invalid post verb"""

        response = self.client.post(
            reverse("static_page_edit", args=(self.page_1.pk,)),
            {'title': "Testing", 'URL': "testing/", 'nav_bar': True, 'nav_order': 5})
        self.assertTemplateUsed(response, "console/static_page/edit.html")

    def test_static_page_delete(self):
        """test the delete view"""

        static_page_count = StaticPage.objects.count()
        response = self.client.post(
            reverse("static_page_delete", args=(self.page_1.pk,)), follow=True)
        self.assertRedirects(response, reverse("static_pages"), status_code=302)
        self.assertEqual(StaticPage.objects.count(), static_page_count - 1)


class TestFrontPageButton(TestMixin):
    """ Test that all views are behaving as expected """

    def setUp(self):
        """ Login a test user and create a frontpage button """

        super().setUp()
        self.client.login(username='admin', password='Tester11!')
        self.button_1 = FrontPageButton.objects.create(
            label="Testing Button", url="https://www.test.com", order=1)
        self.button_2 = FrontPageButton.objects.create(
            label="Testing Button 2", url="/about/test", order=2)

    def test_frontpage_button_add_get(self):
        """test the get verb"""

        response = self.client.get(reverse("frontpage_button_add"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "console/frontpage_button/add.html")

    def test_frontpage_button_add_post_valid(self):
        """test the valid post verb"""

        button_count = FrontPageButton.objects.count()
        response = self.client.post(reverse("frontpage_button_add"),
                                    {'label': "Google", 'url': "https://google.com",
                                    'order': 50})
        self.assertRedirects(response, reverse("frontpage_buttons"), status_code=302)
        self.assertEqual(FrontPageButton.objects.count(), button_count + 1)

    def test_frontpage_button_add_post_invalid(self):
        """test the invalid post verb"""

        response = self.client.post(reverse("frontpage_button_add"),
                                    {'label': "Testing", 'url': "testing/",
                                    'order': 5})
        self.assertTemplateUsed(response, "console/frontpage_button/add.html")

    def test_frontpage_button_ordering(self):
        """test the ordering post verb"""

        response = self.client.post(reverse("frontpage_buttons"),
                                    {'up': self.button_2.pk, })
        self.assertRedirects(response, reverse("frontpage_buttons"), status_code=302)
        current_order = FrontPageButton.objects.get(id=self.button_2.id).order
        self.assertEqual(current_order, self.button_2.order - 1)

    def test_frontpage_button_edit_get(self):
        """test the get verb"""

        response = self.client.get(
            reverse("frontpage_button_edit", args=(self.button_1.pk,)))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "console/frontpage_button/edit.html")

    def test_frontpage_button_edit_post_valid(self):
        """test the valid post verb"""

        response = self.client.post(
            reverse("frontpage_button_edit", args=(self.button_1.pk,)),
            {'label': "Testing", 'url': "/about/testing/page/", 'order': 500}, follow=True)
        self.assertRedirects(response, reverse("frontpage_buttons"), status_code=302)

    def test_frontpage_button_edit_post_invalid(self):
        """test the invalid post verb"""

        response = self.client.post(
            reverse("frontpage_button_edit", args=(self.button_1.pk,)),
            {'label': "Testing", 'url': "testing/", 'order': 5})
        self.assertTemplateUsed(response, "console/frontpage_button/edit.html")

    def test_frontpage_button_delete(self):
        """test the delete view"""

        frontpage_button_count = FrontPageButton.objects.count()
        response = self.client.post(
            reverse("frontpage_button_delete", args=(self.button_1.pk,)), follow=True)
        self.assertRedirects(response, reverse("frontpage_buttons"), status_code=302)
        self.assertEqual(FrontPageButton.objects.count(), frontpage_button_count - 1)


class TestEventAgreements(TestMixin):
    """ Test that all views are behaving as expected """

    def setUp(self):
        """Setup for tests"""

        super().setUp()
        self.event_agreement_name = "test event agreement"
        self.event_agreement_version = "0.1"
        self.event_agreement_version_invalid = "1"
        self.event_agreement_version_new_version = "0.2"
        self.event_agreement_slug = "pyvo3g6nuc"
        self.event_agreement_slug_new_version = "a1b2c3d4e5"
        self.updated_event_agreement_name = "updated test event agreement"
        self.event_agreement_html_content = "<p>My test Event Agreement test content</p>"
        self.updated_event_agreement_html_content = "<p>My updated test Event Agreement test content</p>"
        self.event_agreement_access_template = "<p>My test Event Agreement test content</p>"

        self.client.login(username='admin', password='Tester11!')

    def test_add_event_agreement_valid(self):
        """tests the view that adds a valid event agreement"""

        # Create an event Agreement
        response = self.client.post(
            reverse('event_agreement_list'),
            data={
                'name': self.event_agreement_name,
                'version': self.event_agreement_version,
                'slug': self.event_agreement_slug,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })
        self.assertEqual(response.status_code, 200)
        event_agreement = EventAgreement.objects.get(slug=self.event_agreement_slug)
        self.assertEqual(event_agreement.name, self.event_agreement_name)
        return event_agreement

    def test_add_event_agreement_invalid(self):
        """tests the view that adds an invalid event agreement"""

        # Try to Create an Invalid event Agreement
        response = self.client.post(
            reverse('event_agreement_list'),
            data={
                'name': self.event_agreement_name,
                'version': self.event_agreement_version_invalid,
                'slug': self.event_agreement_slug,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/event_agreement_list.html')

    def test_edit_event_agreement_valid_1(self):
        """tests the view that edits name in event agreement"""

        event_agreement = self.test_add_event_agreement_valid()

        # Edit the event Agreement
        response = self.client.post(
            reverse('event_agreement_detail', args=[event_agreement.pk]),
            data={
                'name': self.updated_event_agreement_name,
                'version': self.event_agreement_version,
                'slug': self.event_agreement_slug,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 200)
        event_agreement = EventAgreement.objects.get(slug=self.event_agreement_slug)
        self.assertEqual(event_agreement.name, self.updated_event_agreement_name)

    def test_edit_event_agreement_valid_2(self):
        """tests the view that edits html_content in event agreement"""

        event_agreement = self.test_add_event_agreement_valid()

        # Edit the event Agreement
        response = self.client.post(
            reverse('event_agreement_detail', args=[event_agreement.pk]),
            data={
                'name': self.event_agreement_name,
                'version': self.event_agreement_version,
                'slug': self.event_agreement_slug,
                'is_active': True,
                'html_content': self.updated_event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 200)
        event_agreement = EventAgreement.objects.get(slug=self.event_agreement_slug)
        self.assertEqual(event_agreement.html_content, self.updated_event_agreement_html_content)

    def test_edit_event_agreement_invalid_version(self):
        """tests the view that edits an invalid event agreement(invalid version)"""

        event_agreement = self.test_add_event_agreement_valid()

        # Edit the event Agreement
        response = self.client.post(
            reverse('event_agreement_detail', args=[event_agreement.pk]),
            data={
                'name': self.updated_event_agreement_name,
                'version': self.event_agreement_version_invalid,
                'slug': self.event_agreement_slug,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/event_agreement_detail.html')

    def test_delete_event_agreement(self):
        """tests the view that deletes an event agreement"""

        event_agreement = self.test_add_event_agreement_valid()

        # Delete the event Agreement
        response = self.client.post(
            reverse('event_agreement_delete', args=[event_agreement.pk]))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(EventAgreement.objects.filter(slug=self.event_agreement_slug).exists(), False)

    def test_event_agreement_new_version_valid(self):
        """tests the view that adds a valid new version of event agreement"""

        event_agreement = self.test_add_event_agreement_valid()

        # Create an event Agreement
        response = self.client.post(
            reverse('event_agreement_new_version', args=[event_agreement.pk]),
            data={
                'name': self.event_agreement_name,
                'version': self.event_agreement_version_new_version,
                'slug': self.event_agreement_slug_new_version,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 302)
        event_agreement = EventAgreement.objects.get(slug=self.event_agreement_slug_new_version)
        self.assertEqual(event_agreement.version, self.event_agreement_version_new_version)

    def test_event_agreement_new_version_invalid_slug(self):
        """tests the view that adds an invalid new version of event agreement(invalid slug)"""

        event_agreement = self.test_add_event_agreement_valid()

        # Create an event Agreement
        response = self.client.post(
            reverse('event_agreement_new_version', args=[event_agreement.pk]),
            data={
                'name': self.event_agreement_name,
                'version': self.event_agreement_version_new_version,
                'slug': self.event_agreement_slug,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/event_agreement_new_version.html')

    def test_event_agreement_new_version_invalid_version(self):
        """tests the view that adds an invalid new version of event agreement(invalid version)"""

        event_agreement = self.test_add_event_agreement_valid()

        # Create an event Agreement
        response = self.client.post(
            reverse('event_agreement_new_version', args=[event_agreement.pk]),
            data={
                'name': self.event_agreement_name,
                'version': self.event_agreement_version_invalid,
                'slug': self.event_agreement_slug_new_version,
                'is_active': True,
                'html_content': self.event_agreement_html_content,
                'access_template': self.event_agreement_access_template
            })

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/event_agreement_new_version.html')


class TestAnonymousAccess(TestMixin):
    """
    Test anonymous access functionality for project previews,
    including standard and author-masked links.
    """

    def setUp(self):
        super().setUp()
        self.project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.editor = User.objects.get(username='admin')
        self.client.login(username='admin', password='Tester11!')

    def test_generate_standard_anonymous_link(self):
        """
        Test generating a standard anonymous access link (shows authors)
        """
        # Ensure no anonymous access exists initially
        self.assertEqual(self.project.anonymous.count(), 0)

        # Generate standard anonymous link
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'generate_passphrase': ''}
        )

        # Check that anonymous access was created
        self.assertEqual(self.project.anonymous.count(), 1)
        anonymous = self.project.anonymous.first()
        self.assertIsNotNone(anonymous)
        self.assertFalse(anonymous.hide_authors)
        self.assertIsNotNone(anonymous.url)
        self.assertIsNotNone(anonymous.passphrase)

    def test_generate_author_masked_anonymous_link(self):
        """
        Test generating an author-masked anonymous access link (hides authors)
        """
        # Ensure no anonymous access exists initially
        self.assertEqual(self.project.anonymous.count(), 0)

        # Generate author-masked anonymous link
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'generate_passphrase_masked': ''}
        )

        # Check that anonymous access was created with hide_authors=True
        self.assertEqual(self.project.anonymous.count(), 1)
        anonymous = self.project.anonymous.first()
        self.assertIsNotNone(anonymous)
        self.assertTrue(anonymous.hide_authors)
        self.assertIsNotNone(anonymous.url)
        self.assertIsNotNone(anonymous.passphrase)

    def test_regenerate_link_changes_hide_authors_flag(self):
        """
        Test that regenerating a link can change the hide_authors flag
        """
        # Generate standard link first
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'generate_passphrase': ''}
        )
        anonymous = self.project.anonymous.first()
        self.assertFalse(anonymous.hide_authors)

        # Regenerate as author-masked link
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'generate_passphrase_masked': ''}
        )
        anonymous.refresh_from_db()
        self.assertTrue(anonymous.hide_authors)

        # Regenerate as standard link again
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'generate_passphrase': ''}
        )
        anonymous.refresh_from_db()
        self.assertFalse(anonymous.hide_authors)

    def test_remove_anonymous_access(self):
        """
        Test revoking anonymous access
        """
        # Generate anonymous link
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'generate_passphrase': ''}
        )
        self.assertEqual(self.project.anonymous.count(), 1)

        # Revoke access
        self.client.post(
            reverse('submission_info', args=[self.project.slug]),
            data={'remove_passphrase': ''}
        )

        # Check that anonymous access was deleted
        self.assertEqual(self.project.anonymous.count(), 0)

    def test_only_editors_can_create_or_revoke_links(self):
        """
        Console staff who are not the project's editor or a managing
        editor cannot create or revoke a reviewer link.
        """
        staff = User.objects.get(username='amitupreti')
        self.assertTrue(staff.has_perm('project.change_activeproject'))
        self.assertNotEqual(self.project.editor, staff)
        self.client.login(username='amitupreti', password='Tester11!')
        url = reverse('submission_info', args=[self.project.slug])

        response = self.client.get(url)
        self.assertContains(response, 'id="reviewer-link-editor-only"')
        self.assertNotContains(response, 'name="generate_passphrase"')

        self.client.post(url, data={'generate_passphrase': ''})
        self.client.post(url, data={'generate_passphrase_masked': ''})
        self.assertEqual(self.project.anonymous.count(), 0)

        self.project.generate_anonymous_access()
        self.client.post(url, data={'remove_passphrase': ''})
        self.assertEqual(self.project.anonymous.count(), 1)

        # The assigned editor can
        self.project.editor = staff
        self.project.save()
        response = self.client.get(url)
        self.assertContains(response, 'name="remove_passphrase"')
        self.client.post(url, data={'remove_passphrase': ''})
        self.assertEqual(self.project.anonymous.count(), 0)

    def test_author_masked_preview_hides_author_info(self):
        """
        Test that author information is hidden in preview when using author-masked link
        """
        # Generate author-masked link
        url, passphrase = self.project.generate_anonymous_access(hide_authors=True)

        # Login using the anonymous access credentials
        self.client.post(
            reverse('anonymous_login', args=[url]),
            data={'passphrase': passphrase}
        )

        # Access the preview page
        response = self.client.get(reverse('project_preview', args=[self.project.slug]))

        # Check that the response contains the "hidden for blind review" text
        self.assertContains(response, 'Author information hidden')

        # Check that author names are NOT in the response
        authors = self.project.authors.all()
        for author in authors:
            self.assertNotContains(response, author.get_full_name())

    def test_standard_preview_shows_author_info(self):
        """
        Test that author information is shown in preview when using standard link
        """
        # Generate standard link
        url, passphrase = self.project.generate_anonymous_access(hide_authors=False)

        # Login using the anonymous access credentials
        self.client.post(
            reverse('anonymous_login', args=[url]),
            data={'passphrase': passphrase}
        )

        # Access the preview page
        response = self.client.get(reverse('project_preview', args=[self.project.slug]))

        # Check that the response does NOT contain the "hidden" text
        self.assertNotContains(response, 'Author information hidden')

        # Check that author names ARE in the response
        authors = self.project.authors.all()
        for author in authors:
            self.assertContains(response, author.get_full_name())


class TestOnHold(TestMixin):
    """
    Test the on-hold functionality for active projects.
    """

    PROJECT_TITLE = 'MIT-BIH Arrhythmia Database'
    ADMIN_USER = 'admin'
    ADMIN_PASSWORD = 'Tester11!'
    EDITOR_USER = 'amitupreti'
    EDITOR_PASSWORD = 'Tester11!'
    NON_EDITOR_USER = 'cindyehlert'
    NON_EDITOR_PASSWORD = 'Tester11!'

    def _submit_and_assign(self, editor_username=None):
        """Submit the project and optionally assign an editor."""
        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        project.submit(author_comments='')
        if editor_username:
            editor = User.objects.get(username=editor_username)
            self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
            self.client.post(reverse('submitted_projects'), data={
                'assign_editor': '',
                'project': project.id,
                'editor': editor.id,
            })
            project.refresh_from_db()
        return project

    def test_place_on_hold_as_admin(self):
        """Admin can place an unassigned project on hold."""
        project = self._submit_and_assign()
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
        })
        project.refresh_from_db()
        self.assertTrue(project.is_on_hold)

    def test_place_on_hold_as_editor(self):
        """The assigned editor can place their project on hold."""
        project = self._submit_and_assign(self.EDITOR_USER)
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
        })
        project.refresh_from_db()
        self.assertTrue(project.is_on_hold)

    def test_place_on_hold_with_message_notifies_authors(self):
        """A hold message is sent to every author and shown in-app."""
        project = self._submit_and_assign(self.EDITOR_USER)
        author_users = [author.user for author in project.authors.all()]
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        mail.outbox.clear()

        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
            'hold_message': 'We need to verify the data-use agreement.',
        })

        project.refresh_from_db()
        self.assertTrue(project.is_on_hold)
        self.assertTrue(project.hold_logs.filter(
            message='We need to verify the data-use agreement.',
            created_by=User.objects.get(username=self.EDITOR_USER),
        ).exists())
        self.assertEqual(len(mail.outbox), len(author_users))
        self.assertTrue(all('Project placed on hold' in message.subject for message in mail.outbox))
        self.assertTrue(all('verify the data-use agreement' in message.body for message in mail.outbox))
        for author_user in author_users:
            self.assertTrue(author_user.notifications.filter(
                message=f'Project placed on hold: {project.title}',
                notification_type=NotificationType.PROJECT_HOLD,
            ).exists())

        self.client.force_login(author_users[0])
        response = self.client.get(reverse('project_submission', args=(project.slug,)))
        self.assertContains(response, 'The project is on hold.')
        self.assertContains(response, 'The editor placed the project on hold')
        self.assertContains(response, 'We need to verify the data-use agreement.')

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submission_info', args=(project.slug,)))
        self.assertContains(response, 'The project is on hold.')
        self.assertContains(response, 'The editor placed the project on hold')
        self.assertContains(response, 'We need to verify the data-use agreement.')

    def test_place_on_hold_without_message_does_not_notify_authors(self):
        """The existing silent hold action remains available."""
        project = self._submit_and_assign(self.EDITOR_USER)
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        mail.outbox.clear()

        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
            'hold_message': '   ',
        })

        project.refresh_from_db()
        self.assertTrue(project.is_on_hold)
        self.assertFalse(project.hold_logs.exists())
        self.assertEqual(mail.outbox, [])

        self.client.force_login(project.submitting_author().user)
        response = self.client.get(reverse('project_submission', args=(project.slug,)))
        self.assertNotContains(response, 'The project is on hold.')

    def test_hold_notice_does_not_hide_author_actions(self):
        """A hold message is displayed in addition to the current status."""
        project = self._submit_and_assign(self.EDITOR_USER)
        author = project.submitting_author().user

        project.submission_status = SubmissionStatus.NEEDS_APPROVAL
        project.save(update_fields=['submission_status'])
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
            'hold_message': 'Please wait while we verify the files.',
        })

        self.client.force_login(author)
        response = self.client.get(reverse('project_submission', args=(project.slug,)))
        self.assertContains(response, 'The project is on hold.')
        self.assertContains(response, 'Waiting for all authors to approve the final project.')
        self.assertContains(response, 'View Project Preview')
        self.assertContains(response, 'Approve Publication')

        project.refresh_from_db()
        project.remove_from_hold()
        project.refresh_from_db()
        self.assertFalse(project.is_on_hold)
        project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        project.save(update_fields=['submission_status'])
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
            'hold_message': 'Please wait while we verify the files.',
        })

        project.refresh_from_db()
        self.assertTrue(project.is_on_hold)
        self.assertEqual(project.hold_logs.count(), 2)
        self.client.force_login(author)
        response = self.client.get(reverse('project_submission', args=(project.slug,)))
        self.assertContains(response, 'The project is on hold.')
        self.assertContains(response, 'Waiting for the submitting author to make revisions and resubmit.')
        self.assertContains(response, 'Resubmit Project')

    def test_hold_modal_is_available_on_project_lists(self):
        """Both project lists provide the optional author-message modal."""
        project = self._submit_and_assign(self.EDITOR_USER)

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submitted_projects'))
        self.assertContains(response, f'place-on-hold-{project.pk}')
        self.assertContains(response, 'name="hold_message"')

        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        response = self.client.get(reverse('editor_home'))
        self.assertContains(response, f'place-on-hold-{project.pk}')
        self.assertContains(response, 'Message to authors (optional)')

    def test_place_on_hold_denied_for_non_editor(self):
        """An editor who is not assigned to the project cannot place it on hold."""
        project = self._submit_and_assign(self.EDITOR_USER)
        self.client.login(username=self.NON_EDITOR_USER, password=self.NON_EDITOR_PASSWORD)
        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'place_on_hold': '',
        })
        project.refresh_from_db()
        self.assertFalse(project.is_on_hold)

    def test_remove_from_hold(self):
        """A project can be taken off hold."""
        project = self._submit_and_assign(self.EDITOR_USER)
        project.place_on_hold()
        self.assertTrue(project.is_on_hold)

        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(reverse('project_on_hold', args=(project.slug,)), data={
            'remove_from_hold': '',
        })
        project.refresh_from_db()
        self.assertFalse(project.is_on_hold)

    def test_on_hold_preserves_submission_status(self):
        """Placing on hold does not change the submission status."""
        project = self._submit_and_assign(self.EDITOR_USER)
        original_status = project.submission_status
        project.place_on_hold()
        project.refresh_from_db()
        self.assertEqual(project.submission_status, original_status)
        self.assertTrue(project.is_on_hold)

    def test_on_hold_project_hidden_from_active_tabs(self):
        """On-hold projects should not appear in the active tab listings."""
        project = self._submit_and_assign(self.EDITOR_USER)
        project.place_on_hold()

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submitted_projects'))
        self.assertNotIn(project, response.context['reviewer_assignment_projects'])
        self.assertIn(project, response.context['on_hold_projects'])

    def test_removed_from_hold_project_returns_to_active_tab(self):
        """A project removed from hold should reappear in its active tab."""
        project = self._submit_and_assign(self.EDITOR_USER)
        project.place_on_hold()
        project.remove_from_hold()

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submitted_projects'))
        self.assertIn(project, response.context['reviewer_assignment_projects'])
        self.assertNotIn(project, response.context['on_hold_projects'])

    def test_on_hold_shown_on_submission_info(self):
        """The submission info page should show the on-hold badge."""
        project = self._submit_and_assign(self.EDITOR_USER)
        project.place_on_hold()

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submission_info', args=(project.slug,)))
        self.assertContains(response, 'On Hold')

    def test_editor_home_excludes_on_hold(self):
        """On-hold projects should be excluded from the editor home active lists."""
        project = self._submit_and_assign(self.EDITOR_USER)
        project.place_on_hold()

        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        response = self.client.get(reverse('editor_home'))
        self.assertNotIn(project, response.context['reviewer_assignment_projects'])
        self.assertIn(project, response.context['on_hold_projects'])

    def test_archived_on_hold_project_is_hidden_until_reopened(self):
        """Archiving retains on-hold state without leaving the project queued."""
        project = self._submit_and_assign(self.EDITOR_USER)
        project.place_on_hold()
        project.archive(archive_reason=ArchiveReason.ARCHIVED_BY_EDITOR)

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submitted_projects'))
        self.assertNotIn(project, response.context['on_hold_projects'])

        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        response = self.client.get(reverse('editor_home'))
        self.assertNotIn(project, response.context['on_hold_projects'])

        project.reopen()

        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('submitted_projects'))
        self.assertIn(project, response.context['on_hold_projects'])

        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        response = self.client.get(reverse('editor_home'))
        self.assertIn(project, response.context['on_hold_projects'])


class TestDUALogs(TestMixin):
    """Test DUA Logs console views."""

    ADMIN_USER = 'admin'
    ADMIN_PASSWORD = 'Tester11!'
    REGULAR_USER = 'rgmark'
    REGULAR_PASSWORD = 'Tester11!'

    def setUp(self):
        super().setUp()
        self.credentialed_project = PublishedProject.objects.get(
            slug='demoeicu', access_policy=AccessPolicy.CREDENTIALED
        )
        self.admin = User.objects.get(username=self.ADMIN_USER)
        self.regular_user = User.objects.get(username=self.REGULAR_USER)

        # Track pre-existing signatures before adding test data
        self.pre_existing_count = DUASignature.objects.filter(
            project=self.credentialed_project
        ).count()

        # Create DUA signatures inline (Option B)
        self.sig1 = DUASignature.objects.create(
            project=self.credentialed_project,
            user=self.admin,
        )
        self.sig2 = DUASignature.objects.create(
            project=self.credentialed_project,
            user=self.regular_user,
        )

    # View access tests

    def test_dua_logs_list(self):
        """GET the DUA logs list page returns 200 and shows credentialed projects."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('dua_logs'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/dua_logs.html')
        # The credentialed project should appear in the list
        self.assertContains(response, self.credentialed_project.title)

    def test_dua_logs_list_only_credentialed(self):
        """Only credentialed projects appear on the DUA logs page."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('dua_logs'))
        projects = response.context['projects']
        for project in projects:
            self.assertEqual(project.access_policy, AccessPolicy.CREDENTIALED)

    def test_dua_logs_list_shows_counts(self):
        """The list page annotates projects with their DUA signature count."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('dua_logs'))
        projects = response.context['projects']
        project = [p for p in projects if p.pk == self.credentialed_project.pk][0]
        self.assertEqual(project.dua_count, self.pre_existing_count + 2)

    def test_dua_logs_search(self):
        """Search filter narrows results by title."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        # Search with matching term
        response = self.client.get(reverse('dua_logs'), {'q': 'eicu'})
        self.assertContains(response, self.credentialed_project.title)
        # Search with non-matching term
        response = self.client.get(reverse('dua_logs'), {'q': 'nonexistent'})
        self.assertNotContains(response, self.credentialed_project.title)

    def test_dua_logs_detail(self):
        """GET the detail page for a credentialed project returns 200."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('dua_logs_detail', args=[self.credentialed_project.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/dua_logs_detail.html')
        self.assertContains(response, self.admin.email)
        self.assertContains(response, self.regular_user.email)

    @prevent_request_warnings
    def test_dua_logs_detail_non_credentialed_404(self):
        """Requesting detail for a non-credentialed project returns 404."""
        open_project = PublishedProject.objects.filter(
            access_policy=AccessPolicy.OPEN
        ).first()
        self.assertIsNotNone(open_project)
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('dua_logs_detail', args=[open_project.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_dua_logs_detail_filter_by_user(self):
        """Filtering by user shows only that user's signatures."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('dua_logs_detail', args=[self.credentialed_project.pk]),
            {'user': self.admin.pk}
        )
        self.assertEqual(response.status_code, 200)
        signatures = response.context['signatures']
        self.assertEqual(signatures.paginator.count, 1)

    # CSV download tests

    def test_download_dua_signatures_csv(self):
        """Per-project CSV download contains correct headers and data."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('download_dua_signatures', args=[self.credentialed_project.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn('project_', response['Content-Disposition'])

        content = response.content.decode('utf-8')
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)

        self.assertEqual(rows[0], ['User', 'Email address', 'Sign datetime'])
        self.assertEqual(len(rows), self.pre_existing_count + 2 + 1)  # +1 for header
        emails_in_csv = {row[1] for row in rows[1:]}
        self.assertIn(self.admin.email, emails_in_csv)
        self.assertIn(self.regular_user.email, emails_in_csv)

    def test_download_dua_signatures_csv_empty(self):
        """CSV for a project with no signatures has only the header row."""
        DUASignature.objects.filter(project=self.credentialed_project).delete()
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('download_dua_signatures', args=[self.credentialed_project.pk])
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)
        self.assertEqual(len(rows), 1)  # header only

    def test_download_all_dua_signatures_csv(self):
        """Bulk CSV download contains correct headers and all signature data."""
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(reverse('download_all_dua_signatures'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn('all_dua_signatures', response['Content-Disposition'])

        content = response.content.decode('utf-8')
        reader = csv.reader(io.StringIO(content))
        rows = list(reader)

        self.assertEqual(
            rows[0],
            ['Project', 'Project slug', 'Version',
             'User', 'Email address', 'Sign datetime']
        )
        # At least our 2 test signatures
        self.assertGreaterEqual(len(rows), 3)

    @prevent_request_warnings
    def test_download_dua_signatures_non_credentialed_404(self):
        """CSV download for a non-credentialed project returns 404."""
        open_project = PublishedProject.objects.filter(
            access_policy=AccessPolicy.OPEN
        ).first()
        self.assertIsNotNone(open_project)
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('download_dua_signatures', args=[open_project.pk])
        )
        self.assertEqual(response.status_code, 404)

    # Permission tests

    def test_dua_logs_anonymous_redirects(self):
        """Anonymous users are redirected from DUA logs pages."""
        self.client.logout()
        for url_name in ['dua_logs', 'download_all_dua_signatures']:
            response = self.client.get(reverse(url_name))
            self.assertNotEqual(response.status_code, 200)

    def test_dua_logs_unprivileged_denied(self):
        """A user without can_view_access_logs permission gets 403."""
        self.client.login(username=self.REGULAR_USER, password=self.REGULAR_PASSWORD)
        response = self.client.get(reverse('dua_logs'))
        self.assertEqual(response.status_code, 403)

    def test_dua_logs_detail_unprivileged_denied(self):
        """A user without can_view_access_logs permission gets 403 on detail."""
        self.client.login(username=self.REGULAR_USER, password=self.REGULAR_PASSWORD)
        response = self.client.get(
            reverse('dua_logs_detail', args=[self.credentialed_project.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_download_unprivileged_denied(self):
        """A user without can_view_access_logs permission gets 403 on CSV downloads."""
        self.client.login(username=self.REGULAR_USER, password=self.REGULAR_PASSWORD)
        for url_name, args in [
            ('download_dua_signatures', [self.credentialed_project.pk]),
            ('download_all_dua_signatures', []),
        ]:
            response = self.client.get(reverse(url_name, args=args))
            self.assertEqual(response.status_code, 403)


class TestExternalReview(TestMixin):
    """
    Test the external review workflow for project submissions.
    """

    PROJECT_TITLE = 'MIT-BIH Arrhythmia Database'
    ADMIN_USER = 'admin'
    ADMIN_PASSWORD = 'Tester11!'
    EDITOR_USER = 'amitupreti'
    EDITOR_PASSWORD = 'Tester11!'
    REVIEWER_USER = 'george'
    REVIEWER_PASSWORD = 'Tester11!'

    def _submit_and_assign(self):
        """Submit the project and assign an editor."""
        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        project.submit(author_comments='')
        editor = User.objects.get(username=self.EDITOR_USER)
        self.client.login(username=self.ADMIN_USER, password=self.ADMIN_PASSWORD)
        self.client.post(reverse('submitted_projects'), data={
            'assign_editor': '',
            'project': project.id,
            'editor': editor.id,
        })
        project.refresh_from_db()
        self.assertEqual(project.submission_status,
                         SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT)
        return project

    def _initiate_review(self, project, required_reviews=2):
        """Initiate external review for a project."""
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(
            reverse('initiate_external_review', args=(project.slug,)),
            data={
                'required_reviews': required_reviews,
                'review_deadline': (datetime.date.today()
                                    + datetime.timedelta(days=30)).isoformat(),
            },
        )
        project.refresh_from_db()
        return project

    def _invite_reviewer(self, project, reviewer_email):
        """Invite a reviewer to the project."""
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        response = self.client.post(
            reverse('manage_external_review', args=(project.slug,)),
            data={'reviewer_email': reviewer_email},
        )
        return response

    def test_initiate_external_review(self):
        """Initiating external review changes status to NEEDS_EXTERNAL_REVIEW."""
        project = self._submit_and_assign()
        project = self._initiate_review(project, required_reviews=2)
        self.assertEqual(project.submission_status,
                         SubmissionStatus.NEEDS_EXTERNAL_REVIEW)
        self.assertEqual(project.required_reviews, 2)

    def test_initiate_review_wrong_status(self):
        """Cannot initiate review if project is not awaiting reviewer assignment."""
        project = self._submit_and_assign()
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save()
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(
            reverse('initiate_external_review', args=(project.slug,)),
            data={
                'required_reviews': 2,
                'review_deadline': (datetime.date.today()
                                    + datetime.timedelta(days=30)).isoformat(),
            },
        )
        project.refresh_from_db()
        self.assertEqual(project.submission_status,
                         SubmissionStatus.NEEDS_DECISION)

    def test_skip_external_review(self):
        """Skipping external review moves project to NEEDS_DECISION."""
        project = self._submit_and_assign()
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(
            reverse('skip_external_review', args=(project.slug,)),
        )
        project.refresh_from_db()
        self.assertEqual(project.submission_status,
                         SubmissionStatus.NEEDS_DECISION)

    def test_invite_reviewer(self):
        """Inviting a reviewer creates an invitation and sends an email."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)

        mail.outbox.clear()
        self._invite_reviewer(project, reviewer.email)

        self.assertTrue(
            ReviewerInvitation.objects.filter(
                project=project, reviewer=reviewer, is_active=True
            ).exists()
        )
        # An invitation email should have been sent
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(reviewer.email, mail.outbox[0].to)

    def test_invite_reviewer_cc_editor(self):
        """The invitation email should CC the editor."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        editor = User.objects.get(username=self.EDITOR_USER)

        mail.outbox.clear()
        self._invite_reviewer(project, reviewer.email)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(editor.email, mail.outbox[0].cc)

    def test_invite_author_as_reviewer_rejected(self):
        """Cannot invite a project author as a reviewer."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        author = project.authors.first().user

        self._invite_reviewer(project, author.email)

        self.assertFalse(
            ReviewerInvitation.objects.filter(
                project=project, reviewer=author
            ).exists()
        )

    def test_invite_duplicate_reviewer_rejected(self):
        """Cannot invite the same reviewer twice."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)

        self._invite_reviewer(project, reviewer.email)
        initial_count = ReviewerInvitation.objects.filter(
            project=project, reviewer=reviewer, is_active=True
        ).count()

        self._invite_reviewer(project, reviewer.email)
        self.assertEqual(
            ReviewerInvitation.objects.filter(
                project=project, reviewer=reviewer, is_active=True
            ).count(),
            initial_count,
        )

    def test_remove_reviewer(self):
        """Removing a reviewer deactivates the invitation."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        self._invite_reviewer(project, reviewer.email)

        invitation = ReviewerInvitation.objects.get(
            project=project, reviewer=reviewer
        )
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(
            reverse('manage_external_review', args=(project.slug,)),
            data={'remove_reviewer': invitation.id},
        )

        invitation.refresh_from_db()
        self.assertFalse(invitation.is_active)

    @prevent_request_warnings
    def test_submit_review(self):
        """A reviewer can submit a review for their invitation."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        self._invite_reviewer(project, reviewer.email)

        invitation = ReviewerInvitation.objects.get(
            project=project, reviewer=reviewer
        )
        self.client.login(username=self.REVIEWER_USER,
                          password=self.REVIEWER_PASSWORD)
        self.client.post(
            reverse('submit_external_review',
                    args=(project.slug, invitation.id)),
            data={
                'recommendation': 2,
                'comments_to_editor': 'Looks good overall.',
                'comments_to_author': 'Minor issues to address.',
            },
        )

        self.assertTrue(
            ExternalReview.objects.filter(invitation=invitation).exists()
        )
        review = ExternalReview.objects.get(invitation=invitation)
        self.assertEqual(review.recommendation, 2)

    @prevent_request_warnings
    def test_submit_review_redirects_to_home(self):
        """After submitting, the reviewer is redirected to home (not console)."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        self._invite_reviewer(project, reviewer.email)

        invitation = ReviewerInvitation.objects.get(
            project=project, reviewer=reviewer
        )
        self.client.login(username=self.REVIEWER_USER,
                          password=self.REVIEWER_PASSWORD)
        response = self.client.post(
            reverse('submit_external_review',
                    args=(project.slug, invitation.id)),
            data={
                'recommendation': 1,
                'comments_to_editor': 'Accept.',
                'comments_to_author': 'Well done.',
            },
        )
        self.assertRedirects(response, reverse('home'))

    @prevent_request_warnings
    def test_submit_review_already_submitted(self):
        """Revisiting the submit page after submission redirects to home."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        self._invite_reviewer(project, reviewer.email)

        invitation = ReviewerInvitation.objects.get(
            project=project, reviewer=reviewer
        )
        self.client.login(username=self.REVIEWER_USER,
                          password=self.REVIEWER_PASSWORD)
        self.client.post(
            reverse('submit_external_review',
                    args=(project.slug, invitation.id)),
            data={
                'recommendation': 1,
                'comments_to_editor': 'Accept.',
                'comments_to_author': 'Well done.',
            },
        )
        # Try to access the review page again
        response = self.client.get(
            reverse('submit_external_review',
                    args=(project.slug, invitation.id)),
        )
        self.assertRedirects(response, reverse('home'))

    @prevent_request_warnings
    def test_wrong_user_cannot_submit_review(self):
        """A user who is not the invited reviewer gets a 404."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        self._invite_reviewer(project, reviewer.email)

        invitation = ReviewerInvitation.objects.get(
            project=project, reviewer=reviewer
        )
        # Log in as a different user
        self.client.login(username=self.ADMIN_USER,
                          password=self.ADMIN_PASSWORD)
        response = self.client.get(
            reverse('submit_external_review',
                    args=(project.slug, invitation.id)),
        )
        self.assertEqual(response.status_code, 404)

    def test_complete_external_review(self):
        """Completing external review moves project to NEEDS_DECISION."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)

        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(
            reverse('complete_external_review', args=(project.slug,)),
        )
        project.refresh_from_db()
        self.assertEqual(project.submission_status,
                         SubmissionStatus.NEEDS_DECISION)

    def test_reviewer_can_access_project_preview(self):
        """An invited reviewer can access the project preview page."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)
        reviewer = User.objects.get(username=self.REVIEWER_USER)
        self._invite_reviewer(project, reviewer.email)

        self.client.login(username=self.REVIEWER_USER,
                          password=self.REVIEWER_PASSWORD)
        response = self.client.get(
            reverse('project_preview', args=(project.slug,)),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['hide_authors'])
        self.assertTrue(response.context['is_reviewer'])

    @prevent_request_warnings
    def test_non_reviewer_cannot_access_project_preview(self):
        """A user who is not a reviewer or author cannot access preview."""
        project = self._submit_and_assign()
        project = self._initiate_review(project)

        # Log in as a user who is not an author, editor, or reviewer
        self.client.login(username=self.REVIEWER_USER,
                          password=self.REVIEWER_PASSWORD)
        response = self.client.get(
            reverse('project_preview', args=(project.slug,)),
        )
        self.assertEqual(response.status_code, 403)

    def test_complete_review_wrong_status(self):
        """Cannot complete review if project is not in external review."""
        project = self._submit_and_assign()
        self.client.login(username=self.EDITOR_USER, password=self.EDITOR_PASSWORD)
        self.client.post(
            reverse('complete_external_review', args=(project.slug,)),
        )
        project.refresh_from_db()
        # Status should remain unchanged
        self.assertEqual(project.submission_status,
                         SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT)


class TestArchivePermission(TestMixin):
    def test_project_editor_can_archive_copyedit_or_author_approval_project(self):
        project = ActiveProject.objects.get(title='Demo software for parsing clinical notes')
        self.client.login(username='tompollard', password='Tester11!')
        url = reverse('submission_info', args=(project.slug,))

        for status in (SubmissionStatus.NEEDS_COPYEDIT, SubmissionStatus.NEEDS_APPROVAL):
            project.submission_status = status
            project.save()
            mail.outbox.clear()

            if status == SubmissionStatus.NEEDS_APPROVAL:
                approved_author = project.authors.order_by('display_order').first()
                approved_author.approval_datetime = timezone.now()
                approved_author.save(update_fields=['approval_datetime'])

            response = self.client.get(url)
            self.assertContains(response, 'id="archive-tab"')
            archive_url = f'{url}?tab=archive'
            self.assertContains(self.client.get(reverse('editor_home')), archive_url)
            self.assertContains(self.client.get(reverse('submitted_projects')), archive_url)

            self.client.post(url, {'archive_project': ''})
            project.refresh_from_db()
            self.assertEqual(project.submission_status, SubmissionStatus.ARCHIVED)
            self.assertEqual(project.archive_submission_status, status)

            if status == SubmissionStatus.NEEDS_COPYEDIT:
                response = self.client.get(url)
                self.assertContains(
                    response,
                    'You can reopen it to submission accepted; awaiting editor copyedits.',
                )
                self.assertNotContains(response, 'copyedits..')

            response = self.client.post(url, {'reopen_project': ''})
            self.assertRedirects(response, url, fetch_redirect_response=False)
            project.refresh_from_db()
            self.assertEqual(project.submission_status, status)
            self.assertIsNone(project.archive_submission_status)
            if status == SubmissionStatus.NEEDS_COPYEDIT:
                note = InternalNote.objects.filter(project=project).latest('created_at')
                self.assertEqual(
                    note.content,
                    'Reopened to submission accepted; awaiting editor copyedits '
                    '(archived: Archived by editor).',
                )
            if status == SubmissionStatus.NEEDS_APPROVAL:
                self.assertEqual(
                    {email.to[0] for email in mail.outbox},
                    {author.user.email for author in project.authors.all() if not author.approval_datetime},
                )
                self.assertTrue(all('Your approval needed to publish' in email.subject for email in mail.outbox))
                self.assertTrue(all(
                    'has been reopened and is awaiting your approval' in ' '.join(email.body.split())
                    for email in mail.outbox
                ))
                self.assertTrue(all(
                    'copyediting of your project' not in ' '.join(email.body.split())
                    for email in mail.outbox
                ))
            else:
                self.assertEqual(mail.outbox, [])

    def test_project_editor_cannot_archive_unarchivable_statuses(self):
        project = ActiveProject.objects.get(title='Demo software for parsing clinical notes')
        self.client.login(username='tompollard', password='Tester11!')
        url = reverse('submission_info', args=(project.slug,))

        for status in (SubmissionStatus.NEEDS_DECISION, SubmissionStatus.NEEDS_PUBLICATION):
            project.submission_status = status
            project.save()

            response = self.client.post(url, {'archive_project': ''})

            self.assertRedirects(response, f'{url}?tab=archive', fetch_redirect_response=False)
            project.refresh_from_db()
            self.assertEqual(project.submission_status, status)

    def test_non_editor_without_permission_cannot_archive(self):
        project = ActiveProject.objects.get(title='Demo software for parsing clinical notes')
        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        project.save()
        self.client.login(username='amitupreti', password='Tester11!')
        url = reverse('submission_info', args=(project.slug,))
        response = self.client.post(url, {'archive_project': ''})
        self.assertRedirects(response, f'{url}?tab=archive', fetch_redirect_response=False)
        self.assertTrue(
            ActiveProject.objects.filter(
                slug=project.slug,
                submission_status=SubmissionStatus.NEEDS_RESUBMISSION
            )
        )
        self.assertFalse(
            ActiveProject.objects.filter(
                slug=project.slug,
                submission_status=SubmissionStatus.ARCHIVED
            )
        )

    def test_managing_editor_can_archive(self):
        project = ActiveProject.objects.get(title='Demo software for parsing clinical notes')
        editor = User.objects.get(username='admin')
        project.assign_editor(editor)
        project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        project.save()
        user = User.objects.get(username='amitupreti')
        group, _ = Group.objects.get_or_create(name='Managing Editor')
        group.permissions.add(Permission.objects.get(codename='can_archive_project'))
        user.groups.add(group)
        self.client.login(username='amitupreti', password='Tester11!')
        url = reverse('submission_info', args=(project.slug,))
        self.client.post(url, {'archive_project': ''})

        self.assertFalse(
            ActiveProject.objects.filter(
                slug=project.slug,
                submission_status=SubmissionStatus.NEEDS_RESUBMISSION
            )
        )
        self.assertTrue(
            ActiveProject.objects.filter(
                slug=project.slug,
                submission_status=SubmissionStatus.ARCHIVED
            )
        )

    def test_project_editor_can_still_archive(self):
        project = ActiveProject.objects.get(title='Demo software for parsing clinical notes')
        self.client.login(username='tompollard', password='Tester11!')
        project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        project.save()
        url = reverse('submission_info', args=(project.slug,))
        self.client.post(url, {'archive_project': ''})

        self.assertFalse(
            ActiveProject.objects.filter(
                slug=project.slug,
                submission_status=SubmissionStatus.NEEDS_RESUBMISSION
            )
        )
        self.assertTrue(
            ActiveProject.objects.filter(
                slug=project.slug,
                submission_status=SubmissionStatus.ARCHIVED
            )
        )


class TestArchivedSubmissions(TestMixin):
    """Tests for the console archived-project list and its filters."""

    PROJECT_TITLES = (
        'MIT-BIH Arrhythmia Database',
        'MIMIC-III Clinical Database',
        'Demo Limited Clinical Dataset',
    )

    fixtures = [
        'demo-training-type.json', 'demo-user.json',
        'site-data.json', 'demo-project.json',
    ]

    def setUp(self):
        super().setUp()
        self.client.login(username='admin', password='Tester11!')
        self.editor = User.objects.get(username='admin')
        self.projects = [
            ActiveProject.objects.get(title=title)
            for title in self.PROJECT_TITLES
        ]
        now = timezone.now()

        ActiveProject.objects.filter(pk=self.projects[0].pk).update(
            title='Archived console test one',
            submission_status=SubmissionStatus.ARCHIVED,
            archive_reason=ArchiveReason.REJECTED,
            archive_datetime=now,
            creation_datetime=now - datetime.timedelta(days=3),
            editor=self.editor,
        )
        ActiveProject.objects.filter(pk=self.projects[1].pk).update(
            title='Archived console test two',
            submission_status=SubmissionStatus.ARCHIVED,
            archive_reason=ArchiveReason.DELETED_BY_AUTHOR,
            archive_datetime=now - datetime.timedelta(days=1),
            creation_datetime=now - datetime.timedelta(days=1),
            editor=None,
        )
        ActiveProject.objects.filter(pk=self.projects[2].pk).update(
            title='Archived console test three',
            submission_status=SubmissionStatus.ARCHIVED,
            archive_reason=ArchiveReason.REJECTED,
            archive_datetime=now - datetime.timedelta(days=1),
            creation_datetime=now - datetime.timedelta(days=2),
            editor=self.editor,
        )

    def test_archived_projects_order_by_archive_then_creation_datetime(self):
        response = self.client.get(reverse('archived_submissions'))

        self.assertEqual(response.status_code, 200)
        projects = list(response.context['projects'])
        test_project_ids = {project.pk for project in self.projects}
        self.assertEqual(
            [project.pk for project in projects if project.pk in test_project_ids],
            [self.projects[0].pk, self.projects[1].pk, self.projects[2].pk],
        )

    def test_archived_projects_order_is_stable_when_dates_tie(self):
        now = timezone.now()
        ActiveProject.objects.filter(pk__in=[project.pk for project in self.projects]).update(
            archive_datetime=now,
            creation_datetime=now,
        )

        response = self.client.get(reverse('archived_submissions'))

        test_project_ids = {project.pk for project in self.projects}
        projects = [project for project in response.context['projects']
                    if project.pk in test_project_ids]
        self.assertEqual(
            [project.pk for project in projects],
            sorted(test_project_ids, reverse=True),
        )

    def test_assigned_editor_filter_excludes_projects_without_an_editor(self):
        response = self.client.get(
            reverse('archived_submissions'),
            {'has_assigned_editor': 'true'},
        )

        self.assertEqual(response.status_code, 200)
        projects = list(response.context['projects'])
        project_ids = {project.pk for project in projects}
        self.assertIn(self.projects[0].pk, project_ids)
        self.assertIn(self.projects[2].pk, project_ids)
        self.assertNotIn(self.projects[1].pk, project_ids)

    def test_assigned_editor_filter_is_retained_in_pagination_links(self):
        response = self.client.get(
            reverse('archived_submissions'),
            {'has_assigned_editor': 'true', 'page': 2},
        )

        self.assertEqual(response.context['querystring'], 'has_assigned_editor=true')

    def test_assigned_editor_filter_is_retained_during_search(self):
        response = self.client.post(
            reverse('project_search', kwargs={'bucket': 'archived'}),
            {'search': 'Archived console test', 'has_assigned_editor': 'true'},
        )

        self.assertEqual(response.status_code, 200)
        projects = list(response.context['projects'])
        self.assertEqual(
            [project.pk for project in projects],
            [self.projects[0].pk, self.projects[2].pk],
        )

    def test_assigned_editor_filter_is_retained_when_search_is_cleared(self):
        response = self.client.post(
            reverse('project_search', kwargs={'bucket': 'archived'}),
            {'search': '', 'has_assigned_editor': 'true'},
        )

        self.assertEqual(response.context['querystring'], 'has_assigned_editor=true')

    def test_archived_search_retains_all_non_search_pagination_filters(self):
        response = self.client.post(
            reverse('project_search', kwargs={'bucket': 'archived'}),
            {
                'search': '',
                'has_assigned_editor': 'true',
                'page': '2',
                'csrfmiddlewaretoken': 'token',
                'additional_filter': 'value',
            },
        )

        self.assertEqual(
            response.context['querystring'],
            'has_assigned_editor=true&additional_filter=value',
        )


class TestUsersSearch(TestCase):
    """Tests for the console user search."""

    @classmethod
    def setUpTestData(cls):
        cls.search_url = reverse('users_list_search', kwargs={'group': 'active'})
        cls.admin = User.objects.create_user(
            username='searchadmin', email='searchadmin@example.com',
            password='Tester11!', is_active=True, is_admin=True,
            first_names='Admin', last_name='Tester',
        )
        admin_group, _ = Group.objects.get_or_create(name='Admin')
        cls.admin.groups.add(admin_group)

        cls.user_john = User.objects.create_user(
            username='jsmith', email='john.smith@example.com',
            password='Tester11!', is_active=True,
            first_names='John', last_name='Smith',
        )
        cls.user_jane = User.objects.create_user(
            username='jdoe', email='jane.doe@example.com',
            password='Tester11!', is_active=True,
            first_names='Jane', last_name='Doe',
        )

    def setUp(self):
        self.client.login(username='searchadmin', password='Tester11!')

    def test_search_by_first_name(self):
        response = self.client.post(self.search_url, {'search': 'John'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'jsmith')
        self.assertNotContains(response, 'jdoe')

    def test_search_by_last_name(self):
        response = self.client.post(self.search_url, {'search': 'Doe'})
        self.assertContains(response, 'jdoe')
        self.assertNotContains(response, 'jsmith')

    def test_search_case_insensitive(self):
        response = self.client.post(self.search_url, {'search': 'john'})
        self.assertContains(response, 'jsmith')

    def test_search_multi_term(self):
        """Searching 'John Smith' should match user with those names."""
        response = self.client.post(self.search_url, {'search': 'John Smith'})
        self.assertContains(response, 'jsmith')
        self.assertNotContains(response, 'jdoe')

    def test_search_multi_term_reversed(self):
        """Term order should not matter."""
        response = self.client.post(self.search_url, {'search': 'Smith John'})
        self.assertContains(response, 'jsmith')
        self.assertNotContains(response, 'jdoe')

    def test_search_by_email(self):
        response = self.client.post(self.search_url, {'search': 'jane.doe'})
        self.assertContains(response, 'jdoe')
        self.assertNotContains(response, 'jsmith')

    def test_search_by_username(self):
        response = self.client.post(self.search_url, {'search': 'jsmith'})
        self.assertContains(response, 'jsmith')
        self.assertNotContains(response, 'jdoe')

    def test_empty_search_returns_paginated(self):
        response = self.client.post(self.search_url, {'search': ''})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(hasattr(response.context['users'], 'paginator'))
        all_usernames = {
            u.username
            for page_num in response.context['users'].paginator.page_range
            for u in response.context['users'].paginator.page(page_num)
        }
        self.assertIn('jsmith', all_usernames)
        self.assertIn('jdoe', all_usernames)

    def test_search_no_match(self):
        response = self.client.post(self.search_url, {'search': 'zzzznonexistent'})
        self.assertNotContains(response, 'jsmith')
        self.assertNotContains(response, 'jdoe')

    def test_get_returns_404(self):
        response = self.client.get(self.search_url)
        self.assertEqual(response.status_code, 404)

    def test_login_count_not_inflated_by_associated_emails(self):
        """Each search term must not multiply login_time_count."""
        self.user_john.associated_emails.create(email='john@work.example.org')
        self.user_john.associated_emails.create(email='js@other.example.net')
        for _ in range(3):
            self.user_john.login_time.create(ip='127.0.0.1')
        response = self.client.post(self.search_url, {'search': 'John Smith'})
        john = next(u for u in response.context['users'] if u.username == 'jsmith')
        self.assertEqual(john.login_time_count, 3)

    def test_search_results_not_paginated(self):
        """Pagination links can't carry the search term, so return all matches."""
        for i in range(55):
            User.objects.create_user(
                username=f'bulk{i:02d}', email=f'bulk{i:02d}@example.com',
                password='Tester11!', is_active=True,
            )
        response = self.client.post(self.search_url, {'search': 'bulk'})
        self.assertEqual(len(response.context['users']), 55)


class TestUserAutocomplete(TestMixin):
    """
    Test that the user autocomplete is limited to admin console users.
    """

    @prevent_request_warnings
    def test_anonymous_user_denied(self):
        response = self.client.get(reverse('user-autocomplete'), {'q': 'rgmark'})
        self.assertEqual(response.status_code, 403)

    @prevent_request_warnings
    def test_user_without_console_access_denied(self):
        self.client.login(username='aewj', password='Tester11!')
        response = self.client.get(reverse('user-autocomplete'), {'q': 'rgmark'})
        self.assertEqual(response.status_code, 403)

    def test_console_user_allowed(self):
        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse('user-autocomplete'), {'q': 'rgmark'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('rgmark', [r['text'] for r in response.json()['results']])


class EditorAuthorManagement(TestMixin):
    """Test author management during copyedit."""

    def setUp(self):
        super().setUp()
        self.client.login(username='tompollard', password='Tester11!')
        self.project = ActiveProject.objects.get(
            title='Demo software for parsing clinical notes')
        self.client.post(
            reverse('edit_submission', args=(self.project.slug,)),
            data={
                'soundly_produced': 1,
                'well_described': 1,
                'open_format': 1,
                'data_machine_readable': 1,
                'reusable': 1,
                'no_phi': 1,
                'pn_suitable': 1,
                'editor_comments': 'Good.',
                'decision': 2,
                'ethics_included': 1,
            },
        )
        self.project.refresh_from_db()
        self.copyedit_url = reverse('copyedit_submission',
                                    args=(self.project.slug,))

    def test_editor_can_save_author_order(self):
        """Editors save a complete author order in one copyedit POST."""
        authors = list(self.project.authors.order_by('display_order'))
        response = self.client.post(self.copyedit_url, {
            'save_author_order': '',
            'author_order': [author.pk for author in reversed(authors)],
        })
        self.assertRedirects(response, f'{self.copyedit_url}#author-edit')
        self.assertEqual(
            list(self.project.authors.order_by('display_order').values_list('pk', flat=True)),
            [author.pk for author in reversed(authors)],
        )

    def test_invalid_author_order_is_rejected(self):
        """The saved order must include every project author exactly once."""
        author = self.project.authors.order_by('display_order').first()
        response = self.client.post(self.copyedit_url, {
            'save_author_order': '',
            'author_order': [author.pk],
        })
        self.assertRedirects(
            response, f'{self.copyedit_url}#author-edit',
            fetch_redirect_response=False,
        )
        response = self.client.get(response.url)
        self.assertMessage(response, 40)

    def test_editor_can_add_edit_and_remove_affiliations(self):
        """Editors can create, update, and delete affiliations together."""
        author = self.project.authors.get(user__username='aewj')
        affiliation = author.affiliations.first()
        removed_affiliation = author.affiliations.create(
            name='Removed Institution', country='US')
        prefix = f'aff_{author.pk}'

        response = self.client.post(self.copyedit_url, {
            'edit_author_affiliation': author.pk,
            f'{prefix}-TOTAL_FORMS': '3',
            f'{prefix}-INITIAL_FORMS': '2',
            f'{prefix}-MIN_NUM_FORMS': '0',
            f'{prefix}-MAX_NUM_FORMS': '3',
            f'{prefix}-0-id': affiliation.pk,
            f'{prefix}-0-name': 'Updated Institution',
            f'{prefix}-0-country': 'CA',
            f'{prefix}-1-id': removed_affiliation.pk,
            f'{prefix}-1-name': removed_affiliation.name,
            f'{prefix}-1-country': removed_affiliation.country,
            f'{prefix}-1-DELETE': 'on',
            f'{prefix}-2-name': 'New Institution',
            f'{prefix}-2-country': 'GB',
        })

        self.assertRedirects(response, f'{self.copyedit_url}#author-edit')
        affiliation.refresh_from_db()
        self.assertEqual(affiliation.name, 'Updated Institution')
        self.assertEqual(affiliation.country, 'CA')
        self.assertFalse(author.affiliations.filter(
            pk=removed_affiliation.pk).exists())
        self.assertTrue(author.affiliations.filter(
            name='New Institution', country='GB').exists())

    def test_duplicate_affiliations_are_rejected(self):
        """Duplicate affiliation names do not create another record."""
        author = self.project.authors.get(user__username='aewj')
        affiliation = author.affiliations.first()
        prefix = f'aff_{author.pk}'

        response = self.client.post(self.copyedit_url, {
            'edit_author_affiliation': author.pk,
            f'{prefix}-TOTAL_FORMS': '2',
            f'{prefix}-INITIAL_FORMS': '1',
            f'{prefix}-MIN_NUM_FORMS': '0',
            f'{prefix}-MAX_NUM_FORMS': '3',
            f'{prefix}-0-id': affiliation.pk,
            f'{prefix}-0-name': affiliation.name,
            f'{prefix}-0-country': affiliation.country,
            f'{prefix}-1-name': affiliation.name,
            f'{prefix}-1-country': 'CA',
        })

        self.assertEqual(response.status_code, 200)
        self.assertMessage(response, 40)
        self.assertEqual(author.affiliations.filter(
            name=affiliation.name).count(), 1)

    def test_editor_cannot_delete_all_affiliations(self):
        """At least one affiliation is required while copyediting."""
        author = self.project.authors.get(user__username='aewj')
        affiliations = list(author.affiliations.all())
        prefix = f'aff_{author.pk}'
        data = {
            'edit_author_affiliation': author.pk,
            f'{prefix}-TOTAL_FORMS': str(len(affiliations)),
            f'{prefix}-INITIAL_FORMS': str(len(affiliations)),
            f'{prefix}-MIN_NUM_FORMS': '1',
            f'{prefix}-MAX_NUM_FORMS': '3',
        }
        for index, affiliation in enumerate(affiliations):
            data.update({
                f'{prefix}-{index}-id': affiliation.pk,
                f'{prefix}-{index}-name': affiliation.name,
                f'{prefix}-{index}-country': affiliation.country,
                f'{prefix}-{index}-DELETE': 'on',
            })

        response = self.client.post(self.copyedit_url, data)

        self.assertEqual(response.status_code, 200)
        self.assertMessage(response, 40)
        self.assertEqual(author.affiliations.count(), len(affiliations))

    def test_editor_can_update_corresponding_author_and_email(self):
        """Editors can update the corresponding author and their email."""
        new_author = self.project.authors.exclude(
            is_corresponding=True).filter(
            user__associated_emails__is_primary_email=True,
            user__associated_emails__is_verified=True,
        ).first()
        primary_email = new_author.user.associated_emails.get(
            is_primary_email=True, is_verified=True)

        response = self.client.post(self.copyedit_url, {
            'corresponding_author': '',
            'author': new_author.pk,
        })
        self.assertRedirects(response, f'{self.copyedit_url}#author-edit')
        new_author.refresh_from_db()
        self.assertTrue(new_author.is_corresponding)
        self.assertEqual(new_author.corresponding_email, primary_email)

        alternate_email = AssociatedEmail.objects.create(
            user=new_author.user,
            email='editor-test@example.com',
            is_verified=True,
            is_primary_email=False,
        )
        response = self.client.post(self.copyedit_url, {
            'corresponding_email': '',
            'associated_email': alternate_email.email,
        })
        self.assertRedirects(response, f'{self.copyedit_url}#author-edit')
        new_author.refresh_from_db()
        self.assertEqual(new_author.corresponding_email, alternate_email)

        response = self.client.post(self.copyedit_url, {
            'corresponding_author': '',
            'author': new_author.pk,
        })
        self.assertRedirects(response, f'{self.copyedit_url}#author-edit')
        new_author.refresh_from_db()
        self.assertEqual(new_author.corresponding_email, alternate_email)
