# pylint: disable=cyclic-import, missing-module-docstring

import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import ddt
import pytest
from django.apps import apps
from django.http import HttpResponse
from django.template import Context, Engine, TemplateDoesNotExist
from django.template.autoreload import get_template_directories
from django.test import SimpleTestCase, TestCase
from django.test.client import RequestFactory
from django.test.utils import override_settings
from edx_django_utils.cache import RequestCache

from common.djangoapps.edxmako import LOOKUP, add_lookup
from common.djangoapps.edxmako.request_context import get_template_request_context
from common.djangoapps.edxmako.services import MakoService
from common.djangoapps.edxmako.shortcuts import (
    is_any_marketing_link_set,
    is_marketing_link_set,
    marketing_link,
    render_to_string,
)
from common.djangoapps.student.tests.factories import UserFactory
from common.djangoapps.util.testing import UrlResetMixin
from openedx.core.djangolib.testing.utils import skip_unless_cms, skip_unless_lms


@ddt.ddt
class ShortcutsTests(UrlResetMixin, TestCase):
    """
    Test the edxmako shortcuts file
    """

    @override_settings(MKTG_URLS={'ROOT': 'https://dummy-root', 'ABOUT': '/about-us'})
    def test_marketing_link(self):
        expected_link = 'https://dummy-root/about-us'
        link = marketing_link('ABOUT')
        assert link == expected_link

    @override_settings(MKTG_URLS={'ROOT': 'https://dummy-root', 'ABOUT': '/about-us'})
    def test_marketing_link_unconfigured(self):
        assert marketing_link('NOT_CONFIGURED') == '#'

    @override_settings(MKTG_URLS={'ROOT': 'https://dummy-root', 'ABOUT': '/about-us'})
    def test_is_marketing_link_set(self):
        assert is_marketing_link_set('ABOUT')
        assert not is_marketing_link_set('NOT_CONFIGURED')

    @override_settings(MKTG_URLS={'ROOT': 'https://dummy-root', 'ABOUT': '/about-us'})
    def test_is_any_marketing_link_set(self):
        assert is_any_marketing_link_set(['ABOUT'])
        assert is_any_marketing_link_set(['ABOUT', 'NOT_CONFIGURED'])
        assert not is_any_marketing_link_set(['NOT_CONFIGURED'])

    @override_settings(MKTG_URLS={'ROOT': 'https://dummy-root', 'TOS': '/tos'})
    @override_settings(MKTG_URL_OVERRIDES={'TOS': 'https://edx.org'})
    def test_override_marketing_link_valid(self):
        link = marketing_link('TOS')
        assert link == 'https://edx.org'

    @override_settings(MKTG_URLS={'ROOT': 'https://dummy-root', 'TOS': '/tos'})
    @override_settings(MKTG_URL_OVERRIDES={'TOS': '123456'})
    def test_override_marketing_link_invalid(self):
        link = marketing_link('TOS')
        assert link == '#'


class AddLookupTests(TestCase):
    """
    Test the `add_lookup` function.
    """

    @patch('common.djangoapps.edxmako.LOOKUP', {})
    def test_with_package(self):
        add_lookup('test', 'management', __name__)
        dirs = LOOKUP['test'].directories
        assert len(dirs) == 1
        assert dirs[0].endswith('management')


class MakoRequestContextTest(TestCase):
    """
    Test MakoMiddleware.
    """

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create()
        self.url = "/"
        self.request = RequestFactory().get(self.url)
        self.request.user = self.user
        self.response = Mock(spec=HttpResponse)

        self.addCleanup(RequestCache.clear_all_namespaces)

    def test_with_current_request(self):
        """
        Test that if get_current_request returns a request, then get_template_request_context
        returns a RequestContext.
        """

        with patch('common.djangoapps.edxmako.request_context.get_current_request', return_value=self.request):
            # requestcontext should not be None.
            assert get_template_request_context() is not None

    def test_without_current_request(self):
        """
        Test that if get_current_request returns None, then get_template_request_context
        returns None.
        """
        with patch('common.djangoapps.edxmako.request_context.get_current_request', return_value=None):
            # requestcontext should be None.
            assert get_template_request_context() is None

    def test_request_context_caching(self):
        """
        Test that the RequestContext is cached in the RequestCache.
        """
        with patch('common.djangoapps.edxmako.request_context.get_current_request', return_value=None):
            # requestcontext should be None, because the cache isn't filled
            assert get_template_request_context() is None

        with patch('common.djangoapps.edxmako.request_context.get_current_request', return_value=self.request):
            # requestcontext should not be None, and should fill the cache
            assert get_template_request_context() is not None

        mock_get_current_request = Mock()
        with patch('common.djangoapps.edxmako.request_context.get_current_request'):
            with patch('common.djangoapps.edxmako.request_context.RequestContext.__init__') as mock_context_init:
                # requestcontext should not be None, because the cache is filled
                assert get_template_request_context() is not None
                mock_context_init.assert_not_called()
        mock_get_current_request.assert_not_called()

        RequestCache.clear_all_namespaces()

        with patch('common.djangoapps.edxmako.request_context.get_current_request', return_value=None):
            # requestcontext should be None, because the cache isn't filled
            assert get_template_request_context() is None

    @skip_unless_lms
    def test_render_to_string_when_no_global_context_lms(self):
        """
        Test render_to_string() when makomiddleware has not initialized
        the threadlocal REQUEST_CONTEXT.context. This is meant to run in LMS.
        """
        assert 'this module is temporarily unavailable' in render_to_string('courseware/error-message.html', None)

    @skip_unless_cms
    def test_render_to_string_when_no_global_context_cms(self):
        """
        Test render_to_string() when makomiddleware has not initialized
        the threadlocal REQUEST_CONTEXT.context. This is meant to run in CMS.
        """
        assert "We're having trouble rendering your component" in render_to_string('html_error.html', None)


@ddt.ddt
class MakoServiceTestCase(TestCase):
    """
    Tests for the MakoService
    """
    @ddt.data(
        (MakoService(),
         '<div id="mako_id" ns="main">Testing the MakoService</div>\n'),
        (MakoService(namespace_prefix='lms.'),
         '<div id="mako_id" ns="main">Testing the MakoService</div>\n'),
    )
    @ddt.unpack
    def test_render_template(self, service, expected_html):
        """
        Tests MakoService.render_template returns the expected rendered content.
        """
        html = service.render_template('templates/edxmako.html', {'element_id': 'mako_id'})
        assert html == expected_html


class MakoLoaderCacheTests(SimpleTestCase):
    """
    Test the template cache in the Django template loaders that support Mako.
    """

    def setUp(self):
        super().setUp()
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.template_dir = Path(temp_dir.name)
        engine = Engine(
            dirs=[self.template_dir],
            loaders=['common.djangoapps.edxmako.makoloader.MakoFilesystemLoader'],
        )
        self.loader = engine.template_loaders[0]

    def _write(self, content):
        """
        Write a template called test.html.
        """
        (self.template_dir / 'test.html').write_text(content)

    def _render(self):
        """
        Load and render test.html.
        """
        return self.loader.get_template('test.html').render(Context({'name': 'World'}))

    def test_template_is_loaded_once(self):
        self._write('Hello, {{ name }}')
        with patch.object(self.loader, 'load_template', wraps=self.loader.load_template) as load_template:
            assert self._render() == 'Hello, World'
            assert self._render() == 'Hello, World'
        load_template.assert_called_once_with('test.html')

    def test_missing_template_is_looked_up_once(self):
        with patch.object(self.loader, 'load_template', wraps=self.loader.load_template) as load_template:
            for _ in range(2):
                with pytest.raises(TemplateDoesNotExist, match='test.html'):
                    self.loader.get_template('test.html')
        load_template.assert_called_once_with('test.html')

    def test_mako_template_is_cached(self):
        self._write('## mako\nHello, ${name}')
        assert self._render() == 'Hello, World'
        assert self.loader.get_template('test.html') is self.loader.get_template('test.html')

    def test_reset_empties_the_cache(self):
        with pytest.raises(TemplateDoesNotExist):
            self._render()
        self._write('Hello, {{ name }}')
        self.loader.reset()
        assert self._render() == 'Hello, World'
        self._write('Goodbye, {{ name }}')
        self.loader.reset()
        assert self._render() == 'Goodbye, World'

    def test_autoreloader_watches_app_templates(self):
        """
        Django's autoreloader resets the loaders only for changes in the directories they say they search.
        """
        app_templates = Path(apps.get_app_config('waffle').path) / 'templates'
        assert app_templates in get_template_directories()
