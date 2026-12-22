from datetime import timedelta
from unittest import mock

from django.core import mail
from django.urls import reverse
from django.utils import timezone

from notification.models import Notification, NotificationType
from project.models import ActiveProject, SubmissionMessage, SubmissionStatus
from user.models import User
from user.test_views import TestMixin


class TestSubmissionMessages(TestMixin):
    def setUp(self):
        super().setUp()
        self.project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.editor = User.objects.get(username='admin')
        self.author = self.project.authors.get(is_submitting=True).user
        self.project.editor = self.editor
        self.project.submission_status = SubmissionStatus.NEEDS_DECISION
        self.project.save()

    def test_only_active_submissions_can_receive_messages(self):
        self.assertTrue(self.project.can_receive_submission_messages())

        self.project.submission_status = SubmissionStatus.ARCHIVED
        self.assertFalse(self.project.can_receive_submission_messages())

        self.project.submission_status = SubmissionStatus.UNSUBMITTED
        self.assertFalse(self.project.can_receive_submission_messages())

    def test_author_and_editor_can_exchange_project_messages(self):
        self.client.login(username=self.author.username, password='Tester11!')
        response = self.client.post(
            reverse('project_submission', args=(self.project.slug,)),
            {'content': 'Could you clarify the required provenance details?', 'send_submission_message': ''},
        )

        self.assertRedirects(response, reverse('project_submission', args=(self.project.slug,)) + '?tab=conversation')
        author_message = SubmissionMessage.objects.get()
        self.assertEqual(author_message.sender, self.author)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Editorial conversation', self.client.get(
            reverse('project_submission', args=(self.project.slug,)) + '?tab=conversation').content.decode())

        self.client.login(username=self.editor.username, password='Tester11!')
        response = self.client.post(
            reverse('submission_info', args=(self.project.slug,)),
            {
                'content': 'Please describe how the derived fields were created.',
                'send_submission_message': '',
            },
        )

        self.assertRedirects(response, reverse('submission_info', args=(self.project.slug,)) + '?tab=conversation')
        editor_message = SubmissionMessage.objects.get(sender=self.editor)
        self.assertEqual(editor_message.content, 'Please describe how the derived fields were created.')
        self.assertEqual(len(mail.outbox), 2)

    def test_conversation_marks_messages_read_only_when_opened(self):
        message = SubmissionMessage.objects.create(
            project=self.project, sender=self.editor,
            sender_role=SubmissionMessage.SenderRole.EDITORIAL,
            content='A question for the authors.')
        self.client.login(username=self.author.username, password='Tester11!')

        self.client.get(reverse('project_submission', args=(self.project.slug,)))
        self.assertEqual(self.project.unread_submission_message_count(self.author), 1)

        response = self.client.get(
            reverse('project_submission', args=(self.project.slug,)) + '?tab=conversation')
        self.assertContains(response, message.content)
        self.assertEqual(self.project.unread_submission_message_count(self.author), 0)

    def test_editor_can_log_relevant_author_email_without_notification(self):
        self.client.login(username=self.editor.username, password='Tester11!')

        response = self.client.post(
            reverse('submission_info', args=(self.project.slug,)),
            {
                'author': self.project.authors.get(is_submitting=True).id,
                'sent_at': '2026-12-10T09:30',
                'content': 'The derived values were calculated from the source records.',
                'log_author_email': '',
            },
        )

        self.assertRedirects(response, reverse('submission_info', args=(self.project.slug,)) + '?tab=conversation')
        message = SubmissionMessage.objects.get()
        self.assertEqual(message.sender, self.author)
        self.assertEqual(message.recorded_by, self.editor)
        self.assertEqual(message.source, SubmissionMessage.Source.EMAIL)
        self.assertEqual(message.sender_role, SubmissionMessage.SenderRole.AUTHOR)
        self.assertEqual(len(mail.outbox), 0)

    def test_authors_see_editor_messages_as_editorial_team(self):
        SubmissionMessage.objects.create(
            project=self.project, sender=self.editor, recorded_by=self.editor,
            sender_role=SubmissionMessage.SenderRole.EDITORIAL,
            content='Could you clarify the source of the derived fields?')

        self.client.login(username=self.author.username, password='Tester11!')
        author_response = self.client.get(
            reverse('project_submission', args=(self.project.slug,)) + '?tab=conversation')
        self.assertContains(author_response, 'Editorial team')
        self.assertNotContains(author_response, self.editor.get_full_name())

        self.client.login(username=self.editor.username, password='Tester11!')
        editor_response = self.client.get(
            reverse('submission_info', args=(self.project.slug,)) + '?tab=conversation')
        self.assertContains(editor_response, self.editor.get_full_name())

    def test_opening_conversation_marks_its_notification_read(self):
        Notification.objects.create(
            recipient=self.author,
            notification_type=NotificationType.GENERIC,
            message='New editorial message about project: {}'.format(self.project.title),
            url=reverse('project_submission', args=(self.project.slug,)) + '?tab=conversation',
            actor=self.editor,
        )
        self.client.login(username=self.author.username, password='Tester11!')

        self.client.get(reverse('project_submission', args=(self.project.slug,)) + '?tab=conversation')

        self.assertTrue(self.author.notifications.get().is_read)

    def test_logged_email_is_ordered_by_its_email_time(self):
        later = SubmissionMessage.objects.create(
            project=self.project, sender=self.author,
            sender_role=SubmissionMessage.SenderRole.AUTHOR,
            sent_at=timezone.now(), content='Later email.')
        earlier = SubmissionMessage.objects.create(
            project=self.project, sender=self.author,
            sender_role=SubmissionMessage.SenderRole.AUTHOR,
            sent_at=timezone.now() - timedelta(days=1), content='Earlier email.')

        self.assertEqual(
            list(self.project.submission_messages.all()), [earlier, later])

    @mock.patch('notification.utility.send_mail', side_effect=RuntimeError('mail unavailable'))
    def test_failed_message_notification_rolls_back_the_message(self, mocked_send_mail):
        self.client.login(username=self.author.username, password='Tester11!')

        with self.assertRaisesRegex(RuntimeError, 'mail unavailable'):
            self.client.post(
                reverse('project_submission', args=(self.project.slug,)),
                {'content': 'Could you clarify this?', 'send_submission_message': ''},
            )

        self.assertEqual(SubmissionMessage.objects.count(), 0)
        mocked_send_mail.assert_called_once()
