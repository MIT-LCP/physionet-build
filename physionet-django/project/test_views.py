import base64
from datetime import date, datetime, timedelta
from dateutil.relativedelta import relativedelta
import html.parser
import os
import urllib.parse
import uuid
from http import HTTPStatus
import json
from unittest import mock

import requests
from background_task.models import Task
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core import signing
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application
from physionet.settings.base import StorageTypes
from project.cloud.s3 import PROJECT_ZIP_FILE, public_s3_download_url
from project.models import (
    AccessLog,
    AccessPolicy,
    ActiveProject,
    Author,
    AuthorInvitation,
    CitingWork,
    CitingWorksRefresh,
    DataAccessRequest,
    DataAccessRequestReviewer,
    DUASignature,
    License,
    Log,
    PublishedAuthor,
    PublishedProject,
    PublishedPublication,
    ScholarData,
    StorageRequest,
    SubmissionStatus,
    UploadAgreement,
    AWS,
    AWSAccessPoint,
    AWSAccessPointUser,
)
from project import openalex
from project.authorization.access import can_access_project
from project.validators import validate_abstract_word_count
from user.enums import TrainingStatus
from user.models import Orcid, PersonalAccessToken, Training, TrainingType, User
from user.test_views import TestMixin, prevent_request_warnings
from project.views import ARCHIVE_VIEW_DAYS, _format_chart_data
from project.modelcomponents.activeproject import ArchiveConflictError

PROJECT_VIEWS = [
    'project_overview', 'project_authors', 'project_content',
    'project_access', 'project_discovery', 'project_ethics',
    'project_upload_agreement', 'project_files',
    'project_proofread', 'project_preview', 'project_submission'
]

def _basic_auth(username, password, encoding='UTF-8'):
    """
    Generate an HTTP Basic authorization header.
    """
    token = username + ':' + password
    token = base64.b64encode(token.encode(encoding)).decode()
    return 'Basic ' + token


def _parse_html_form_fields(content):
    """
    Parse HTML and return all form fields as a dictionary.

    Note that this currently only handles input and textarea elements,
    not other form elements such as select.  It also makes no
    distinction between multiple forms.
    """
    fields = {}

    class Parser(html.parser.HTMLParser):
        textarea = None

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'input' and 'name' in attrs:
                fields[attrs['name']] = attrs.get('value', '')
            elif tag == 'textarea' and 'name' in attrs:
                self.textarea = attrs['name']
                fields[self.textarea] = ''

        def handle_data(self, data):
            if self.textarea:
                fields[self.textarea] += data

        def handle_endtag(self, tag):
            if tag == 'textarea' and self.textarea:
                # As in browsers, a newline at the start is ignored
                if fields[self.textarea].startswith('\n'):
                    fields[self.textarea] = fields[self.textarea][1:]
                self.textarea = None

    Parser().feed(content)
    return fields


class TestAccessPresubmission(TestMixin):
    """
    Test that certain views or content in their various states can only
    be accessed by the appropriate users.

    Projects in presubmission state.

    """

    @prevent_request_warnings
    def test_visit_get(self):
        """
        Test visiting all project pages.

        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')

        # Visit all the views of the project, along with a file download
        # as submitting author
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        for view in PROJECT_VIEWS:
            response = self.client.get(reverse(view, args=(project.slug,)))
            self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('serve_active_project_file',
            args=(project.slug, 'notes/notes.txt')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('display_active_project_file',
            args=(project.slug, 'notes')))
        self.assertEqual(response.status_code, 302)
        response = self.client.get(reverse('display_active_project_file',
            args=(project.slug, 'notes/notes.txt')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('display_active_project_file',
            args=(project.slug, 'notes/notes.txt/fnord')))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse('display_active_project_file',
            args=(project.slug, 'fnord')))
        self.assertEqual(response.status_code, 404)

        # Visit as project coauthor
        self.client.login(username='aewj@mit.edu', password='Tester11!')
        for view in PROJECT_VIEWS:
            response = self.client.get(reverse(view, args=(project.slug,)))
            self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('serve_active_project_file',
            args=(project.slug, 'notes/notes.txt')))
        self.assertEqual(response.status_code, 200)

        # Visit as non-author
        self.client.login(username='george@mit.edu', password='Tester11!')
        for view in PROJECT_VIEWS:
            response = self.client.get(reverse(view, args=(project.slug,)))
            self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse('serve_active_project_file',
            args=(project.slug, 'notes/notes.txt')))
        self.assertEqual(response.status_code, 403)

        # Visit non-existent project
        for view in PROJECT_VIEWS:
            response = self.client.get(reverse(view, args=('fnord',)))
            self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse('serve_active_project_file',
            args=('fnord', 'notes/notes.txt')))
        self.assertEqual(response.status_code, 403)

    @prevent_request_warnings
    def test_project_authors(self):
        """
        Test project_authors post.

        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')

        # Non-submitting author
        self.client.login(username='aewj@mit.edu', password='Tester11!')
        # Not allowed to invite authors
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'invite_author':'', 'email':'admin@mit.edu'})
        self.assertFalse(AuthorInvitation.objects.filter(email='admin@mit.edu', project=project))
        # Change corresponding email as corresponding author.
        # Valid and invalid emails.
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'corresponding_email':'', 'associated_email':'aewj@mit.edu'})
        self.assertMessage(response, 25)
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'corresponding_email':'', 'associated_email':'rgmark@mit.edu'})
        self.assertMessage(response, 40)

        # Submitting author
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        # Invite author
        # Outstanding invitation
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'invite_author':'', 'email':'george@mit.edu'})
        self.assertMessage(response, 40)
        # Already an author
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'invite_author':'', 'email':'rgmark@mit.edu'})
        self.assertMessage(response, 40)
        # Non-author
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'invite_author':'', 'email':'admin@mit.edu'})
        self.assertMessage(response, 25)

        # Change corresponding email, but user is not corresponding author.
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'corresponding_email':'', 'associated_email':'rgmark@gmail.com'})
        self.assertEqual(project.authors.get(
            user=response.context['user']).corresponding_email.email,
            'rgmark@mit.edu')

        # Select corresponding author
        # Not a valid author
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'corresponding_author':'', 'author':999999})
        self.assertMessage(response, 40)
        # Valid author
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'corresponding_author':'', 'author':4})
        self.assertMessage(response, 25)
        self.assertEqual(project.corresponding_author().user.username, 'aewj')

        author = project.authors.get(user__username='rgmark')
        author.affiliations.all().delete()
        response = self.client.post(
            reverse('project_authors', args=(project.slug,)),
            data={
                'edit_affiliations': '',
                'affiliations-TOTAL_FORMS': '1',
                'affiliations-INITIAL_FORMS': '0',
                'affiliations-MIN_NUM_FORMS': '0',
                'affiliations-MAX_NUM_FORMS': '3',
                'affiliations-0-name': 'MIT',
                'affiliations-0-country': 'US',
            }
        )
        self.assertMessage(response, 25)
        affiliation = author.affiliations.get(name='MIT')
        self.assertEqual(affiliation.country, 'US')

    @prevent_request_warnings
    def test_project_access(self):
        """
        Post requests for project_access.
        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')

        # Submitting author
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        # Ensure valid license policy combination
        open_data_license = License.objects.filter(
            access_policy=AccessPolicy.OPEN, project_types__pk=0
        ).first()
        restricted_data_license = License.objects.filter(
            access_policy=AccessPolicy.RESTRICTED, project_types__pk=0
        ).first()
        software_license = License.objects.filter(project_types__pk=1).first()

        response = self.client.post(
            reverse('project_access', args=(project.slug,)),
            data={'access_policy': AccessPolicy.OPEN.value, 'license': open_data_license.id},
        )
        self.assertMessage(response, 25)

        response = self.client.post(
            reverse('project_access', args=(project.slug,)),
            data={'access_policy': AccessPolicy.OPEN.value, 'license': restricted_data_license.id},
        )
        self.assertMessage(response, 40)

        response = self.client.post(
            reverse('project_access', args=(project.slug,)),
            data={'access_policy': AccessPolicy.OPEN.value, 'license': software_license.id},
        )
        self.assertMessage(response, 40)

        # Non-submitting author is not allowed
        self.client.login(username='aewj@mit.edu', password='Tester11!')
        response = self.client.post(
            reverse('project_access', args=(project.slug,)),
            data={'access_policy': AccessPolicy.OPEN.value, 'license': open_data_license.id},
        )
        self.assertEqual(response.status_code, 403)

    @prevent_request_warnings
    def test_project_files(self):
        """
        Post requests for project_files.

        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        # Submitting author
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        # Create folder
        # Clashing item name
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'create_folder':'', 'folder_name':'D_ITEMS.csv.gz'})
        self.assertMessage(response, 40)
        # Valid new folder
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'create_folder':'', 'folder_name':'new-patients'})
        self.assertMessage(response, 25)
        # Invalid subdir (contains ..)
        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={'create_folder': '', 'subdir': 'new-patients/..',
                  'folder_name': 'blabla'})
        self.assertMessage(response, 40)
        # Invalid subdir (absolute path)
        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={'create_folder': '', 'subdir': project.file_root(),
                  'folder_name': 'blabla2'})
        self.assertMessage(response, 40)

        # Rename Item
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'rename_item':'', 'subdir':'', 'items':'new-patients',
                  'new_name':'updated-patients'})
        self.assertMessage(response, 25)
        self.assertTrue(os.path.isdir(os.path.join(project.file_root(), 'updated-patients')))

        # Move Items
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'move_items':'', 'subdir':'', 'items':['ICUSTAYS.csv.gz', 'PATIENTS.csv.gz'],
                  'destination_folder':'notes'})
        self.assertMessage(response, 25)
        self.assertTrue(os.path.isfile(os.path.join(project.file_root(), 'notes', 'ICUSTAYS.csv.gz')))
        self.assertTrue(os.path.isfile(os.path.join(project.file_root(), 'notes', 'PATIENTS.csv.gz')))

        # Delete Items
        # Invalid items
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'delete_items':'', 'subdir':'', 'items':['ICUSTAYS.csv.gz', 'PATIENTS.csv.gz']})
        self.assertMessage(response, 40)
        self.assertTrue(os.path.isfile(os.path.join(project.file_root(), 'notes', 'ICUSTAYS.csv.gz')))
        # Invalid subdir
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'delete_items': '', 'subdir': os.path.join(project.file_root(), 'notes'),
                  'items': ['ICUSTAYS.csv.gz', 'PATIENTS.csv.gz']})
        self.assertMessage(response, 40)
        self.assertTrue(os.path.isfile(os.path.join(project.file_root(), 'notes', 'ICUSTAYS.csv.gz')))
        self.assertTrue(os.path.isfile(os.path.join(project.file_root(), 'notes', 'PATIENTS.csv.gz')))
        # Existing items
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'delete_items':'', 'subdir':'notes', 'items':['ICUSTAYS.csv.gz', 'PATIENTS.csv.gz']})
        self.assertMessage(response, 25)
        self.assertFalse(os.path.isfile(os.path.join(project.file_root(), 'notes', 'ICUSTAYS.csv.gz')))
        self.assertFalse(os.path.isfile(os.path.join(project.file_root(), 'notes', 'PATIENTS.csv.gz')))

        # Upload file. Use same file content already existing.
        project.refresh_from_db()
        timestamp = project.modified_datetime
        with open(os.path.join(project.file_root(), 'D_ITEMS.csv.gz'), 'rb') as f:
            response = self.client.post(reverse(
                'project_files', args=(project.slug,)),
                data={'upload_files':'', 'subdir':'notes',
                      'file_field':SimpleUploadedFile(f.name, f.read())})
        self.assertMessage(response, 25)

        with open(os.path.join(project.file_root(), 'D_ITEMS.csv.gz'), 'rb') as f:
            f1 = f.read()
        with open(os.path.join(project.file_root(), 'notes', 'D_ITEMS.csv.gz'), 'rb') as f:
            f2 = f.read()
        self.assertEqual(f1, f2)

        project.refresh_from_db()
        self.assertGreater(project.modified_datetime, timestamp)

        # Invalid subdir
        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={'upload_files': '', 'subdir': project.file_root(),
                  'file_field': SimpleUploadedFile('blabla3', b'')})
        self.assertMessage(response, 40)
        self.assertFalse(os.path.isfile(os.path.join(project.file_root(), 'blabla3')))

        # Non-submitting author cannot post
        self.client.login(username='aewj@mit.edu', password='Tester11!')
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'create_folder':'', 'folder_name':'new-folder-valid'})
        self.assertEqual(response.status_code, 403)

    def test_project_file_upload(self):
        """
        Additional test cases for project_files.
        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        # Set a small storage allowance
        project.core_project.storage_allowance = project.storage_used() + 50000
        project.core_project.save()

        # Upload multiple files
        self.client.post(reverse('project_files', args=(project.slug,)), data={
            'upload_files': '', 'subdir': '',
            'file_field': (
                SimpleUploadedFile('t1', b'x'),
                SimpleUploadedFile('t2', b'x'),
            )
        })
        self.assertTrue(os.path.exists(os.path.join(project.file_root(), 't1')))
        self.assertTrue(os.path.exists(os.path.join(project.file_root(), 't2')))

        # Upload a file with an invalid name
        self.client.post(reverse('project_files', args=(project.slug,)), data={
            'upload_files': '', 'subdir': '',
            'file_field': (
                SimpleUploadedFile('\n', b'x'),
            )
        })
        self.assertFalse(os.path.exists(os.path.join(project.file_root(), '\n')))

        # Upload files whose combined size exceeds allowance
        self.client.post(reverse('project_files', args=(project.slug,)), data={
            'upload_files': '', 'subdir': '',
            'file_field': (
                SimpleUploadedFile('t3', b'x' * 30000),
                SimpleUploadedFile('t4', b'x' * 30000),
            )
        })
        self.assertFalse(os.path.exists(os.path.join(project.file_root(), 't3')))
        self.assertFalse(os.path.exists(os.path.join(project.file_root(), 't4')))

    @prevent_request_warnings
    @override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=20)
    def test_project_files_many_items(self):
        """
        Selections larger than DATA_UPLOAD_MAX_NUMBER_FIELDS can be moved and
        deleted when sent as a single JSON-encoded `items_json` field.
        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        url = reverse('project_files', args=(project.slug,))

        bulk_dir = os.path.join(project.file_root(), 'bulk')
        os.mkdir(bulk_dir)
        os.mkdir(os.path.join(bulk_dir, 'dest'))
        names = ['f{:03d}'.format(i) for i in range(50)]
        for name in names:
            open(os.path.join(bulk_dir, name), 'w').close()

        # One field per item exceeds the limit and gets an explanatory 400
        response = self.client.post(url, data={'delete_items': '', 'subdir': 'bulk', 'items': names})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'too many items', status_code=400)
        self.assertTrue(os.path.isfile(os.path.join(bulk_dir, 'f000')))

        # Invalid selections are rejected, for both delete and move
        invalid_selections = ['[not json', '{"a": 1}', '[1, null]', '[' * 100000 + ']' * 100000]
        for items_json in invalid_selections:
            response = self.client.post(url, data={
                'delete_items': '', 'subdir': 'bulk', 'items_json': items_json})
            self.assertMessage(response, 40)
            response = self.client.post(url, data={
                'move_items': '', 'subdir': 'bulk', 'destination_folder': 'dest', 'items_json': items_json})
            self.assertMessage(response, 40)
        self.assertTrue(os.path.isfile(os.path.join(bulk_dir, 'f000')))

        # Invalid item names inside the JSON list are still validated
        response = self.client.post(url, data={
            'delete_items': '', 'subdir': 'bulk', 'items_json': json.dumps(['../f000'])})
        self.assertMessage(response, 40)
        self.assertTrue(os.path.isfile(os.path.join(bulk_dir, 'f000')))

        # Move more items than the field limit in a single field
        moved, deleted = names[:25], names[25:]
        response = self.client.post(url, data={
            'move_items': '', 'subdir': 'bulk', 'destination_folder': 'dest',
            'items_json': json.dumps(moved)})
        self.assertMessage(response, 25)
        for name in moved:
            self.assertTrue(os.path.isfile(os.path.join(bulk_dir, 'dest', name)))

        # Delete more items than the field limit in a single field
        response = self.client.post(url, data={
            'delete_items': '', 'subdir': 'bulk', 'items_json': json.dumps(deleted + ['dest'])})
        self.assertMessage(response, 25)
        self.assertEqual(os.listdir(bulk_dir), [])


class TestProjectCreation(TestMixin):
    """
    Test that we can create new projects and new versions.
    """

    def test_new_project(self):
        """
        Test that we can create a new project from scratch.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        # Create project
        response = self.client.post(
            reverse('create_project'),
            data={
                'resource_type': 0,
                'title': 'Neuro-Electric Widget Database',
                'abstract': '<p>Test</p>',
            })
        self.assertEqual(response.status_code, 302)
        project = ActiveProject.objects.get(
            title='Neuro-Electric Widget Database')
        self.assertEqual(response['Location'],
                         reverse('project_overview', args=(project.slug,)))

        # Load overview page
        response = self.client.get(
            reverse('project_overview', args=(project.slug,)))
        self.assertEqual(response.status_code, 200)

        # Create an upload agreement for the new project so file uploads work
        submitting_author = project.authors.get(is_submitting=True)
        UploadAgreement.objects.create(
            author=submitting_author,
            accepted=True,
            no_human_subjects=True
        )

        # Upload a file
        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={
                'upload_files': '',
                'subdir': '',
                'file_field': SimpleUploadedFile('asdf', b'hello world'),
            })
        self.assertEqual(response.status_code, 200)
        with open(os.path.join(project.file_root(), 'asdf')) as f:
            self.assertEqual(f.read(), 'hello world')

    def test_new_version(self):
        """
        Test that we can create a new version of a published project.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        oldproject = PublishedProject.objects.get(
            title='Demo eICU Collaborative Research Database')
        oldproject.references.create(description='A dataset.', doi='10.13026/C2XW26', order=99)
        PublishedProject.objects.filter(pk=oldproject.pk).update(
            background=oldproject.background + '<p>Tables [1, 2] and a dataset [3]. Not [9].</p>')
        old_references = list(oldproject.references.order_by('order', 'id'))
        response = self.client.post(
            reverse('new_project_version', args=(oldproject.slug,)),
            data={
                'version': '3.0.0',
            })
        self.assertEqual(response.status_code, 302)
        newproject = ActiveProject.objects.get(
            title='Demo eICU Collaborative Research Database')
        self.assertEqual(response['Location'],
                         reverse('project_overview', args=(newproject.slug,)))

        # Check that attributes are copied correctly
        self.assertEqual(newproject.abstract, oldproject.abstract)
        self.assertEqual(newproject.core_project, oldproject.core_project)
        self.assertEqual(newproject.access_policy, oldproject.access_policy)
        self.assertEqual(newproject.version, '3.0.0')
        self.assertEqual(
            [(f.funder_name, f.funder_identifier, f.award_number)
             for f in newproject.funding.all()],
            [(f.funder_name, f.funder_identifier, f.award_number)
             for f in oldproject.funding.all()])
        self.assertTrue(newproject.funding.exists())
        self.assertEqual(newproject.references.get(description='A dataset.').doi, '10.13026/C2XW26')
        # The references are given keys, made from the citations since
        # the published references have none. Numbered citations are left
        # for the authors to change, since they can't be told apart from
        # other numbers in brackets.
        new_references = list(newproject.references.order_by('order'))
        self.assertEqual([r.description for r in new_references],
                         [r.description for r in old_references])
        keys = [r.key for r in new_references]
        self.assertEqual(len(set(keys)), 3)
        self.assertTrue(all(keys))
        self.assertIn('<p>Tables [1, 2] and a dataset [3]. Not [9].</p>', newproject.background)

        # Load overview page
        response = self.client.get(
            reverse('project_overview', args=(newproject.slug,)))
        self.assertEqual(response.status_code, 200)

        # Existing files should be hard-linked
        oldpath = os.path.join(oldproject.file_root(), 'admissions.csv')
        newpath = os.path.join(newproject.file_root(), 'admissions.csv')
        self.assertTrue(os.path.samefile(oldpath, newpath))

        # SHA256SUMS.txt should not be linked
        oldpath = os.path.join(oldproject.file_root(), 'SHA256SUMS.txt')
        newpath = os.path.join(newproject.file_root(), 'SHA256SUMS.txt')
        self.assertTrue(os.path.exists(oldpath))
        self.assertFalse(os.path.exists(newpath))

        # Test quota functions: published files should not be counted
        # by active project quota - so deleting a file shouldn't
        # affect inodes_used
        quota = newproject.quota_manager()
        num_inodes = quota.inodes_used
        newpath = os.path.join(newproject.file_root(), 'admissions.csv')
        os.unlink(newpath)
        quota.refresh()
        self.assertEqual(quota.inodes_used, num_inodes)

        # Uploading a new file should be counted by active project quota
        num_inodes = quota.inodes_used
        num_bytes = quota.bytes_used
        with open(newpath, 'w') as f:
            f.write('hello world')
        quota.refresh()
        self.assertEqual(quota.inodes_used, num_inodes + 1)
        self.assertGreater(quota.bytes_used, num_bytes)

    def test_abstract_length(self):
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        abstract_text = " ".join(["word"] * 250)

        # Create project
        response = self.client.post(
            reverse('create_project'),
            data={
                'resource_type': 0,
                'title': 'Neuro-Electric Widget Database',
                'abstract': abstract_text,
            })
        self.assertEqual(response.status_code, 302)

    def test_create_abstract_limit_exceeded(self):
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        abstract_text = " ".join(["word"] * 251)

        # Create project
        response = self.client.post(
            reverse('create_project'),
            data={
                'resource_type': 0,
                'title': 'Neuro-Electric Widget Database',
                'abstract': abstract_text,
            })
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertIn('abstract', form.errors)
        self.assertIn('no more than 250 words', str(form.errors['abstract']))
        self.assertIn('251', str(form.errors['abstract']))


@override_settings(UPLOAD_AGREEMENT_START_DATE=None)
class TestUploadAgreement(TestMixin):
    """
    Test the upload agreement requirement for file uploads.
    """

    def test_upload_blocked_without_agreement(self):
        """
        Upload should be rejected with a specific message if the
        submitting author has no agreement.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        # Ensure no agreement exists
        UploadAgreement.objects.filter(
            author=project.submitting_author()
        ).delete()

        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={
                'upload_files': '',
                'subdir': '',
                'file_field': SimpleUploadedFile('testfile.txt', b'test'),
            })
        self.assertContains(response, 'You must accept the upload agreement')
        self.assertFalse(
            os.path.exists(os.path.join(project.file_root(), 'testfile.txt'))
        )

    def test_upload_allowed_with_agreement(self):
        """
        Upload should succeed when the submitting author has accepted.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        UploadAgreement.objects.update_or_create(
            author=project.submitting_author(),
            defaults={'accepted': True, 'no_human_subjects': True},
        )

        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={
                'upload_files': '',
                'subdir': '',
                'file_field': SimpleUploadedFile('testfile.txt', b'test'),
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            os.path.exists(os.path.join(project.file_root(), 'testfile.txt'))
        )

    def test_warning_shown_for_submitting_author(self):
        """
        Submitting author should see the upload agreement warning when
        no agreement exists.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        UploadAgreement.objects.filter(
            author=project.submitting_author()
        ).delete()

        response = self.client.get(
            reverse('project_files', args=(project.slug,)))
        self.assertContains(response, 'Upload Agreement Required!')

    def test_non_submitting_author_no_warning(self):
        """
        Non-submitting authors should not see the upload agreement warning.
        """
        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')

        # Ensure no agreement exists
        UploadAgreement.objects.filter(
            author=project.submitting_author()
        ).delete()

        # Login as non-submitting coauthor
        self.client.login(username='aewj@mit.edu', password='Tester11!')
        response = self.client.get(
            reverse('project_files', args=(project.slug,)))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Upload Agreement Required!')

    def test_agreement_form_requires_checkbox(self):
        """
        Submitting the agreement form with no checkboxes selected should
        show a validation error.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        author = project.submitting_author()

        # Remove any existing agreement
        UploadAgreement.objects.filter(author=author).delete()

        response = self.client.post(
            reverse('project_upload_agreement', args=(project.slug,)),
            data={})
        self.assertContains(response, 'Please select at least one option')
        self.assertFalse(
            UploadAgreement.objects.filter(author=author).exists()
        )

    def test_editor_can_upload_during_copyedit(self):
        """
        The handling editor should be able to upload files during
        copyediting, without needing an upload agreement.
        """
        from project.modelcomponents.submission import CopyeditLog

        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        editor = User.objects.get(username='admin')

        # Set up project for copyediting
        project.submission_status = SubmissionStatus.NEEDS_COPYEDIT
        project.editor = editor
        project.save()

        CopyeditLog.objects.create(
            content_type=ContentType.objects.get_for_model(ActiveProject),
            object_id=project.pk,
        )

        self.client.login(username='admin@mit.edu', password='Tester11!')
        response = self.client.get(
            reverse('copyedit_submission', args=(project.slug,)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-target="#upload-files-modal"')

    @override_settings(UPLOAD_AGREEMENT_START_DATE=timezone.now() + timedelta(days=1))
    def test_project_exempt_before_start_date(self):
        """
        Projects created before UPLOAD_AGREEMENT_START_DATE should be
        exempt from the upload agreement requirement.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        # Ensure no agreement exists
        UploadAgreement.objects.filter(
            author=project.submitting_author()
        ).delete()

        # Project was created in the past, start date is in the future
        self.assertTrue(project.upload_agreement_accepted())

        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={
                'upload_files': '',
                'subdir': '',
                'file_field': SimpleUploadedFile('testfile.txt', b'test'),
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            os.path.exists(os.path.join(project.file_root(), 'testfile.txt'))
        )

    @override_settings(UPLOAD_AGREEMENT_START_DATE=timezone.make_aware(
        timezone.datetime(2000, 1, 1)))
    def test_project_not_exempt_after_start_date(self):
        """
        Projects created after UPLOAD_AGREEMENT_START_DATE should
        require the upload agreement.
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        # Ensure no agreement exists
        UploadAgreement.objects.filter(
            author=project.submitting_author()
        ).delete()

        # Project was created after the start date
        self.assertFalse(project.upload_agreement_accepted())

        response = self.client.post(
            reverse('project_files', args=(project.slug,)),
            data={
                'upload_files': '',
                'subdir': '',
                'file_field': SimpleUploadedFile('testfile.txt', b'test'),
            })
        self.assertContains(response, 'You must accept the upload agreement')

    def test_check_integrity_requires_agreement(self):
        """
        check_integrity should report an error when the upload
        agreement has not been accepted.
        """
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        UploadAgreement.objects.filter(
            author=project.submitting_author()
        ).delete()

        project.check_integrity()
        self.assertIn(
            'You must accept the upload agreement before submitting.',
            project.integrity_errors
        )


class TestProjectIntegrityWarnings(TestMixin):
    def test_check_integrity_names_fields_with_copyedit_warnings(self):
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        UploadAgreement.objects.update_or_create(
            author=project.submitting_author(),
            defaults={'accepted': True, 'no_human_subjects': True},
        )
        ActiveProject.objects.filter(id=project.id).update(
            abstract='<div>Text</div>',
            methods=(
                '<table><tbody><tr><td><strong>Heading</strong></td></tr>'
                '<tr><td>Content</td></tr></tbody></table>'
            ),
        )

        response = self.client.get(reverse('check_integrity', args=(project.slug,)))

        self.assertTrue(response.json()['passes_checks'])
        self.assertIn(
            'The following fields contain div elements: Abstract.',
            response.json()['integrity_warnings'],
        )
        self.assertIn(
            'The following fields have a table whose first row appears to be a header: Methods.',
            response.json()['integrity_warnings'],
        )

    def test_check_integrity_reports_nonblocking_file_warnings(self):
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        UploadAgreement.objects.update_or_create(
            author=project.submitting_author(),
            defaults={'accepted': True, 'no_human_subjects': True},
        )

        cases = (
            (
                {
                    'entries': [{'path': 'data/model.PKL'}],
                    'truncated': False,
                },
                'This project contains files in formats that are typically '
                'not published: .pkl.',
            ),
            (
                {'entries': [], 'truncated': False},
                'This project has no files.',
            ),
            (
                {
                    'entries': [{'path': 'data/records.PKL.GZ'}],
                    'truncated': False
                },
                'This project contains files in formats that are typically '
                'not published: .pkl.gz.',
            ),
            (
                {
                    'entries': [{'path': 'model.JOBLIB'}],
                    'truncated': False
                },
                'This project contains files in formats that are typically '
                'not published: .joblib.',
            ),
        )
        for manifest, warning in cases:
            with self.subTest(manifest=manifest), mock.patch.object(
                    ActiveProject, 'submission_file_manifest',
                    return_value=manifest):
                response = self.client.get(
                    reverse('check_integrity', args=(project.slug,)))

            self.assertTrue(response.json()['passes_checks'])
            self.assertIn(warning, response.json()['integrity_warnings'])


class TestProjectEditing(TestCase):
    """
    Tests for the submitting author to edit the project information.
    """

    AUTHOR = 'rgmark@mit.edu'
    PASSWORD = 'Tester11!'
    PROJECT_TITLE = 'MIT-BIH Arrhythmia Database'

    def test_content(self):
        """
        Test editing the project page content.
        """
        self.client.login(username=self.AUTHOR, password=self.PASSWORD)

        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        self.assertTrue(project.is_submittable())

        content_url = reverse('project_content', args=(project.slug,))
        response = self.client.get(content_url)
        self.assertEqual(response.status_code, 200)

        # Test post with existing data
        # (abstract, background, content_description, etc.)
        data = {
            'project-reference-content_type-object_id-TOTAL_FORMS': '0',
            'project-reference-content_type-object_id-INITIAL_FORMS': '0',
            'project-reference-content_type-object_id-MIN_NUM_FORMS': '0',
            'project-reference-content_type-object_id-MAX_NUM_FORMS': '0',
            'title': project.title,
        }
        for section in project.content_sections():
            data[section.field_name] = section.body

        response = self.client.post(content_url, data=data)
        self.assertEqual(response.status_code, 200)

        project.refresh_from_db()
        timestamp = project.modified_datetime

        # Post some HTML, and verify that forbidden tags/attributes
        # are removed
        input_html = """
        <p>
        Example text with <em>emphasis</em>, <code>sample code</code>,
        <a href="https://physionet.org">links</a>,
        <math><mi>&#960;</mi><mo>=</mo>
        <mfrac><mn>22</mn><mn>7</mn></mfrac></math>,
        some ambiguous characters & < >,
        non-breaking&nbsp;spaces,&nbsp;&nbsp;
        <form>invalid tags</form>,
        <span onclick="evil()">invalid attributes</span>,
        <img src="http://testserver/foo.jpg" alt="full URL to image">,
        <img src="/foo.jpg" alt="partial URL to image">,
        <img src="https://example.com/foo.jpg" alt="cross-domain">
        </p>
        """

        expected_html = """
        <p>
        Example text with <em>emphasis</em>, <code>sample code</code>,
        <a href="https://physionet.org">links</a>,
        <math><mi>&#960;</mi><mo>=</mo>
        <mfrac><mn>22</mn><mn>7</mn></mfrac></math>,
        some ambiguous characters &amp; &lt; &gt;,
        non-breaking spaces,
        &lt;form&gt;invalid tags&lt;/form&gt;,
        invalid attributes,
        <img src="/foo.jpg" alt="full URL to image">,
        <img src="/foo.jpg" alt="partial URL to image">,
        <img alt="cross-domain">
        </p>
        """

        data['background'] = input_html
        response = self.client.post(content_url, data=data)
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertHTMLEqual(project.background, expected_html)
        self.assertNotIn('<span', project.background)
        self.assertNotIn('&nbsp;', project.background)
        self.assertNotIn('<span', response.context['description_form']['background'].value())
        self.assertNotIn('&nbsp;', response.context['description_form']['background'].value())
        self.assertGreater(project.modified_datetime, timestamp)

        # Post some blank text in a required field and verify that the
        # project cannot be submitted
        self.assertTrue(project.is_submittable())
        data['background'] = '<p>&nbsp;</p>'
        response = self.client.post(content_url, data=data)
        self.assertEqual(response.status_code, 200)
        project.refresh_from_db()
        self.assertFalse(project.is_submittable())

    def test_reference_order(self):
        """
        Test handling of references with invalid order.
        """
        self.client.login(username=self.AUTHOR, password=self.PASSWORD)

        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        self.assertEqual(project.references.count(), 0)
        self.assertTrue(project.is_submittable())

        # References with distinct order values are okay.
        ref1 = project.references.create(description="asdf", order=1)
        ref2 = project.references.create(description="ghjk", order=2)
        self.assertTrue(project.is_submittable())

        # Same order value for two references is an error.
        ref1.order = 2
        ref1.save()
        self.assertFalse(project.is_submittable())

        # Order value of None is an error.
        ref2.order = None
        ref2.save()
        self.assertFalse(project.is_submittable())

        content_url = reverse('project_content', args=(project.slug,))
        response = self.client.get(content_url)
        data = _parse_html_form_fields(response.content.decode())

        # Try submitting form without confirm_reference_order.
        # Existing order values should be unchanged.
        data.pop('confirm_reference_order', None)
        response = self.client.post(content_url, data=data)
        ref1.refresh_from_db()
        self.assertEqual(ref1.order, 2)
        ref2.refresh_from_db()
        self.assertEqual(ref2.order, None)
        self.assertFalse(project.is_submittable())

        # Try submitting form with confirm_reference_order.
        # Order values should be unique.
        data['confirm_reference_order'] = '1'
        response = self.client.post(content_url, data=data)
        ref1.refresh_from_db()
        self.assertEqual(ref1.order, 1)
        ref2.refresh_from_db()
        self.assertEqual(ref2.order, 2)
        self.assertTrue(project.is_submittable())

    def test_abstract_word_limit(self):
        """
        Test that abstract word limit works properly
        """

        abstract_text = " ".join(["word"] * 250)

        self.client.login(username=self.AUTHOR, password=self.PASSWORD)
        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        content_url = reverse('project_content', args=(project.slug,))

        data = {
            'project-reference-content_type-object_id-TOTAL_FORMS': '0',
            'project-reference-content_type-object_id-INITIAL_FORMS': '0',
            'project-reference-content_type-object_id-MIN_NUM_FORMS': '0',
            'project-reference-content_type-object_id-MAX_NUM_FORMS': '0',
            'title': project.title,
        }
        for section in project.content_sections():
            data[section.field_name] = section.body

        data['abstract'] = "<p>" + abstract_text + "</p>"
        response = self.client.post(content_url, data=data)

        form = response.context['form']
        self.assertFalse(form.errors)
        project.refresh_from_db()
        self.assertIn(abstract_text, project.abstract)

    def test_abstract_word_limit_exceeds(self):
        """
        Test that abstract rejects more than 250 words
        """
        abstract_test = " ".join(["word"] * 251)  # 251 words, should fail

        self.client.login(username=self.AUTHOR, password=self.PASSWORD)
        project = ActiveProject.objects.get(title=self.PROJECT_TITLE)
        content_url = reverse('project_content', args=(project.slug,))

        data = {
            'project-reference-content_type-object_id-TOTAL_FORMS': '0',
            'project-reference-content_type-object_id-INITIAL_FORMS': '0',
            'project-reference-content_type-object_id-MIN_NUM_FORMS': '0',
            'project-reference-content_type-object_id-MAX_NUM_FORMS': '0',
            'title': project.title,
        }
        for section in project.content_sections():
            data[section.field_name] = section.body

        data['abstract'] = "<p>" + abstract_test + "</p>"
        response = self.client.post(content_url, data=data)

        form = response.context['form']
        self.assertIn('abstract', form.errors)
        self.assertIn('no more than 250 words', str(form.errors['abstract']))
        self.assertIn('251', str(form.errors['abstract']))

    def test_abstract_word_count_with_html_tags(self):
        """Test that words separated only by HTML tags are counted correctly"""

        # Test case 1: Adjacent tags should not merge words
        html_with_tags = "<p>one</p><p>two</p>"
        word_count = validate_abstract_word_count(html_with_tags)
        self.assertEqual(word_count, 2)

        # Test case 2: Multiple nested tags
        html_nested = "<div><p>hello</p><span>world</span></div>"
        word_count = validate_abstract_word_count(html_nested)
        self.assertEqual(word_count, 2)


class TestProjectTransfer(TestCase):
    """
    Tests that submitting author status can be transferred to a co-author
    """
    AUTHOR_EMAIL = 'rgmark@mit.edu'
    COAUTHOR_EMAIL = 'aewj@mit.edu'
    PASSWORD = 'Tester11!'
    PROJECT_SLUG = 'T108xFtYkRAxiRiuOLEJ'

    def setUp(self):
        self.client.login(username=self.AUTHOR_EMAIL, password=self.PASSWORD)
        self.project = ActiveProject.objects.get(slug=self.PROJECT_SLUG)
        self.submitting_author = self.project.authors.filter(is_submitting=True).first()
        self.coauthor = self.project.authors.filter(is_submitting=False).first()

    def test_transfer_author(self):
        """
        Test that an activate project can be transferred to a co-author.
        """
        self.assertEqual(self.submitting_author.user.email, self.AUTHOR_EMAIL)
        self.assertEqual(self.coauthor.user.email, self.COAUTHOR_EMAIL)

        response = self.client.post(
            reverse('project_authors', args=(self.project.slug,)),
            data={
                'transfer_author': self.coauthor.user.id,
            })

        # Check if redirect happens, implying successful transfer
        self.assertEqual(response.status_code, 302)

        # Fetch the updated project data
        updated_project = ActiveProject.objects.get(slug=self.PROJECT_SLUG)

        # Verify that the author has been transferred
        self.assertFalse(updated_project.authors.get(user=self.submitting_author.user).is_submitting)
        self.assertTrue(updated_project.authors.get(user=self.coauthor.user).is_submitting)


class TestAccessPublished(TestMixin):
    """
    Test that certain views or content in their various states can only
    be accessed by the appropriate users.

    Published projects.

    """
    def test_author_orcid_icon(self):
        """
        Authors with a linked ORCID iD get an icon linking to their record.
        """
        project = PublishedProject.objects.filter(access_policy=AccessPolicy.OPEN).first()
        authors = list(project.authors.order_by('display_order'))
        url = reverse('published_project', args=(project.slug, project.version))

        Orcid.objects.filter(user__in=[a.user for a in authors]).delete()
        response = self.client.get(url)
        self.assertNotContains(response, 'class="author-orcid"')

        orcid_id = '0000-0002-1825-0097'
        Orcid.objects.create(user=authors[0].user, orcid_id=orcid_id)
        response = self.client.get(url)
        self.assertContains(response, 'class="author-orcid"', count=1)
        self.assertContains(response, f'href="{settings.ORCID_DOMAIN}/{orcid_id}"')

    def test_pending_training_requirements(self):
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        user = User.objects.get(email='rgmark@mit.edu')
        reviewed_training = TrainingType.objects.create(name='Reviewed training')
        outstanding_training = TrainingType.objects.create(name='Outstanding training')
        project.required_trainings.set([reviewed_training, outstanding_training])
        Training.objects.create(
            user=user,
            slug='reviewed-training',
            training_type=reviewed_training,
            status=TrainingStatus.REVIEW,
            reviewer_comments='',
        )
        self.client.login(username=user.username, password='Tester11!')

        response = self.client.get(reverse('published_project', args=(project.slug, project.version)))

        self.assertContains(response, reviewed_training.name)
        self.assertContains(response, outstanding_training.name)
        self.assertNotContains(response, 'Your training report is under review.')

    def test_all_trainings_under_review(self):
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        user = User.objects.get(email='rgmark@mit.edu')
        first_training = TrainingType.objects.create(name='First training')
        second_training = TrainingType.objects.create(name='Second training')
        project.required_trainings.set([first_training, second_training])
        Training.objects.create(
            user=user,
            slug='first-training',
            training_type=first_training,
            status=TrainingStatus.REVIEW,
            reviewer_comments='',
        )
        Training.objects.create(
            user=user,
            slug='second-training',
            training_type=second_training,
            status=TrainingStatus.REVIEW,
            reviewer_comments='',
        )
        self.client.login(username=user.username, password='Tester11!')

        response = self.client.get(reverse('published_project', args=(project.slug, project.version)))

        self.assertContains(response, 'Your training report is under review.')
        self.assertContains(response, f'check its status on the <a href="{reverse("edit_training")}">Training</a>')

    def test_each_required_training_type_must_be_completed(self):
        """
        Several valid trainings of one type do not stand in for another required type.
        """
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        user = User.objects.get(email='rgmark@mit.edu')
        first_training = TrainingType.objects.create(name='First required training')
        second_training = TrainingType.objects.create(name='Second required training')
        project.required_trainings.set([first_training, second_training])
        DUASignature.objects.create(project=project, user=user)

        def complete(training_type, slug):
            Training.objects.create(
                user=user, slug=slug, training_type=training_type,
                status=TrainingStatus.ACCEPTED, process_datetime=timezone.now(),
                reviewer_comments='',
            )

        complete(first_training, 'first-training-1')
        complete(first_training, 'first-training-2')
        self.assertFalse(can_access_project(project, user))
        self.client.login(username=user.username, password='Tester11!')
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 403)

        complete(second_training, 'second-training-1')
        self.assertTrue(can_access_project(project, user))
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 200)

    @override_settings(SHOW_PHYSIONET_PACKAGE_DOWNLOAD=True)
    @prevent_request_warnings
    def test_credentialed(self):
        """
        Test access to a credentialed project, including dua signing.
        """
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')

        # Public user. Anyone can access landing page.
        response = self.client.get(reverse('published_project',
            args=(project.slug, project.version)))
        self.assertEqual(response.status_code, 200)
        # Cannot access files
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse(
            'display_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse(
            'published_project_subdir',
            args=(project.slug, project.version, 'timeseries')))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse(
            'published_project_subdir',
            args=(project.slug, project.version, 'fnord')))
        self.assertEqual(response.status_code, 403)

        # Non-credentialed user
        self.client.login(username='admin@mit.edu', password='Tester11!')
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse(
            'published_project_subdir',
            args=(project.slug, project.version, 'timeseries')))
        self.assertEqual(response.status_code, 403)

        # Credentialed user that has not signed dua
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse(
            'published_project_subdir',
            args=(project.slug, project.version, 'timeseries')))
        self.assertEqual(response.status_code, 403)

        # Sign the dua and get file again
        response = self.client.post(reverse('sign_dua',
            args=(project.slug, project.version,)),
            data={'agree': '', 'initials': 'RGM'})
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse(
            'display_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'admissions.csv')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse(
            'published_project', args=(project.slug, project.version)))
        self.assertContains(
            response,
            'physionet download {} --version {} --username {}'.format(
                project.slug, project.version, 'rgmark'))
        response = self.client.get(reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'fnord.txt')))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse(
            'published_project_subdir',
            args=(project.slug, project.version, 'timeseries')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse(
            'published_project_subdir',
            args=(project.slug, project.version, 'fnord')))
        self.assertEqual(response.status_code, 404)

        # The Python package uses its own user agent for HTTP Basic auth.
        client_agent = 'PhysioNet-Python-Client/1.0'
        manifest_url = reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'SHA256SUMS.txt'))
        file_url = reverse(
            'serve_published_project_file',
            args=(project.slug, project.version, 'admissions.csv'))
        self.client.logout()
        response = self.client.get(
            manifest_url, secure=True, HTTP_USER_AGENT=client_agent)
        self.assertEqual(response.status_code, 401)
        response = self.client.get(
            manifest_url, secure=True, HTTP_USER_AGENT=client_agent,
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'badpassword'))
        self.assertEqual(response.status_code, 401)
        response = self.client.get(
            manifest_url, secure=True, HTTP_USER_AGENT=client_agent,
            HTTP_AUTHORIZATION=_basic_auth('admin@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 403)
        self.client.logout()
        for url in (manifest_url, file_url):
            response = self.client.get(
                url, secure=True, HTTP_USER_AGENT=client_agent,
                HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'Tester11!'))
            self.assertEqual(response.status_code, 200)

        # Download file using wget
        self.client.logout()
        response = self.client.get(
            reverse('serve_published_project_file',
                    args=(project.slug, project.version, 'SHA256SUMS.txt')),
            secure=True,
            HTTP_USER_AGENT='Wget/1.18')
        self.assertEqual(response.status_code, 401)
        self.client.logout()
        response = self.client.get(
            reverse('serve_published_project_file',
                    args=(project.slug, project.version, 'SHA256SUMS.txt')),
            secure=True,
            HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('admin@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 403)
        self.client.logout()
        response = self.client.get(
            reverse('serve_published_project_file',
                    args=(project.slug, project.version, 'SHA256SUMS.txt')),
            secure=True,
            HTTP_USER_AGENT='libwfdb/10.6.0',
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'badpassword'))
        self.assertEqual(response.status_code, 401)
        self.client.logout()
        response = self.client.get(
            reverse('serve_published_project_file',
                    args=(project.slug, project.version, 'SHA256SUMS.txt')),
            secure=True,
            HTTP_USER_AGENT='libwfdb/10.6.0',
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 200)

        # Download archive using wget
        self.client.logout()
        response = self.client.get(
            reverse('serve_published_project_zip',
                    args=(project.slug, project.version)),
            secure=True,
            HTTP_USER_AGENT='Wget/1.18')
        self.assertEqual(response.status_code, 401)
        self.client.logout()
        response = self.client.get(
            reverse('serve_published_project_zip',
                    args=(project.slug, project.version)),
            secure=True,
            HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 200)

        # Download file using wget on active projects
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')

        self.client.logout()
        response = self.client.get(reverse('serve_active_project_file_editor',
            args=(project.slug, 'RECORDS')), secure=True,
             HTTP_USER_AGENT='Wget/1.18')
        self.assertEqual(response.status_code, 401)

        self.client.logout()
        response = self.client.get(reverse('serve_active_project_file_editor',
            args=(project.slug, 'RECORDS')), secure=True,
            HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('aewj@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 403)

        self.client.logout()
        response = self.client.get(reverse('serve_active_project_file_editor',
            args=(project.slug, 'RECORDS')), secure=True,
            HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'badpassword'))
        self.assertEqual(response.status_code, 401)

        self.client.logout()
        response = self.client.get(reverse('serve_active_project_file_editor',
            args=(project.slug, 'RECORDS')), secure=True,
            HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 200)

        self.client.logout()
        response = self.client.get(reverse('serve_active_project_file_editor',
            args=(project.slug, '')), secure=True,
            HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('admin@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 200)

    def test_bearer_token_downloads(self):
        """
        Access tokens with the download scope can download files, and only files.
        """
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        self.client.post(reverse('sign_dua', args=(project.slug, project.version)),
                         data={'agree': '', 'initials': 'RGM'})
        self.client.logout()

        user = User.objects.get(email='rgmark@mit.edu')
        application = Application.objects.create(
            name='Bearer download test', user=user,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE)

        def bearer(token, scope, expires_in=timedelta(hours=1)):
            AccessToken.objects.create(user=user, application=application, token=token,
                                       scope=scope, expires=timezone.now() + expires_in)
            return 'Bearer ' + token

        download = bearer('download-token', 'data:download')
        profile = bearer('profile-token', 'profile:read')
        expired = bearer('expired-token', 'data:download', expires_in=-timedelta(hours=1))

        file_url = reverse('serve_published_project_file',
                           args=(project.slug, project.version, 'admissions.csv'))
        zip_url = reverse('serve_published_project_zip', args=(project.slug, project.version))

        # Any client may use a download token, over HTTPS
        for url in (file_url, zip_url):
            response = self.client.get(url, secure=True, HTTP_USER_AGENT='curl/8.0',
                                       HTTP_AUTHORIZATION=download)
            self.assertEqual(response.status_code, 200)

        # Tokens without the download scope, expired tokens and plain HTTP are refused
        for header, secure in ((profile, True), (expired, True), (download, False)):
            response = self.client.get(file_url, secure=secure, HTTP_USER_AGENT='curl/8.0',
                                       HTTP_AUTHORIZATION=header)
            self.assertEqual(response.status_code, 403)

        # A token does not sign the user in to other pages
        response = self.client.get(reverse('edit_credentialing'), secure=True,
                                   HTTP_AUTHORIZATION=download)
        self.assertEqual(response.status_code, 302)

        # Nor can a token be exchanged for a session through the login form
        self.client.post(reverse('login'), {'username': 'nobody', 'password': 'wrong'},
                         secure=True, HTTP_AUTHORIZATION=download)
        self.assertNotIn('_auth_user_id', self.client.session)

        # SHA256SUMS also requires the download scope
        sha256sums_url = reverse('published_project_sha256sums',
                                 kwargs={'project_slug': project.slug, 'version': project.version})
        response = self.client.get(sha256sums_url, secure=True, HTTP_AUTHORIZATION=profile)
        self.assertEqual(response.status_code, 403)
        response = self.client.get(sha256sums_url, secure=True, HTTP_AUTHORIZATION=download)
        self.assertEqual(response.status_code, 200)
        # and, like file downloads, HTTPS
        response = self.client.get(sha256sums_url, secure=False, HTTP_AUTHORIZATION=download)
        self.assertEqual(response.status_code, 403)

    def test_personal_token_downloads(self):
        """
        Personal access tokens with the download scope can download files.
        """
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        self.client.post(reverse('sign_dua', args=(project.slug, project.version)),
                         data={'agree': '', 'initials': 'RGM'})
        self.client.logout()

        user = User.objects.get(email='rgmark@mit.edu')
        _, download = PersonalAccessToken.create_for_user(user, ['data:download'])
        _, annotations = PersonalAccessToken.create_for_user(user, ['annotations:collections:read'])
        expired_record, expired = PersonalAccessToken.create_for_user(user, ['data:download'])
        expired_record.expires = timezone.now() - timedelta(hours=1)
        expired_record.save()

        file_url = reverse('serve_published_project_file',
                           args=(project.slug, project.version, 'admissions.csv'))
        zip_url = reverse('serve_published_project_zip', args=(project.slug, project.version))
        sha256sums_url = reverse('published_project_sha256sums',
                                 kwargs={'project_slug': project.slug, 'version': project.version})

        for url in (file_url, zip_url, sha256sums_url):
            response = self.client.get(url, secure=True, HTTP_USER_AGENT='curl/8.0',
                                       HTTP_AUTHORIZATION='Bearer ' + download)
            self.assertEqual(response.status_code, 200)

        # Tokens without the download scope, expired, unknown or over plain HTTP are refused
        for token, secure in ((annotations, True), (expired, True), ('pnpat_unknown', True),
                              (download, False)):
            for url in (file_url, zip_url, sha256sums_url):
                response = self.client.get(url, secure=secure, HTTP_USER_AGENT='curl/8.0',
                                           HTTP_AUTHORIZATION='Bearer ' + token)
                # The SHA256SUMS API answers 401 for unknown or expired tokens
                self.assertIn(response.status_code, (401, 403))

        # A token is no use once its owner's account is deactivated
        User.objects.filter(id=user.id).update(is_active=False)
        response = self.client.get(file_url, secure=True, HTTP_USER_AGENT='curl/8.0',
                                   HTTP_AUTHORIZATION='Bearer ' + download)
        self.assertEqual(response.status_code, 403)

    def test_personal_token_needs_project_access(self):
        """
        A download token grants no more than its owner's own access.
        """
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        user = User.objects.get(email='rgmark@mit.edu')
        _, download = PersonalAccessToken.create_for_user(user, ['data:download'])
        # The user has not signed the DUA
        response = self.client.get(
            reverse('serve_published_project_file',
                    args=(project.slug, project.version, 'admissions.csv')),
            secure=True, HTTP_USER_AGENT='curl/8.0', HTTP_AUTHORIZATION='Bearer ' + download)
        self.assertEqual(response.status_code, 403)

    def test_package_download_recommendation_is_off_by_default(self):
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse(
            'published_project', args=(project.slug, project.version)))
        self.assertNotContains(response, 'PhysioNet Python package')
        self.assertContains(response, 'wget -r -N -c -np')

    @override_settings(REQUIRE_LOGIN_FOR_DOWNLOAD=True)
    def test_require_login_for_download(self):
        """
        With REQUIRE_LOGIN_FOR_DOWNLOAD, open files need a signed-in user.
        """
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        page_url = reverse('published_project', args=(project.slug, project.version))
        file_url = reverse('serve_published_project_file',
                           args=(project.slug, project.version, 'Makefile'))
        display_url = reverse('display_published_project_file',
                              args=(project.slug, project.version, 'Makefile'))
        zip_url = reverse('serve_published_project_zip', args=(project.slug, project.version))
        panel_url = reverse('published_files_panel', args=(project.slug, project.version))

        # Anonymous users see a sign-in prompt instead of the download options
        response = self.client.get(page_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'to access the files')
        self.assertNotContains(response, 'wget -r -N -c -np')
        self.assertNotContains(response, 'Download the ZIP file')

        # Anonymous downloads are refused with an explanation. Command-line
        # tools are asked for HTTP Basic credentials, as for restricted data.
        for url in (file_url, zip_url):
            with self.assertLogs('project.views', level='INFO') as logs:
                response = self.client.get(url)
            self.assertIn('Download refused, login required', logs.output[0])
            self.assertContains(response, 'requires an account', status_code=403)
            self.assertEqual(response['X-Download-Denied'], 'login-required')
            with self.assertLogs('project.views', level='INFO') as logs:
                response = self.client.get(url, secure=True, HTTP_USER_AGENT='Wget/1.18')
            self.assertIn('Download challenged, login required', logs.output[0])
            self.assertContains(response, 'requires an account', status_code=401)
            self.assertIn('WWW-Authenticate', response)
            self.assertEqual(response['X-Download-Denied'], 'login-challenge')
        response = self.client.get(display_url)
        self.assertContains(response, 'to access the files', status_code=403)
        self.assertEqual(response['X-Download-Denied'], 'login-required')
        response = self.client.get(panel_url, {'subdir': ''})
        self.assertEqual(response.status_code, 404)

        # Command-line tools can download with a username and password
        response = self.client.get(
            file_url, secure=True, HTTP_USER_AGENT='Wget/1.18',
            HTTP_AUTHORIZATION=_basic_auth('rgmark@mit.edu', 'Tester11!'))
        self.assertEqual(response.status_code, 200)
        self.client.logout()

        # Signed-in users can download, and the wget command asks for a password
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        response = self.client.get(page_url)
        self.assertNotContains(response, 'to access the files')
        self.assertContains(response, 'wget -r -N -c -np --user rgmark --ask-password')
        self.assertEqual(self.client.get(file_url).status_code, 200)
        self.assertEqual(self.client.get(display_url).status_code, 200)
        self.assertEqual(self.client.get(panel_url, {'subdir': ''}).status_code, 200)

    @override_settings(REQUIRE_LOGIN_FOR_DOWNLOAD=True)
    def test_require_login_for_download_disabled_files(self):
        """
        Don't ask users to sign in when the authors have disabled downloads.
        """
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        project.allow_file_downloads = False
        project.save()
        response = self.client.get(reverse('published_project', args=(project.slug, project.version)))
        self.assertNotContains(response, 'to access the files')
        response = self.client.get(reverse('display_published_project_file',
                                           args=(project.slug, project.version, 'Makefile')))
        self.assertNotContains(response, 'to access the files', status_code=403)
        self.assertNotIn('X-Download-Denied', response)

    @override_settings(REQUIRE_LOGIN_FOR_DOWNLOAD=True)
    def test_require_login_for_download_anonymous_access_link(self):
        """
        Reviewers with an anonymous access link can download, and the page
        doesn't show commands with a username.
        """
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        anonymous_url = '/anonymous/test/'
        self.client.cookies['anonymousaccess'] = signing.get_cookie_signer(
            salt='anonymousaccess').sign(anonymous_url)
        with mock.patch.object(PublishedProject, 'get_anonymous_url', return_value=anonymous_url):
            response = self.client.get(reverse('published_project', args=(project.slug, project.version)))
            self.assertNotContains(response, 'to access the files')
            self.assertContains(response, 'wget -r -N -c -np http')
            self.assertNotContains(response, '--user')
            response = self.client.get(reverse('serve_published_project_file',
                                               args=(project.slug, project.version, 'Makefile')))
            self.assertEqual(response.status_code, 200)

    @override_settings(REQUIRE_LOGIN_FOR_DOWNLOAD=True)
    def test_require_login_for_download_restricted(self):
        """
        Anonymous users still see the access requirements for restricted projects.
        """
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        response = self.client.get(reverse('published_project', args=(project.slug, project.version)))
        self.assertContains(response, 'This is a restricted-access resource')
        self.assertNotContains(response, 'to access the files')

    @override_settings(SHOW_PHYSIONET_PACKAGE_DOWNLOAD=True)
    def test_open(self):
        """
        Test access to an open project.
        """
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')

        # Public user. Anyone can access files and landing page
        response = self.client.get(reverse('published_project',
            args=(project.slug, project.version,)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, 'physionet download {} --version {}'.format(project.slug, project.version))
        response = self.client.get(reverse('serve_published_project_file',
            args=(project.slug, project.version, 'Makefile')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('display_published_project_file',
            args=(project.slug, project.version, 'Makefile')))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('display_published_project_file',
            args=(project.slug, project.version, 'doc')))
        self.assertEqual(response.status_code, 302)
        response = self.client.get(reverse('display_published_project_file',
            args=(project.slug, project.version, 'fnord')))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse('display_published_project_file',
            args=(project.slug, project.version, 'Makefile/fnord')))
        self.assertEqual(response.status_code, 404)

        # Raise a 404 if the requested filename is too long
        long_fn = 'Makefile/fnord'*1000
        response = self.client.get(reverse('display_published_project_file',
            args=(project.slug, project.version, long_fn)))
        self.assertEqual(response.status_code, 404)

        # Raise a 404 for a null byte or any other error opening the file
        response = self.client.get(reverse(
            'display_published_project_file',
            args=(project.slug, project.version, 'Make\x00file')))
        self.assertEqual(response.status_code, 404)
        with mock.patch.object(type(project.files), 'open',
                               side_effect=OSError('Structure needs cleaning')):
            response = self.client.get(reverse(
                'display_published_project_file',
                args=(project.slug, project.version, 'Makefile')))
        self.assertEqual(response.status_code, 404)

        AWS.objects.create(
            project=project,
            bucket_name='testproject',
            is_private=False,
            sent_zip=True,
            sent_files=True,
        )

        response = self.client.get(reverse(
            'published_project', args=(project.slug, project.version,)
        ))
        self.assertEqual(response.status_code, 200)

    @prevent_request_warnings
    def test_nonexistent(self):
        """
        Test access to a non-existent project.
        """
        response = self.client.get(reverse(
            'published_project_latest', args=('fnord',)))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse(
            'published_project', args=('fnord', '1.0')))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse(
            'published_project_subdir', args=('fnord', '1.0', 'data')))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse(
            'serve_published_project_file', args=('fnord', '1.0', 'Makefile')))
        self.assertEqual(response.status_code, 404)

    def test_serve_file(self):
        """
        Test serving files via X-Accel-Redirect.
        """
        with self.settings(MEDIA_X_ACCEL_ALIAS='/protected'):
            # Open project
            project = PublishedProject.objects.get(
                title='Demo ECG Signal Toolbox')

            # Requests for this public URL:
            url = '/files/{}/{}/'.format(project.slug, project.version)
            # should be redirected to this internal path:
            path = '/protected/published-projects/{}/{}/'.format(
                project.slug, project.version)

            response = self.client.get(url + 'foo/')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Accel-Redirect'], path + 'foo/')
            response = self.client.get(url + 'asdf/%')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Accel-Redirect'], path + 'asdf/%25')
            response = self.client.get(url + '%C3%80')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Accel-Redirect'], path + '%C3%80')

            # Credentialed project
            project = PublishedProject.objects.get(
                title='Demo eICU Collaborative Research Database')

            # Authorized requests for this public URL:
            url = '/files/{}/{}/'.format(project.slug, project.version)
            # should be redirected to this internal path:
            path = '/protected/published-projects/{}/{}/'.format(
                project.slug, project.version)

            response = self.client.get(url + 'foo/')
            self.assertEqual(response.status_code, 403)

            self.client.login(username='rgmark@mit.edu', password='Tester11!')
            response = self.client.post(
                reverse('sign_dua', args=(project.slug, project.version,)),
                data={'agree': '', 'initials': 'RGM'})

            response = self.client.get(url + 'foo/')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Accel-Redirect'], path + 'foo/')
            response = self.client.get(url + 'asdf/%')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Accel-Redirect'], path + 'asdf/%25')
            response = self.client.get(url + '%C3%80')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Accel-Redirect'], path + '%C3%80')


class TestDUASignatureValidation(TestMixin):
    """
    Test DUA signing with initials validation.
    """

    def test_sign_dua_with_correct_initials(self):
        """User can sign DUA when typing their correct initials."""
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        response = self.client.post(
            reverse('sign_dua', args=(project.slug, project.version)),
            data={'agree': '', 'initials': 'RGM'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(DUASignature.objects.filter(
            user__email='rgmark@mit.edu', project=project
        ).exists())

    def test_sign_dua_with_wrong_initials(self):
        """User cannot sign DUA when typing wrong initials."""
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        response = self.client.post(
            reverse('sign_dua', args=(project.slug, project.version)),
            data={'agree': '', 'initials': 'XYZ'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DUASignature.objects.filter(
            user__email='rgmark@mit.edu', project=project
        ).exists())
        self.assertContains(response, 'do not match')

    def test_sign_dua_with_empty_initials(self):
        """User cannot sign DUA without entering their initials."""
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        response = self.client.post(
            reverse('sign_dua', args=(project.slug, project.version)),
            data={'agree': '', 'initials': ''}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(DUASignature.objects.filter(
            user__email='rgmark@mit.edu', project=project
        ).exists())
        self.assertContains(response, 'This field is required')

    def test_sign_dua_case_insensitive(self):
        """Initials validation is case-insensitive."""
        project = PublishedProject.objects.get(slug='demoeicu', version='2.0.0')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        response = self.client.post(
            reverse('sign_dua', args=(project.slug, project.version)),
            data={'agree': '', 'initials': 'rgm'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(DUASignature.objects.filter(
            user__email='rgmark@mit.edu', project=project
        ).exists())


class TestDUASignatureNormalization(TestCase):
    """
    Test Unicode normalization for initials comparison.
    """

    def test_normalize_for_comparison(self):
        """Test that normalize_for_comparison handles Unicode properly."""
        normalize = DUASignature.normalize_for_comparison

        # Case insensitivity
        self.assertEqual(normalize('ABC'), normalize('abc'))

        # German sharp S (ß) casefolds to 'ss'
        self.assertEqual(normalize('ß'), normalize('ss'))

        # Different Unicode representations of same character
        # é as single character vs e + combining acute accent
        self.assertEqual(normalize('é'), normalize('é'))


class TestState(TestMixin):
    """
    Test that all objects are in their intended states, during and
    after review/publication state transitions.

    """
    def test_create_archive(self):
        """
        Create and archive a project
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        response = self.client.post(reverse('create_project'),
            data={'title': 'Database 1', 'resource_type': 0,
                  'abstract': '<p class=xyz lang=en>x & y'})

        project = ActiveProject.objects.get(title='Database 1')
        self.assertRedirects(response, reverse('project_overview',
            args=(project.slug,)))
        self.assertEqual(project.authors.all().get().user.email, 'rgmark@mit.edu')
        self.assertEqual(project.abstract, '<p lang="en">x &amp; y</p>')

    def test_archive(self):
        """
        Archive a project
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.assertTrue(ActiveProject.objects.filter(title='MIT-BIH Arrhythmia Database',
                                                     submission_status=SubmissionStatus.UNSUBMITTED))
        author_id = project.authors.all().first().id
        abstract = project.abstract

        # 'Delete' (archive) the project
        self.client.post(reverse('project_overview',
            args=(project.slug,)), data={'delete_project':''})

        # The ActiveProject model should be set to "Archived" status
        self.assertFalse(ActiveProject.objects.filter(title='MIT-BIH Arrhythmia Database',
                                                      submission_status=SubmissionStatus.UNSUBMITTED))
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database',
                                            submission_status=SubmissionStatus.ARCHIVED)
        self.assertTrue(Author.objects.get(id=author_id).project == project)
        self.assertEqual(project.abstract, abstract)

    def test_archive_conflict_does_not_show_delete_success(self):
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        url = reverse('project_overview', args=(project.slug,))

        with mock.patch.object(
                ActiveProject,
                'archive',
                side_effect=ArchiveConflictError('Project changed before it could be archived')):
            response = self.client.post(url, data={'delete_project': ''})

        self.assertRedirects(response, url, fetch_redirect_response=False)
        project.refresh_from_db()
        self.assertEqual(project.submission_status, SubmissionStatus.UNSUBMITTED)

    def test_submittable(self):
        """
        Make sure some projects are and others are not able to be
        submitted.
        """
        self.assertTrue(ActiveProject.objects.get(
            title='MIT-BIH Arrhythmia Database').is_submittable())
        self.assertFalse(ActiveProject.objects.get(
            title='MIMIC-III Clinical Database').is_submittable())

    def test_submit(self):
        """
        Submit a ready project
        """
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.assertFalse(project.under_submission())
        self.client.post(reverse(
            'project_submission', args=(project.slug,)),
            data={'submit_project':''})
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        self.assertTrue(project.under_submission())
        self.assertFalse(project.author_editable())


class TestInteraction(TestMixin):
    """
    Test project views that require multiple user interaction that are
    not directly related to reviewing/editing the project.

    """

    def test_storage_request(self):
        """
        Request storage allowance and process the request.
        """
        # Delete existing storage requests to make formset simpler
        StorageRequest.objects.all().delete()

        for decision in range(2):
            self.client.login(username='rgmark@mit.edu', password='Tester11!')
            project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
            response = self.client.post(reverse(
                'project_files', args=(project.slug,)),
                data={'request_storage':'', 'request_allowance':5})
            self.assertMessage(response, 25)

            # Fails with outstanding request
            response = self.client.post(reverse(
                'project_files', args=(project.slug,)),
                data={'request_storage':'', 'request_allowance':5})
            self.assertMessage(response, 40)

            # Process storage request. First time reject, next time accept
            self.client.login(username='admin', password='Tester11!')
            rid = StorageRequest.objects.get(project=project, is_active=True).id
            data = {
                'form-TOTAL_FORMS': ['1'], 'form-MAX_NUM_FORMS': ['1000'],
                'form-0-response': [str(decision)], 'form-MIN_NUM_FORMS': ['0'],
                'form-INITIAL_FORMS': ['1'],
                'form-0-id': [str(rid)], 'storage_response': [str(rid)]
            }
            response = self.client.post(reverse('storage_requests'), data=data)
            self.assertEqual(StorageRequest.objects.get(id=rid).response,
                bool(decision))
        # Test successful allowance increase
        self.assertEqual(ActiveProject.objects.get(
            title='MIT-BIH Arrhythmia Database').storage_allowance(),
            5 * 1024**3)
        # Fails if already has the allowance
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        response = self.client.post(reverse(
            'project_files', args=(project.slug,)),
            data={'request_storage':'', 'request_allowance':5})
        self.assertMessage(response, 40)

    def test_invite_author(self):
        """
        Test the functionality of inviting and rejecting/accepting authorship.

        """
        # Test both accept and reject
        for inv_response in range(2):
            # Invite aewj to project as rgmark
            self.client.login(username='rgmark@mit.edu', password='Tester11!')
            project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
            response = self.client.post(reverse(
                'project_authors', args=(project.slug,)),
                data={'invite_author':'', 'email':'aewj@mit.edu'})
            self.assertMessage(response, 25)
            # Try again. Fails with outstanding invitation
            response = self.client.post(reverse(
                'project_authors', args=(project.slug,)),
                data={'invite_author':'', 'email':'aewj@mit.edu'})
            self.assertMessage(response, 40)
            # Process invitation. First time reject, next time accept
            self.client.login(username='aewj', password='Tester11!')
            iid = AuthorInvitation.objects.get(email='aewj@mit.edu',
                project=project, is_active=True).id
            data = {
                'form-TOTAL_FORMS': ['1'], 'form-MAX_NUM_FORMS': ['1000'],
                'form-0-response': [str(inv_response)], 'form-MIN_NUM_FORMS': ['0'],
                'form-0-affiliation': ['MIT' if inv_response else ''],
                'form-0-affiliation_country': ['US' if inv_response else ''],
                'form-INITIAL_FORMS': ['1'],
                'form-0-id': [str(iid)], 'invitation_response': [str(iid)]
            }
            response = self.client.post(reverse('project_home'), data=data)
            self.assertEqual(AuthorInvitation.objects.get(id=iid).response,
                bool(inv_response))

        # Test successful new author
        self.assertTrue(project.authors.filter(user__username='aewj'))
        # Fails if user is already an author
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        response = self.client.post(reverse(
            'project_authors', args=(project.slug,)),
            data={'invite_author':'', 'email':'aewj@mit.edu'})
        self.assertMessage(response, 40)


class TestSelfManagedProjectWorkflows(TestMixin):
    """
    Testing workflows around self-managed projects
    """

    SUBMITTER = 'george'
    REQUESTER = 'rgmark'

    PASSWORD = 'Tester11!'

    PROJECT_NAME = "Self Managed Access Database Demo"

    def test_basic_workflow(self):

        def submit_request(msg_purpose):
            mail_outbox_size = len(mail.outbox)
            self.client.post(reverse('request_data_access',
                                     args=(project.slug, project.version,)),
                             data={
                                 'proj-data_use_purpose': msg_purpose,
                                 'proj-data_use_title': 'example title',
                                 'proj-lay_summary': 'example lay summary',
                                 'proj-agree_dua': ['on']})

            da_req = DataAccessRequest.objects.filter(
                requester_id=User.objects.get(username=self.REQUESTER),
                project_id=project.id).order_by('-request_datetime')

            self.assertTrue(da_req)
            self.assertTrue(
                any(d.data_use_purpose == msg_purpose for d in da_req),
                msg_purpose)

            # submitter should receive a notification, requester a confirmation
            self.assertEqual(len(mail.outbox), mail_outbox_size + 2)
            self.assertIn('New Data Access Request', mail.outbox[-2].subject)

            # submitter should see task in project home
            logged_in = self.client.login(username=self.SUBMITTER,
                                          password=self.PASSWORD)
            self.assertTrue(logged_in)

            response = self.client.get(reverse('project_home'))
            self.assertContains(response, "Pending data use request", html=True)

            return da_req

        def accept_request(da_req):
            mail_outbox_size = len(mail.outbox)

            # submitter accepts with comment
            self.client.post(reverse('data_access_request_view', args=(
                project.slug, project.version, da_req.first().id)),
                             data={'proj-status': [
                                 str(DataAccessRequest.ACCEPT_REQUEST_VALUE)],
                                 'proj-duration': ['14'],
                                 'proj-responder_comments': ['great!'],
                                 'data_access_response': [str(da_req[0].id)]}
                             )

            # requester should receive an email
            self.assertEqual(len(mail.outbox), mail_outbox_size + 1)
            self.assertIn('Data Access Request Decision',
                          mail.outbox[-1].subject)


        logged_in = self.client.login(username=self.REQUESTER,
                                      password=self.PASSWORD)
        self.assertTrue(logged_in)

        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        response = self.client.get(
            reverse('published_project', args=(project.slug, project.version,)))
        # requester shouldn't see files, but a link to form to request access
        self.assertContains(response, "request to the authors")

        # requester fills in form
        da_req = submit_request('I would like ...')

        accept_request(da_req)

        response = self.client.get(reverse('data_access_requests_overview',
                                           args=(
                                           project.slug, project.version,)))
        self.assertContains(response, "1 accepted requests")

        logged_in = self.client.login(username=self.REQUESTER,
                                      password=self.PASSWORD)
        self.assertTrue(logged_in)

        # requester should see the files now
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        response = self.client.get(
            reverse('published_project', args=(project.slug, project.version,)))
        self.assertContains(response, "Access the files")

        # additional requests
        da_req_additional = submit_request('Furthermore, I would like to...')

        accept_request(da_req_additional)

        # should have two accepted requests now
        self.assertEqual(len(DataAccessRequest.objects.filter(
            requester_id=User.objects.get(username=self.REQUESTER),
            project_id=project.id,
            status=DataAccessRequest.ACCEPT_REQUEST_VALUE)), 2)

    def _make_request(self, project, status=DataAccessRequest.ACCEPT_REQUEST_VALUE, title='example title'):
        decided = status != DataAccessRequest.PENDING_VALUE
        return DataAccessRequest.objects.create(
            requester=User.objects.get(username=self.REQUESTER),
            project=project,
            data_use_title=title,
            data_use_purpose='purpose',
            status=status,
            decision_datetime=timezone.now() if decided else None,
            responder=User.objects.get(username=self.SUBMITTER) if decided else None,
            responder_comments='no' if status == DataAccessRequest.REJECT_REQUEST_VALUE else '',
        )

    def _revoke(self, project, access_request):
        self.client.login(username=self.SUBMITTER, password=self.PASSWORD)
        return self.client.post(
            reverse('data_access_requests_overview', args=(project.slug, project.version)),
            data={'revoke_request_id': access_request.id},
        )

    def test_additional_reviewers_notified_of_new_request(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        reviewer = User.objects.get(username='admin')
        DataAccessRequestReviewer.objects.create(project=project, reviewer=reviewer)

        self.client.login(username=self.REQUESTER, password=self.PASSWORD)
        self.client.post(
            reverse('request_data_access', args=(project.slug, project.version)),
            data={
                'proj-data_use_purpose': 'purpose',
                'proj-data_use_title': 'example title',
                'proj-lay_summary': 'summary',
                'proj-agree_dua': ['on'],
            },
        )

        notified = [m.to[0] for m in mail.outbox if 'New Data Access Request' in m.subject]
        self.assertCountEqual(notified, [project.corresponding_author().user.email, reviewer.email])

    def test_revoke_records_revoker_and_notifies_requester(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        access_request = self._make_request(project)

        response = self._revoke(project, access_request)
        self.assertRedirects(
            response, reverse('data_access_requests_overview', args=(project.slug, project.version))
        )

        access_request.refresh_from_db()
        self.assertTrue(access_request.is_revoked())
        self.assertEqual(access_request.revoker.username, self.SUBMITTER)
        self.assertIsNotNone(access_request.revocation_datetime)
        # The original decision is kept
        self.assertEqual(access_request.responder.username, self.SUBMITTER)

        self.assertIn('Data Access Revoked', mail.outbox[-1].subject)
        self.assertEqual(mail.outbox[-1].to, [access_request.requester.email])

    @prevent_request_warnings
    def test_cannot_revoke_request_on_another_project(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        other_project = PublishedProject.objects.exclude(pk=project.pk).first()
        other_request = self._make_request(other_project)

        response = self._revoke(project, other_request)
        self.assertEqual(response.status_code, 404)

        other_request.refresh_from_db()
        self.assertTrue(other_request.is_accepted())

    def test_cannot_revoke_request_that_is_not_accepted(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        access_request = self._make_request(project, status=DataAccessRequest.PENDING_VALUE)

        self._revoke(project, access_request)

        access_request.refresh_from_db()
        self.assertTrue(access_request.is_pending())

    @mock.patch('project.views.remove_user_from_access_point_policy')
    @mock.patch('project.views.has_s3_credentials', return_value=True)
    def test_revoke_removes_aws_access_only_when_no_other_request_is_active(self, _creds, remove_from_aws):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        first = self._make_request(project, title='first')
        second = self._make_request(project, title='second')

        self._revoke(project, first)
        remove_from_aws.assert_not_called()

        self._revoke(project, second)
        remove_from_aws.assert_called_once_with(project, second.requester)

    @mock.patch('project.views.remove_user_from_access_point_policy', side_effect=Exception('AWS error'))
    @mock.patch('project.views.has_s3_credentials', return_value=True)
    def test_aws_failure_is_reported_and_can_be_retried(self, _creds, remove_from_aws):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        access_request = self._make_request(project)
        aws = AWS.objects.create(project=project, bucket_name='bucket', is_private=True)
        access_point = AWSAccessPoint.objects.create(aws=aws, name='ap-01')
        AWSAccessPointUser.objects.create(access_point=access_point, user=access_request.requester, aws=aws)

        response = self._revoke(project, access_request)
        response = self.client.get(response.url)
        page_messages = [str(m) for m in response.context['messages']]
        self.assertEqual(len(page_messages), 1)
        self.assertIn('removing them from AWS failed', page_messages[0])
        self.assertNotIn('has been revoked', page_messages[0])

        # The request is still revoked on the site, and the reviewer can retry
        access_request.refresh_from_db()
        self.assertTrue(access_request.is_revoked())
        self.assertContains(response, 'Retry AWS removal')

        remove_from_aws.side_effect = None
        remove_from_aws.return_value = True
        response = self._revoke(project, access_request)
        self.assertEqual(remove_from_aws.call_count, 2)
        AWSAccessPointUser.objects.all().delete()
        response = self.client.get(response.url)
        self.assertIn('has been removed from AWS', [str(m) for m in response.context['messages']][0])
        self.assertNotContains(response, 'Retry AWS removal')

    def test_decided_request_cannot_be_decided_again(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        access_request = self._make_request(project, status=DataAccessRequest.REJECT_REQUEST_VALUE)
        outbox_size = len(mail.outbox)

        self.client.login(username=self.SUBMITTER, password=self.PASSWORD)
        self.client.post(
            reverse('data_access_request_view', args=(project.slug, project.version, access_request.id)),
            data={
                'proj-status': [str(DataAccessRequest.ACCEPT_REQUEST_VALUE)],
                'proj-duration': ['0'],
                'proj-responder_comments': [''],
            },
        )

        access_request.refresh_from_db()
        self.assertTrue(access_request.is_rejected())
        self.assertEqual(len(mail.outbox), outbox_size)

    def test_each_revoke_button_opens_its_own_dialog(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        requests = [self._make_request(project, title=f'use {i}') for i in range(2)]

        self.client.login(username=self.SUBMITTER, password=self.PASSWORD)
        response = self.client.get(reverse('data_access_requests_overview', args=(project.slug, project.version)))

        for access_request in requests:
            self.assertContains(response, f'data-target="#revoke-access-request-{access_request.id}"', count=1)
            self.assertContains(response, f'id="revoke-access-request-{access_request.id}"', count=1)

    def test_only_pending_requests_can_be_withdrawn(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        access_request = self._make_request(project)

        self.client.login(username=self.REQUESTER, password=self.PASSWORD)
        self.client.post(
            reverse('data_access_request_status', args=(project.slug, project.version)),
            data={'withdraw_request_id': access_request.id},
        )

        access_request.refresh_from_db()
        self.assertTrue(access_request.is_accepted())


class TestInviteDataAccessReviewer(TestMixin):
    SUBMITTER = 'george'
    ADDITIONAL_REVIEWER = 'admin'
    ADDITIONAL_AUTHOR = 'aewj'

    PASSWORD = 'Tester11!'

    PROJECT_NAME = "Self Managed Access Database Demo"

    def _add_additional_author(self, project):
        author = PublishedAuthor()
        author.project = project
        author.display_order = 2
        author.is_corresponding = False
        author.is_submitting = False
        author.user = User.objects.get(username=self.ADDITIONAL_AUTHOR)
        author.save()

    def _see_manage_requests_button(self, username):
        self.client.login(username=username,
                          password=self.PASSWORD)

        response = self.client.get(reverse('project_home'))
        return "Access requests".encode('UTF-8') in response.content

    def test_appointing(self):
        self.assertFalse(self._see_manage_requests_button(self.ADDITIONAL_REVIEWER))

        self.client.login(username=self.SUBMITTER, password=self.PASSWORD)
        # corresponding author/submitter should see Manage reviewers button in project home
        self.assertContains(self.client.get(reverse('project_home')), "Manage reviewers", html=True)

        project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        self.client.post(reverse('manage_data_access_reviewers',
                                 args=(project.slug, project.version,)),
                         data={'reviewer': self.ADDITIONAL_REVIEWER,
                               'invite_reviewer' : ['']})

        reviewer = User.objects.get(username=self.ADDITIONAL_REVIEWER)

        assert DataAccessRequestReviewer.objects.filter(
            project_id=project.id, reviewer_id=reviewer.id).exists()

        self.assertTrue(
            self._see_manage_requests_button(self.ADDITIONAL_REVIEWER))

        # reviewer shouldn't be able to manage other reviewers
        self.assertNotContains(self.client.get(reverse('project_home')), "Manage reviewers", html=True)

        # check reviewer can access request view
        self.assertContains(self.client.get(reverse('data_access_requests_overview',
                                           args=(
                                           project.slug, project.version,))), '')

        # test self-revocation
        self.client.post(reverse('data_access_requests_overview',
                                 args=(project.slug, project.version,)),
                         data={'stop_review': ['']})

        self.assertFalse(
            self._see_manage_requests_button(self.ADDITIONAL_REVIEWER))

        # add published author
        self._add_additional_author(project)
        self.assertFalse(
            self._see_manage_requests_button(self.ADDITIONAL_AUTHOR))

    def test_self_appointing_not_possible(self):
        project = PublishedProject.objects.get(title=self.PROJECT_NAME)

        self.client.login(username=self.SUBMITTER, password=self.PASSWORD)
        response = self.client.post(
            reverse('manage_data_access_reviewers', args=(project.slug, project.version,)),
            data={'reviewer': self.SUBMITTER, 'invite_reviewer': ['']}
        )

        self.assertContains(response, "is already allowed to review requests!")


class TestDataAccessRequestsInbox(TestMixin):
    MANAGER = 'george'
    REQUESTER = 'rgmark'
    PASSWORD = 'Tester11!'
    PROJECT_NAME = "Self Managed Access Database Demo"

    def setUp(self):
        super().setUp()
        self.project = PublishedProject.objects.get(title=self.PROJECT_NAME)
        self.url = reverse('data_access_requests_inbox')

    def _make_request(self, title, status=DataAccessRequest.PENDING_VALUE, decided_days_ago=0, duration_days=None):
        decided = status != DataAccessRequest.PENDING_VALUE
        return DataAccessRequest.objects.create(
            requester=User.objects.get(username=self.REQUESTER),
            project=self.project,
            data_use_title=title,
            data_use_purpose='purpose',
            status=status,
            decision_datetime=timezone.now() - timedelta(days=decided_days_ago) if decided else None,
            duration=timedelta(days=duration_days) if duration_days else None,
        )

    def _get(self, username=MANAGER, **params):
        self.client.login(username=username, password=self.PASSWORD)
        return self.client.get(self.url, params)

    def test_pending_requests_shown_by_default(self):
        self._make_request('Pending study')
        self._make_request('Accepted study', status=DataAccessRequest.ACCEPT_REQUEST_VALUE)

        response = self._get()
        self.assertContains(response, 'Pending study')
        self.assertNotContains(response, 'Accepted study')

    def test_status_tabs(self):
        self._make_request('Pending study')
        self._make_request('Active study', status=DataAccessRequest.ACCEPT_REQUEST_VALUE)
        self._make_request('Expiring study', status=DataAccessRequest.ACCEPT_REQUEST_VALUE,
                           decided_days_ago=20, duration_days=30)
        self._make_request('Expired study', status=DataAccessRequest.ACCEPT_REQUEST_VALUE,
                           decided_days_ago=10, duration_days=5)
        self._make_request('Rejected study', status=DataAccessRequest.REJECT_REQUEST_VALUE)

        expected = {
            'active': ({'Active study', 'Expiring study'}, {'Expired study', 'Pending study'}),
            'expiring': ({'Expiring study'}, {'Active study', 'Expired study'}),
            'expired': ({'Expired study'}, {'Active study', 'Expiring study'}),
            'rejected': ({'Rejected study'}, {'Pending study'}),
        }
        for status, (shown, hidden) in expected.items():
            with self.subTest(status=status):
                response = self._get(status=status)
                for title in shown:
                    self.assertContains(response, title)
                for title in hidden:
                    self.assertNotContains(response, title)

    def test_search_and_project_filters(self):
        self._make_request('Arrhythmia study')
        self._make_request('Sepsis study')

        response = self._get(q='sepsis')
        self.assertContains(response, 'Sepsis study')
        self.assertNotContains(response, 'Arrhythmia study')

        other_project = PublishedProject.objects.exclude(pk=self.project.pk).first()
        response = self._get(project=other_project.pk)
        self.assertNotContains(response, 'Sepsis study')

    def test_project_filter_cannot_reach_unmanaged_projects(self):
        other_project = PublishedProject.objects.exclude(
            pk__in=PublishedProject.objects.data_access_managed_by(User.objects.get(username=self.MANAGER))
        ).first()
        DataAccessRequest.objects.create(
            requester=User.objects.get(username=self.REQUESTER),
            project=other_project,
            data_use_title='Unmanaged study',
            data_use_purpose='purpose',
        )

        for params in ({}, {'project': other_project.pk}, {'project': other_project.pk, 'status': 'all'}):
            with self.subTest(params=params):
                self.assertNotContains(self._get(**params), 'Unmanaged study')

    def test_training_badges(self):
        self._make_request('Training study')
        requester = User.objects.get(username=self.REQUESTER)
        completed = TrainingType.objects.create(name='Completed training')
        outstanding = TrainingType.objects.create(name='Outstanding training')
        Training.objects.create(user=requester, slug='completed-training', training_type=completed,
                                status=TrainingStatus.ACCEPTED, process_datetime=timezone.now())

        self.project.required_trainings.set([])
        self.assertNotContains(self._get(), 'Training complete')
        self.assertNotContains(self._get(), 'Training missing')

        self.project.required_trainings.set([completed])
        self.assertContains(self._get(), 'Training complete')

        self.project.required_trainings.set([completed, outstanding])
        self.assertContains(self._get(), 'Training missing')

    def test_requester_orcid_shown(self):
        self._make_request('Orcid study')
        Orcid.objects.create(user=User.objects.get(username=self.REQUESTER), orcid_id='0000-0002-8983-9907')

        self.assertContains(self._get(), 'https://orcid.org/0000-0002-8983-9907')

    def test_only_managers_see_requests(self):
        self._make_request('Secret study')

        response = self._get(username='aewj')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Secret study')
        self.assertContains(response, 'not reviewing access requests')

    def test_invited_reviewer_sees_requests_until_revoked(self):
        self._make_request('Shared study')
        reviewer = User.objects.get(username='aewj')
        entry = DataAccessRequestReviewer.objects.create(project=self.project, reviewer=reviewer)

        self.assertContains(self._get(username='aewj'), 'Shared study')

        entry.revoke()
        self.assertNotContains(self._get(username='aewj'), 'Shared study')

    def test_requests_on_older_versions_are_included(self):
        self._make_request('Old version study')
        PublishedProject.objects.filter(pk=self.project.pk).update(is_latest_version=False)

        self.assertContains(self._get(), 'Old version study')

    def test_project_home_links_to_inbox(self):
        self.client.login(username=self.MANAGER, password=self.PASSWORD)
        self.assertContains(self.client.get(reverse('project_home')), self.url)

        self.client.login(username='aewj', password=self.PASSWORD)
        self.assertNotContains(self.client.get(reverse('project_home')), self.url)


@override_settings(STORAGE_TYPE=StorageTypes.GCP)
class TestGenerateSignedUrl(TestMixin):
    @classmethod
    def setUpTestData(cls):
        cls.url = reverse(
            'generate_signed_url',
            kwargs={"project_slug": ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database').slug},
        )
        cls.user_credentials = {'username': 'rgmark@mit.edu', 'password': 'Tester11!'}
        cls.unauthorized_user_credentials = {'username': 'aewj@mit.edu', 'password': 'Tester11!'}
        cls.invalid_size_data_1 = {'size': -10, 'filename': '/random.txt'}
        cls.invalid_size_data_2 = {'size': 'file_size', 'filename': '/random.txt'}
        cls.invalid_size_data_3 = {'filename': '/random.txt'}
        cls.invalid_filename_data_1 = {'size': 250000, 'filename': '/ran dom.txt'}
        cls.invalid_filename_data_2 = {'size': 250000, 'filename': '/random§.txt'}
        cls.invalid_filename_data_3 = {'size': 250000, 'filename': 'random.txt'}
        cls.invalid_filename_data_4 = {'size': 250000, 'filename': '//random.txt'}
        cls.invalid_filename_data_5 = {'size': 250000, 'filename': '/random.txt/'}
        cls.invalid_filename_data_6 = {'size': 250000, 'filename': '/ran//dom.txt'}
        cls.invalid_filename_length_data_1 = {'size': 250000, 'filename': '/invalid' * 100 + '.txt'}
        cls.valid_data = {'size': 250000, 'filename': '/folder1/folder2/random.txt'}

    def test_invalid_size(self):
        self.client.login(**self.user_credentials)

        with self.subTest('A negative file size returns a bad request.'):
            response = self.client.post(self.url, self.invalid_size_data_1, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A non-numeric file size returns a bad request.'):
            response = self.client.post(self.url, self.invalid_size_data_2, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('Missing file size returns a bad request.'):
            response = self.client.post(self.url, self.invalid_size_data_3, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    def test_invalid_filename(self):
        self.client.login(**self.user_credentials)

        with self.subTest('A filename containing whitespaces returns a bad request.'):
            response = self.client.post(self.url, self.invalid_filename_data_1, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A filename containing non-ascii characters returns a bad request.'):
            response = self.client.post(self.url, self.invalid_filename_data_2, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A filename without a leading slash returns a bad request.'):
            response = self.client.post(self.url, self.invalid_filename_data_3, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A filename with  leading slashes returns a bad request.'):
            response = self.client.post(self.url, self.invalid_filename_data_4, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A filename with a trailing slash returns a bad request.'):
            response = self.client.post(self.url, self.invalid_filename_data_5, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A filename with an empty segment returns a bad request.'):
            response = self.client.post(self.url, self.invalid_filename_data_6, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('Non-numeric file size returns a bad request.'):
            response = self.client.post(self.url, self.invalid_size_data_2, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        with self.subTest('A filename cannot be longer than 256 characters.'):
            response = self.client.post(self.url, self.invalid_filename_length_data_1, format='json')

            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    # With STORAGE_TYPE overridden to GCP, the storage quota would be read from GCS
    @mock.patch.object(ActiveProject, 'storage_used', return_value=0)
    @mock.patch('project.views.generate_signed_url_helper')
    def test_valid_size_and_filename(self, signed_url_mock, storage_used_mock):
        signed_url_mock.return_value = 'https://example.com'

        self.client.login(**self.user_credentials)
        response = self.client.post(self.url, self.valid_data, format='json')

        signed_url_mock.assert_called_once()
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(json.loads(response.content).get('url'), 'https://example.com')

    @override_settings(STORAGE_TYPE=StorageTypes.LOCAL)
    @mock.patch('project.views.generate_signed_url_helper')
    def test_not_available_without_cloud_storage(self, signed_url_mock):
        signed_url_mock.return_value = 'https://example.com'
        self.client.login(**self.user_credentials)
        response = self.client.post(self.url, self.valid_data, format='json')

        signed_url_mock.assert_not_called()
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    @override_settings(STORAGE_TYPE=StorageTypes.LOCAL)
    def test_files_page_has_no_upload_script_without_cloud_storage(self):
        self.client.login(**self.user_credentials)
        project = ActiveProject.objects.get(title='MIT-BIH Arrhythmia Database')
        response = self.client.get(reverse('project_files', args=(project.slug,)))

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertNotContains(response, self.url)

    def test_files_panel_includes_upload_script_only_with_cloud_storage(self):
        project = ActiveProject(slug='example')
        url = reverse('generate_signed_url', kwargs={'project_slug': project.slug})
        context = {'project': project, 'subdir': ''}

        html = render_to_string('project/edit_files_panel.html', {**context, 'storage_type': StorageTypes.GCP})
        self.assertIn(url, html)
        html = render_to_string('project/edit_files_panel.html', {**context, 'storage_type': StorageTypes.LOCAL})
        self.assertNotIn(url, html)

    @mock.patch('project.views.generate_signed_url_helper')
    def test_unauthorized_access(self, signed_url_mock):
        signed_url_mock.return_value = 'https://example.com'

        self.client.login(**self.unauthorized_user_credentials)
        response = self.client.post(self.url, self.valid_data, format='json')

        signed_url_mock.assert_not_called()
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

    def test_invalid_access(self):
        self.client.login(**self.user_credentials)

        # Non-submitting author
        self.client.login(username='george@mit.edu', password='Tester11!')
        with self.subTest('Non Submitting author can not upload files.'):
            project = ActiveProject.objects.get(
                title='Demo software for parsing clinical notes')
            response = self.client.post(
                reverse('generate_signed_url', kwargs={
                    "project_slug": project.slug
                }),
                self.valid_data,
                format='json')

            self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

        # awaiting editor decision
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        with self.subTest('Editor cannot upload files unless the project has been accepted.'):
            response = self.client.post(
                reverse('generate_signed_url',
                        kwargs={
                            "project_slug": ActiveProject.objects.get(title='Demo database project').slug
                        }
                        ),
                self.valid_data,
                format='json'
            )
            self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)


@override_settings(REDIRECT_DOWNLOADS_TO_CLOUD=True)
class TestCloudDownloadRedirect(TestMixin):
    """
    Test that downloads of open-access files are redirected to S3.
    """
    S3_BASE = 'https://physionet-open.s3.amazonaws.com/'

    def setUp(self):
        super().setUp()
        self.project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        self.aws = AWS.objects.create(
            project=self.project,
            bucket_name='physionet-open',
            is_private=False,
            sent_zip=True,
            sent_files=True,
        )

    def file_url(self, project, path):
        return reverse('serve_published_project_file', args=(project.slug, project.version, path))

    def zip_url(self, project):
        return reverse('serve_published_project_zip', args=(project.slug, project.version))

    def test_browser_download_redirects(self):
        response = self.client.get(self.file_url(self.project, 'Makefile') + '?download')
        self.assertRedirects(
            response, self.S3_BASE + 'demoecg/10.5.24/Makefile', fetch_redirect_response=False
        )

    def test_plain_request_redirects(self):
        # Directory listings stay local, so wget -r can follow them
        response = self.client.get(self.file_url(self.project, 'doc/'))
        self.assertEqual(response.status_code, 200)

        path = os.path.join(self.project.file_root(), 'doc')
        name = sorted(os.listdir(path))[0]
        response = self.client.get(self.file_url(self.project, 'doc/' + name))
        self.assertRedirects(
            response, self.S3_BASE + 'demoecg/10.5.24/doc/' + urllib.parse.quote(name),
            fetch_redirect_response=False,
        )

    def test_inline_view_served_locally(self):
        response = self.client.get(self.file_url(self.project, 'Makefile') + '?inline')
        self.assertEqual(response.status_code, 200)

    def test_viewer_urls_are_inline(self):
        self.assertTrue(self.project.files.raw_url(self.project, 'Makefile').endswith('/Makefile?inline'))
        self.assertTrue(self.project.files.download_url(self.project, 'Makefile').endswith('/Makefile?download'))

        response = self.client.get(reverse(
            'display_published_project_file', args=(self.project.slug, self.project.version, 'Makefile')))
        self.assertContains(response, 'Makefile?inline')

    def test_embedded_files_served_locally(self):
        url = self.file_url(self.project, 'Makefile')
        for dest in ('image', 'style', 'script', 'iframe'):
            with self.subTest(dest=dest):
                response = self.client.get(url, HTTP_SEC_FETCH_DEST=dest)
                self.assertEqual(response.status_code, 200)

        # Navigating to the file (e.g. a '?download' link) is redirected
        response = self.client.get(url + '?download', HTTP_SEC_FETCH_DEST='document')
        self.assertEqual(response.status_code, 302)

    def test_checksum_file_served_locally(self):
        response = self.client.get(self.file_url(self.project, 'SHA256SUMS.txt'))
        self.assertEqual(response.status_code, 200)

    def test_regenerating_zip_stops_zip_redirect(self):
        from console.views import make_zip_background
        os.chmod(self.project.project_file_root(), 0o755)
        make_zip_background.now(self.project.id)

        self.aws.refresh_from_db()
        self.assertFalse(self.aws.sent_zip)
        self.assertTrue(self.aws.sent_files)
        response = self.client.get(self.zip_url(self.project))
        self.assertEqual(response.status_code, 200)

    def test_content_type_sensitive_files_served_locally(self):
        root = self.project.file_root()
        os.chmod(root, 0o755)
        for name in ('diagram.svg', 'page.HTML', 'intro.htm'):
            with self.subTest(name=name):
                with open(os.path.join(root, name), 'w') as f:
                    f.write('<p>test</p>')
                response = self.client.get(self.file_url(self.project, name))
                self.assertEqual(response.status_code, 200)

    @prevent_request_warnings
    def test_missing_file_not_redirected(self):
        response = self.client.get(self.file_url(self.project, 'fnord') + '?download')
        self.assertEqual(response.status_code, 404)

    def test_zip_redirects(self):
        response = self.client.get(self.zip_url(self.project))
        self.assertRedirects(
            response, self.S3_BASE + 'demoecg/demoecg-10.5.24.zip', fetch_redirect_response=False
        )

    def test_key_is_quoted(self):
        self.assertEqual(
            public_s3_download_url(self.project, 'a b/c%#.txt'),
            self.S3_BASE + 'demoecg/10.5.24/a%20b/c%25%23.txt',
        )

    def test_not_redirected_when_cloud_copy_unavailable(self):
        url = self.file_url(self.project, 'Makefile') + '?download'
        cases = [
            {'sent_files': False},
            {'is_private': True},
            {'access_disabled': True},
            {'bucket_name': ''},
        ]
        defaults = {'bucket_name': 'physionet-open', 'is_private': False,
                    'access_disabled': False, 'sent_files': True}
        for case in cases:
            with self.subTest(**case):
                AWS.objects.filter(pk=self.aws.pk).update(**{**defaults, **case})
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

        AWS.objects.filter(pk=self.aws.pk).update(sent_files=True, sent_zip=False)
        response = self.client.get(self.zip_url(self.project))
        self.assertEqual(response.status_code, 200)

    def test_not_redirected_when_setting_disabled(self):
        with self.settings(REDIRECT_DOWNLOADS_TO_CLOUD=False):
            response = self.client.get(self.file_url(self.project, 'Makefile') + '?download')
            self.assertEqual(response.status_code, 200)
            response = self.client.get(self.zip_url(self.project))
            self.assertEqual(response.status_code, 200)

    def test_georestricted_not_redirected(self):
        # Georestricted files are kept in a bucket that requires login
        self.project.georestricted = True
        self.assertIsNone(public_s3_download_url(self.project, 'Makefile'))
        self.assertIsNone(public_s3_download_url(self.project, PROJECT_ZIP_FILE))

    def test_protected_project_not_redirected(self):
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        AWS.objects.create(project=project, bucket_name='physionet-open', is_private=False,
                           sent_zip=True, sent_files=True)
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        self.client.post(reverse('sign_dua', args=(project.slug, project.version)),
                         data={'agree': '', 'initials': 'RGM'})

        name = sorted(os.listdir(project.file_root()))[0]
        response = self.client.get(self.file_url(project, name) + '?download')
        self.assertEqual(response.status_code, 200)
        response = self.client.get(self.zip_url(project))
        self.assertEqual(response.status_code, 200)


@override_settings(BLOCKED_REGIONS={'localhost'})
class TestGeoRestrictedAccess(TestCase):
    def setUp(self):
        # Use existing fixtures and set georestricted flag
        self.credentialed_project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        self.credentialed_project.georestricted = True
        self.credentialed_project.save()

        self.open_project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        self.open_project.georestricted = True
        self.open_project.save()

        # Ensure LICENSE.txt exists for both projects in the test media directory
        for project in [self.open_project, self.credentialed_project]:
            project_path = os.path.join(
                settings.MEDIA_ROOT, 'published-projects', project.slug, str(project.version)
            )
            os.makedirs(project_path, exist_ok=True)
            license_path = os.path.join(project_path, 'LICENSE.txt')
            if not os.path.exists(license_path):
                with open(license_path, 'w') as f:
                    f.write('Test license content\n')

    @mock.patch('physionet.utility.get_country_code')
    def test_blocked_country_open_project(self, mock_get_country_code):
        mock_get_country_code.return_value = 'localhost'
        # Test that direct file access is blocked
        url = reverse('serve_published_project_file', args=(self.open_project.slug,
                                                            self.open_project.version,
                                                            'LICENSE.txt'))
        response = self.client.get(url, REMOTE_ADDR='localhost')
        self.assertEqual(response.status_code, 403)

        # Test that project page shows georestriction message
        url = reverse('published_project', args=(self.open_project.slug,
                                                 self.open_project.version))
        response = self.client.get(url, REMOTE_ADDR='localhost')
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'Data is not available in your region due to legal or policy restrictions',
            response.content
        )

    @mock.patch('physionet.utility.get_country_code')
    def test_blocked_country_credentialed_project(self, mock_get_country_code):
        mock_get_country_code.return_value = 'localhost'
        # Test that direct file access is blocked
        url = reverse('serve_published_project_file', args=(self.credentialed_project.slug,
                                                            self.credentialed_project.version,
                                                            'LICENSE.txt'))
        response = self.client.get(url, REMOTE_ADDR='localhost')
        self.assertEqual(response.status_code, 403)

        # Test that project page shows georestriction message
        url = reverse('published_project', args=(self.credentialed_project.slug,
                                                 self.credentialed_project.version))
        response = self.client.get(url, REMOTE_ADDR='localhost')
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'Data is not available in your region due to legal or policy restrictions',
            response.content
        )

    @mock.patch('physionet.utility.get_country_code')
    def test_allowed_country_open_project(self, mock_get_country_code):
        mock_get_country_code.return_value = 'US'
        # Test that direct file access is allowed for allowed countries
        url = reverse('serve_published_project_file', args=(self.open_project.slug,
                                                            self.open_project.version,
                                                            'LICENSE.txt'))
        response = self.client.get(url, REMOTE_ADDR='192.168.1.1')
        # Should not be blocked by region restriction
        self.assertNotEqual(response.status_code, 403)
        self.assertNotEqual(response.status_code, 404)
        if response.status_code == 200:
            self.assertNotIn(
                b'Data is not available in your region due to legal or policy restrictions',
                response.content
            )

        # Test that project page doesn't show georestriction message
        url = reverse('published_project', args=(self.open_project.slug, self.open_project.version))
        response = self.client.get(url, REMOTE_ADDR='192.168.1.1')
        # Should not be blocked by region restriction
        self.assertNotEqual(response.status_code, 403)
        self.assertNotEqual(response.status_code, 404)
        if response.status_code == 200:
            self.assertNotIn(
                b'Data is not available in your region due to legal or policy restrictions',
                response.content
            )

    @mock.patch('physionet.utility.get_country_code')
    def test_not_georestricted(self, mock_get_country_code):
        mock_get_country_code.return_value = 'localhost'

        # Temporarily set project to non-georestricted for this test
        self.open_project.georestricted = False
        self.open_project.save()

        # Test that non-georestricted projects allow access even from blocked countries
        url = reverse('serve_published_project_file', args=(self.open_project.slug,
                                                            self.open_project.version,
                                                            'LICENSE.txt'))
        response = self.client.get(url, REMOTE_ADDR='localhost')
        # Should not be blocked by region restriction
        self.assertNotEqual(response.status_code, 403)

        # Test that project page doesn't show georestriction message
        url = reverse('published_project', args=(self.open_project.slug, self.open_project.version))
        response = self.client.get(url, REMOTE_ADDR='localhost')
        # Should not be blocked by region restriction
        self.assertNotEqual(response.status_code, 403)
        if response.status_code == 200:
            self.assertNotIn(
                b'Data is not available in your region due to legal or policy restrictions',
                response.content
            )

    def tearDown(self):
        # Reset georestriction flags
        self.credentialed_project.georestricted = False
        self.credentialed_project.save()
        self.open_project.georestricted = False
        self.open_project.save()


class TestDisplayAuthors(TestMixin):
    """Test the display_authors method on projects."""

    def test_display_authors_few(self):
        """Projects with 3 or fewer authors show all names."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        result = project.display_authors()
        self.assertNotIn('et al.', result)
        # Should contain all author names
        for author in project.authors.all():
            self.assertIn(author.get_full_name(), result)

    def test_display_authors_many(self):
        """Projects with more than 3 authors show truncated list."""
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        # This project should have many authors from the fixture
        if project.authors.count() > 3:
            result = project.display_authors()
            self.assertIn('et al.', result)
            # Should only contain first 3 author names
            authors = list(project.authors.all().order_by('display_order'))
            for author in authors[:3]:
                self.assertIn(author.get_full_name(), result)

    def test_display_authors_custom_max(self):
        """Test custom max_authors parameter."""
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        if project.authors.count() > 1:
            result = project.display_authors(max_authors=1)
            authors = list(project.authors.all().order_by('display_order'))
            self.assertIn(authors[0].get_full_name(), result)
            if project.authors.count() > 1:
                self.assertIn('et al.', result)


class TestBibTeXCitation(TestMixin):
    """Test the BibTeX citation generation."""

    def test_bibtex_structure(self):
        """BibTeX output has correct structure."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        bibtex = project.citation_text_bibtex()

        self.assertIn('@article{', bibtex)
        self.assertIn('author = {', bibtex)
        self.assertIn('title = {{', bibtex)
        self.assertIn('journal = {{', bibtex)
        self.assertIn('year = {', bibtex)
        self.assertIn('month = ', bibtex)
        self.assertIn('}', bibtex)

    def test_bibtex_authors_format(self):
        """Authors are formatted as 'Last, First and Last2, First2'."""
        project = PublishedProject.objects.get(title='Demo eICU Collaborative Research Database')
        bibtex = project.citation_text_bibtex()

        authors = project.authors.all().order_by('display_order')
        if authors.count() > 1:
            self.assertIn(' and ', bibtex)

        for author in authors:
            expected_name = author.get_full_name(reverse=True)
            self.assertIn(expected_name, bibtex)

    def test_bibtex_doi_and_url(self):
        """BibTeX includes DOI and URL when available."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        bibtex = project.citation_text_bibtex()

        if project.doi:
            self.assertIn(f'doi = {{{project.doi}}}', bibtex)
            self.assertIn(f'url = {{https://doi.org/{project.doi}}}', bibtex)

    def test_bibtex_version_in_note(self):
        """BibTeX includes version in note field."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        bibtex = project.citation_text_bibtex()

        if project.version:
            self.assertIn(f'note = {{Version {project.version}}}', bibtex)

    def test_bibtex_citation_key(self):
        """Citation key uses site name, slug, and version."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        bibtex = project.citation_text_bibtex()

        version_str = project.version if project.version else ''
        expected_key = f'{settings.SITE_NAME}-{project.slug}-{version_str}'
        self.assertIn(f'@article{{{expected_key},', bibtex)

    def test_bibtex_special_characters_escaped(self):
        """Special characters in title are escaped."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        original_title = project.title

        project.title = 'Test & Title with % special _ chars'
        bibtex = project.citation_text_bibtex()
        self.assertIn(r'Test \& Title with \% special \_ chars', bibtex)

        project.title = 'Price $100 and {braces} with #hashtag'
        bibtex = project.citation_text_bibtex()
        self.assertIn(r'Price \$100 and \{braces\} with \#hashtag', bibtex)

        project.title = original_title

    def test_bibtex_multiword_last_name(self):
        """Multi-word last names are wrapped in braces."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        author = project.authors.first()
        original_last_name = author.last_name

        author.last_name = 'Van der Berg'
        author.save()

        bibtex = project.citation_text_bibtex()
        self.assertIn('{Van der Berg}', bibtex)

        author.last_name = original_last_name
        author.save()

    def test_bibtex_in_citation_text_all(self):
        """BibTeX is included in citation_text_all() output."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        citations = project.citation_text_all()

        self.assertIn('BibTeX', citations)
        self.assertIn('@article{', citations['BibTeX'])


class TestProjectViewsMetric(TestMixin):
    """Test the project views metric on published project pages."""

    def setUp(self):
        """Clear AccessLog data and cached view counts before each test."""
        super().setUp()
        Log.objects.all().delete()
        cache.clear()

    def add_version(self, project, version):
        """Create another published version of a project."""
        new_version = PublishedProject.objects.get(pk=project.pk)
        new_version.pk = None
        new_version.id = None
        new_version.version = version
        new_version.version_order = project.version_order + 1
        new_version.is_latest_version = False
        new_version.doi = None
        new_version.public_project_uuid = uuid.uuid4()
        new_version.submission_slug = f'{project.submission_slug}-{version}'
        new_version.save()
        return new_version

    def log_view(self, project, email):
        AccessLog.objects.create(
            user=User.objects.get(email=email),
            object_id=project.id,
            content_type=ContentType.objects.get_for_model(project),
            data='',
        )

    def test_project_views_count_displayed(self):
        """Project views count is displayed on the published project page."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project',
                                           args=(project.slug, project.version)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Current Version')
        self.assertContains(response, 'All Versions')
        self.assertEqual(response.context['project_views_count'], 0)
        self.assertEqual(response.context['all_versions_views_count'], 0)

    def test_project_views_increments_on_authenticated_view(self):
        """Project views count increments when authenticated user views files."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')

        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        # First visit creates the AccessLog
        self.client.get(reverse('published_project',
                                args=(project.slug, project.version)))
        # Counts are cached, so the new view appears once the cache expires
        cache.clear()
        response = self.client.get(reverse('published_project',
                                           args=(project.slug, project.version)))
        self.assertEqual(response.context['project_views_count'], 1)
        self.assertEqual(response.context['all_versions_views_count'], 1)

    def test_view_counts_multiple_versions(self):
        """Counts are per version, and the all-versions count is their sum."""
        v1 = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        v2 = self.add_version(v1, '10.5.25')
        self.log_view(v1, 'rgmark@mit.edu')
        self.log_view(v1, 'rgmark@mit.edu')
        self.log_view(v2, 'rgmark@mit.edu')
        self.log_view(v2, 'admin@mit.edu')

        self.assertEqual(v1.view_count(), 1)
        self.assertEqual(v2.view_count(), 2)
        self.assertEqual(v1.view_count(all_versions=True), 3)
        self.assertEqual(v2.view_count(all_versions=True), 3)
        self.assertEqual(v1.views_by_version(), [
            {'version': v1.version, 'count': 1},
            {'version': v2.version, 'count': 2},
        ])

    def test_view_counts_cached(self):
        """View counts are cached, and refreshed when the cache expires."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        url = reverse('published_project', args=(project.slug, project.version))
        self.log_view(project, 'rgmark@mit.edu')
        self.assertEqual(self.client.get(url).context['project_views_count'], 1)

        self.log_view(project, 'admin@mit.edu')
        self.assertEqual(self.client.get(url).context['project_views_count'], 1)

        cache.clear()
        self.assertEqual(self.client.get(url).context['project_views_count'], 2)

    def test_view_counts_single_query(self):
        """Counts for all versions come from one query, then from the cache."""
        v1 = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        v2 = self.add_version(v1, '10.5.25')
        ContentType.objects.get_for_model(PublishedProject)
        with self.assertNumQueries(1):
            v1.view_count()
            v1.view_count(all_versions=True)
            v2.view_count()
        with self.assertNumQueries(1):
            v1.views_by_version()

    def test_metrics_detail_page_accessible(self):
        """Metrics detail page is publicly accessible."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Metrics')
        self.assertContains(response, 'Project Views')

    def test_metrics_detail_page_context(self):
        """Metrics detail page includes required context data."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertIn('project_views_count', response.context)
        self.assertIn('views_over_time', response.context)
        self.assertIn('views_by_version', response.context)
        self.assertIn('tracking_start_date', response.context)

    def test_metrics_link_on_project_page(self):
        """Project page includes link to metrics detail page."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project',
                                           args=(project.slug, project.version)))
        self.assertContains(response, 'View Details')

    def test_metrics_detail_with_access_data(self):
        """Metrics detail page shows correct counts with access data."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user1 = User.objects.get(email='rgmark@mit.edu')
        user2 = User.objects.get(email='admin@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        # Create access logs for two users
        AccessLog.objects.create(
            user=user1,
            object_id=project.id,
            content_type=content_type,
            data=''
        )
        AccessLog.objects.create(
            user=user2,
            object_id=project.id,
            content_type=content_type,
            data=''
        )

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertEqual(response.context['project_views_count'], 2)
        self.assertEqual(len(response.context['views_by_version']), 1)
        self.assertEqual(response.context['views_by_version'][0]['count'], 2)

    def test_tracking_start_date_with_views(self):
        """Tracking start date is set when views exist."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        AccessLog.objects.create(
            user=user,
            object_id=project.id,
            content_type=content_type,
            data=''
        )

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertIsNotNone(response.context['tracking_start_date'])

    def test_tracking_start_date_without_views(self):
        """Tracking start date is None when no views exist."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertIsNone(response.context['tracking_start_date'])

    def test_unique_viewers_count(self):
        """AccessLog.unique_viewers_count() returns correct count."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user1 = User.objects.get(email='rgmark@mit.edu')
        user2 = User.objects.get(email='admin@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        # Create multiple logs for same user
        AccessLog.objects.create(
            user=user1, object_id=project.id, content_type=content_type, data='')
        AccessLog.objects.create(
            user=user1, object_id=project.id, content_type=content_type, data='')
        AccessLog.objects.create(
            user=user2, object_id=project.id, content_type=content_type, data='')

        logs = AccessLog.objects.filter(object_id=project.id, content_type=content_type)
        self.assertEqual(logs.unique_viewers_count(), 2)

    def test_unique_viewers_by_month(self):
        """AccessLog.unique_viewers_by_month() counts unique users per month."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user1 = User.objects.get(email='rgmark@mit.edu')
        user2 = User.objects.get(email='admin@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        now = timezone.now()
        last_month = now - timedelta(days=35)

        # User1 views in both months (should be counted in both)
        AccessLog.objects.create(
            user=user1, object_id=project.id, content_type=content_type, data='')
        AccessLog.objects.filter(user=user1).update(creation_datetime=last_month)
        AccessLog.objects.create(
            user=user1, object_id=project.id, content_type=content_type, data='')

        # User2 views only this month
        AccessLog.objects.create(
            user=user2, object_id=project.id, content_type=content_type, data='')

        logs = AccessLog.objects.filter(object_id=project.id, content_type=content_type)
        views_by_month = logs.unique_viewers_by_month()

        # Total unique viewers across all time is 2
        self.assertEqual(logs.unique_viewers_count(), 2)

        # Sum of monthly counts is 3 (user1 counted in both months + user2 in current month)
        total_from_months = sum(m['count'] for m in views_by_month)
        self.assertEqual(total_from_months, 3)

    def test_views_over_time_reverse_ordering(self):
        """Views over time are displayed newest month first."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        now = timezone.now()
        old_month = now - timedelta(days=60)

        # Create access logs in two different months
        log1 = AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')
        AccessLog.objects.filter(pk=log1.pk).update(creation_datetime=old_month)
        AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        page = response.context['views_over_time']
        months = [item['month'] for item in page]
        self.assertGreater(months[0], months[1])

    def test_views_over_time_pagination(self):
        """Views over time are paginated with 12 items per page."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        now = timezone.now()
        # Create access logs spanning 14 months
        for i in range(14):
            log = AccessLog.objects.create(
                user=user, object_id=project.id, content_type=content_type, data='')
            AccessLog.objects.filter(pk=log.pk).update(
                creation_datetime=now - relativedelta(months=i))

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        page = response.context['views_over_time']
        self.assertEqual(len(page), 12)
        self.assertTrue(page.has_next())

    def test_views_over_time_page_parameter(self):
        """Page 2 returns the remaining older months."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        now = timezone.now()
        # Create access logs spanning 14 months
        for i in range(14):
            log = AccessLog.objects.create(
                user=user, object_id=project.id, content_type=content_type, data='')
            AccessLog.objects.filter(pk=log.pk).update(
                creation_datetime=now - relativedelta(months=i))

        response = self.client.get(
            reverse('published_project_metrics',
                    args=(project.slug, project.version)) + '?page=2')
        page = response.context['views_over_time']
        self.assertGreater(len(page), 0)
        self.assertLessEqual(len(page), 12)
        self.assertFalse(page.has_next())

    def test_chart_data_in_context(self):
        """chart_data is present in the metrics page context."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertIn('chart_data', response.context)

    def test_chart_data_empty_when_no_views(self):
        """chart_data is empty and no chart is rendered when there are no views."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        self.assertEqual(response.context['chart_data'], [])
        self.assertNotContains(response, 'id="views-chart"')

    def test_chart_data_structure(self):
        """chart_data entries have 'month' and 'count' keys."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        data = response.context['chart_data']
        self.assertGreater(len(data), 0)
        self.assertIn('month', data[0])
        self.assertIn('count', data[0])

    def test_chart_data_rendered_as_json_script(self):
        """chart_data is embedded in the page with json_script."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        month = timezone.localtime().strftime('%b %Y')
        self.assertContains(
            response,
            '<script id="views-chart-data" type="application/json">'
            f'[{{"month": "{month}", "count": 1}}]</script>',
            html=False)

    def test_chart_data_chronological_order(self):
        """chart_data is in chronological order (oldest first)."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        now = timezone.now()
        old_month = now - timedelta(days=60)

        log1 = AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')
        AccessLog.objects.filter(pk=log1.pk).update(creation_datetime=old_month)
        AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        data = response.context['chart_data']
        self.assertEqual(len(data), 2)
        dates = [datetime.strptime(d['month'], '%b %Y') for d in data]
        self.assertLess(dates[0], dates[1])

    def test_chart_data_single_month(self):
        """chart_data with a single month of views produces one entry."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        AccessLog.objects.create(
            user=user, object_id=project.id, content_type=content_type, data='')

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        data = response.context['chart_data']
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['count'], 1)

    def test_chart_data_long_history(self):
        """chart_data spans the full history, not just the first page of the table."""
        project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        user = User.objects.get(email='rgmark@mit.edu')
        content_type = ContentType.objects.get_for_model(project)

        now = timezone.now()
        # Create access logs spanning 36 months
        for i in range(36):
            log = AccessLog.objects.create(
                user=user, object_id=project.id, content_type=content_type, data='')
            AccessLog.objects.filter(pk=log.pk).update(
                creation_datetime=now - relativedelta(months=i))

        response = self.client.get(reverse('published_project_metrics',
                                           args=(project.slug, project.version)))
        data = response.context['chart_data']
        self.assertEqual(len(data), 36)
        self.assertEqual(len(response.context['views_over_time']), 12)
        for entry in data:
            datetime.strptime(entry['month'], '%b %Y')
            self.assertEqual(entry['count'], 1)


class TestFormatChartData(TestCase):
    """Unit tests for the _format_chart_data helper."""

    def test_empty_list(self):
        self.assertEqual(_format_chart_data([]), [])

    def test_formats_month_and_count(self):
        views = [
            {'month': date(2024, 1, 1), 'count': 5},
            {'month': date(2024, 12, 1), 'count': 10},
        ]
        self.assertEqual(_format_chart_data(views), [
            {'month': 'Jan 2024', 'count': 5},
            {'month': 'Dec 2024', 'count': 10},
        ])

    def test_single_month(self):
        """A single data point produces one entry."""
        views = [{'month': date(2025, 6, 1), 'count': 3}]
        self.assertEqual(_format_chart_data(views),
                         [{'month': 'Jun 2025', 'count': 3}])

    def test_long_history(self):
        """100 months of data keep their count and chronological order."""
        views = [
            {'month': date(2017 + i // 12, 1 + i % 12, 1), 'count': i + 1}
            for i in range(100)
        ]
        result = _format_chart_data(views)
        self.assertEqual(len(result), 100)
        self.assertEqual(result[0], {'month': 'Jan 2017', 'count': 1})
        self.assertEqual(result[99], {'month': 'Apr 2025', 'count': 100})

    def test_all_zero_counts(self):
        """Months with zero counts are preserved in the output."""
        views = [
            {'month': date(2025, 1, 1), 'count': 0},
            {'month': date(2025, 2, 1), 'count': 0},
            {'month': date(2025, 3, 1), 'count': 0},
        ]
        result = _format_chart_data(views)
        self.assertEqual(len(result), 3)
        self.assertTrue(all(d['count'] == 0 for d in result))


class TestScholarDataIntegration(TestMixin):
    """
    Test the ScholarData integration on the metrics page.

    The page only reads stored data; fetching happens in a background
    task, so the external API is never called during a web request.
    """

    SCHOLAR_DATA_RESPONSE = {
        'datasetId': 12463514,
        'totalCitations': 42,
        'totalMentions': 0,
        'fujiScore': {
            'score': 85,
            'evaluationDate': '2026-01-02T00:25:27.000Z',
            'metricVersion': '0.8',
            'softwareVersion': '3.5.1',
        },
        'latestDIndex': {
            'score': 7,
            'year': 2025,
        },
    }

    def setUp(self):
        super().setUp()
        self.project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        self.project.doi = '10.1234/test'
        self.project.save()
        self.metrics_url = reverse(
            'published_project_metrics',
            args=(self.project.slug, self.project.version),
        )

    def mock_api_response(self):
        response = mock.Mock()
        response.json.return_value = self.SCHOLAR_DATA_RESPONSE
        return response

    def get_metrics_page(self):
        """Request the metrics page, failing if it calls the external API."""
        with mock.patch('project.tasks.requests.get') as mock_get:
            response = self.client.get(self.metrics_url)
        mock_get.assert_not_called()
        self.assertEqual(response.status_code, 200)
        return response

    @override_settings(ENABLE_SCHOLAR_DATA_API=False)
    def test_disabled(self):
        """Nothing is stored or queued when ENABLE_SCHOLAR_DATA_API is False."""
        response = self.get_metrics_page()
        self.assertIsNone(response.context['scholar_data'])
        self.assertFalse(ScholarData.objects.exists())
        self.assertEqual(Task.objects.count(), 0)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_no_doi(self):
        """Nothing is stored or queued when the project has no DOI."""
        self.project.doi = ''
        self.project.save()
        response = self.get_metrics_page()
        self.assertIsNone(response.context['scholar_data'])
        self.assertFalse(ScholarData.objects.exists())
        self.assertEqual(Task.objects.count(), 0)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_first_view_queues_fetch(self):
        """The first view queues one fetch; the stored data is shown afterwards."""
        response = self.get_metrics_page()
        self.assertIsNone(response.context['scholar_data'])

        # Further views before the fetch has run do not queue duplicates.
        self.get_metrics_page()
        self.assertEqual(Task.objects.count(), 1)
        # Refreshes must not delay other background tasks.
        self.assertEqual(Task.objects.get().priority, -1)

        with mock.patch('project.tasks.requests.get',
                        return_value=self.mock_api_response()) as mock_get:
            self.assertBackgroundTasks(1)
        mock_get.assert_called_once()

        response = self.get_metrics_page()
        self.assertEqual(response.context['scholar_data'], self.SCHOLAR_DATA_RESPONSE)
        self.assertContains(response, 'Total scholarly citations')
        self.assertContains(response, '42')
        self.assertContains(response, 'FUJI Score')
        self.assertContains(response, '85')
        self.assertContains(response, 'D-Index')
        self.assertEqual(Task.objects.count(), 0)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_stale_data_queues_one_refresh(self):
        """Stale data is still shown, and exactly one refresh is queued."""
        ScholarData.objects.create(
            doi=self.project.doi,
            data=self.SCHOLAR_DATA_RESPONSE,
            refresh_datetime=timezone.now() - ScholarData.REFRESH_INTERVAL - timedelta(minutes=1),
        )
        response = self.get_metrics_page()
        self.assertEqual(response.context['scholar_data'], self.SCHOLAR_DATA_RESPONSE)
        self.get_metrics_page()
        self.assertEqual(Task.objects.count(), 1)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_fresh_data_queues_nothing(self):
        """No refresh is queued while the data is fresh."""
        ScholarData.objects.create(
            doi=self.project.doi,
            data=self.SCHOLAR_DATA_RESPONSE,
            refresh_datetime=timezone.now(),
        )
        with CaptureQueriesContext(connection) as queries:
            self.get_metrics_page()
        self.assertEqual(Task.objects.count(), 0)
        writes = [q['sql'] for q in queries
                  if 'scholardata' in q['sql'] and not q['sql'].startswith('SELECT')]
        self.assertEqual(writes, [])

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_queued_fetch_skipped_when_disabled(self):
        """A queued fetch does not call the API if the feature is turned off."""
        self.get_metrics_page()
        with override_settings(ENABLE_SCHOLAR_DATA_API=False), \
                mock.patch('project.tasks.requests.get') as mock_get:
            self.assertBackgroundTasks(1)
        mock_get.assert_not_called()
        self.assertIsNone(ScholarData.objects.get(doi=self.project.doi).data)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_fetch_failure_keeps_previous_data(self):
        """A failed fetch keeps the stored data and does not fail the task."""
        ScholarData.objects.create(
            doi=self.project.doi,
            data=self.SCHOLAR_DATA_RESPONSE,
            refresh_datetime=timezone.now(),
        )
        for error in (requests.ConnectionError, requests.Timeout):
            ScholarData.objects.update(refresh_datetime=timezone.now() - timedelta(days=2))
            self.get_metrics_page()
            with mock.patch('project.tasks.requests.get', side_effect=error):
                self.assertBackgroundTasks(1)
            self.assertEqual(
                ScholarData.objects.get(doi=self.project.doi).data,
                self.SCHOLAR_DATA_RESPONSE,
            )

    def get_landing_page(self):
        """Request the project landing page, failing if it calls the external API."""
        url = reverse('published_project', args=(self.project.slug, self.project.version))
        with mock.patch('project.tasks.requests.get') as mock_get:
            response = self.client.get(url)
        mock_get.assert_not_called()
        self.assertEqual(response.status_code, 200)
        return response

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_landing_page_badge(self):
        """The landing page header shows the stored Dataset Index, linked to the metrics page."""
        ScholarData.objects.create(
            doi=self.project.doi,
            data=self.SCHOLAR_DATA_RESPONSE,
            refresh_datetime=timezone.now(),
        )
        response = self.get_landing_page()
        self.assertContains(response, 'class="badge badge-dataset-index"', count=1)
        self.assertContains(response, '<span class="badge-dataset-index-value">7</span>')
        self.assertContains(response, f'href="{self.metrics_url}" class="badge badge-dataset-index"')
        self.assertEqual(Task.objects.count(), 0)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_landing_page_first_view_queues_fetch(self):
        """With no stored data, the landing page has no badge and queues one fetch."""
        response = self.get_landing_page()
        self.assertNotContains(response, 'badge-dataset-index')
        self.assertEqual(Task.objects.count(), 1)

    @override_settings(ENABLE_SCHOLAR_DATA_API=True)
    def test_landing_page_no_score(self):
        """No badge is shown if the stored data has no D-Index score."""
        for data in ({}, {'latestDIndex': None}, {'latestDIndex': {'score': None, 'year': 2025}}):
            ScholarData.objects.update_or_create(
                doi=self.project.doi,
                defaults={'data': data, 'refresh_datetime': timezone.now()},
            )
            response = self.get_landing_page()
            self.assertNotContains(response, 'badge-dataset-index')

    @override_settings(ENABLE_SCHOLAR_DATA_API=False)
    def test_landing_page_disabled(self):
        """No badge is shown, and nothing is stored, when the feature is off."""
        ScholarData.objects.create(
            doi=self.project.doi,
            data=self.SCHOLAR_DATA_RESPONSE,
            refresh_datetime=timezone.now(),
        )
        response = self.get_landing_page()
        self.assertNotContains(response, 'badge-dataset-index')
        self.assertEqual(Task.objects.count(), 0)


def openalex_work(work_id, title, doi=None, date='2025-01-02', authors=('Ann Lee',), venue='Journal A'):
    """Return a work record in the form the OpenAlex API returns it."""
    return {
        'id': f'https://openalex.org/{work_id}',
        'doi': f'https://doi.org/{doi}' if doi else None,
        'display_name': title,
        'publication_date': date,
        'authorships': [{'author': {'display_name': name}} for name in authors],
        'primary_location': {'source': {'display_name': venue}},
    }


class FakeOpenAlex:
    """
    Stand-in for requests.get that answers OpenAlex API requests.

    The project's DOIs map to work W1 (two DOIs, as OpenAlex merges
    dataset versions) and its paper to W2. W1 is cited by A, B and W2
    (over two pages); W2 is cited by B and C.
    """
    WORK_IDS = {
        'doi:10.1234/test': 'W1',
        'doi:10.1234/core': 'W1',
        'doi:10.5555/paper': 'W2',
    }
    CITING = {
        ('W1', '*'): ([openalex_work('A', 'Paper <i>A</i>', doi='10.1000/A', date='2024-05-01',
                                     authors=('Ann Lee', 'Bo Chen', 'Cy Diaz', 'Di Evans'))],
                      'page2'),
        ('W1', 'page2'): ([openalex_work('B', 'Paper B &amp; more', doi='10.1000/B', date='2026-03-01'),
                           openalex_work('W2', 'The project paper')], 'page3'),
        ('W1', 'page3'): ([], None),
        ('W2', '*'): ([openalex_work('B', 'Paper B', doi='10.1000/B', date='2026-03-01'),
                       openalex_work('C', 'Paper C', date=None, venue=None, authors=())], None),
    }

    def __call__(self, url, params=None, timeout=None):
        path = url.removeprefix(settings.OPENALEX_API_URL + '/')
        response = mock.Mock()
        if path.startswith('works/doi:'):
            work_id = self.WORK_IDS.get(path.removeprefix('works/'))
            if work_id is None:
                error = requests.HTTPError(response=mock.Mock(status_code=404))
                response.raise_for_status.side_effect = error
            response.json.return_value = {'id': f'https://openalex.org/{work_id}'}
        else:
            target = params['filter'].removeprefix('cites:')
            # Cursor paging needs an API key; without one, numbered pages are used.
            if settings.OPENALEX_API_KEY:
                assert params['api_key'] == settings.OPENALEX_API_KEY
                position = params['cursor']
            else:
                assert 'cursor' not in params
                position = {1: '*'}.get(params['page'], f"page{params['page']}")
            results, next_cursor = self.CITING.get((target, position), ([], None))
            response.json.return_value = {'meta': {'next_cursor': next_cursor}, 'results': results}
        return response


@override_settings(OPENALEX_API_URL='https://openalex.test', OPENALEX_API_KEY='test-key')
class TestCitingWorks(TestMixin):
    """
    Test the list of works citing a project, fetched from OpenAlex.

    Pages only read stored data; fetching happens in a background task,
    so the external API is never called during a web request.
    """

    def setUp(self):
        super().setUp()
        self.project = PublishedProject.objects.get(title='Demo ECG Signal Toolbox')
        self.project.doi = '10.1234/test'
        self.project.save()
        self.core_project = self.project.core_project
        self.core_project.doi = '10.1234/core'
        self.core_project.save()
        self.project.publications.all().delete()
        PublishedPublication.objects.create(
            project=self.project, citation='The project paper', url='https://doi.org/10.5555/PAPER')
        self.landing_url = reverse('published_project', args=(self.project.slug, self.project.version))
        self.citations_url = reverse('published_project_citations',
                                     args=(self.project.slug, self.project.version))

    def get_page(self, url, status=200):
        """Request a page, failing if it calls the external API."""
        with mock.patch('project.openalex.requests.get') as mock_get:
            response = self.client.get(url)
        mock_get.assert_not_called()
        self.assertEqual(response.status_code, status)
        return response

    def run_refresh(self, fake=None):
        """Run the queued refresh task against a fake OpenAlex API."""
        with mock.patch('project.openalex.requests.get', side_effect=fake or FakeOpenAlex()):
            self.assertBackgroundTasks(1)

    def stored_works(self):
        return {
            w.openalex_id: (w.cites_dataset, w.cites_publication)
            for w in CitingWork.objects.filter(core_project=self.core_project)
        }

    @override_settings(ENABLE_OPENALEX_API=False)
    def test_disabled(self):
        """Nothing is shown or queued when ENABLE_OPENALEX_API is False."""
        response = self.get_page(self.landing_url)
        self.assertEqual(response.context['citing_works_count'], 0)
        self.assertNotContains(response, 'id="cited-by"')
        self.get_page(self.citations_url, status=404)
        self.assertFalse(CitingWorksRefresh.objects.exists())
        self.assertEqual(Task.objects.count(), 0)

    @override_settings(ENABLE_OPENALEX_API=True)
    def test_first_view_queues_fetch(self):
        """The first view queues one fetch; the stored list is shown afterwards."""
        response = self.get_page(self.landing_url)
        self.assertNotContains(response, 'id="cited-by"')
        self.get_page(self.landing_url)
        self.get_page(self.citations_url)
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(Task.objects.get().priority, -1)

        self.run_refresh()
        self.assertEqual(self.stored_works(), {
            'A': (True, False),
            'B': (True, True),
            'C': (False, True),
        })
        self.assertIsNotNone(CitingWorksRefresh.objects.get(core_project=self.core_project).fetch_datetime)
        # HTML tags and entities are removed from titles
        self.assertEqual(CitingWork.objects.get(openalex_id='A').title, 'Paper A')
        self.assertEqual(CitingWork.objects.get(openalex_id='B').title, 'Paper B & more')

        response = self.get_page(self.landing_url)
        self.assertEqual(response.context['citing_works_count'], 3)
        # Newest first, undated last
        self.assertEqual([w.openalex_id for w in response.context['citing_works']], ['B', 'A', 'C'])
        self.assertContains(response, 'id="cited-by"')
        self.assertContains(response, 'Paper A')
        self.assertContains(response, 'Ann Lee, Bo Chen, Cy Diaz et al.\n')
        self.assertNotContains(response, 'et al..')
        self.assertContains(response, 'https://doi.org/10.1000/a')
        self.assertContains(response, 'https://openalex.org/C')
        self.assertContains(response, self.citations_url)

        response = self.get_page(self.citations_url)
        self.assertContains(response, 'or its primary paper')
        self.assertContains(response, 'Cites:\n          dataset, paper')
        self.assertEqual(Task.objects.count(), 0)

    @override_settings(ENABLE_OPENALEX_API=True, OPENALEX_API_KEY='')
    def test_without_api_key(self):
        """Without an API key, numbered pages are used and give the same list."""
        self.get_page(self.landing_url)
        self.run_refresh()
        self.assertEqual(self.stored_works(), {
            'A': (True, False),
            'B': (True, True),
            'C': (False, True),
        })

    @override_settings(ENABLE_OPENALEX_API=True)
    def test_stale_list_queues_one_refresh(self):
        """A stale list is still shown, and exactly one refresh is queued."""
        self.get_page(self.landing_url)
        self.run_refresh()
        CitingWorksRefresh.objects.update(
            refresh_datetime=timezone.now() - CitingWorksRefresh.REFRESH_INTERVAL - timedelta(minutes=1))
        response = self.get_page(self.landing_url)
        self.assertEqual(response.context['citing_works_count'], 3)
        self.get_page(self.landing_url)
        self.assertEqual(Task.objects.count(), 1)

    @override_settings(ENABLE_OPENALEX_API=True)
    def test_fetch_failure_keeps_previous_list(self):
        """A failed fetch keeps the stored list and does not fail the task."""
        self.get_page(self.landing_url)
        self.run_refresh()
        for error in (requests.ConnectionError, requests.Timeout):
            CitingWorksRefresh.objects.update(refresh_datetime=timezone.now() - timedelta(days=30))
            self.get_page(self.landing_url)
            self.run_refresh(fake=mock.Mock(side_effect=error))
            self.assertEqual(len(self.stored_works()), 3)

    @override_settings(ENABLE_OPENALEX_API=True)
    def test_fetch_failure_does_not_log_api_key(self):
        """The API key is sent in the URL, so it is removed from logged errors."""
        self.get_page(self.landing_url)
        error = requests.ConnectionError(
            f'Max retries exceeded with url: /works?select=id&api_key={settings.OPENALEX_API_KEY}')
        with self.assertLogs('project.tasks', level='WARNING') as logs:
            self.run_refresh(fake=mock.Mock(side_effect=error))
        self.assertIn('api_key=[api_key]', logs.output[0])
        self.assertNotIn(settings.OPENALEX_API_KEY, logs.output[0])

    @override_settings(ENABLE_OPENALEX_API=True)
    def test_unknown_dois_and_no_publication(self):
        """DOIs unknown to OpenAlex are skipped; with no paper, only dataset citations are listed."""
        self.project.publications.all().delete()
        self.project.doi = '10.1234/unknown'
        self.project.save()
        self.get_page(self.landing_url)
        self.run_refresh()
        self.assertEqual(self.stored_works(), {'A': (True, False), 'B': (True, False), 'W2': (True, False)})
        response = self.get_page(self.citations_url)
        self.assertNotContains(response, 'Cites:')

    @override_settings(ENABLE_OPENALEX_API=True)
    def test_queued_fetch_skipped_when_disabled(self):
        """A queued fetch does not call the API if the feature is turned off."""
        self.get_page(self.landing_url)
        with override_settings(ENABLE_OPENALEX_API=False), \
                mock.patch('project.openalex.requests.get') as mock_get:
            self.assertBackgroundTasks(1)
        mock_get.assert_not_called()
        self.assertFalse(CitingWork.objects.exists())

    def test_extract_doi(self):
        self.assertEqual(openalex.extract_doi('https://doi.org/10.1038/S41597-022-01899-X'),
                         '10.1038/s41597-022-01899-x')
        self.assertEqual(openalex.extract_doi('doi:10.13026/kpb9-mt58.'), '10.13026/kpb9-mt58')
        self.assertIsNone(openalex.extract_doi('https://example.com/paper'))
        self.assertIsNone(openalex.extract_doi(''))


class TestViewArchiveProject(TestMixin):
    def test_author_view_archive(self):
        """Test that an author can access the project preview of an archived project"""

        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        self.client.post(reverse('project_overview', args=(project.slug,)), data={'delete_project': ''})
        response = self.client.post(reverse('project_preview', args=(project.slug,)))

        self.assertEqual(response.status_code, 200)

    def test_other_user_view_archive(self):
        """
        Test if other users can access the project preview
        of an archived project that they are not an author of
        """

        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')
        self.client.post(reverse('project_overview', args=(project.slug,)), data={'delete_project': ''})

        self.client.login(username='adam_finn@fake_gmail.com', password='Tester11!')
        response = self.client.post(reverse('project_preview', args=(project.slug,)))

        self.assertEqual(response.status_code, 403)

    def test_author_view_archive_30days(self):
        """Test if author access expires after ARCHIVE_VIEW_DAYS days"""

        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        self.client.post(reverse('project_overview', args=(project.slug,)), data={'delete_project': ''})
        project.refresh_from_db()

        project.archive_datetime = timezone.now() - timedelta(days=ARCHIVE_VIEW_DAYS + 1)
        project.save()

        response = self.client.post(reverse('project_preview', args=(project.slug,)))

        self.assertEqual(response.status_code, 403)

    def test_admin_view_archive_30days(self):
        """Test if editor can access archive after ARCHIVE_VIEW_DAYS days"""

        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        self.client.post(reverse('project_overview', args=(project.slug,)), data={'delete_project': ''})
        project.refresh_from_db()
        project.archive_datetime = timezone.now() - timedelta(days=ARCHIVE_VIEW_DAYS + 1)
        project.save()

        self.client.login(username='tompollard', password='Tester11!')

        response = self.client.post(reverse('project_preview', args=(project.slug,)))

        self.assertEqual(response.status_code, 200)

    def test_author_access_archived_overview(self):
        """Test if author can access the project overview of an archived project"""

        project = ActiveProject.objects.get(title='MIMIC-III Clinical Database')
        self.client.login(username='rgmark@mit.edu', password='Tester11!')

        self.client.post(reverse('project_overview', args=(project.slug,)), data={'delete_project': ''})
        response = self.client.post(reverse('project_overview', args=(project.slug,)))

        self.assertEqual(response.status_code, 403)
