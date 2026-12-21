from django.core import mail
from django.test import TestCase, override_settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from unittest.mock import patch

from user.models import AssociatedEmail, CredentialApplication, CredentialReview, User


class CredentialReferenceAccountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.applicant = User.objects.create_user(
            username='applicant', email='applicant@example.com',
            password='Tester11!', is_active=True,
            first_names='Alex', last_name='Applicant',
        )
        cls.reference = User.objects.create_user(
            username='reference', email='reference@example.com',
            password='Tester11!', is_active=True,
        )
        cls.other_user = User.objects.create_user(
            username='otheruser', email='other@example.com',
            password='Tester11!', is_active=True,
        )
        cls.application = CredentialApplication.objects.create(
            user=cls.applicant, slug='ref-account-test',
            first_names='Alex', last_name='Applicant',
            researcher_category=3,
            reference_name='Reference Person', reference_email='reference@example.com',
            reference_verification_token='reference-token',
        )
        CredentialReview.objects.create(application=cls.application, status=30)
        cls.url = reverse('credential_reference_verification', args=[
            cls.application.slug, cls.application.reference_verification_token,
        ])
        cls.old_url = reverse('credential_reference', args=[cls.application.slug])
        cls.response_data = {
            'reference_response': '2',
            'reference_response_text': 'I have worked with this applicant on the research.',
        }

    def test_anonymous_user_cannot_view_or_submit_response(self):
        for url in (self.url, self.old_url):
            with self.subTest(url=url):
                self.assertRedirects(self.client.get(url), f'/login/?next={url}',
                                     fetch_redirect_response=False)
                self.assertRedirects(self.client.post(url, self.response_data),
                                     f'/login/?next={url}', fetch_redirect_response=False)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reference_response_datetime)

    def test_wrong_account_cannot_view_or_submit_response(self):
        self.client.force_login(self.other_user)
        for url in (self.url, self.old_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, self.response_data).status_code, 403)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reference_user)
        self.assertIsNone(self.application.reference_response_datetime)

    def test_unverified_invitation_address_cannot_respond(self):
        email = self.reference.get_primary_email()
        email.is_verified = False
        email.save()
        self.client.force_login(self.reference)
        response = self.client.post(self.url, self.response_data)
        self.assertEqual(response.status_code, 403)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reference_response_datetime)

    def test_contacted_request_is_shown_on_reference_notifications_page(self):
        self.application.reference_email = 'Reference@Example.com'
        self.application.reference_contact_datetime = timezone.now()
        self.application.save()
        self.client.force_login(self.reference)

        response = self.client.get(reverse('notification_list'))

        self.assertContains(response, 'Reference requests awaiting your response')
        self.assertContains(response, self.url)
        self.assertContains(response, 'Alex Applicant')
        self.assertEqual(list(response.context['reference_requests']), [self.application])

    def test_notifications_show_only_open_requests_for_verified_email(self):
        self.application.reference_contact_datetime = timezone.now()
        self.application.save()
        email = self.reference.get_primary_email()
        email.is_verified = False
        email.save()
        self.client.force_login(self.reference)
        self.assertNotContains(self.client.get(reverse('notification_list')),
                               'Reference requests awaiting your response')

        email.is_verified = True
        email.save()
        self.assertContains(self.client.get(reverse('notification_list')), self.url)

        self.application.status = CredentialApplication.Status.REJECTED
        self.application.save()
        self.assertNotContains(self.client.get(reverse('notification_list')), self.url)

    def test_applicant_does_not_see_own_request_on_notifications_page(self):
        self.application.reference_email = self.applicant.email
        self.application.reference_contact_datetime = timezone.now()
        self.application.save()
        self.assertTrue(self.applicant.get_primary_email().is_verified)
        self.client.force_login(self.applicant)

        response = self.client.get(reverse('notification_list'))

        self.assertEqual(list(response.context['reference_requests']), [])
        self.assertNotContains(response, 'Reference requests awaiting your response')

    def test_notifications_skip_requests_without_a_verification_token(self):
        self.application.reference_contact_datetime = timezone.now()
        self.application.reference_verification_token = None
        self.application.save()
        self.client.force_login(self.reference)

        response = self.client.get(reverse('notification_list'))

        self.assertEqual(list(response.context['reference_requests']), [])
        self.assertNotContains(response, self.old_url)

    def test_staff_user_page_lists_reference_applications_and_email_status(self):
        older_application = CredentialApplication.objects.create(
            user=self.applicant, slug='older-ref-request',
            first_names='Alex', last_name='Applicant',
            researcher_category=3,
            reference_name='Reference Person',
            reference_email='reference@example.com',
            status=CredentialApplication.Status.REJECTED,
        )
        self.other_user.is_superuser = True
        self.other_user.save()
        self.client.force_login(self.other_user)
        url = reverse('user_management', args=[self.reference.username])

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {application.pk for application in response.context['reference_applications']},
            {self.application.pk, older_application.pk},
        )
        self.assertContains(response, 'verified on this account')
        self.assertContains(response, 'Rejected')

        email = self.reference.get_primary_email()
        email.is_verified = False
        email.save()
        self.assertContains(self.client.get(url), 'unverified on this account')

    def test_verified_secondary_address_can_respond(self):
        self.application.reference_email = 'alternate@example.com'
        self.application.save()
        AssociatedEmail.objects.create(
            user=self.reference, email='alternate@example.com', is_verified=True,
        )
        self.client.force_login(self.reference)
        response = self.client.post(self.url, self.response_data)
        self.assertEqual(response.status_code, 200)
        self.application.refresh_from_db()
        self.assertEqual(self.application.reference_user, self.reference)
        self.assertEqual(self.application.reference_response, 2)
        self.assertIsNotNone(self.application.reference_response_datetime)
        self.assertEqual(self.application.credential_review.status, 40)
        self.assertContains(self.client.get(self.url), 'A response has already been submitted.')

    def test_primary_address_can_respond_with_old_link(self):
        self.client.force_login(self.reference)
        response = self.client.post(self.old_url, self.response_data)
        self.assertEqual(response.status_code, 200)
        self.application.refresh_from_db()
        self.assertEqual(self.application.reference_user, self.reference)

    def test_invalid_token_does_not_accept_response(self):
        self.client.force_login(self.reference)
        url = reverse('credential_reference_verification', args=[self.application.slug, 'wrong-token'])
        response = self.client.post(url, self.response_data)
        self.assertContains(response, 'Reference request not found', status_code=404)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reference_response_datetime)

    def test_second_response_cannot_overwrite_first(self):
        self.client.force_login(self.reference)
        with patch('user.views.process_credential_complete') as notify:
            first = self.client.post(self.url, {
                'reference_response': '1',
                'reference_response_text': 'I cannot support this request.',
            })
            second = self.client.post(self.url, self.response_data)
        self.assertEqual(first.status_code, 200)
        self.assertContains(second, 'A response has already been submitted.')
        notify.assert_called_once()
        self.application.refresh_from_db()
        self.assertEqual(self.application.reference_response, 1)
        self.assertEqual(self.application.reference_user, self.reference)

    def test_completed_request_is_explained_without_login(self):
        self.application.reference_response_datetime = timezone.now()
        self.application.save()
        for url in (self.url, self.old_url):
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), 'A response has already been submitted.')
                self.assertContains(self.client.post(url, self.response_data),
                                    'A response has already been submitted.')
        self.application.refresh_from_db()
        self.assertEqual(self.application.reference_response, 0)
        self.assertIsNone(self.application.reference_user)

    def test_wrong_token_does_not_reveal_completed_request(self):
        self.application.reference_response_datetime = timezone.now()
        self.application.save()
        url = reverse('credential_reference_verification', args=[self.application.slug, 'wrong-token'])
        response = self.client.get(url)
        self.assertContains(response, 'Reference request not found', status_code=404)
        self.assertNotContains(response, 'A response has already been submitted.', status_code=404)

    def test_closed_request_without_response_does_not_claim_it_was_answered(self):
        self.application.status = CredentialApplication.Status.WITHDRAWN
        self.application.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'Reference request closed')
        self.assertNotContains(response, 'A response has already been submitted.')

    def test_reference_following_link_after_rejection_is_told_no_response_is_needed(self):
        self.application.status = CredentialApplication.Status.REJECTED
        self.application.save()
        # The page is shown with or without an account, and for both link formats.
        for user in (None, self.reference):
            if user:
                self.client.force_login(user)
            for url in (self.url, self.old_url):
                with self.subTest(user=user, url=url):
                    response = self.client.get(url)
                    self.assertContains(response, 'your response is not needed')
                    # The reference isn't told how the application was decided.
                    self.assertNotIn('reject', response.content.decode().lower())
                    response = self.client.post(url, self.response_data)
                    self.assertContains(response, 'Reference request closed')
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reference_response_datetime)
        self.assertIsNone(self.application.reference_user)

    def test_completed_response_uses_recorded_account_after_email_reassignment(self):
        self.application.reference_email = 'alternate@example.com'
        self.application.reference_user = self.reference
        self.application.reference_response_datetime = timezone.now()
        self.application.save()
        AssociatedEmail.objects.create(
            user=self.other_user, email='alternate@example.com', is_verified=True,
        )
        self.reference.is_credentialed = True
        self.reference.save()

        self.assertEqual(self.application.get_reference_user(), self.reference)
        self.assertTrue(self.application.ref_user_flag())
        self.assertTrue(self.application.ref_credentialed_flag())
        page = render_to_string('console/application_display_table.html', {
            'application': self.application, 'training_list': {},
        })
        self.assertIn('Responding account: <mark>reference</mark>', page)
        self.assertNotIn('Responding account: <mark>otheruser</mark>', page)

    def test_legacy_response_falls_back_to_invitation_email(self):
        self.reference.is_credentialed = True
        self.reference.save()
        self.application.reference_response_datetime = timezone.now()
        self.application.save()
        self.assertEqual(self.application.get_reference_user(), self.reference)
        self.assertTrue(self.application.ref_credentialed_flag())

    def test_reference_account_cannot_be_deleted_after_response(self):
        self.application.reference_user = self.reference
        self.application.save()
        deletable, reasons = self.reference.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You have responded to a credential reference request.', reasons)

    def test_applicant_cannot_answer_own_reference_request(self):
        AssociatedEmail.objects.create(
            user=self.applicant, email='alternate@example.com', is_verified=True,
        )
        self.application.reference_email = 'alternate@example.com'
        self.application.save()
        self.client.force_login(self.applicant)
        self.assertEqual(self.client.post(self.url, self.response_data).status_code, 403)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.reference_response_datetime)


@override_settings(MAX_DAYS_TO_REACTIVATE_AFTER_AUTO_REJECTION=90)
class ReactivationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.applicant = User.objects.create_user(
            username='lateapplicant', email='lateapplicant@example.com',
            password='Tester11!', is_active=True,
            first_names='Lee', last_name='Applicant',
        )
        cls.reference = User.objects.create_user(
            username='latereference', email='latereference@example.com',
            password='Tester11!', is_active=True,
        )

    def setUp(self):
        self.application = CredentialApplication.objects.create(
            user=self.applicant, slug='late-reference-test',
            first_names='Lee', last_name='Applicant', researcher_category=3,
            reference_name='Late Reference', reference_email='latereference@example.com',
            reference_verification_token='late-token', reference_contact_datetime=timezone.now(),
        )
        CredentialReview.objects.create(application=self.application, status=30)
        self.application.auto_reject(CredentialApplication.AutoRejectionReason.NO_RESPONSE_FROM_REFERENCE)
        self.url = reverse('credential_reference_verification', args=[
            self.application.slug, self.application.reference_verification_token,
        ])

    def respond(self, reference_response):
        self.client.force_login(self.reference)
        response = self.client.post(self.url, {
            'reference_response': reference_response,
            'reference_response_text': 'I supervise this applicant.',
        })
        self.application.refresh_from_db()
        return response

    def assert_not_reopened(self):
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, CredentialApplication.Status.REJECTED)
        self.assertIsNone(self.application.reactivated_datetime)
        self.assertIsNone(self.application.reference_response_datetime)

    def test_opening_the_link_does_not_reopen_the_application(self):
        self.assertRedirects(self.client.get(self.url), f'/login/?next={self.url}', fetch_redirect_response=False)
        self.client.force_login(self.reference)
        self.assertContains(self.client.get(self.url), 'Submit Response')
        self.assert_not_reopened()

    def test_late_confirmation_reopens_the_application_for_final_review(self):
        self.respond('2')
        self.assertEqual(self.application.status, CredentialApplication.Status.PENDING)
        self.assertEqual(self.application.credential_review.status, 40)
        self.assertIsNotNone(self.application.reactivated_datetime)
        self.assertIsNone(self.application.auto_rejection_reason)
        self.assertIsNone(self.application.decision_datetime)
        self.assertEqual(self.application.reference_user, self.reference)
        self.assertEqual(mail.outbox[-1].to, ['lateapplicant@example.com'])
        self.assertIn('reopened', mail.outbox[-1].subject)

    def test_late_no_rejects_the_application_with_the_right_reason(self):
        self.respond('1')
        self.assertEqual(self.application.status, CredentialApplication.Status.REJECTED)
        self.assertIsNone(self.application.auto_rejection_reason)
        self.assertIsNotNone(self.application.reactivated_datetime)
        self.assertNotIn('did not receive a response from your reference', mail.outbox[-1].body)

    def test_response_after_the_limit_is_told_the_application_expired(self):
        self.application.decision_datetime = timezone.now() - timezone.timedelta(days=91)
        self.application.save()
        response = self.respond('2')
        self.assertContains(response, 'This credentialing application has expired')
        self.assert_not_reopened()

    def test_applicant_who_moved_on_is_not_reopened(self):
        newer = CredentialApplication.objects.create(
            user=self.applicant, slug='late-reference-newer',
            first_names='Lee', last_name='Applicant', researcher_category=3,
        )
        response = self.respond('2')
        self.assertContains(response, 'your response is not needed')
        self.assert_not_reopened()

        newer.delete()
        self.applicant.is_credentialed = True
        self.applicant.save()
        response = self.respond('2')
        self.assertContains(response, 'your response is not needed')
        self.assert_not_reopened()
