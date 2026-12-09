from django.test import TestCase
from django.urls import reverse


class TestContentOverviewRedirect(TestCase):
    def test_old_content_overview_redirects_to_search_page(self):
        for url in ('/about/content/', '/about/content/?q=ecg'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertRedirects(response, reverse('content_index'), status_code=301)
