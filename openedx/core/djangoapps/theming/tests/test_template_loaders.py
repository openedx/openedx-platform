"""
Tests for the theming aware template loaders.
"""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.template import Context, Engine, TemplateDoesNotExist
from django.test import SimpleTestCase

from openedx.core.djangoapps.theming.template_loaders import ThemeFilesystemLoader


class ThemeTemplateLoaderTests(SimpleTestCase):
    """
    Test that ThemeTemplateLoader's cache keeps the templates of different themes apart.
    """

    def setUp(self):
        super().setUp()
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.themes_dir = Path(temp_dir.name)
        for theme in ('red', 'blue', 'plain'):
            (self.themes_dir / theme).mkdir()
        for theme in ('red', 'blue'):
            (self.themes_dir / theme / 'test.html').write_text(f'The {theme} theme')
        engine = Engine(loaders=['openedx.core.djangoapps.theming.template_loaders.ThemeTemplateLoader'])
        self.loader = engine.template_loaders[0]

    def _render(self, theme):
        """
        Load and render test.html as a request whose site has the given theme would.
        """
        theme_dirs = [self.themes_dir / theme] if theme else None
        with patch.object(ThemeFilesystemLoader, 'get_theme_template_sources', return_value=theme_dirs):
            return self.loader.get_template('test.html').render(Context())

    def test_each_theme_gets_its_own_template(self):
        for _ in range(2):  # The second time, everything comes from the cache.
            assert self._render('red') == 'The red theme'
            assert self._render('blue') == 'The blue theme'
            for theme in ('plain', None):
                with pytest.raises(TemplateDoesNotExist):
                    self._render(theme)
