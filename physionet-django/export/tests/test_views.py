from html import unescape

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils.html import strip_tags
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework import status

from project.models import CoreProject, PublishedProject, ProjectType, AccessPolicy
from user.models import User


class TestRateLimiting(TestCase):
    """Test rate limiting on API endpoints"""

    def setUp(self):
        """Set up test data"""
        # Throttle counts are kept in the cache, so clear it before and after each test
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()

        self.resource_type = ProjectType.objects.create(
            id=125, name='TestType'
        )
        self.project = PublishedProject.objects.create(
            slug='test-project',
            submission_slug='test-project',
            version='1.0.0',
            title='Test Project',
            abstract='Test abstract',
            resource_type=self.resource_type,
            core_project=CoreProject.objects.create(),
            access_policy=AccessPolicy.CREDENTIALED
        )
        self.user = User.objects.create_user(
            email='rate-limit@example.com', username='ratelimituser',
            password='rate-limit-password', is_active=True,
        )

    def test_anonymous_rate_limit(self):
        """Test rate limiting for anonymous users"""
        url = reverse('published_project_list')

        # Make requests up to the limit
        for _ in range(20):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Next request should be rate limited
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_authenticated_rate_limit(self):
        """Test rate limiting for authenticated users"""
        url = reverse('published_project_list')

        self.client.force_authenticate(user=self.user)

        # Make requests up to the limit
        for _ in range(100):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Next request should be rate limited
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_search_rate_limit(self):
        """Test rate limiting on search endpoint"""
        url = reverse('published_project_search')

        # Make requests up to the limit
        for _ in range(20):
            response = self.client.get(url, {'search_term': 'test'})
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Next request should be rate limited
        response = self.client.get(url, {'search_term': 'test'})
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_project_detail_rate_limit(self):
        """Test rate limiting on project detail endpoint"""
        url = reverse('published_project_detail',
                      kwargs={'project_slug': self.project.slug,
                              'version': self.project.version})

        # Make requests up to the limit
        for _ in range(20):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Next request should be rate limited
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)


class TestAPIFieldSerialization(TestCase):
    """Test that new API fields are correctly serialized"""

    def setUp(self):
        """Set up test data"""
        from project.models import CoreProject, PublishedTopic, License
        from datetime import datetime
        from django.utils import timezone as tz

        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()

        # Create core project
        self.core_project = CoreProject.objects.create()

        # Create license
        self.license, _ = License.objects.get_or_create(
            slug='test-license-slug',
            defaults={
                'name': 'Test License For API',
                'version': '1.0'
            }
        )

        # Create project types for testing
        self.db_type = ProjectType.objects.get_or_create(
            id=0,
            defaults={'name': 'Database', 'description': 'Test database type'}
        )[0]
        self.sw_type = ProjectType.objects.get_or_create(
            id=1,
            defaults={'name': 'Software', 'description': 'Test software type'}
        )[0]
        self.ch_type = ProjectType.objects.get_or_create(
            id=2,
            defaults={'name': 'Challenge', 'description': 'Test challenge type'}
        )[0]
        self.md_type = ProjectType.objects.get_or_create(
            id=3,
            defaults={'name': 'Model', 'description': 'Test model type'}
        )[0]

        # Create published project
        self.project = PublishedProject.objects.create(
            slug='test-api-project',
            submission_slug='test-api-project',
            version='1.0.0',
            title='Test API Project',
            abstract='Test abstract for API',
            short_description='Short desc',
            resource_type=self.db_type,
            access_policy=AccessPolicy.CREDENTIALED,
            core_project=self.core_project,
            license=self.license,
            publish_datetime=tz.make_aware(datetime(2024, 1, 1))
        )

        # Create and add topics
        self.topic1 = PublishedTopic.objects.create(
            description='critical care'
        )
        self.topic2 = PublishedTopic.objects.create(
            description='ehr'
        )
        self.project.topics.add(self.topic1, self.topic2)

    def test_published_project_list_includes_new_fields(self):
        """Test that list endpoint includes resource_type, access_policy, topics"""
        url = reverse('published_project_list')
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Find our test project in the results
        data = response.json()
        results = data.get('results', data) if isinstance(data, dict) else data
        test_project = next(
            (p for p in results if p['slug'] == 'test-api-project'),
            None
        )

        self.assertIsNotNone(test_project, "Test project not found in API response")

        # Verify new fields exist and have correct values
        self.assertEqual(test_project['resource_type'], 'Database')
        self.assertEqual(test_project['access_policy'], 'Credentialed')
        self.assertIn('critical care', test_project['topics'])
        self.assertIn('ehr', test_project['topics'])
        self.assertEqual(len(test_project['topics']), 2)
        self.assertIsNotNone(test_project.get('source_url'))

    def test_published_project_detail_includes_new_fields(self):
        """Test that detail endpoint includes resource_type, access_policy, topics"""
        url = reverse('published_project_detail',
                      kwargs={'project_slug': 'test-api-project',
                              'version': '1.0.0'})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Verify new fields exist and have correct values
        self.assertEqual(data['resource_type'], 'Database')
        self.assertEqual(data['access_policy'], 'Credentialed')
        self.assertIn('critical care', data['topics'])
        self.assertIn('ehr', data['topics'])
        self.assertEqual(len(data['topics']), 2)
        self.assertIsNotNone(data.get('source_url'))

    def test_access_policy_values(self):
        """Test all access policy values serialize correctly"""
        from datetime import datetime
        from django.utils import timezone as tz
        from project.models import CoreProject

        test_cases = [
            (AccessPolicy.OPEN, 'Open'),
            (AccessPolicy.RESTRICTED, 'Restricted'),
            (AccessPolicy.CREDENTIALED, 'Credentialed'),
            (AccessPolicy.CONTRIBUTOR_REVIEW, 'Contributor Review'),
        ]

        for policy_value, expected_name in test_cases:
            with self.subTest(policy=policy_value):
                # Create a new core project for each iteration to avoid uniqueness constraints
                # on (core_project, version) if version is kept constant
                core_project = CoreProject.objects.create(doi=None)

                project = PublishedProject.objects.create(
                    slug=f'test-policy-{policy_value}',
                    submission_slug=f'test-policy-{policy_value}',
                    version='1.0.0',
                    title=f'Test Policy {policy_value}',
                    abstract='Test',
                    resource_type=self.db_type,
                    access_policy=policy_value,
                    core_project=core_project,
                    license=self.license,
                    publish_datetime=tz.make_aware(datetime(2024, 1, 1))
                )

                url = reverse('published_project_detail',
                              kwargs={'project_slug': project.slug,
                                      'version': project.version})
                response = self.client.get(url)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['access_policy'], expected_name)

    def test_resource_type_values(self):
        """Test all resource type values serialize correctly"""
        from datetime import datetime
        from django.utils import timezone as tz
        from project.models import CoreProject

        type_data = [
            (self.db_type, 'Database'),
            (self.sw_type, 'Software'),
            (self.ch_type, 'Challenge'),
            (self.md_type, 'Model'),
        ]

        for project_type, type_name in type_data:
            with self.subTest(resource_type=type_name):
                # Create a new core project for each iteration
                core_project = CoreProject.objects.create(doi=None)

                project = PublishedProject.objects.create(
                    slug=f'test-type-{project_type.id}',
                    submission_slug=f'test-type-{project_type.id}',
                    version='1.0.0',
                    title=f'Test Type {type_name}',
                    abstract='Test',
                    resource_type=project_type,
                    access_policy=AccessPolicy.OPEN,
                    core_project=core_project,
                    license=self.license,
                    publish_datetime=tz.make_aware(datetime(2024, 1, 1))
                )

                url = reverse('published_project_detail',
                              kwargs={'project_slug': project.slug,
                                      'version': project.version})
                response = self.client.get(url)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()['resource_type'], type_name)

    def test_project_without_topics(self):
        """Test that projects without topics return empty list"""
        from datetime import datetime
        from django.utils import timezone as tz
        from project.models import CoreProject

        core_project = CoreProject.objects.create(doi=None)

        project = PublishedProject.objects.create(
            slug='test-no-topics',
            submission_slug='test-no-topics',
            version='1.0.0',
            title='Test No Topics',
            abstract='Test',
            resource_type=self.db_type,
            access_policy=AccessPolicy.OPEN,
            core_project=core_project,
            license=self.license,
            publish_datetime=tz.make_aware(datetime(2024, 1, 1))
        )

        url = reverse('published_project_detail',
                      kwargs={'project_slug': project.slug,
                              'version': project.version})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()['topics'], [])

    def test_backward_compatibility(self):
        """Test that all existing fields are still present"""
        url = reverse('published_project_detail',
                      kwargs={'project_slug': 'test-api-project',
                              'version': '1.0.0'})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Verify all existing fields are still present
        expected_existing_fields = [
            'slug', 'title', 'version', 'abstract', 'license',
            'short_description', 'project_home_page', 'publish_datetime',
            'doi', 'main_storage_size', 'compressed_storage_size'
        ]

        for field in expected_existing_fields:
            self.assertIn(field, data, f"Field '{field}' missing from response")


class TestCitationFields(TestCase):
    """The list and search endpoints include the citations shown on the project page."""

    def setUp(self):
        from datetime import datetime
        from django.utils import timezone as tz
        from project.models import License

        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()
        self.license, _ = License.objects.get_or_create(
            slug='test-citation-license', defaults={'name': 'Test Citation License', 'version': '1.0'})
        self.resource_type = ProjectType.objects.get_or_create(
            id=0, defaults={'name': 'Database', 'description': 'Test database type'})[0]
        self.publish_datetime = tz.make_aware(datetime(2024, 1, 1))
        self.project = self.create_project('test-citation-project')

    def create_project(self, slug, authors=(('Alice', 'Smith'), ('Bob', 'Jones'))):
        from project.models import PublishedAuthor, PublishedPublication

        project = PublishedProject.objects.create(
            slug=slug, submission_slug=slug, version='1.0.0', title=f'Citation test {slug}',
            abstract='Abstract', short_description='Short', access_policy=AccessPolicy.OPEN,
            resource_type=self.resource_type,
            core_project=CoreProject.objects.create(), license=self.license,
            publish_datetime=self.publish_datetime, doi=f'10.13026/{slug}')
        # Created in reverse display order, to check the citation follows display_order
        for order, (first, last) in reversed(list(enumerate(authors, start=1))):
            user = User.objects.create(username=f'{slug}-{order}', email=f'{slug}-{order}@example.com')
            PublishedAuthor.objects.create(project=project, user=user, display_order=order,
                                           first_names=first, last_name=last)
        PublishedPublication.objects.create(project=project, citation=f'Original paper for {slug}.',
                                            url='https://doi.org/10.1000/example')
        return project

    def get_listed(self, slug):
        response = self.client.get(reverse('published_project_list'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return next(p for p in response.json() if p['slug'] == slug)

    def plain_citation(self):
        return unescape(strip_tags(self.project.citation_text('APA')))

    def test_list_includes_citation_and_publication(self):
        listed = self.get_listed('test-citation-project')

        # The page citation is HTML; the API returns it as plain text, like the other two citations.
        self.assertIn('<i>', self.project.citation_text('APA'))
        self.assertEqual(listed['citation'], self.plain_citation())
        self.assertNotIn('<', listed['citation'])
        self.assertNotIn('&amp;', listed['citation'])
        self.assertLess(listed['citation'].index('Smith'), listed['citation'].index('Jones'))
        self.assertIn('10.13026/test-citation-project', listed['citation'])
        self.assertEqual(listed['publication'], {'citation': 'Original paper for test-citation-project.',
                                                 'url': 'https://doi.org/10.1000/example'})

    def test_search_includes_citation_and_publication(self):
        response = self.client.get(reverse('published_project_search'), {'search_term': 'citation'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        listed = next(p for p in response.json() if p['slug'] == 'test-citation-project')

        self.assertEqual(listed['citation'], self.plain_citation())
        self.assertIsNotNone(listed['publication'])

    def test_no_publication(self):
        self.project.publications.all().delete()

        self.assertIsNone(self.get_listed('test-citation-project')['publication'])

    def test_no_authors(self):
        self.project.authors.all().delete()

        self.assertIsNone(self.get_listed('test-citation-project')['citation'])

    def test_legacy_project_has_no_citation(self):
        PublishedProject.objects.filter(pk=self.project.pk).update(is_legacy=True)

        self.assertIsNone(self.get_listed('test-citation-project')['citation'])

    @override_settings(PLATFORM_WIDE_CITATION={'APA': 'Platform citation.', 'BibTeX': None})
    def test_citations_hidden_when_the_page_hides_them(self):
        PublishedProject.objects.filter(pk=self.project.pk).update(display_publications=False)
        listed = self.get_listed('test-citation-project')

        self.assertIsNone(listed['citation'])
        self.assertIsNone(listed['publication'])
        self.assertIsNone(listed['platform_citation'])

    @override_settings(PLATFORM_WIDE_CITATION={'APA': 'Platform citation.', 'BibTeX': None})
    def test_platform_citation_on_each_project(self):
        self.assertEqual(self.get_listed('test-citation-project')['platform_citation'], 'Platform citation.')

    @override_settings(PLATFORM_WIDE_CITATION={'APA': None, 'BibTeX': None})
    def test_platform_citation_is_null_when_not_configured(self):
        self.assertIsNone(self.get_listed('test-citation-project')['platform_citation'])

    def test_list_queries_do_not_grow_with_projects(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as before:
            self.client.get(reverse('published_project_list'))
        self.create_project('test-citation-project-2', authors=(('Carol', 'Lee'), ('Dan', 'Wu'), ('Eve', 'Kim')))
        with CaptureQueriesContext(connection) as after:
            self.client.get(reverse('published_project_list'))

        self.assertEqual(len(after), len(before))
