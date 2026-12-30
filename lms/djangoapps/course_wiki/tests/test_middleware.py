"""
Tests for wiki middleware.
"""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from django.http import HttpResponse
from django.test import RequestFactory
from django.test.client import Client
from wiki.models import URLPath, reverse

from common.djangoapps.student.tests.factories import InstructorFactory
from lms.djangoapps.course_wiki.middleware import WikiAccessMiddleware
from lms.djangoapps.course_wiki.views import get_or_create_root
from xmodule.modulestore.tests.django_utils import TEST_DATA_SPLIT_MODULESTORE, ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory


class TestWikiAccessMiddleware(ModuleStoreTestCase):
    """Tests for WikiAccessMiddleware."""
    MODULESTORE = TEST_DATA_SPLIT_MODULESTORE

    def setUp(self):
        """Test setup."""
        super().setUp()

        self.wiki = get_or_create_root()

        self.course_math101 = CourseFactory.create(org='edx', number='math101', display_name='2014')
        self.course_math101_instructor = InstructorFactory(course_key=self.course_math101.id, username='instructor', password='secret')  # pylint: disable=line-too-long
        self.wiki_math101 = URLPath.create_article(self.wiki, 'math101', title='math101')

        self.client = Client()
        self.client.login(username='instructor', password='secret')

    def test_url_tranform(self):
        """Test that the correct prefix ('/courses/<course_id>') is added to the urls in the wiki."""
        response = self.client.get('/courses/course-v1:edx+math101+2014/wiki/math101/')
        self.assertContains(response, '/courses/course-v1:edx+math101+2014/wiki/math101/_edit/')
        self.assertContains(response, '/courses/course-v1:edx+math101+2014/wiki/math101/_settings/')

    def test_finds_course_by_wiki_slug(self):
        """Test that finds course by wiki slug, if course id is not present in the url."""
        response = self.client.get('/wiki/math101/')
        request = response.wsgi_request
        self.assertTrue(hasattr(request, 'course'))  # noqa: PT009
        self.assertEqual(request.course.id, self.course_math101.id)  # noqa: PT009

    @patch('lms.djangoapps.course_wiki.middleware.get_course_with_access', Mock())
    def test_url_transform_overlapping_requests(self):
        """Test that a request keeps its course prefix while another request starts and finishes."""
        middleware = WikiAccessMiddleware(Mock())

        def process_view(course):
            request = RequestFactory().get(f'/courses/course-v1:edx+{course}+2014/wiki/{course}/')
            request.user = Mock()
            middleware.process_view(request, Mock(__module__='wiki.views'), (), {})

        # The pool's one thread stands in for the server thread handling request A. It runs
        # every task in that thread's own context, so the prefix that request A's
        # process_view() sets is still there when the second task reverses the URL.
        with ThreadPoolExecutor(max_workers=1) as request_a:
            request_a.submit(process_view, 'math101').result()
            process_view('math102')
            middleware.process_response(RequestFactory().get('/'), HttpResponse())
            url = request_a.submit(reverse, 'wiki:get', kwargs={'path': 'math101/'}).result()

        self.assertEqual(url, '/courses/course-v1:edx+math101+2014/wiki/math101/')  # noqa: PT009
        self.assertEqual(reverse('wiki:get', kwargs={'path': 'math101/'}), '/wiki/math101/')  # noqa: PT009
