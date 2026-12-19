"""
Tests for the system checks in openedx.core.djangoapps.util.checks
"""
import ddt
from django.test import SimpleTestCase, override_settings

from openedx.core.djangoapps.util.checks import check_frontend_urls

ALL_URLS_SET = {
    "LEARNING_MICROFRONTEND_URL": "http://apps.example.com/learning",
    "AUTHN_MICROFRONTEND_URL": "http://apps.example.com/authn",
    "CATALOG_MICROFRONTEND_URL": "http://apps.example.com/catalog",
    "ENABLE_AUTHN_MICROFRONTEND": True,
    "ENABLE_CATALOG_MICROFRONTEND": True,
}


@ddt.ddt
class CheckFrontendUrlsTest(SimpleTestCase):
    """
    Tests for check_frontend_urls
    """

    @override_settings(**ALL_URLS_SET)
    def test_all_set(self):
        assert not check_frontend_urls()

    @override_settings(**{**ALL_URLS_SET, "LEARNING_MICROFRONTEND_URL": None})
    def test_learning_url_always_required(self):
        errors = check_frontend_urls()
        assert [error.id for error in errors] == ["openedx.core.djangoapps.util.E001"]
        assert errors[0].msg == "LEARNING_MICROFRONTEND_URL is not set."
        assert "FRONTEND_SITE_URL" in errors[0].hint

    @ddt.data(
        ("AUTHN_MICROFRONTEND_URL", "ENABLE_AUTHN_MICROFRONTEND", "openedx.core.djangoapps.util.E002"),
        ("CATALOG_MICROFRONTEND_URL", "ENABLE_CATALOG_MICROFRONTEND", "openedx.core.djangoapps.util.E003"),
    )
    @ddt.unpack
    def test_url_required_when_switch_on(self, url_setting, switch_setting, error_id):
        with override_settings(**{**ALL_URLS_SET, url_setting: None}):
            errors = check_frontend_urls()
        assert [error.id for error in errors] == [error_id]
        assert errors[0].msg == f"{switch_setting} is True but {url_setting} is not set."
        assert f"set {switch_setting} = False" in errors[0].hint

    @ddt.data(
        ("AUTHN_MICROFRONTEND_URL", "ENABLE_AUTHN_MICROFRONTEND"),
        ("CATALOG_MICROFRONTEND_URL", "ENABLE_CATALOG_MICROFRONTEND"),
    )
    @ddt.unpack
    def test_url_not_required_when_switch_off(self, url_setting, switch_setting):
        with override_settings(**{**ALL_URLS_SET, url_setting: None, switch_setting: False}):
            assert not check_frontend_urls()
