"""
Tests for warmup.py
"""
import inspect
import sys
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase
from django.test.utils import override_settings
from django.urls import URLResolver, clear_url_caches, get_resolver, reverse
from organizations.models import Organization
from xblock.core import XBlock, XBlockAside
from xblock.runtime import _CLASS_CACHE, Mixologist

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.content_libraries import api as library_api
from openedx.core.djangoapps.xblock import api as xblock_api
from openedx.core.djangoapps.xblock.api import OpenedXContentRuntime
from openedx.core.lib.warmup import import_stores, load_admin_urls, load_urls, mix_xblock_classes
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory


class TestWarmUpSteps(SimpleTestCase):
    """
    Run each warm-up step with nothing mocked, against the URLconf and the stores of whichever
    service's test settings are in use. CI runs this file under both the LMS and the Studio
    settings.

    These tests catch a step that breaks, such as a renamed URL or a change in the shape of the
    store settings. They can't show that a step is what loads the code, because most of it is
    already imported by the time a test runs.

    SimpleTestCase refuses database queries, so these also check that the steps make none.
    """

    def test_load_urls(self):
        load_urls()

        assert settings.ROOT_URLCONF in sys.modules
        assert get_resolver().reverse("heartbeat") == "heartbeat"

    def test_load_admin_urls(self):
        """
        After the step, reversing an admin URL doesn't build any more URL tables.
        """
        clear_url_caches()  # so the step has to build the tables even if an earlier test already did

        load_admin_urls()

        with patch.object(URLResolver, "_populate", autospec=True) as mock_populate:
            assert reverse("admin:index") == "/admin/"
        mock_populate.assert_not_called()

    @override_settings(ROOT_URLCONF="openedx.core.djangoapps.heartbeat.urls")
    def test_load_admin_urls_without_the_admin(self):
        assert "admin" not in get_resolver().namespace_dict

        load_admin_urls()  # doesn't raise NoReverseMatch

    def test_import_stores(self):
        modulestore_settings = settings.MODULESTORE["default"]
        stores = modulestore_settings["OPTIONS"]["stores"]
        assert stores, "The test settings should name at least one store for this test to mean anything."
        engines = [modulestore_settings["ENGINE"], settings.CONTENTSTORE["ENGINE"]]
        engines += [store["ENGINE"] for store in stores]

        import_stores()

        for engine in engines:
            module_name, class_name = engine.rsplit(".", 1)
            assert hasattr(sys.modules[module_name], class_name)

    @patch.dict("xblock.plugin.PLUGIN_CACHE", clear=True)
    @patch.dict("xblock.runtime._CLASS_CACHE", clear=True)
    def test_mix_xblock_classes(self):
        """
        After the step, mixing every block class with either runtime's mixins creates no new
        class, and every lazy class property of the mixed classes and the asides is built.

        The class cache is emptied first, so the step has to mix the classes again even when
        earlier tests have already loaded blocks. The properties are checked in XBlock's own
        cache, because reading one here would build it.
        """
        # pylint: disable=protected-access
        with self.assertNoLogs("openedx.core.lib.warmup", level="ERROR"):
            mix_xblock_classes()
        mixed_count = len(_CLASS_CACHE)

        mixologists = [Mixologist(settings.XBLOCK_MIXINS), Mixologist(OpenedXContentRuntime.MIXINS)]
        classes = [m.mix(cls) for _, cls in XBlock.load_classes() for m in mixologists]
        classes += [cls for _, cls in XBlockAside.load_classes()]

        assert len(_CLASS_CACHE) == mixed_count
        unbuilt = [
            (cls, name)
            for cls in classes
            for name in ("fields", "_combined_services", "_class_tags", "_combined_asides")
            if (prop := inspect.getattr_static(cls, name, None)) and cls not in prop._LazyClassProperty__cache
        ]
        assert not unbuilt


class TestRuntimesUseMixedClasses(ModuleStoreTestCase):
    """
    Check that blocks loaded through the real runtimes get classes that the step already mixed.
    """

    @patch.dict("xblock.runtime._CLASS_CACHE", clear=True)
    def test_real_runtimes(self):
        mix_xblock_classes()
        mixed = set(_CLASS_CACHE.values())

        course = CourseFactory.create()
        html = BlockFactory.create(parent=course, category="html")
        assert type(modulestore().get_item(html.location)) in mixed

        org = Organization.objects.create(name="Org", short_name="org")
        library = library_api.create_library(org=org, slug="lib", title="Library")
        usage_key = library_api.create_library_block(library.key, "html", "html1").usage_key
        library_api.publish_changes(library.key)
        user = UserFactory.create(is_staff=True, is_superuser=True)
        assert type(xblock_api.load_block(usage_key, user)) in mixed
