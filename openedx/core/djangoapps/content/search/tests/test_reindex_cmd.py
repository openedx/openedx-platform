"""
Tests for the reindex_studio management command and the rebuild_index_incremental Celery task.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from openedx_search.api import RebuildInProgress

from openedx.core.djangolib.testing.utils import skip_unless_cms

from .search_engine import BACKENDS

try:
    from ..tasks import rebuild_index_incremental, rebuild_library_index
except RuntimeError:
    pass


@skip_unless_cms
@override_settings(OPENEDX_SEARCH_BACKENDS=BACKENDS, OPENEDX_SEARCH_DEFAULT_BACKEND="default")
class TestReindexStudioCommand(TestCase):
    """Tests for the reindex_studio management command."""

    @patch("openedx.core.djangoapps.content.search.tasks.rebuild_index_incremental.delay")
    def test_enqueues_task(self, mock_delay):
        """Command enqueues the incremental rebuild task."""
        mock_delay.return_value = Mock(id="fake-task-id")

        call_command("reindex_studio")

        mock_delay.assert_called_once_with()

    @override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND=None)
    def test_disabled(self):
        """Command raises error when no search backend is configured."""
        with pytest.raises(CommandError, match="not enabled"):
            call_command("reindex_studio")

    @patch("openedx.core.djangoapps.content.search.tasks.rebuild_index_incremental.delay")
    @patch("openedx.core.djangoapps.content.search.management.commands.reindex_studio.log")
    def test_incremental_flag_accepted_with_warning(self, mock_log, mock_delay):
        """Passing old flags logs a warning but still enqueues the task."""
        mock_delay.return_value = Mock(id="fake-task-id")

        call_command("reindex_studio", "--incremental", "--init", "--experimental", "--reset")

        assert mock_log.warning.call_count == 4
        mock_delay.assert_called_once_with()

    @patch("openedx.core.djangoapps.content.search.tasks.rebuild_index_incremental.delay")
    @patch("openedx.core.djangoapps.content.search.tasks.rebuild_library_index.delay")
    def test_libraries_only(self, mock_library_delay, mock_incremental_delay):
        """--libraries-only enqueues the library index rebuild and not the full incremental rebuild."""
        mock_library_delay.return_value = Mock(id="fake-task-id")

        call_command("reindex_studio", "--libraries-only")

        mock_library_delay.assert_called_once_with()
        mock_incremental_delay.assert_not_called()


@skip_unless_cms
@override_settings(OPENEDX_SEARCH_BACKENDS=BACKENDS, OPENEDX_SEARCH_DEFAULT_BACKEND="default")
class TestRebuildIndexIncrementalTask(TestCase):
    """Tests for the rebuild_index_incremental Celery task."""

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_calls_rebuild_incremental(self, mock_rebuild):
        """Task calls api.rebuild_index with incremental=True."""
        rebuild_index_incremental()

        mock_rebuild.assert_called_once()
        _, kwargs = mock_rebuild.call_args
        assert kwargs["incremental"] is True

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_rebuild_already_in_progress(self, mock_rebuild):
        """Task exits gracefully if rebuild lock is already held."""
        mock_rebuild.side_effect = RebuildInProgress("a rebuild is already running")

        # Should not raise
        rebuild_index_incremental()

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_other_runtime_error_raised(self, mock_rebuild):
        """Task re-raises errors other than a rebuild already running."""
        mock_rebuild.side_effect = RuntimeError("Something else went wrong")

        with pytest.raises(RuntimeError, match="Something else went wrong"):
            rebuild_index_incremental()

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_idempotent(self, mock_rebuild):
        """Task can be called multiple times safely."""
        rebuild_index_incremental()
        rebuild_index_incremental()

        assert mock_rebuild.call_count == 2


@skip_unless_cms
@override_settings(OPENEDX_SEARCH_BACKENDS=BACKENDS, OPENEDX_SEARCH_DEFAULT_BACKEND="default")
class TestRebuildLibraryIndexTask(TestCase):
    """Tests for the rebuild_library_index Celery task."""

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_rebuilds_libraries_only(self, mock_rebuild):
        """Task rebuilds the library index without reindexing courses."""
        rebuild_library_index()

        mock_rebuild.assert_called_once()
        _, kwargs = mock_rebuild.call_args
        assert kwargs["include_courses"] is False
        assert kwargs.get("incremental", False) is False

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_rebuild_already_in_progress(self, mock_rebuild):
        """Task exits gracefully if the library index rebuild lock is already held."""
        mock_rebuild.side_effect = RebuildInProgress("a rebuild is already running")

        # Should not raise
        rebuild_library_index()

    @patch("openedx.core.djangoapps.content.search.api.rebuild_index")
    def test_other_runtime_error_raised(self, mock_rebuild):
        """Task re-raises errors other than a rebuild already running."""
        mock_rebuild.side_effect = RuntimeError("Something else went wrong")

        with pytest.raises(RuntimeError, match="Something else went wrong"):
            rebuild_library_index()
