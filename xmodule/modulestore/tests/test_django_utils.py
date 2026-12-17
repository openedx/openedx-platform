"""
Tests for the modulestore.django module
"""

from pathlib import Path
from unittest.mock import Mock, patch

import django.utils.translation
import pytest

from xmodule.modulestore.api import get_javascript_i18n_file_path
from xmodule.modulestore.django import XBlockI18nService
from xmodule.modulestore.tests.conftest import create_mock_xblock

JS_XBLOCK = 'my_js_xblock'


def test_get_python_locale_with_atlas_oep58_translations(mock_modern_xblock):
    """
    Test that the XBlockI18nService.get_python_locale() method finds the atlas locale if it exists.

    More on OEP-58 and atlas pull: https://docs.openedx.org/en/latest/developers/concepts/oep58.html.
    """
    i18n_service = XBlockI18nService()
    block = mock_modern_xblock['modern_xblock']
    domain, locale_path = i18n_service.get_python_locale(block)

    assert locale_path.endswith('conf/plugins-locale/xblock.v1/my_modern_xblock'), 'Uses atlas locale if found.'
    assert domain == 'django', 'Uses django domain when atlas locale is found.'


@patch('importlib.resources.files', return_value=Path('/lib/my_legacy_xblock'))
def test_get_python_locale_with_bundled_translations(mock_modern_xblock):
    """
    Ensure that get_python_locale() falls back to XBlock internal translations if atlas translations weren't pulled.

    Pre-OEP-58 translations were stored in the `translations` directory of the XBlock which is
    accessible via the `importlib.resources.files` function.
    """
    i18n_service = XBlockI18nService()
    block = mock_modern_xblock['legacy_xblock']
    domain, path = i18n_service.get_python_locale(block)

    assert path == '/lib/my_legacy_xblock/translations', 'Backward compatible with pre-OEP-58.'
    assert domain == 'text', 'Use the legacy `text` domain for backward compatibility with old XBlocks.'


def test_i18n_service_translator_with_modern_xblock(mock_modern_xblock):
    """
    Ensure the XBlockI18nService uses the atlas translations if found.
    """
    block = mock_modern_xblock['modern_xblock']

    with django.utils.translation.override('fr'):
        i18n_service = XBlockI18nService(block)
        assert i18n_service.translator is django.utils.translation, 'French is not pulled by `mock_modern_xblock`.'

    with django.utils.translation.override('tr'):
        i18n_service = XBlockI18nService(block)
        assert i18n_service.translator is not django.utils.translation, 'Turkish is pulled by `mock_modern_xblock`.'


@pytest.fixture
def js_catalogs(tmp_translations_dir):
    """
    Yield a function that writes compiled JavaScript catalogs for the given locales and returns the XBlock.
    """
    with tmp_translations_dir(xblocks=[(JS_XBLOCK, Mock())]):
        def _write_catalogs(*locales):
            for locale in locales:
                catalog_path = get_javascript_i18n_file_path(JS_XBLOCK, locale)
                catalog_path.parent.makedirs_p()
                catalog_path.write_text('// compiled catalog')
            return create_mock_xblock(JS_XBLOCK)

        with patch('xmodule.modulestore.django.staticfiles_storage.url', side_effect=lambda path: f'/static/{path}'):
            yield _write_catalogs


@pytest.mark.parametrize(('language', 'available_locales', 'expected_locale'), [
    ('ko', ['ko'], 'ko'),
    ('es-419', ['es_419'], 'es_419'),
    ('ko-kr', ['ko'], 'ko'),  # Regional language with only a base catalog, the case from the bug report.
    ('ja-jp', ['ja'], 'ja'),
    ('pt-br', ['pt_BR', 'pt'], 'pt_BR'),  # The exact regional catalog wins over the base one.
])
def test_get_javascript_i18n_catalog_url(js_catalogs, language, available_locales, expected_locale):
    """
    Ensure the JavaScript catalog of the active language is used, falling back to its base language.
    """
    block = js_catalogs(*available_locales)

    with django.utils.translation.override(language):
        url = XBlockI18nService().get_javascript_i18n_catalog_url(block)

    assert url == f'/static/js/xblock.v1-i18n/{JS_XBLOCK}/{expected_locale}.js'


@pytest.mark.parametrize(('language', 'available_locales'), [
    ('ko-kr', []),
    ('ko-kr', ['ja']),
    ('ko', ['ko_KR']),  # The fallback only goes from regional to base, never the other way.
])
def test_get_javascript_i18n_catalog_url_missing(js_catalogs, language, available_locales):
    """
    Ensure no catalog url is returned when neither the exact nor the base language catalog exists.
    """
    block = js_catalogs(*available_locales)

    with django.utils.translation.override(language):
        assert XBlockI18nService().get_javascript_i18n_catalog_url(block) is None
