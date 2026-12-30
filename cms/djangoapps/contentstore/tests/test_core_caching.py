"""
Tests core caching facilities.
"""

from threading import Thread
from unittest import mock

from django.conf import settings
from django.core.cache import caches
from django.test import TestCase, override_settings
from opaque_keys.edx.locator import AssetLocator, CourseLocator

from common.djangoapps.util.cache import cache as general_cache
from openedx.core.djangoapps.contentserver.caching import del_cached_content, get_cached_content, set_cached_content


class Content:
    """
    Mock cached content
    """
    def __init__(self, location, content):
        self.location = location
        self.content = content

    def get_id(self):
        return self.location.to_deprecated_son()


class CachingTestCase(TestCase):
    """
    Tests for https://edx.lighthouseapp.com/projects/102637/tickets/112-updating-asset-does-not-refresh-the-cached-copy
    """
    unicodeLocation = AssetLocator(CourseLocator('c4x', 'mitX', '800'), 'thumbnail', 'monsters.jpg')
    # Note that some of the parts are strings instead of unicode strings
    nonUnicodeLocation = AssetLocator(CourseLocator('c4x', 'mitX', '800'), 'thumbnail', 'monsters.jpg')
    mockAsset = Content(unicodeLocation, 'my content')

    def test_put_and_get(self):
        set_cached_content(self.mockAsset)
        self.assertEqual(self.mockAsset.content, get_cached_content(self.unicodeLocation).content,  # noqa: PT009
                         'should be stored in cache with unicodeLocation')
        self.assertEqual(self.mockAsset.content, get_cached_content(self.nonUnicodeLocation).content,  # noqa: PT009
                         'should be stored in cache with nonUnicodeLocation')

    def test_delete(self):
        set_cached_content(self.mockAsset)
        del_cached_content(self.nonUnicodeLocation)
        self.assertEqual(None, get_cached_content(self.unicodeLocation),  # noqa: PT009
                         'should not be stored in cache with unicodeLocation')
        self.assertEqual(None, get_cached_content(self.nonUnicodeLocation),  # noqa: PT009
                         'should not be stored in cache with nonUnicodeLocation')


class PerThreadCacheTestCase(TestCase):
    """
    The module-level caches must resolve to the calling thread's backend instance,
    not the one of the thread that imported the module.
    """

    def _get_on_new_thread(self, alias, call):
        """Run `call` on a new thread and return the mock wrapping that thread's own `get`."""
        result = {}

        def run():
            with mock.patch.object(caches[alias], 'get', return_value=None) as mock_get:
                call()
            result['mock_get'] = mock_get

        thread = Thread(target=run)
        thread.start()
        thread.join()
        return result['mock_get']

    def test_content_cache(self):
        alias = 'course_assets' if 'course_assets' in settings.CACHES else 'default'
        location = AssetLocator(CourseLocator('c4x', 'mitX', '800'), 'thumbnail', 'monsters.jpg')
        self._get_on_new_thread(alias, lambda: get_cached_content(location)).assert_called_once()

    def test_general_cache(self):
        alias = 'general' if 'general' in settings.CACHES else 'default'
        self._get_on_new_thread(alias, lambda: general_cache.get('key')).assert_called_once()

    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_falls_back_to_default_when_alias_removed(self):
        # The alias is checked on each access, so overriding CACHES after import still falls back.
        general_cache.set('general-key', 'value')
        location = AssetLocator(CourseLocator('c4x', 'mitX', '800'), 'thumbnail', 'monsters.jpg')
        set_cached_content(Content(location, 'content'))
        assert caches['default'].get('general-key') == 'value'
        # Operators and attribute patching bypass __getattr__, but must fall back too.
        assert 'general-key' in general_cache
        assert general_cache == caches['default']
        with mock.patch.object(general_cache, 'get', return_value='patched'):
            assert general_cache.get('general-key') == 'patched'
        assert get_cached_content(location) is not None
