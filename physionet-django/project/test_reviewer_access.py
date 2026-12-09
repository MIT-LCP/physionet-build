from datetime import timedelta

from django.contrib.auth.models import Group
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from notification.models import Notification, NotificationType
from project.modelcomponents.activeproject import ArchiveReason
from project.models import ActiveProject, ReviewerAccessRequest, SubmissionStatus
from user.models import User
from user.test_views import TestMixin


class TestReviewerAccessRequests(TestMixin):
    """
    Authors can ask for a private reviewer link, and editors grant or
    decline the request from the console.
    """

    def setUp(self):
        super().setUp()
        self.project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.author = User.objects.get(username='rgmark')
        self.editor = User.objects.get(username='admin')
        self.project.submit(author_comments='')
        self.project.assign_editor(self.editor)
        mail.outbox.clear()

    def request_access(self, **data):
        self.client.login(username='rgmark', password='Tester11!')
        return self.client.post(reverse('project_submission', args=(self.project.slug,)), data={
            'request_reviewer_access': '',
            'journal': 'IEEE Transactions on Affective Computing',
            'hide_authors': 'False',
            'message': 'The manuscript is under review.',
            **data,
        })

    def respond(self, action, access_request, **data):
        self.client.login(username='admin', password='Tester11!')
        return self.client.post(reverse('submission_info', args=(self.project.slug,)), data={
            action: '',
            'access_request_id': access_request.id,
            **data,
        })

    def test_author_requests_access(self):
        response = self.request_access(hide_authors='True')
        self.assertRedirects(response, reverse('project_submission', args=(self.project.slug,)))

        access_request = self.project.revieweraccessrequests.get()
        self.assertTrue(access_request.is_active)
        self.assertTrue(access_request.hide_authors)
        self.assertEqual(access_request.requester, self.author)
        self.assertEqual(access_request.journal, 'IEEE Transactions on Affective Computing')

        # The editor is told by email and in the app
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.editor.email])
        self.assertIn('IEEE Transactions on Affective Computing', mail.outbox[0].body)
        self.assertTrue(Notification.objects.filter(
            recipient=self.editor, notification_type=NotificationType.REVIEWER_ACCESS).exists())

        # The author sees the pending request, and the editor sees it in the console
        response = self.client.get(reverse('project_submission', args=(self.project.slug,)))
        self.assertContains(response, 'Request pending')
        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse('submission_info', args=(self.project.slug,)))
        self.assertContains(response, 'Reviewer access requested')

    def test_only_one_pending_request(self):
        self.request_access()
        self.request_access()
        self.assertEqual(self.project.revieweraccessrequests.count(), 1)

    def test_cannot_request_before_submission(self):
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        project.submission_status = SubmissionStatus.UNSUBMITTED
        project.save()
        self.request_access()
        self.assertFalse(ReviewerAccessRequest.objects.exists())

    def test_author_withdraws_request(self):
        self.request_access()
        self.client.post(reverse('project_submission', args=(self.project.slug,)),
                         data={'cancel_reviewer_access_request': ''})
        self.assertFalse(self.project.revieweraccessrequests.exists())

    def test_editor_grants_request(self):
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()
        mail.outbox.clear()

        response = self.respond('grant_reviewer_access', access_request, link_type='masked')
        self.assertEqual(response.status_code, 200)

        access_request.refresh_from_db()
        self.assertFalse(access_request.is_active)
        self.assertTrue(access_request.response)
        self.assertEqual(access_request.responder, self.editor)

        anonymous = self.project.anonymous.get()
        self.assertTrue(anonymous.hide_authors)

        # The author receives a working link and passphrase
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.author.email])
        body = mail.outbox[0].body
        self.assertIn(reverse('anonymous_login', args=(anonymous.url,)), body)
        self.assertIn('no guarantee that it will be accepted', ' '.join(body.split()))
        self.assertIn('the link will stop working immediately', ' '.join(body.split()))
        passphrase = body.split('Passphrase: ')[1].split()[0]
        self.assertTrue(self.project.is_valid_passphrase(passphrase))

        # The author's page shows the active link but not the passphrase
        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.get(reverse('project_submission', args=(self.project.slug,)))
        self.assertContains(response, 'A reviewer link is active')
        self.assertContains(response, anonymous.url)
        self.assertNotContains(response, passphrase)

        # Answering the same request twice does nothing
        mail.outbox.clear()
        self.respond('grant_reviewer_access', access_request)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.project.anonymous.get().url, anonymous.url)

    def test_new_link_replaces_old_one(self):
        old_url, old_passphrase = self.project.generate_anonymous_access()
        anonymous = self.project.anonymous.get()
        anonymous.creation_datetime = timezone.now() - timedelta(days=365)
        anonymous.save()

        self.request_access()
        self.respond('grant_reviewer_access', self.project.revieweraccessrequests.get(), link_type='standard')

        anonymous = self.project.anonymous.get()
        self.assertNotEqual(anonymous.url, old_url)
        self.assertFalse(self.project.is_valid_passphrase(old_passphrase))
        # A replacement link gets a fresh validity period
        self.assertGreater(anonymous.expiry_datetime, timezone.now() + timedelta(days=179))

    def test_editor_declines_request(self):
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()
        mail.outbox.clear()

        # A reason is required
        self.respond('decline_reviewer_access', access_request)
        access_request.refresh_from_db()
        self.assertTrue(access_request.is_active)

        self.respond('decline_reviewer_access', access_request,
                     response_message='Please contact us once the files are uploaded.')
        access_request.refresh_from_db()
        self.assertFalse(access_request.is_active)
        self.assertFalse(access_request.response)
        self.assertFalse(self.project.anonymous.exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('declined', mail.outbox[0].subject)
        self.assertIn('Please contact us once the files are uploaded.', mail.outbox[0].body)

        # The author sees the reason and can ask again
        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.get(reverse('project_submission', args=(self.project.slug,)))
        self.assertContains(response, 'was declined')
        self.assertContains(response, 'name="request_reviewer_access"')

    def test_non_editor_cannot_respond(self):
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()
        self.client.login(username='rgmark', password='Tester11!')
        self.client.post(reverse('submission_info', args=(self.project.slug,)), data={
            'grant_reviewer_access': '',
            'access_request_id': access_request.id,
        })
        access_request.refresh_from_db()
        self.assertTrue(access_request.is_active)
        self.assertFalse(self.project.anonymous.exists())

    def test_expired_link_is_not_shown_as_active(self):
        self.project.generate_anonymous_access()
        anonymous = self.project.anonymous.get()
        anonymous.creation_datetime = timezone.now() - timedelta(days=365)
        anonymous.save()

        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.get(reverse('project_submission', args=(self.project.slug,)))
        self.assertContains(response, 'The previous reviewer link expired')
        self.assertNotContains(response, 'A reviewer link is active')

    def test_form_mentions_doi(self):
        self.client.login(username='rgmark', password='Tester11!')
        response = self.client.get(reverse('project_submission', args=(self.project.slug,)))
        self.assertContains(response, 'A DOI is not assigned at this stage')
        self.assertContains(response, 'there is no guarantee that the')
        self.assertContains(response, 'working immediately if the project is rejected')

    def test_only_submitting_author_can_request(self):
        co_author = User.objects.get(username='aewj')
        self.project.authors.create(user=co_author, display_order=self.project.authors.count() + 1)
        self.client.login(username='aewj', password='Tester11!')
        url = reverse('project_submission', args=(self.project.slug,))

        response = self.client.get(url)
        self.assertContains(response, 'Only the submitting author can request a reviewer link')
        self.assertNotContains(response, 'name="request_reviewer_access"')

        self.client.post(url, data={
            'request_reviewer_access': '',
            'journal': 'Some Journal',
            'hide_authors': 'False',
        })
        self.assertFalse(self.project.revieweraccessrequests.exists())

        # A co-author can see a pending request but cannot withdraw it
        self.request_access()
        self.client.login(username='aewj', password='Tester11!')
        response = self.client.get(url)
        self.assertContains(response, 'Request pending')
        self.assertNotContains(response, 'name="cancel_reviewer_access_request"')
        self.client.post(url, data={'cancel_reviewer_access_request': ''})
        self.assertTrue(self.project.revieweraccessrequests.filter(is_active=True).exists())

    def test_other_console_staff_cannot_respond(self):
        """
        Console staff who are not the project's editor or a managing
        editor can see the request but cannot grant or decline it.
        """
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()
        staff = User.objects.get(username='amitupreti')
        self.assertTrue(staff.has_perm('project.change_activeproject'))
        self.assertFalse(staff.has_perm('project.can_assign_editor'))

        self.client.login(username='amitupreti', password='Tester11!')
        url = reverse('submission_info', args=(self.project.slug,))
        response = self.client.get(url)
        self.assertContains(response, 'Reviewer access requested')
        self.assertContains(response, 'or a managing editor can grant or decline this request')
        self.assertNotContains(response, 'name="grant_reviewer_access"')

        for action in ('grant_reviewer_access', 'decline_reviewer_access'):
            self.client.post(url, data={
                action: '',
                'access_request_id': access_request.id,
                'response_message': 'No',
            })
        access_request.refresh_from_db()
        self.assertTrue(access_request.is_active)
        self.assertFalse(self.project.anonymous.exists())

    def test_managing_editor_can_respond(self):
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()
        managing_editor = User.objects.get(username='amitupreti')
        managing_editor.groups.add(Group.objects.get(name='Managing Editor'))

        self.client.login(username='amitupreti', password='Tester11!')
        self.client.post(reverse('submission_info', args=(self.project.slug,)), data={
            'grant_reviewer_access': '',
            'access_request_id': access_request.id,
            'link_type': 'standard',
        })
        access_request.refresh_from_db()
        self.assertFalse(access_request.is_active)
        self.assertEqual(access_request.responder, managing_editor)
        self.assertTrue(self.project.anonymous.exists())

    def test_console_shows_link_expiry(self):
        self.project.generate_anonymous_access()
        anonymous = self.project.anonymous.get()
        self.client.login(username='admin', password='Tester11!')
        url = reverse('submission_info', args=(self.project.slug,))

        response = self.client.get(url)
        self.assertContains(response, 'Active Link Type')
        self.assertContains(response, 'Expires:')
        self.assertNotContains(response, 'id="reviewer-link-expired"')

        anonymous.creation_datetime = timezone.now() - timedelta(days=365)
        anonymous.save()
        response = self.client.get(url)
        self.assertContains(response, 'id="reviewer-link-expired"')
        self.assertNotContains(response, 'Active Link Type')
        self.assertNotContains(response, anonymous.url)
        # The editor can generate a replacement without revoking first
        self.assertContains(response, 'name="generate_passphrase"')
        self.assertContains(response, 'Remove Expired Link')

        self.client.post(url, data={'generate_passphrase': ''})
        anonymous = self.project.anonymous.get()
        self.assertFalse(anonymous.is_expired)

    def test_request_shown_in_edit_mode(self):
        self.project.submission_status = SubmissionStatus.NEEDS_DECISION
        self.project.save()
        self.request_access()
        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse('edit_submission', args=(self.project.slug,)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Reviewer access requested')
        self.assertContains(response, 'name="grant_reviewer_access"')

    def test_editor_home_shows_pending_request(self):
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()

        self.client.login(username='admin', password='Tester11!')
        response = self.client.get(reverse('editor_home'))
        self.assertContains(response, 'id="reviewer-access-requests"')
        self.assertContains(response, self.project.title)
        self.assertIn(access_request, response.context['reviewer_access_requests'])

        self.respond('decline_reviewer_access', access_request,
                     response_message='Please contact us once the files are uploaded.')
        response = self.client.get(reverse('editor_home'))
        self.assertNotContains(response, 'id="reviewer-access-requests"')
        self.assertNotIn(access_request, response.context['reviewer_access_requests'])

    def test_managing_editor_home_shows_pending_request(self):
        self.request_access()
        access_request = self.project.revieweraccessrequests.get()
        managing_editor = User.objects.get(username='amitupreti')
        managing_editor.groups.add(Group.objects.get(name='Managing Editor'))

        self.client.login(username='amitupreti', password='Tester11!')
        response = self.client.get(reverse('editor_home'))
        self.assertContains(response, 'id="reviewer-access-requests"')
        self.assertIn(access_request, response.context['reviewer_access_requests'])


class TestReviewerLinkEndsWithReview(TestMixin):
    """
    A reviewer link only works while the project is with the editors.
    Once the project is archived (including when it is rejected or
    deleted by its authors), the link stops working.
    """

    def setUp(self):
        super().setUp()
        self.project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.project.submit(author_comments='')
        self.project.assign_editor(User.objects.get(username='admin'))
        self.url, self.passphrase = self.project.generate_anonymous_access()
        self.preview_url = reverse('project_preview', args=(self.project.slug,))

    def log_in_with_link(self, client):
        return client.post(reverse('anonymous_login', args=(self.url,)),
                           data={'passphrase': self.passphrase})

    def assertLinkWorks(self):
        reviewer = Client()
        self.assertRedirects(self.log_in_with_link(reviewer), self.preview_url)
        self.assertEqual(reviewer.get(self.preview_url).status_code, 200)

    def assertLinkRefused(self, reviewer=None):
        reviewer = reviewer or Client()
        self.assertEqual(self.log_in_with_link(reviewer).status_code, 404)
        response = reviewer.get(self.preview_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response['Location'])

    def test_link_works_during_review(self):
        self.assertLinkWorks()

        # Including while the authors are revising the submission
        self.project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        self.project.save()
        self.assertLinkWorks()

    def test_link_ends_when_editor_archives_project(self):
        self.project.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        self.project.save()
        self.client.login(username='admin', password='Tester11!')
        self.client.post(reverse('submission_info', args=(self.project.slug,)),
                         data={'archive_project': '', 'archive_reason': 'No response from authors'})

        self.project.refresh_from_db()
        self.assertEqual(self.project.submission_status, SubmissionStatus.ARCHIVED)
        self.assertFalse(self.project.anonymous.exists())
        self.client.logout()
        self.assertLinkRefused()

    def test_link_ends_when_project_is_rejected(self):
        self.project.reject()
        self.assertFalse(self.project.anonymous.exists())
        self.assertLinkRefused()

    def test_submitting_author_keeps_access_after_rejection(self):
        # The reviewer link stops working straight away, but the submitting
        # author can still see the project for the usual 30 days.
        self.project.reject()
        self.assertLinkRefused()

        author = Client()
        author.login(username='rgmark', password='Tester11!')
        self.assertEqual(author.get(self.preview_url).status_code, 200)

        ActiveProject.objects.filter(pk=self.project.pk).update(
            archive_datetime=timezone.now() - timedelta(days=31))
        self.assertEqual(author.get(self.preview_url).status_code, 403)

    def test_link_ends_when_authors_delete_project(self):
        self.project.archive(archive_reason=ArchiveReason.DELETED_BY_AUTHOR)
        self.assertFalse(self.project.anonymous.exists())
        self.assertLinkRefused()

    def test_reviewer_already_viewing_loses_access(self):
        reviewer = Client()
        self.log_in_with_link(reviewer)
        self.assertEqual(reviewer.get(self.preview_url).status_code, 200)

        self.project.reject()
        self.assertLinkRefused(reviewer)

    def test_link_on_project_archived_earlier_is_refused(self):
        # Projects archived before links were removed on archiving still
        # have their links stored. These must not work either.
        reviewer = Client()
        self.log_in_with_link(reviewer)
        ActiveProject.objects.filter(pk=self.project.pk).update(
            submission_status=SubmissionStatus.ARCHIVED, archive_datetime=timezone.now())
        self.assertTrue(self.project.anonymous.exists())
        self.assertLinkRefused(reviewer)

    def test_pending_request_closed_when_project_archived(self):
        self.project.revieweraccessrequests.create(
            requester=User.objects.get(username='rgmark'), journal='Some Journal')
        self.project.reject()
        self.assertFalse(self.project.revieweraccessrequests.filter(is_active=True).exists())
