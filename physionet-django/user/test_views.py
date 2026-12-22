import contextlib
import datetime
import json
import logging
import os
import re
import shutil
import time
from unittest import mock

from background_task.models import Task
from background_task.tasks import tasks
import boto3
from django.conf import settings

from lightwave.views import DBCAL_FILE, ORIGINAL_DBCAL_FILE
from django.contrib import messages as msgs
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core import mail, signing
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.template.defaultfilters import date as date_filter
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import requests_mock

from user.enums import TrainingStatus
from user.models import (
    AssociatedEmail,
    CloudInformation,
    CredentialApplication,
    CredentialReview,
    Profile,
    Question,
    Training,
    TrainingQuestion,
    TrainingType,
    User,
)
from user.views import edit_emails, edit_profile, edit_password_complete, public_profile, user_settings

from unittest.mock import patch


def prevent_request_warnings(original_function):
    """
    Decorator to prevent request class from throwing warnings for 404s.

    """
    def new_function(*args, **kwargs):
        # raise logging level to ERROR
        logger = logging.getLogger('django.request')
        previous_logging_level = logger.getEffectiveLevel()
        logger.setLevel(logging.ERROR)
        # trigger original function that would throw warning
        original_function(*args, **kwargs)
        # lower logging level back to previous
        logger.setLevel(previous_logging_level)

    return new_function


@contextlib.contextmanager
def offset_system_clock(**kwargs):
    """
    Context manager to shift the apparent system clock time.

    The keyword arguments are used to construct a time offset (see the
    standard datetime.timedelta class).  During execution of the
    context manager, the standard functions 'time.time',
    'datetime.datetime.now', and 'datetime.datetime.utcnow' will
    return an offset time value.
    """
    delta = datetime.timedelta(**kwargs)

    # This is a bit of a kludge; it seems like it should be possible
    # to do this more elegantly using unittest.mock (perhaps using
    # unittest.mock.patch.)  However, the obvious approaches fail in
    # strange ways (mostly because datetime.datetime is built-in and
    # immutable.)

    real_time = time.time

    def fake_time():
        return real_time() + delta.total_seconds()

    real_datetime = datetime.datetime

    class fake_datetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(fake_time(), tz)

        @classmethod
        def utcnow(cls):
            return cls.utcfromtimestamp(fake_time())

    try:
        time.time = fake_time
        datetime.datetime = fake_datetime
        yield
    finally:
        time.time = real_time
        datetime.datetime = real_datetime


def _force_delete_tree(path):
    """
    Recursively delete a directory tree, including read-only directories.
    """
    if os.path.exists(path):
        # Make each (recursive) subdirectory writable, so that we can
        # delete files from it.
        for subdir, _, _ in os.walk(path):
            os.chmod(subdir, 0o700)
        shutil.rmtree(path)


class TestMixin(TestCase):
    """
    Mixin for test methods

    Because the fixtures are installed and database is rolled back
    before each setup and teardown respectively, the demo test files
    will be created and destroyed after each test also. We want the
    demo files as well as the demo data reset each time, and individual
    test methods such as publishing projects may change the files.

    Note about inheriting: https://nedbatchelder.com/blog/201210/multiple_inheritance_is_hard.html

    """
    def setUp(self):
        """
        Copy demo media files to the testing media root.
        Copy demo static files to the testing effective static root.
        Symlink dbcal file to the testing effective static root.

        Does not run collectstatic. The StaticLiveServerTestCase should
        do that automatically for tests that need it.
        """
        _force_delete_tree(settings.MEDIA_ROOT)
        shutil.copytree(os.path.abspath(os.path.join(settings.DEMO_FILE_ROOT, 'media')),
                        settings.MEDIA_ROOT,
                        ignore=shutil.ignore_patterns('.gitkeep'))

        self.test_static_root = settings.STATIC_ROOT if settings.STATIC_ROOT else settings.STATICFILES_DIRS[0]
        _force_delete_tree(self.test_static_root)
        os.mkdir(self.test_static_root)

        if os.path.exists(ORIGINAL_DBCAL_FILE):
            os.symlink(ORIGINAL_DBCAL_FILE, DBCAL_FILE)

        # Published project files should have been made read-only at
        # the time of publication
        ppdir = os.path.join(settings.MEDIA_ROOT, 'published-projects')
        for dirpath, subdirs, files in os.walk(ppdir):
            if dirpath != ppdir:
                for f in files:
                    os.chmod(os.path.join(dirpath, f), 0o444)
                for d in subdirs:
                    os.chmod(os.path.join(dirpath, d), 0o555)

    def tearDown(self):
        """
        Remove the testing media root
        """
        _force_delete_tree(settings.MEDIA_ROOT)
        _force_delete_tree(self.test_static_root)

    def assertMessage(self, response, level):
        """
        Assert that the max message level in the request equals `level`.

        Can use message success or error to test outcome, since there
        are different cases where forms are reloaded, not present, etc.

        The response code for invalid form submissions are still 200
        so cannot use that to test form submissions.

        """
        self.assertEqual(max(m.level for m in response.context['messages']),
            level)

    def assertBackgroundTasks(self, expected_number_of_tasks):
        """
        Run pending background tasks and assert that they succeed.

        This method should be called after a test case performs an
        action (such as submitting a form) that triggers one or more
        background tasks.  `expected_number_of_tasks` is the number of
        tasks that we expect to see in the queue.

        All tasks in the queue will then be executed in order, as if
        they were being run in the background by `manage.py
        process_tasks`.  (If one task adds additional tasks to the
        queue, those additional tasks will also be executed,
        recursively.)

        If any task raises an exception, this method will raise
        BackgroundTaskError.
        """
        self.assertEqual(Task.objects.count(), expected_number_of_tasks)
        with override_settings(BACKGROUND_TASK_RUN_ASYNC=False):
            while tasks.run_next_task():
                failed_task = Task.objects.exclude(last_error='').first()
                if failed_task is not None:
                    raise BackgroundTaskError(failed_task)

    def make_get_request(self, viewname, reverse_kwargs=None):
        """
        Helper Function.
        Create and set a get request

        - viewname: The view name
        - reverse_kwargs: kwargs of additional url parameters
        """
        self.get_request = self.factory.get(reverse(viewname,
            kwargs=reverse_kwargs))
        self.get_request.user = self.user

    def make_post_request(self, viewname, data, reverse_kwargs=None):
        """
        Helper Function.
        Create and set a get request

        - viewname: The view name
        - data: Dictionary of post parameters
        - reverse_kwargs: Kwargs of additional url parameters
        """
        self.post_request = self.factory.post(reverse(viewname,
            kwargs=reverse_kwargs), data)
        self.post_request.user = self.user
        # Provide the message object to the request because middleware
        # is not supported by RequestFactory
        setattr(self.post_request, 'session', 'session')
        messages = FallbackStorage(self.post_request)
        setattr(self.post_request, '_messages', messages)

    def tst_get_request(self, view, view_kwargs=None, status_code=200,
        redirect_viewname=None, redirect_reverse_kwargs=None):
        """
        Helper Function.
        Test the get request with the view against the expected status code

        - view: The view function
        - view_kwargs: The kwargs dictionary of additional arguments to put into
          view function aside from request
        - status_code: expected status code of response
        - redirect_viewname: view name of the expected redirect
        - redirect_reverse_kwargs: kwargs dictionary of expected redirect
        """
        if view_kwargs:
            response = view(self.get_request, **view_kwargs)
        else:
            response = view(self.get_request)
        self.assertEqual(response.status_code, status_code)
        if status_code == 302:
            # We don't use assertRedirects because the response has no client
            self.assertEqual(response['location'], reverse(redirect_viewname,
                kwargs=redirect_reverse_kwargs))

    def tst_post_request(self, view, view_kwargs=None, status_code=200,
        redirect_viewname=None, redirect_reverse_kwargs=None):
        """
        Helper Function.
        Test the post request with the view against the expected status code

        - view: The view function
        - view_kwargs: The kwargs dictionary of additional arguments to put into
          view function aside from request
        - status_code: expected status code of response
        - redirect_viewname: view name of the expected redirect
        - redirect_reverse_kwargs: kwargs dictionary of expected redirect
        """
        if view_kwargs:
            response = view(self.post_request, **view_kwargs)
        else:
            response = view(self.post_request)
        self.assertEqual(response.status_code, status_code)
        if status_code == 302:
            self.assertEqual(response['location'], reverse(redirect_viewname,
                kwargs=redirect_reverse_kwargs))


class TestAuth(TestMixin):
    """
    Test views that require authentication
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.user = User.objects.get(email='admin@mit.edu')
        self.anonymous_user = AnonymousUser()

    def test_user_settings(self):
        self.make_get_request('user_settings')
        self.tst_get_request(user_settings, status_code=302,
            redirect_viewname='edit_profile')

    def test_edit_profile(self):
        self.make_get_request('edit_profile')
        self.tst_get_request(edit_profile)

        self.make_post_request('edit_profile',
            data={'first_names': 'Roger', 'last_name': 'Federer'})
        self.tst_post_request(edit_profile)

    def test_edit_password_complete(self):
        self.make_get_request('edit_password_complete')
        self.tst_get_request(edit_password_complete)

    def test_edit_emails(self):
        """
        Test all functions of the edit_emails view:
        - setting email public status
        - set primary email
        - add email
        - remove email

        In addition, also test verification of added email
        """
        self.make_get_request('edit_emails')
        self.tst_get_request(edit_emails)

        # Test 0: login
        self.client.login(username='admin@mit.edu', password='Tester11!')
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

        # Test 1: set public email
        self.make_post_request('edit_emails',
            data={'set_public_email': [''], 'associated_email': 'admin3@mit.edu'})
        self.tst_post_request(edit_emails)
        # order is admin2@mit.edu, admin3@mit.edu, admin@mit.edu
        public_status = [ae.is_public for ae in AssociatedEmail.objects.filter(user=self.user).order_by('email')]
        self.assertEqual(public_status, [False, True, False])

        # Test 2: set primary email
        self.make_post_request('edit_emails',
            data={'set_primary_email': [''], 'associated_email': 'admin2@mit.edu'})
        self.tst_post_request(edit_emails)
        self.assertEqual(self.user.email, 'admin2@mit.edu')

        # Test 3: add email
        self.client.post(reverse('edit_emails'), data={
            'add_email': [''], 'email': 'tester0@mit.edu'})
        self.assertIsNotNone(AssociatedEmail.objects.filter(email='tester0@mit.edu'))

        # Test 4: remove email
        remove_id = AssociatedEmail.objects.get(email='admin3@mit.edu').id
        self.make_post_request('edit_emails',
            data={'remove_email': [str(remove_id)]})
        self.tst_post_request(edit_emails)
        remaining_associated_emails = [ae.email for ae in AssociatedEmail.objects.filter(user=self.user)]
        self.assertNotIn('admin3@mit.edu', remaining_associated_emails)

        # Test 5: Verify the newly added email
        # Get the activation info from the sent email
        uidb64, token = re.findall(
            r'http://localhost:8000/verify/(?P<uidb64>[0-9A-Za-z_\-]+)/(?P<token>[0-9A-Za-z]{20})/',
            mail.outbox[0].body)[0]

        self.client.get(reverse('verify_email', args=(uidb64, token)))
        self.assertTrue(AssociatedEmail.objects.get(email='tester0@mit.edu').is_verified)

    def test_email_limit(self):
        """
        Test that the user cannot add more than allowed settings.MAX_EMAILS_PER_USER emails
        """
        # Test 0: login
        self.client.login(username='admin@mit.edu', password='Tester11!')
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

        total_associated_emails = AssociatedEmail.objects.filter(user=self.user).count()

        # Test 1: add emails until limit is reached
        for i in range(total_associated_emails, settings.MAX_EMAILS_PER_USER):
            email_to_add = f'tester{i}@mit.edu'
            self.client.post(reverse('edit_emails'), data={'add_email': [''], 'email': email_to_add})
            self.assertIsNotNone(AssociatedEmail.objects.filter(email=email_to_add))

        # Test 2: add one more email
        email_to_add = f'tester{settings.MAX_EMAILS_PER_USER}@mit.edu'
        self.client.post(reverse('edit_emails'), data={'add_email': [''], 'email': email_to_add})
        self.assertFalse(AssociatedEmail.objects.filter(email=email_to_add))

    def test_purgeaccounts(self):
        # Test 0: login
        self.client.login(username='admin@mit.edu', password='Tester11!')
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)

        # Test 1: add email
        self.client.post(reverse('edit_emails'), data={
            'add_email': [''], 'email': 'tester2@mit.edu'})
        self.assertIsNotNone(AssociatedEmail.objects.filter(email='tester2@mit.edu'))

        # Test 2: add email to be removed
        self.client.post(reverse('edit_emails'), data={
            'add_email': [''], 'email': 'tester1@mit.edu'})
        self.assertIsNotNone(AssociatedEmail.objects.filter(email='tester1@mit.edu'))

        email1 = AssociatedEmail.objects.get(email='tester1@mit.edu')
        email1.added_date -= timezone.timedelta(days=30)
        email1.save()
        email1_id = email1.id

        email2 = AssociatedEmail.objects.get(email='tester2@mit.edu')
        email2_id = email2.id

        call_command('purgeaccounts')

        self.assertFalse(AssociatedEmail.objects.filter(id=email1_id).exists())
        self.assertTrue(AssociatedEmail.objects.filter(id=email2_id).exists())


class TestPublic(TestMixin):
    """
    Test views that do not require authentication
    """

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.user = AnonymousUser()

    def test_public_profile(self):
        self.make_get_request('public_profile', {'username': 'admin'})
        self.tst_get_request(public_profile,
            view_kwargs={'username': 'admin'}, status_code=200)

    def test_register_activate(self):
        """
        Test user account registration and activation
        """
        # Clear cookies
        self.client.logout()
        # Load registration page
        self.client.get(reverse('register'))
        # Try to register
        response = self.client.post(reverse('register'), data={
            'email': 'jackreacher@mit.edu', 'username': 'awesomeness',
            'first_names': 'Jack', 'last_name': 'Reacher', 'privacy_policy': 'True'})
        # User object should not have been created, since we submitted
        # the form too quickly
        self.assertFalse(User.objects.filter(username='awesomeness'))

        # Load registration page 60 seconds ago
        with offset_system_clock(seconds=-60):
            self.client.get(reverse('register'))

        # Register the new user
        response = self.client.post(reverse('register'), data={
            'email': 'jackreacher@mit.edu', 'username': 'awesomeness',
            'first_names': 'Jack', 'last_name': 'Reacher', 'privacy_policy': 'True'})
        # Recall that register uses same view upon success, so not 302
        self.assertEqual(response.status_code, 200)
        # Check user object was created
        self.assertTrue(User.objects.filter(email='jackreacher@mit.edu'))
        self.assertFalse(User.objects.get(email='jackreacher@mit.edu').is_active)

        # Get the activation info from the sent email
        uidb64, token = re.findall(
            r'http://localhost:8000/activate/'
            r'(?P<uidb64>[0-9A-Za-z_\-]+)/(?P<token>[0-9A-Za-z]{1,13}-[0-9A-Za-z]{1,32})/',
            mail.outbox[0].body)[0]
        # Visit the activation link
        response = self.client.get(reverse('activate_user', args=(uidb64, token)))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session['_activation_reset_token'], token)

        response = self.client.post(reverse('activate_user',
            args=(uidb64, 'user-activation')),
            data={'email': 'jackreacher@mit.edu', 'username': 'awesomeness',
            'password1': 'Very5trongt0t@11y', 'password2': 'Very5trongt0t@11y'})
        # Test that the user is active
        self.assertTrue(User.objects.get(email='jackreacher@mit.edu').is_active)

        self.client.get(reverse('activate_user', args=(uidb64, token)))

    def _register_for_activation(self):
        """Register a new account and return its activation link's uidb64 and token."""
        self.client.logout()
        with offset_system_clock(seconds=-60):
            self.client.get(reverse('register'))
        self.client.post(reverse('register'), data={
            'email': 'jackreacher@mit.edu', 'username': 'awesomeness',
            'first_names': 'Jack', 'last_name': 'Reacher', 'privacy_policy': 'True'})
        return re.findall(
            r'http://localhost:8000/activate/'
            r'(?P<uidb64>[0-9A-Za-z_\-]+)/(?P<token>[0-9A-Za-z]{1,13}-[0-9A-Za-z]{1,32})/',
            mail.outbox[-1].body)[0]

    def test_activation_without_first_password_shows_form_error(self):
        """A missing first password is reported as a form error, not a server error."""
        uidb64, token = self._register_for_activation()
        self.client.get(reverse('activate_user', args=(uidb64, token)))

        response = self.client.post(reverse('activate_user', args=(uidb64, 'user-activation')),
                                    data={'password2': 'Very5trongt0t@11y'})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'user/activate_user.html')
        self.assertIn('password1', response.context['form'].errors)
        self.assertFalse(User.objects.get(email='jackreacher@mit.edu').is_active)

    def test_activation_post_requires_the_activation_session(self):
        """Without a valid activation link in the session, the form isn't processed."""
        uidb64, _ = self._register_for_activation()

        response = self.client.post(reverse('activate_user', args=(uidb64, 'user-activation')),
                                    data={'password1': 'Very5trongt0t@11y',
                                          'password2': 'Very5trongt0t@11y'})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'user/activate_user_complete.html')
        self.assertNotIn('form', response.context)
        self.assertFalse(User.objects.get(email='jackreacher@mit.edu').is_active)

    def test_activation_post_with_unknown_user(self):
        """An activation POST for an unknown account shows the invalid link page."""
        self.client.logout()
        response = self.client.post(reverse('activate_user', args=('MA', 'user-activation')),
                                    data={'password1': 'Very5trongt0t@11y',
                                          'password2': 'Very5trongt0t@11y'})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'user/activate_user_complete.html')

    def test_purgeaccounts(self):
        """
        Test automatic deletion of unactivated accounts.
        """

        num_active_accounts = User.objects.filter(is_active=True).count()

        # Register two new user accounts without activating

        with offset_system_clock(seconds=-60):
            self.client.get(reverse('register'))
        response = self.client.post(reverse('register'), data={
            'email': 'jackreacher@mit.edu', 'username': 'awesomeness',
            'first_names': 'Jack', 'last_name': 'Reacher', 'privacy_policy': 'True'})
        self.assertEqual(response.status_code, 200)

        with offset_system_clock(seconds=-60):
            self.client.get(reverse('register'))
        response = self.client.post(reverse('register'), data={
            'email': 'admin@upr.edu', 'username': 'adminupr',
            'first_names': 'admin', 'last_name': 'upr', 'privacy_policy': 'True'})
        self.assertEqual(response.status_code, 200)

        user1 = User.objects.get(email='jackreacher@mit.edu')
        user2 = User.objects.get(email='admin@upr.edu')
        self.assertFalse(user1.is_active)
        self.assertFalse(user2.is_active)

        user1_id = user1.id
        profile1_id = user1.profile.id
        email1_id = user1.associated_emails.get().id

        user2_id = user2.id
        profile2_id = user2.profile.id
        email2_id = user2.associated_emails.get().id

        # Assume the first account was registered 30 days ago
        user1.join_date += datetime.timedelta(days=-30)
        user1.save()

        # Invoke the purgeaccounts command to remove old unactivated
        # accounts
        call_command('purgeaccounts')

        # purgeaccounts should have deleted user1 and the associated
        # Profile and AssociatedEmail objects
        self.assertFalse(User.objects.filter(id=user1_id).exists())
        self.assertFalse(Profile.objects.filter(id=profile1_id).exists())
        self.assertFalse(AssociatedEmail.objects.filter(id=email1_id).exists())

        # purgeaccounts should not have deleted user2
        self.assertTrue(User.objects.filter(id=user2_id).exists())
        self.assertTrue(Profile.objects.filter(id=profile2_id).exists())
        self.assertTrue(AssociatedEmail.objects.filter(id=email2_id).exists())

        # active accounts should be unaffected
        self.assertEqual(num_active_accounts,
                         User.objects.filter(is_active=True).count())

    def test_purgeaccounts_missing_profile(self):
        """Unactivated accounts with no Profile are still purged."""
        orphan = User.objects.create(username='orphan', email='orphan@mit.edu')
        normal = User.objects.create(username='normal', email='normal@mit.edu')
        Profile.objects.create(user=normal, first_names='Normal', last_name='User')

        for user in (orphan, normal):
            user.join_date += datetime.timedelta(days=-30)
            user.save()

        call_command('purgeaccounts')

        self.assertFalse(User.objects.filter(id=orphan.id).exists())
        self.assertFalse(User.objects.filter(id=normal.id).exists())


class TrainingTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.training_url = reverse('edit_training')
        cls.login_url = reverse('login')
        cls.console_training_url = reverse('training_list', kwargs={'status': 'review'})
        cls.user = User.objects.create(username='user', email='user@example.com')
        cls.admin = User.objects.create_admin(username='admin_user', email='admin@example.com', password='Tester11!')
        cls.profile = Profile.objects.create(user=cls.user, first_names="Rafał", last_name="F")

        cls.question = Question.objects.create(content='Is it okay?')
        cls.training_type_1 = TrainingType.objects.create(name='Example', valid_duration=datetime.timedelta(days=10))
        cls.training_type_2 = TrainingType.objects.create(name='Another', valid_duration=datetime.timedelta(days=10))
        cls.training_type_1.questions.add(cls.question)
        cls.training_type_2.questions.add(cls.question)

        training_completion_report = SimpleUploadedFile(
            "hello_world.pdf",
            b"Hello World"
        )
        cls.training = Training.objects.create(
            training_type=cls.training_type_2,
            user=cls.user,
            completion_report=training_completion_report)
        training_question = TrainingQuestion.objects.create(training=cls.training, question=cls.question)
        cls.training_view_url = reverse('edit_training_detail', kwargs={'training_id': cls.training.pk})

        cls.training_process_url = reverse('training_process', kwargs={'pk': cls.training.pk})
        cls.training_process_data = {
            'form-TOTAL_FORMS': ['1'],
            'form-INITIAL_FORMS': ['1'],
            'form-MIN_NUM_FORMS': ['0'],
            'form-MAX_NUM_FORMS': ['1000'],
            'form-0-id': [str(training_question.pk)],
        }

    def setUp(self):
        pdf_content = b'%PDF-1.3\n%\x93\x8c\x8b\x9e ReportLab Generated PDF document http://www.reportlab.com\n1 0 obj\n<<\n/F1 2 0 R\n>>\nendobj\n2 0 obj\n<<\n/BaseFont /Helvetica /Encoding /WinAnsiEncoding /Name /F1 /Subtype /Type1 /Type /Font\n>>\nendobj\n3 0 obj\n<<\n/Contents 7 0 R /MediaBox [ 0 0 595.2756 841.8898 ] /Parent 6 0 R /Resources <<\n/Font 1 0 R /ProcSet [ /PDF /Text /ImageB /ImageC /ImageI ]\n>> /Rotate 0 /Trans <<\n\n>> \n  /Type /Page\n>>\nendobj\n4 0 obj\n<<\n/PageMode /UseNone /Pages 6 0 R /Type /Catalog\n>>\nendobj\n5 0 obj\n<<\n/Author (anonymous) /CreationDate (D:20221219130742+05\'00\') /Creator (ReportLab PDF Library - www.reportlab.com) /Keywords () /ModDate (D:20221219130742+05\'00\') /Producer (ReportLab PDF Library - www.reportlab.com) \n  /Subject (unspecified) /Title (untitled) /Trapped /False\n>>\nendobj\n6 0 obj\n<<\n/Count 1 /Kids [ 3 0 R ] /Type /Pages\n>>\nendobj\n7 0 obj\n<<\n/Filter [ /ASCII85Decode /FlateDecode ] /Length 104\n>>\nstream\nGapQh0E=F,0U\\H3T\\pNYT^QKk?tc>IP,;W#U1^23ihPEM_M(M8&8HllJH6UCj=4hfUupb!lR8"\\(ZhG@C+=mI.>2AcPUg\\R!\'_YE[f~>endstream\nendobj\nxref\n0 8\n0000000000 65535 f \n0000000073 00000 n \n0000000104 00000 n \n0000000211 00000 n \n0000000414 00000 n \n0000000482 00000 n \n0000000778 00000 n \n0000000837 00000 n \ntrailer\n<<\n/ID \n[<cb45d718ea09b37c9695ca3758dbd4ba><cb45d718ea09b37c9695ca3758dbd4ba>]\n% ReportLab generated PDF document -- digest (http://www.reportlab.com)\n\n/Info 5 0 R\n/Root 4 0 R\n/Size 8\n>>\nstartxref\n1031\n%%EOF\n'  # noqa: E501
        self.training_report = SimpleUploadedFile(name='training-report.pdf', content=pdf_content,
                                                  content_type='application/pdf')
        self.training_payload_valid = {
            'training_type': self.training_type_1.pk,
            'completion_report': self.training_report,
        }
        self.training_payload_invalid = {
            'training_type': self.training_type_2.pk,
            'completion_report': self.training_report,
        }

    def test_access_training_page_not_authenticated(self):
        response = self.client.get(self.training_url)

        self.assertRedirects(response, f'{self.login_url}?next={self.training_url}')

    def test_access_training_page_authenticated(self):
        self.client.force_login(user=self.user)

        response = self.client.get(self.training_url)

        self.assertEqual(response.status_code, 200)

    def test_training_page_shows_submissions_by_status(self):
        self.client.force_login(user=self.user)

        response = self.client.get(self.training_url)

        self.assertIn('training_by_status', response.context)
        training_by_status = response.context['training_by_status']
        # The default training has status REVIEW and required_field DOCUMENT,
        # so it should appear under "under review".
        self.assertIn('under review', training_by_status)
        self.assertIn(self.training, training_by_status['under review'])
        # Empty status groups should be filtered out.
        self.assertNotIn('active', training_by_status)
        self.assertNotIn('expired', training_by_status)
        self.assertNotIn('rejected', training_by_status)

    def test_training_page_no_submissions(self):
        # A user with no trainings should see an empty dict.
        self.client.force_login(user=self.admin)

        response = self.client.get(self.training_url)

        self.assertEqual(response.context['training_by_status'], {})
        self.assertContains(response, "You haven't submitted any training yet.")

    def test_submit_new_training_valid(self):
        self.client.force_login(user=self.user)

        response = self.client.post(self.training_url, self.training_payload_valid, follow=True)
        messages = list(response.context['messages'])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].level, msgs.SUCCESS)
        self.assertEqual(Training.objects.count(), 110)

    def test_submit_new_training_invalid(self):
        self.client.force_login(user=self.user)

        response = self.client.post(self.training_url, self.training_payload_invalid)
        messages = list(response.context['messages'])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].level, msgs.ERROR)
        self.assertEqual(Training.objects.count(), 109)

    def test_view_training_not_authenticated(self):
        response = self.client.get(self.training_view_url)

        self.assertRedirects(response, f'{self.login_url}?next={self.training_view_url}')

    def test_view_training_authenticated(self):
        self.client.force_login(user=self.user)

        response = self.client.get(self.training_view_url)

        self.assertEqual(response.status_code, 200)

    def test_view_training_authenticated_as_other_user(self):
        self.client.force_login(user=self.admin)

        response = self.client.get(self.training_view_url)

        self.assertEqual(response.status_code, 404)

    def test_withdraw_training(self):
        self.client.force_login(user=self.user)

        response = self.client.post(self.training_view_url, {'withdraw': ''})
        messages = list(response.context['messages'])
        self.training.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.training.status, TrainingStatus.WITHDRAWN)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].level, msgs.SUCCESS)

    def test_access_training_list(self):
        self.client.force_login(user=self.admin)

        response = self.client.get(self.console_training_url)

        self.assertEqual(response.status_code, 200)

    def test_accept_training_valid(self):
        self.client.force_login(user=self.admin)

        response = self.client.post(
            self.training_process_url, {**self.training_process_data, 'form-0-answer': ['True'], 'accept': ['']}
        )
        self.training.refresh_from_db()

        self.assertRedirects(response, self.console_training_url)
        self.assertEqual(self.training.status, TrainingStatus.ACCEPTED)

    @patch('console.services.get_info_from_certificate_pdf')
    def test_accept_training_invalid(self, mock_get_info_from_certificate_pdf):
        mock_get_info_from_certificate_pdf.return_value = {"Foo": "Bar"}
        self.client.force_login(user=self.admin)

        response = self.client.post(
            self.training_process_url, {**self.training_process_data, 'form-0-answer': ['False'], 'accept': ['']}
        )
        self.training.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.training.status, TrainingStatus.REVIEW)

    def test_reject_training_valid(self):
        self.client.force_login(user=self.admin)

        response = self.client.post(
            self.training_process_url,
            {**self.training_process_data, 'reject': [''], 'reviewer_comments': ['You have been rejected.']},
        )
        self.training.refresh_from_db()

        self.assertRedirects(response, self.console_training_url)
        self.assertEqual(self.training.status, TrainingStatus.REJECTED)

    @patch('console.services.get_info_from_certificate_pdf')
    def test_reject_training_invalid(self, mock_get_info_from_certificate_pdf):
        mock_get_info_from_certificate_pdf.return_value = {"Foo": "Bar"}
        self.client.force_login(user=self.admin)

        response = self.client.post(self.training_process_url, {**self.training_process_data, 'reject': ['']})
        self.training.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.training.status, TrainingStatus.REVIEW)


@override_settings(
    AWS_VERIFICATION_BUCKET_NAME='example-bucket',
    AWS_VERIFICATION_BUCKET_REGION='us-east-1',
)
class TestAWSVerification(TestCase):
    """
    Test AWS user verification
    """

    USER_EMAIL = 'admin@mit.edu'
    AWS_ACCOUNT = '314159265359'
    AWS_USERID = 'AIDAAAAAAAAAAAAAAAAAA'
    AWS_USERNAME = 'tim'
    AWS_ARN = 'arn:aws:iam::314159265359:user/tim'
    IDENTITY_JSON = json.dumps({
        'UserId': AWS_USERID,
        'Account': AWS_ACCOUNT,
        'Arn': AWS_ARN,
    })

    S3_RESPONSE_403 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Error><Code>AccessDenied</Code>'
        '<Message>Access Denied</Message></Error>'
    )
    S3_RESPONSE_404 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Error><Code>NoSuchKey</Code>'
        '<Message>The specified key does not exist.</Message></Error>'
    )

    def setUp(self):
        """Create test user for AWS verification tests"""
        # Delete any existing user with this email to ensure clean state
        User.objects.filter(email=self.USER_EMAIL).delete()

        # Create fresh user
        User.objects.create_user(
            email=self.USER_EMAIL,
            username='admin',
            password='Tester11!'
        )

    def get_cloud_information(self):
        user = User.objects.get(email=self.USER_EMAIL)
        cloud_info, _ = CloudInformation.objects.get_or_create(user=user)
        return cloud_info

    def mock_s3_presign(self, response_text):
        match = re.search(r'aws s3 presign s3://([\w\-]+)/(\S+) '
                          r'--region ([\w\-]+)',
                          response_text)
        self.assertIsNotNone(match)

        with mock.patch.dict(os.environ, {
            'AWS_SHARED_CREDENTIALS_FILE': os.path.join(
                settings.DEMO_FILE_ROOT, 'aws_credentials'),
            'AWS_PROFILE': 'default',
            'AWS_ACCESS_KEY_ID': '',
            'AWS_SECRET_ACCESS_KEY': '',
            'AWS_SECURITY_TOKEN': '',
            'AWS_SESSION_TOKEN': '',
            'AWS_DEFAULT_REGION': '',
        }):
            client = boto3.client('s3', region_name=match.group(3))
            return client.generate_presigned_url('get_object', Params={
                'Bucket': match.group(1),
                'Key': match.group(2),
            })

    @requests_mock.Mocker()
    def test_verify_success(self, mocker):
        """
        Test successfully adding a valid AWS identity
        """
        self.client.login(username=self.USER_EMAIL, password='Tester11!')

        cloud_info = self.get_cloud_information()
        cloud_info.aws_id = None
        cloud_info.aws_userid = None
        cloud_info.aws_user_arn = None
        cloud_info.aws_verification_datetime = None
        cloud_info.save()

        response = self.client.post(
            reverse('edit_cloud'),
            data={'save-aws': '', 'aws_identity': self.IDENTITY_JSON},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['location'], reverse('edit_cloud_aws'))

        response = self.client.get(response['location'])
        self.assertEqual(response.status_code, 200)
        signed_url = self.mock_s3_presign(response.content.decode())

        # Assuming signature is correct, this URL should give a 404.
        # With signature missing, it should give 403.
        mocker.get(
            signed_url, complete_qs=True,
            status_code=404, text=self.S3_RESPONSE_404,
        )
        mocker.get(
            signed_url.split('?')[0], complete_qs=True,
            status_code=403, text=self.S3_RESPONSE_403,
        )
        response = self.client.post(
            reverse('edit_cloud_aws'),
            data={'signed_url': signed_url},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['location'], reverse('edit_cloud'))

        cloud_info = self.get_cloud_information()
        self.assertEqual(cloud_info.aws_id, self.AWS_ACCOUNT)
        self.assertEqual(cloud_info.aws_userid, self.AWS_USERID)
        self.assertEqual(cloud_info.aws_user_arn, self.AWS_ARN)
        self.assertIsNotNone(cloud_info.aws_verification_datetime)

    @requests_mock.Mocker()
    def test_verify_failure(self, mocker):
        """
        Test failure to add an invalid AWS identity
        """
        self.client.login(username=self.USER_EMAIL, password='Tester11!')

        cloud_info = self.get_cloud_information()
        cloud_info.aws_id = None
        cloud_info.aws_userid = None
        cloud_info.aws_user_arn = None
        cloud_info.aws_verification_datetime = None
        cloud_info.save()

        response = self.client.post(
            reverse('edit_cloud'),
            data={'save-aws': '', 'aws_identity': self.IDENTITY_JSON},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['location'], reverse('edit_cloud_aws'))

        response = self.client.get(response['location'])
        self.assertEqual(response.status_code, 200)
        signed_url = self.mock_s3_presign(response.content.decode())

        # Assuming signature is wrong, this URL should give a 403.

        mocker.get(
            signed_url, complete_qs=True,
            status_code=403, text=self.S3_RESPONSE_403,
        )
        response = self.client.post(
            reverse('edit_cloud_aws'),
            data={'signed_url': signed_url},
        )
        self.assertEqual(response.status_code, 200)

        cloud_info = self.get_cloud_information()
        self.assertIsNone(cloud_info.aws_id)
        self.assertIsNone(cloud_info.aws_userid)
        self.assertIsNone(cloud_info.aws_user_arn)
        self.assertIsNone(cloud_info.aws_verification_datetime)

    @requests_mock.Mocker()
    def test_delete_info(self, mocker):
        """
        Test deleting an existing AWS identity
        """
        self.client.login(username=self.USER_EMAIL, password='Tester11!')

        cloud_info = self.get_cloud_information()
        cloud_info.aws_id = self.AWS_ACCOUNT
        cloud_info.aws_userid = self.AWS_USERID
        cloud_info.aws_user_arn = self.AWS_ARN
        cloud_info.aws_verification_datetime = timezone.now()
        cloud_info.save()

        response = self.client.post(
            reverse('edit_cloud'),
            data={'delete-aws': ''},
        )
        self.assertEqual(response.status_code, 200)

        cloud_info = self.get_cloud_information()
        self.assertIsNone(cloud_info.aws_id)
        self.assertIsNone(cloud_info.aws_userid)
        self.assertIsNone(cloud_info.aws_user_arn)
        self.assertIsNone(cloud_info.aws_verification_datetime)

    @requests_mock.Mocker()
    def test_verify_already_linked(self, mocker):
        """
        Test that AWS identity already linked to another user is rejected
        """
        # Create another user with existing AWS identity
        other_user = User.objects.create_user(
            username='otheruser',
            email='other@example.com',
            password='testpass123',
        )
        other_user.is_active = True
        other_user.save()

        other_cloud_info = CloudInformation.objects.create(user=other_user)
        other_cloud_info.aws_id = self.AWS_ACCOUNT
        other_cloud_info.aws_userid = self.AWS_USERID
        other_cloud_info.aws_user_arn = self.AWS_ARN
        other_cloud_info.aws_verification_datetime = timezone.now()
        other_cloud_info.save()

        # Now try to verify with the same AWS identity for our test user
        self.client.login(username=self.USER_EMAIL, password='Tester11!')

        cloud_info = self.get_cloud_information()
        cloud_info.aws_id = None
        cloud_info.aws_userid = None
        cloud_info.aws_user_arn = None
        cloud_info.aws_verification_datetime = None
        cloud_info.save()

        response = self.client.post(
            reverse('edit_cloud'),
            data={'save-aws': '', 'aws_identity': self.IDENTITY_JSON},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['location'], reverse('edit_cloud_aws'))

        response = self.client.get(response['location'])
        self.assertEqual(response.status_code, 200)
        signed_url = self.mock_s3_presign(response.content.decode())

        # Mock successful S3 verification
        mocker.get(
            signed_url, complete_qs=True,
            status_code=404, text=self.S3_RESPONSE_404,
        )
        mocker.get(
            signed_url.split('?')[0], complete_qs=True,
            status_code=403, text=self.S3_RESPONSE_403,
        )

        # Try to submit the verification
        response = self.client.post(
            reverse('edit_cloud_aws'),
            data={'signed_url': signed_url},
        )

        # Should stay on the same page with an error
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'already linked to another PhysioNet account', response.content)

        # Verify that the current user's cloud info was not updated
        cloud_info = self.get_cloud_information()
        self.assertIsNone(cloud_info.aws_id)
        self.assertIsNone(cloud_info.aws_userid)
        self.assertIsNone(cloud_info.aws_user_arn)
        self.assertIsNone(cloud_info.aws_verification_datetime)

        # Verify that the other user's cloud info is still intact
        other_cloud_info.refresh_from_db()
        self.assertEqual(other_cloud_info.aws_userid, self.AWS_USERID)
        self.assertEqual(other_cloud_info.aws_user_arn, self.AWS_ARN)


class TestCertificationRedirect(TestCase):
    """Test that the certification page redirects to the training page."""

    def test_certification_redirects_to_training(self):
        self.client.login(username='admin@mit.edu', password='Tester11!')
        response = self.client.get(reverse('edit_certification'))
        self.assertRedirects(response, reverse('edit_training'))


class TestResendActivation(TestCase):
    """Test the resend activation email feature."""

    def setUp(self):
        # Create an inactive user (simulating a registered but unactivated account)
        self.inactive_user = User.objects.create_user(
            username='inactiveuser',
            email='inactive@example.com',
            password='Testpass123!',
            is_active=False,
        )

    def test_resend_activation_page_loads(self):
        response = self.client.get(reverse('resend_activation'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Resend Activation Email')

    def test_resend_activation_for_inactive_user(self):
        mail.outbox.clear()
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'inactive@example.com',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_resend_activation_for_active_user(self):
        self.inactive_user.is_active = True
        self.inactive_user.save()
        mail.outbox.clear()
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'inactive@example.com',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_activation_for_nonexistent_email(self):
        mail.outbox.clear()
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'nobody@example.com',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_activation_invalid_email(self):
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'not-an-email',
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'a new activation email has been sent')
        self.assertContains(response, 'Enter a valid email address')

    def test_resend_activation_rate_limited(self):
        mail.outbox.clear()
        # First request succeeds
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'inactive@example.com',
        })
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 1)

        # Second request immediately after is rate limited, but shows the
        # same message so it doesn't reveal that the account exists
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'inactive@example.com',
        })
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 1)  # no additional email sent

    def test_resend_activation_for_previously_active_user(self):
        """An account deactivated by an admin should not be reactivatable via this page."""
        self.inactive_user.last_login = timezone.now()
        self.inactive_user.save()
        mail.outbox.clear()
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'inactive@example.com',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_activation_mixed_case_email(self):
        """Email lookup should be case-insensitive, matching registration behavior."""
        mail.outbox.clear()
        response = self.client.post(reverse('resend_activation'), data={
            'email': 'Inactive@Example.COM',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'a new activation email has been sent')
        self.assertEqual(len(mail.outbox), 1)


class TestDeleteAccount(TestCase):
    """Tests for the self-service account deletion feature."""

    @classmethod
    def setUpTestData(cls):
        cls.delete_url = reverse('delete_account')
        cls.login_url = reverse('login')

    def _create_user(self, username='emptyuser', email='empty@example.com',
                     password='Tester11!'):
        user = User.objects.create_user(
            username=username, email=email, password=password,
            is_active=True, first_names='Test', last_name='User',
        )
        return user

    def test_delete_account_page_loads(self):
        user = self._create_user()
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(self.delete_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['deletable'])

    def test_anonymous_redirected(self):
        response = self.client.get(self.delete_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(str(self.login_url), response.url)

    def test_empty_account_can_delete(self):
        user = self._create_user()
        user_id = user.id
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.post(self.delete_url, {
            'username': user.username,
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.filter(id=user_id).exists())
        # Subsequent request should redirect to login (user is logged out)
        response = self.client.get(self.delete_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(str(self.login_url), response.url)

    def test_wrong_username_rejected(self):
        user = self._create_user()
        user_id = user.id
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.post(self.delete_url, {
            'username': 'wrongname',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(User.objects.filter(id=user_id).exists())

    def test_credentialed_user_blocked(self):
        user = self._create_user()
        user.is_credentialed = True
        user.save()
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(self.delete_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['deletable'])
        self.assertIn('Your account is credentialed.', response.context['reasons'])
        # POST should also be blocked
        response = self.client.post(self.delete_url, {
            'username': user.username,
        })
        self.assertTrue(User.objects.filter(id=user.id).exists())

    def test_admin_blocked(self):
        user = self._create_user()
        user.is_admin = True
        user.save()
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(self.delete_url)
        self.assertFalse(response.context['deletable'])
        self.assertIn('Your account has admin privileges.', response.context['reasons'])
        # POST should also be blocked
        self.client.post(self.delete_url, {'username': user.username})
        self.assertTrue(User.objects.filter(id=user.id).exists())

    def test_superuser_blocked(self):
        user = self._create_user()
        user.is_superuser = True
        user.save()
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(self.delete_url)
        self.assertFalse(response.context['deletable'])
        self.assertIn('Your account has admin privileges.', response.context['reasons'])
        # POST should also be blocked
        self.client.post(self.delete_url, {'username': user.username})
        self.assertTrue(User.objects.filter(id=user.id).exists())

    def test_user_with_training_blocked(self):
        user = self._create_user()
        training_type = TrainingType.objects.create(
            name='TestTraining',
            valid_duration=datetime.timedelta(days=10),
        )
        Training.objects.create(
            training_type=training_type,
            user=user,
        )
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(self.delete_url)
        self.assertFalse(response.context['deletable'])
        self.assertIn('You have training records.', response.context['reasons'])
        # POST should also be blocked
        self.client.post(self.delete_url, {'username': user.username})
        self.assertTrue(User.objects.filter(id=user.id).exists())

    def test_user_with_projects_blocked(self):
        from django.contrib.contenttypes.models import ContentType
        from project.models import Author

        user = self._create_user()
        # Create an Author record using the User's own content type and id
        # as a stand-in; can_delete_account just checks Author.exists()
        ct = ContentType.objects.get_for_model(User)
        Author.objects.create(
            user=user, content_type=ct, object_id=user.id,
            display_order=1,
        )
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(self.delete_url)
        self.assertFalse(response.context['deletable'])
        self.assertIn(
            'You are an author on one or more projects.',
            response.context['reasons'],
        )
        # POST should also be blocked
        self.client.post(self.delete_url, {'username': user.username})
        self.assertTrue(User.objects.filter(id=user.id).exists())

    def test_can_delete_account_empty(self):
        user = self._create_user()
        deletable, reasons = user.can_delete_account()
        self.assertTrue(deletable)
        self.assertEqual(reasons, [])

    def test_can_delete_account_credentialed(self):
        user = self._create_user()
        user.is_credentialed = True
        user.save()
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('Your account is credentialed.', reasons)

    def test_can_delete_account_admin(self):
        user = self._create_user()
        user.is_admin = True
        user.save()
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('Your account has admin privileges.', reasons)

    def test_can_delete_account_console_staff(self):
        """Staff with console access through a group, but not is_admin, are blocked."""
        from django.contrib.auth.models import Group, Permission

        user = self._create_user()
        group = Group.objects.create(name='Console Staff Test')
        group.permissions.add(Permission.objects.get(codename='can_view_admin_console'))
        user.groups.add(group)
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('Your account has admin privileges.', reasons)

    def test_can_delete_account_rejected_application(self):
        from user.models import CredentialApplication

        user = self._create_user()
        CredentialApplication.objects.create(
            user=user, slug='deleteaccounttest01', researcher_category=0,
            status=CredentialApplication.Status.REJECTED,
        )
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You have a credential application.', reasons)

    def test_can_delete_account_project_reviewer(self):
        from project.models import ActiveProject, ReviewerInvitation

        user = self._create_user()
        editor = self._create_user(username='editor', email='editor@example.com')
        ReviewerInvitation.objects.create(
            project=ActiveProject.objects.first(), reviewer=user,
            invited_by=editor,
            review_deadline=datetime.date.today(),
        )
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You have been invited to review a project.', reasons)

    def test_can_delete_account_submission_message_sender(self):
        from project.models import ActiveProject, SubmissionMessage

        user = self._create_user()
        SubmissionMessage.objects.create(
            project=ActiveProject.objects.first(),
            sender=user,
            sender_role=SubmissionMessage.SenderRole.AUTHOR,
            content='Please clarify the requested changes.',
        )
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You have sent project correspondence.', reasons)

    def test_can_delete_account_access_request_reviewer(self):
        from project.models import DataAccessRequestReviewer, PublishedProject

        user = self._create_user()
        DataAccessRequestReviewer.objects.create(
            project=PublishedProject.objects.first(), reviewer=user,
        )
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You are a reviewer of data access requests.', reasons)

    def test_can_delete_account_event_cohost(self):
        from events.models import Event, EventParticipant

        user = self._create_user()
        EventParticipant.objects.create(
            user=user, event=Event.objects.first(), is_cohost=True,
        )
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You are hosting events.', reasons)

    def test_can_delete_account_challenge_submission(self):
        from challenge.models import Challenge, Submission
        from project.models import PublishedProject

        user = self._create_user()
        challenge = Challenge.objects.create(
            published_project=PublishedProject.objects.filter(challenge=None).first(),
            slug='test-challenge',
            organizer=User.objects.get(username='rgmark'),
        )
        Submission.objects.create(
            challenge=challenge, submitted_by=user,
            code_archive_gcs_uri='gs://bucket/archive.zip',
        )
        deletable, reasons = user.can_delete_account()
        self.assertFalse(deletable)
        self.assertIn('You have challenge submissions.', reasons)

    def test_delete_account_removes_profile_photo(self):
        from django.core.files.base import ContentFile

        user = self._create_user()
        user.profile.photo.save('photo.png', ContentFile(b'photo'), save=True)
        photo_path = user.profile.photo.path
        self.client.login(username=user.username, password='Tester11!')
        self.client.post(self.delete_url, {'username': user.username})
        self.assertFalse(User.objects.filter(id=user.id).exists())
        self.assertFalse(os.path.exists(photo_path))

    def test_all_cascade_relations_accounted_for(self):
        """
        Guard against new CASCADE foreign keys to User being silently
        deleted.  Every relation must be either checked in
        can_delete_account() or listed here as safe to cascade.
        If this test fails, a new model with a FK to User was added —
        decide whether it should block deletion or is safe to cascade,
        then update the appropriate set.
        """
        from django.db import models as db_models

        # Relations checked by can_delete_account() — deletion is blocked
        # if any of these exist.  Format: (app_label, model_name, field_name)
        CHECKED_RELATIONS = {
            ('project', 'author', 'user'),
            ('project', 'publishedauthor', 'user'),
            ('project', 'dataaccessrequest', 'requester'),
            ('project', 'dataaccessrequestreviewer', 'reviewer'),
            ('project', 'duasignature', 'user'),
            ('project', 'reviewerinvitation', 'reviewer'),
            ('project', 'submissionmessage', 'sender'),
            ('user', 'credentialapplication', 'user'),
            ('user', 'training', 'user'),
            ('events', 'event', 'host'),
            # Only co-hosts (is_cohost=True) block deletion; ordinary
            # participants cascade-delete with the account.
            ('events', 'eventparticipant', 'user'),
            ('challenge', 'submission', 'submitted_by'),
            # A user's leaderboard entry always points at one of their
            # submissions, so the submission check covers it.
            ('challenge', 'leaderboardentry', 'user'),
        }

        # Relations that are safe to cascade-delete with the account.
        SAFE_TO_CASCADE = {
            ('admin', 'logentry', 'user'),
            # Personal API tokens are revoked with the account.
            ('user', 'personalaccesstoken', 'user'),
            ('user', 'userlogin', 'user'),
            ('user', 'associatedemail', 'user'),
            ('user', 'profile', 'user'),
            ('user', 'orcid', 'user'),
            ('user', 'khdpaccount', 'user'),
            ('user', 'cloudinformation', 'user'),
            ('user', 'codeofconductsignature', 'user'),
            ('user', 'legacycredential', 'migrated_user'),
            ('project', 'authorinvitation', 'inviter'),
            ('project', 'awsaccesspointuser', 'user'),
            ('project', 'gcp', 'managed_by'),
            ('project', 'log', 'user'),
            ('project', 'internalnote', 'created_by'),
            ('project', 'reviewerinvitation', 'invited_by'),
            # Read receipts are personal state, not project correspondence.
            ('project', 'submissionmessageread', 'user'),
            # Only the submitting author can request reviewer access, and
            # authors are already blocked from deleting their account.
            ('project', 'revieweraccessrequest', 'requester'),
            ('events', 'eventapplication', 'user'),
            ('events', 'eventagreement', 'creator'),
            ('events', 'eventagreementsignature', 'user'),
            ('training', 'courseprogress', 'user'),
            ('notification', 'notification', 'recipient'),
            ('annotation', 'annotationcollection', 'created_by'),
            ('annotation', 'baselocation', 'created_by'),
            ('annotation', 'annotation', 'created_by'),
            ('challenge', 'challengeparticipant', 'user'),
            ('challenge', 'teaminvitation', 'invited_by'),
            ('oauth2_provider', 'accesstoken', 'user'),
            ('oauth2_provider', 'application', 'user'),
            ('oauth2_provider', 'devicegrant', 'user'),
            ('oauth2_provider', 'grant', 'user'),
            ('oauth2_provider', 'idtoken', 'user'),
            ('oauth2_provider', 'refreshtoken', 'user'),
        }

        known = CHECKED_RELATIONS | SAFE_TO_CASCADE

        cascade_relations = set()
        for rel in User._meta.related_objects:
            if rel.on_delete is db_models.CASCADE:
                key = (
                    rel.related_model._meta.app_label,
                    rel.related_model._meta.model_name,
                    rel.field.name,
                )
                cascade_relations.add(key)

        unknown = cascade_relations - known
        self.assertEqual(
            unknown, set(),
            f"New CASCADE relations to User not accounted for in "
            f"can_delete_account() or SAFE_TO_CASCADE: {unknown}. "
            f"Decide whether each should block deletion or is safe to "
            f"cascade, then add it to the appropriate set in this test.",
        )


class TestCredentialingProgress(TestCase):
    """Tests for the applicant's credentialing progress checklist."""

    def setUp(self):
        self.application = CredentialApplication.objects.get(
            user__username='george',
            status=CredentialApplication.Status.PENDING,
        )
        CredentialReview.objects.filter(application=self.application).delete()
        self.application.reference_contact_datetime = None
        self.application.reference_response_datetime = None
        self.application.save()

    def _steps(self, review_status=None, contacted=False):
        if review_status is not None:
            CredentialReview.objects.create(application=self.application, status=review_status)
        if contacted:
            self.application.reference_contact_datetime = timezone.now()
            self.application.save()
        self.application.refresh_from_db()
        return [(step['label'], step['complete']) for step in self.application.get_progress_steps()]

    def test_new_application(self):
        self.assertEqual(self._steps(), [
            ('Application submitted', True),
            ('Identity check', False),
            ('Reference contacted', False),
            ('Reference responded', False),
            ('Final review', False),
        ])

    def test_reference_contacted(self):
        self.assertEqual(self._steps(review_status=30, contacted=True), [
            ('Application submitted', True),
            ('Identity check', True),
            ('Reference contacted', True),
            ('Reference responded', False),
            ('Final review', False),
        ])

    def test_reference_responded(self):
        self.assertEqual(self._steps(review_status=40, contacted=True), [
            ('Application submitted', True),
            ('Identity check', True),
            ('Reference contacted', True),
            ('Reference responded', True),
            ('Final review', False),
        ])

    def test_reference_skipped(self):
        self.assertEqual(self._steps(review_status=40), [
            ('Application submitted', True),
            ('Identity check', True),
            ('Final review', False),
        ])

    def test_contact_before_review_reset(self):
        self.assertEqual(self._steps(contacted=True), [
            ('Application submitted', True),
            ('Identity check', False),
            ('Reference contacted', False),
            ('Reference responded', False),
            ('Final review', False),
        ])

    def test_checklist_shown_to_applicant(self):
        self.client.login(username='george', password='Tester11!')
        response = self.client.get(reverse('edit_credentialing'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Identity check')
        self.assertContains(response, 'Final review')


class TestCredentialApplicationDisplay(TestCase):
    """Tests for the admin-only parts of the credential application display."""

    def setUp(self):
        self.application = CredentialApplication.objects.get(user__username='admin')
        self.application.status = CredentialApplication.Status.REJECTED
        self.application.save()
        self.client.login(username='admin', password='Tester11!')

    def test_no_admin_form_on_own_applications_page(self):
        response = self.client.get(reverse('user_credential_applications'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="manage_credentialing"')

    def test_admin_form_on_console_page(self):
        response = self.client.get(
            reverse('view_credential_application', args=[self.application.slug]))
        self.assertContains(response, 'name="manage_credentialing"')
        self.assertNotContains(response, 'Reference Contact Date:')


class BackgroundTaskError(Exception):
    def __init__(self, task):
        self.task = task
        # Extract error details and store as __cause__ so that the
        # inner traceback(s) are displayed first, followed by the
        # outer traceback.
        args, kwargs = task.params()
        self.__cause__ = Exception(
            "error in background task:\n"
            f"  task_name = {task.task_name!r}\n"
            f"  args = {args!r}\n"
            f"  kwargs = {kwargs!r}\n\n"
            f"{task.last_error}"
        )

    def __str__(self):
        return f"Task failed: {self.task}"


class TestNewsletter(TestCase):
    """Tests for the newsletter subscription settings and unsubscribe links."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='reader', email='reader@example.com', password='Tester11!',
            is_active=True, first_names='Test', last_name='Reader',
        )
        self.primary = self.user.associated_emails.get(is_primary_email=True)
        self.secondary = AssociatedEmail.objects.create(
            user=self.user, email='reader@work.example.com', is_verified=True,
            verification_date=timezone.now())
        self.unverified = AssociatedEmail.objects.create(
            user=self.user, email='reader@pending.example.com', is_verified=False)
        self.url = reverse('edit_communications')

    def post_preferences(self, **data):
        self.client.login(username='reader', password='Tester11!')
        return self.client.post(self.url, data=data)

    def test_new_addresses_are_not_subscribed(self):
        self.assertFalse(AssociatedEmail.objects.filter(newsletter_subscribed=True).exists())

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)

    def test_page_lists_only_verified_addresses(self):
        self.client.login(username='reader', password='Tester11!')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        choices = list(response.context['form'].fields['newsletter_email'].queryset)
        self.assertEqual(choices, [self.primary, self.secondary])
        self.assertEqual(response.context['form'].fields['newsletter_email'].initial, self.primary)

    def test_subscribe_records_address_and_time(self):
        response = self.post_preferences(newsletter='on', newsletter_email=self.secondary.email)
        self.assertRedirects(response, self.url)
        self.secondary.refresh_from_db()
        self.primary.refresh_from_db()
        self.assertTrue(self.secondary.newsletter_subscribed)
        self.assertIsNotNone(self.secondary.newsletter_subscribed_at)
        self.assertFalse(self.primary.newsletter_subscribed)

    def test_resaving_keeps_original_subscription_time(self):
        self.post_preferences(newsletter='on', newsletter_email=self.primary.email)
        self.primary.refresh_from_db()
        first_subscribed_at = self.primary.newsletter_subscribed_at
        self.post_preferences(newsletter='on', newsletter_email=self.primary.email)
        self.primary.refresh_from_db()
        self.assertEqual(self.primary.newsletter_subscribed_at, first_subscribed_at)

    def test_switching_address_moves_subscription(self):
        self.post_preferences(newsletter='on', newsletter_email=self.primary.email)
        self.post_preferences(newsletter='on', newsletter_email=self.secondary.email)
        self.assertEqual(
            list(self.user.associated_emails.filter(newsletter_subscribed=True)), [self.secondary])

    def test_unchecking_unsubscribes(self):
        self.post_preferences(newsletter='on', newsletter_email=self.primary.email)
        self.post_preferences(newsletter_email=self.primary.email)
        self.primary.refresh_from_db()
        self.assertFalse(self.primary.newsletter_subscribed)
        # The time of the last consent is kept as a record
        self.assertIsNotNone(self.primary.newsletter_subscribed_at)

    def test_cannot_subscribe_unverified_address(self):
        response = self.post_preferences(newsletter='on', newsletter_email=self.unverified.email)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)
        self.unverified.refresh_from_db()
        self.assertFalse(self.unverified.newsletter_subscribed)

    def test_cannot_subscribe_another_users_address(self):
        other = User.objects.create_user(
            username='other', email='other@example.com', password='Tester11!',
            is_active=True, first_names='Other', last_name='User')
        response = self.post_preferences(newsletter='on', newsletter_email=other.email)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AssociatedEmail.objects.filter(newsletter_subscribed=True).exists())

    def test_unsubscribe_link_requires_post(self):
        self.primary.subscribe_to_newsletter()
        url = reverse('newsletter_unsubscribe', args=[self.primary.get_newsletter_unsubscribe_token()])

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.primary.refresh_from_db()
        self.assertTrue(self.primary.newsletter_subscribed)

        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.primary.refresh_from_db()
        self.assertFalse(self.primary.newsletter_subscribed)

    def test_unsubscribe_page_masks_address(self):
        self.primary.subscribe_to_newsletter()
        url = reverse('newsletter_unsubscribe', args=[self.primary.get_newsletter_unsubscribe_token()])
        for response in (self.client.get(url), self.client.post(url)):
            self.assertNotContains(response, self.primary.email)
            self.assertContains(response, 'r***@example.com')

    def test_database_allows_one_subscribed_address_per_user(self):
        self.primary.subscribe_to_newsletter()
        with self.assertRaises(IntegrityError), transaction.atomic():
            AssociatedEmail.objects.filter(pk=self.secondary.pk).update(newsletter_subscribed=True)
        # Unsubscribed addresses are not limited
        self.primary.unsubscribe_from_newsletter()
        self.secondary.unsubscribe_from_newsletter()
        self.assertEqual(self.user.associated_emails.filter(newsletter_subscribed=False).count(), 3)

    def test_unsubscribe_link_accepts_one_click_post_without_csrf(self):
        self.primary.subscribe_to_newsletter()
        url = reverse('newsletter_unsubscribe', args=[self.primary.get_newsletter_unsubscribe_token()])
        client = self.client_class(enforce_csrf_checks=True)
        response = client.post(url, data={'List-Unsubscribe': 'One-Click'})
        self.assertEqual(response.status_code, 200)
        self.primary.refresh_from_db()
        self.assertFalse(self.primary.newsletter_subscribed)

    def test_invalid_unsubscribe_token(self):
        self.primary.subscribe_to_newsletter()
        token = self.primary.get_newsletter_unsubscribe_token()
        response = self.client.post(reverse('newsletter_unsubscribe', args=[token + 'x']))
        self.assertEqual(response.status_code, 404)
        self.primary.refresh_from_db()
        self.assertTrue(self.primary.newsletter_subscribed)

    def test_unsubscribe_token_not_valid_for_re_added_address(self):
        self.secondary.subscribe_to_newsletter()
        token = self.secondary.get_newsletter_unsubscribe_token()
        address = self.secondary.email
        self.secondary.delete()
        new_record = AssociatedEmail.objects.create(
            user=self.user, email=address, is_verified=True, newsletter_subscribed=True)
        self.assertIsNone(AssociatedEmail.from_newsletter_unsubscribe_token(token))
        new_record.refresh_from_db()
        self.assertTrue(new_record.newsletter_subscribed)

    def test_unsubscribe_token_does_not_expose_address(self):
        token = self.primary.get_newsletter_unsubscribe_token()
        self.assertNotIn(self.primary.email, signing.b64_decode(token.split(':')[0].encode()).decode())
        self.assertEqual(AssociatedEmail.from_newsletter_unsubscribe_token(token), self.primary)

    def test_unsubscribe_token_invalid_after_address_changes(self):
        token = self.secondary.get_newsletter_unsubscribe_token()
        AssociatedEmail.objects.filter(pk=self.secondary.pk).update(email='changed@example.com')
        self.assertIsNone(AssociatedEmail.from_newsletter_unsubscribe_token(token))

    def test_page_without_verified_address(self):
        AssociatedEmail.objects.filter(user=self.user).update(is_verified=False)
        self.client.login(username='reader', password='Tester11!')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['has_verified_email'])
        self.assertContains(response, 'You need a verified email address to subscribe.')
        self.assertNotContains(response, 'Save Changes')

    def test_status_when_not_subscribed(self):
        self.client.login(username='reader', password='Tester11!')
        response = self.client.get(self.url)
        self.assertIsNone(response.context['subscribed_email'])
        self.assertContains(response, 'You are not subscribed to the newsletter.')

    def test_status_when_subscribed(self):
        self.secondary.subscribe_to_newsletter()
        self.secondary.refresh_from_db()
        self.client.login(username='reader', password='Tester11!')
        response = self.client.get(self.url)
        self.assertEqual(response.context['subscribed_email'], self.secondary)
        self.assertContains(response, f'You are subscribed at <strong>{self.secondary.email}</strong>')
        # The page shows the date in site time, so format it the same way
        self.assertContains(response, date_filter(timezone.localtime(self.secondary.newsletter_subscribed_at),
                                                  'j M Y'))
        self.assertNotContains(response, 'You are not subscribed')

    def test_communications_tab_shown(self):
        self.client.login(username='reader', password='Tester11!')
        response = self.client.get(reverse('edit_profile'))
        self.assertContains(response, f'href={self.url}')
