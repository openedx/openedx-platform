"""
Tests for warmup.py
"""
import sys

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import get_resolver

from openedx.core.lib.warmup import import_stores, load_urls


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
