import json
import os
from unittest import mock

import moto
from background_task.models import Task
from django.conf import settings
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

import console.test_views as console_test_views
from console.utility import publish_active_project
from project.cloud import staging as aws_staging
from project.cloud.s3 import (
    STAGED_FILES_POLICY_SID,
    create_s3_client,
    create_s3_server_access_log_bucket,
    missing_s3_files,
    upload_project_to_S3,
)
from project.models import AWS, AWSStaging, AccessPolicy, ActiveProject, DUA, License, PublishedProject
from user.models import TrainingType
from user.test_views import TestMixin


@override_settings(
    AWS_PROFILE='default',
    AWS_ACCOUNT_ID='123456789012',
    S3_OPEN_ACCESS_BUCKET='datashare-public',
    S3_SERVER_ACCESS_LOG_BUCKET='datashare-logs',
    S3_CONTROLLED_ACCESS_BUCKET='datashare-protected',
    S3_OPEN_ACCESS_BUCKET_WITH_LOGIN='datashare-geo-restricted',
)
class TestAWSStaging(TestMixin):
    """
    Projects are only published once their files are in AWS.
    """
    PROJECT_TITLE = 'MIT-BIH Arrhythmia Database'

    # Gets the project ready to publish
    approve_publication = console_test_views.TestState.test_approve_publish
    deposit_terms_data = console_test_views.TestState.deposit_terms_data

    def setUp(self):
        super().setUp()
        # See project.test_s3.TestS3
        self.mock_env = mock.patch.dict(os.environ, {
            'AWS_SHARED_CREDENTIALS_FILE': os.path.join(settings.DEMO_FILE_ROOT, 'aws_credentials'),
            'AWS_PROFILE': settings.AWS_PROFILE,
            'AWS_ACCESS_KEY_ID': '',
            'AWS_SECRET_ACCESS_KEY': '',
            'AWS_SECURITY_TOKEN': '',
            'AWS_SESSION_TOKEN': '',
            'AWS_DEFAULT_REGION': '',
        })
        self.mock_env.start()
        self.mock_aws = moto.mock_aws()
        self.mock_aws.start()
        create_s3_server_access_log_bucket()

    def tearDown(self):
        super().tearDown()
        self.mock_aws.stop()
        self.mock_env.stop()

    def ready_project(self, access_policy=None):
        self.approve_publication()
        if access_policy is not None:
            ActiveProject.objects.filter(title=self.PROJECT_TITLE).update(
                access_policy=access_policy, license=License.objects.get(access_policy=access_policy),
                dua=DUA.objects.first())
            ActiveProject.objects.get(title=self.PROJECT_TITLE).required_trainings.set(
                [TrainingType.objects.first()])
        self.client.login(username='admin', password='Tester11!')
        return ActiveProject.objects.get(title=self.PROJECT_TITLE)

    def submit_publish_form(self, project, slug='mitbih', publish_datetime=None):
        data = {'slug': slug, 'make_zip': 1, 'georestricted': False}
        if publish_datetime:
            data['publish_datetime'] = timezone.localtime(publish_datetime).strftime('%Y-%m-%dT%H:%M')
        return self.client.post(reverse('publish_submission', args=(project.slug,)), data=data)

    def run_due_tasks(self):
        """
        Run the background tasks that are due, including any they queue.
        """
        Task.objects.filter(run_at__lte=timezone.now()).update(run_at=timezone.now())
        self.assertBackgroundTasks(Task.objects.count())

    def bucket_keys(self, bucket, prefix=''):
        response = create_s3_client().list_objects_v2(Bucket=bucket, Prefix=prefix)
        return {item['Key'] for item in response.get('Contents', [])}

    def denied_resources(self, bucket):
        policy = json.loads(create_s3_client().get_bucket_policy(Bucket=bucket)['Policy'])
        resources = []
        for statement in policy['Statement']:
            if statement['Sid'] == STAGED_FILES_POLICY_SID:
                self.assertEqual(statement['Effect'], 'Deny')
                self.assertEqual(statement['Principal'], '*')
                resources += statement['Resource']
        return resources

    def test_open_project_published_once_copied(self):
        """
        An open project's files are copied to the open bucket with reads
        denied, and the project is published once the copy is complete.
        """
        project = self.ready_project()
        response = self.submit_publish_form(project)
        self.assertRedirects(response, reverse('publish_submission', args=(project.slug,)))

        # Not published yet: the files are being copied
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())
        staging = AWSStaging.objects.get(project=project)
        self.assertEqual(staging.status, AWSStaging.Status.UPLOADING)
        self.assertEqual(staging.prefix(), 'mitbih/1.0.0/')
        self.assertFalse(staging.is_private)
        response = self.client.get(reverse('publish_submission', args=(project.slug,)))
        self.assertContains(response, 'the files are being copied to <code>s3://datashare-public/mitbih/1.0.0/</code>')
        self.assertContains(response, 'Publication pending:')

        # The copy is made with reads denied
        aws_staging.stage_files(staging.id)
        staging.refresh_from_db()
        self.assertEqual(staging.status, AWSStaging.Status.READY)
        self.assertEqual(self.denied_resources('datashare-public'),
                         ['arn:aws:s3:::datashare-public/mitbih/1.0.0/*'])
        self.assertEqual(missing_s3_files(project.file_root(), 'mitbih/1.0.0/', 'datashare-public'), [])
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())

        # Uploading another open project keeps the staged files closed
        upload_project_to_S3(PublishedProject.objects.get(slug='demobsn', version='1.0'))
        self.assertEqual(self.denied_resources('datashare-public'),
                         ['arn:aws:s3:::datashare-public/mitbih/1.0.0/*'])

        # The project is published, and the files are opened, followed by
        # the zip file
        self.run_due_tasks()
        published = PublishedProject.objects.get(slug='mitbih')
        self.assertFalse(AWSStaging.objects.exists())
        self.assertEqual(self.denied_resources('datashare-public'), [])
        aws = AWS.objects.get(project=published)
        self.assertEqual(aws.bucket_name, 'datashare-public')
        self.assertFalse(aws.is_private)
        self.assertTrue(aws.sent_files)
        self.assertTrue(aws.sent_zip)
        self.assertIn('mitbih/' + published.zip_name(legacy=False), self.bucket_keys('datashare-public'))
        self.assertTrue(any('has been published' in m.subject for m in mail.outbox))

    def test_controlled_project_published_once_copied(self):
        """
        A credentialed project's files are copied to the controlled
        bucket. Access points are created at publication, for any users
        who already have access, and as users are granted access.
        """
        project = self.ready_project(access_policy=AccessPolicy.CREDENTIALED)
        self.submit_publish_form(project)
        staging = AWSStaging.objects.get(project=project)
        self.assertEqual(staging.bucket_name, 'datashare-protected')
        self.assertTrue(staging.is_private)
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())

        self.run_due_tasks()
        published = PublishedProject.objects.get(slug='mitbih')
        aws = AWS.objects.get(project=published)
        self.assertTrue(aws.is_private)
        self.assertTrue(aws.sent_files)
        self.assertEqual(aws.bucket_name, 'datashare-protected')
        self.assertFalse(AWSStaging.objects.exists())
        self.assertEqual(missing_s3_files(published.file_root(), 'mitbih/1.0.0/', 'datashare-protected'), [])

    def test_scheduled_publication_waits_for_copy(self):
        """
        A scheduled publication waits until the copy is complete.
        """
        project = self.ready_project()
        publish_datetime = timezone.now() + timezone.timedelta(days=1)
        self.submit_publish_form(project, publish_datetime=publish_datetime)
        project.refresh_from_db()
        self.assertTrue(any('scheduled for publication' in m.subject for m in mail.outbox))

        # The time arrives before the copy is made
        ActiveProject.objects.filter(id=project.id).update(scheduled_publish_datetime=timezone.now())
        publish_task = Task.objects.get(task_name='project.tasks.publish_scheduled_project')
        publish_task.run_at = timezone.now()
        publish_task.save()
        stage_task = Task.objects.get(task_name='project.tasks.stage_project_files_in_s3')
        stage_task.run_at = timezone.now() + timezone.timedelta(hours=1)
        stage_task.save()
        self.run_due_tasks()
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())
        project.refresh_from_db()
        self.assertIsNotNone(project.scheduled_publish_datetime)
        # It is tried again later
        self.assertTrue(Task.objects.filter(
            task_name='project.tasks.publish_scheduled_project', run_at__gt=timezone.now()).exists())

        # Once the copy is complete, the project is published
        Task.objects.filter(id=stage_task.id).update(run_at=timezone.now())
        self.run_due_tasks()
        self.assertTrue(PublishedProject.objects.filter(slug='mitbih').exists())

    def test_cannot_publish_without_copy(self):
        """
        Publishing a project whose files are not in AWS is refused.
        """
        project = self.ready_project()
        with self.assertRaisesMessage(Exception, 'have not been copied to AWS'):
            publish_active_project(project, slug='mitbih')
        self.assertFalse(PublishedProject.objects.filter(slug='mitbih').exists())

    def test_changed_files_are_copied_again(self):
        """
        If the files change after they have been copied, they are copied
        again before publication.
        """
        project = self.ready_project()
        publish_datetime = timezone.now() + timezone.timedelta(days=1)
        self.submit_publish_form(project, publish_datetime=publish_datetime)
        staging = AWSStaging.objects.get(project=project)
        aws_staging.stage_files(staging.id)
        self.assertIsNotNone(aws_staging.aws_staging_ready(project, 'mitbih'))

        checksums = os.path.join(project.file_root(), 'SHA256SUMS.txt')
        os.chmod(checksums, 0o644)
        with open(checksums, 'a') as f:
            f.write('0' * 64 + ' new-file.txt\n')
        self.assertIsNone(aws_staging.aws_staging_ready(project, 'mitbih'))
        response = self.client.get(reverse('publish_submission', args=(project.slug,)))
        self.assertContains(response, 'the files have changed since they were copied')

        # At the publication time, the files are copied again first
        ActiveProject.objects.filter(id=project.id).update(scheduled_publish_datetime=timezone.now())
        Task.objects.filter(task_name='project.tasks.publish_scheduled_project').update(run_at=timezone.now())
        Task.objects.filter(task_name='project.tasks.stage_project_files_in_s3').delete()
        self.run_due_tasks()
        published = PublishedProject.objects.get(slug='mitbih')
        self.assertTrue(published.aws.sent_files)

    def test_cancel_removes_copy(self):
        """
        Cancelling the publication deletes the copied files, then lifts
        the denial of reads.
        """
        project = self.ready_project()
        self.submit_publish_form(project, publish_datetime=timezone.now() + timezone.timedelta(days=1))
        staging = AWSStaging.objects.get(project=project)
        aws_staging.stage_files(staging.id)
        self.assertTrue(self.bucket_keys('datashare-public', 'mitbih/1.0.0/'))

        self.client.post(reverse('publish_submission', args=(project.slug,)),
                         data={'cancel_scheduled_publication': ''})
        staging.refresh_from_db()
        self.assertEqual(staging.status, AWSStaging.Status.REMOVING)
        # Still denied until the files are gone
        self.assertEqual(self.denied_resources('datashare-public'),
                         ['arn:aws:s3:::datashare-public/mitbih/1.0.0/*'])

        Task.objects.exclude(task_name='project.tasks.remove_staged_files_from_s3').delete()
        self.run_due_tasks()
        self.assertFalse(AWSStaging.objects.exists())
        self.assertEqual(self.bucket_keys('datashare-public', 'mitbih/1.0.0/'), set())
        self.assertEqual(self.denied_resources('datashare-public'), [])

    def test_new_slug_moves_copy(self):
        """
        Choosing another slug copies the files to the new location and
        removes the old copy.
        """
        project = self.ready_project()
        later = timezone.now() + timezone.timedelta(days=1)
        self.submit_publish_form(project, slug='mitbih', publish_datetime=later)
        aws_staging.stage_files(AWSStaging.objects.get(project=project).id)

        self.submit_publish_form(project, slug='mitbih-two', publish_datetime=later)
        self.assertEqual(aws_staging.current_aws_staging(project).slug, 'mitbih-two')
        self.assertEqual(AWSStaging.objects.get(slug='mitbih').status, AWSStaging.Status.REMOVING)

        Task.objects.exclude(task_name__contains='s3').delete()
        self.run_due_tasks()
        self.assertEqual(self.bucket_keys('datashare-public', 'mitbih/1.0.0/'), set())
        self.assertTrue(self.bucket_keys('datashare-public', 'mitbih-two/1.0.0/'))
        self.assertEqual(self.denied_resources('datashare-public'),
                         ['arn:aws:s3:::datashare-public/mitbih-two/1.0.0/*'])

    def test_failed_copy_cancels_publication(self):
        """
        If the files cannot be copied, the publication is cancelled and
        the editor is told.
        """
        project = self.ready_project()
        self.submit_publish_form(project)
        mail.outbox = []
        with mock.patch('project.cloud.staging.send_files_to_s3', side_effect=OSError('disk error')):
            aws_staging.stage_files(AWSStaging.objects.get(project=project).id)

        staging = AWSStaging.objects.get(project=project)
        self.assertEqual(staging.status, AWSStaging.Status.FAILED)
        project.refresh_from_db()
        self.assertIsNone(project.scheduled_publish_datetime)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Scheduled publication failed', mail.outbox[0].subject)
        self.assertIn('disk error', mail.outbox[0].body)
        response = self.client.get(reverse('publish_submission', args=(project.slug,)))
        self.assertContains(response, 'failed: OSError')

        # Submitting the form again retries the copy
        self.submit_publish_form(project)
        staging.refresh_from_db()
        self.assertEqual(staging.status, AWSStaging.Status.UPLOADING)
        self.run_due_tasks()
        self.assertTrue(PublishedProject.objects.filter(slug='mitbih').exists())

    def test_reopen_copyedit_removes_copy(self):
        project = self.ready_project()
        self.submit_publish_form(project, publish_datetime=timezone.now() + timezone.timedelta(days=1))
        project.reopen_copyedit()
        self.assertEqual(AWSStaging.objects.get().status, AWSStaging.Status.REMOVING)

    def test_not_required(self):
        """
        Embargoed projects, projects without downloads, and sites without
        S3 publish as before.
        """
        project = self.ready_project()
        self.assertTrue(aws_staging.aws_staging_required(project))
        with override_settings(AWS_PROFILE=None):
            self.assertFalse(aws_staging.aws_staging_required(project))
        project.embargo_files_days = 30
        self.assertFalse(aws_staging.aws_staging_required(project))
        project.embargo_files_days = None
        project.allow_file_downloads = False
        self.assertFalse(aws_staging.aws_staging_required(project))
