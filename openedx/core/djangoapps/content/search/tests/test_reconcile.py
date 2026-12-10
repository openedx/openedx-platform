"""
Tests for the Studio search index reconciliation.

openedx-search owns drift detection and the settings each engine needs; these tests cover what the platform
does with its result and when it runs.
"""
# pylint: disable=protected-access

from __future__ import annotations

from unittest.mock import Mock, call, patch

import pytest
from django.test import TestCase, override_settings
from openedx_search.adapters import AdapterError, ReconcileResult

from openedx.core.djangolib.testing.utils import skip_unless_cms

from .search_engine import start_in_memory_search

try:
    from .. import api
    from ..apps import ContentSearchConfig
    from ..handlers import handle_post_migrate
except RuntimeError:
    pass


@skip_unless_cms
class TestReconcileIndexes(TestCase):
    """Tests for reconcile_indexes()."""

    def setUp(self):
        super().setUp()
        self.engine = start_in_memory_search(self)

    def test_reconciles_both_indexes(self):
        api.reconcile_indexes(Mock(), Mock())

        assert self.engine.calls_named("reconcile") == [
            ("reconcile", api.STUDIO_COURSE_INDEX_NAME),
            ("reconcile", api.STUDIO_LIBRARY_INDEX_NAME),
        ]

    def test_changed_index_asks_for_a_reindex(self):
        """A created or reconfigured index may be empty, so the operator is told how to populate it."""
        status_cb, warn_cb = Mock(), Mock()
        results = {
            api.STUDIO_COURSE_USE_CASE: ReconcileResult(index=api.STUDIO_COURSE_INDEX_NAME, version=1, changed=True),
            api.STUDIO_LIBRARY_USE_CASE: ReconcileResult(index=api.STUDIO_LIBRARY_INDEX_NAME, version=1),
        }
        with patch.object(api.search_api, "reconcile", side_effect=results.__getitem__):
            api.reconcile_indexes(status_cb, warn_cb)

        warn_cb.assert_called_once_with(
            f"Studio search index '{api.STUDIO_COURSE_INDEX_NAME}' was created or had its settings updated. "
            "If it is new or empty, run './manage.py cms reindex_studio' to populate it."
        )
        status_cb.assert_called_once_with(
            f"Studio search index '{api.STUDIO_LIBRARY_INDEX_NAME}' is correctly configured. No action needed."
        )

    def test_unreconcilable_index_raises(self):
        """An index openedx-search cannot fix in place (e.g. a wrong primary key) is never dropped."""
        with patch.object(api.search_api, "reconcile", side_effect=AdapterError("wrong primary key")):
            with pytest.raises(AdapterError):
                api.reconcile_indexes(Mock(), Mock())

    @patch("openedx.core.djangoapps.content.search.api.reconcile_indexes")
    def test_init_index_delegates_to_reconcile(self, mock_reconcile):
        """init_index() should delegate to reconcile_indexes()."""
        status_cb = Mock()
        warn_cb = Mock()

        api.init_index(status_cb=status_cb, warn_cb=warn_cb)

        mock_reconcile.assert_called_once_with(status_cb=status_cb, warn_cb=warn_cb)


@skip_unless_cms
class TestHandlePostMigrate(TestCase):
    """Tests for the handle_post_migrate signal handler."""

    def setUp(self):
        super().setUp()
        start_in_memory_search(self)
        self.sender = Mock()
        self.sender.label = ContentSearchConfig.label

    @patch("openedx.core.djangoapps.content.search.handlers.reconcile_indexes")
    def test_calls_reconcile_for_search_app(self, mock_reconcile):
        """Handler calls reconcile_indexes when sender is the search app."""
        handle_post_migrate(sender=self.sender)

        mock_reconcile.assert_called_once()

    @patch("openedx.core.djangoapps.content.search.handlers.reconcile_indexes")
    def test_skips_wrong_sender(self, mock_reconcile):
        """Handler does nothing when sender is a different app."""
        sender = Mock()
        sender.label = "some_other_app"

        handle_post_migrate(sender=sender)

        mock_reconcile.assert_not_called()

    @override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND=None)
    @patch("openedx.core.djangoapps.content.search.handlers.reconcile_indexes")
    def test_skips_when_disabled(self, mock_reconcile):
        """Handler does nothing when no search backend is configured."""
        handle_post_migrate(sender=self.sender)

        mock_reconcile.assert_not_called()

    @patch("openedx.core.djangoapps.content.search.handlers.log")
    @patch("openedx.core.djangoapps.content.search.handlers.reconcile_indexes")
    def test_catches_engine_errors(self, mock_reconcile, mock_log):
        """An unreachable or unreconcilable engine is logged, so migrate still completes."""
        for error in (AdapterError("Cannot connect"), RuntimeError("Unexpected")):
            mock_reconcile.side_effect = error

            handle_post_migrate(sender=self.sender)

            assert mock_log.warning.call_args == call(
                "Studio search index reconciliation failed during post_migrate: %s. Will retry on next migrate run.",
                error,
            )

    def test_signal_connected(self):
        """Verify post_migrate signal is connected to handle_post_migrate."""
        from django.db.models.signals import post_migrate

        from ..handlers import handle_post_migrate as handler_fn

        # Check that the handler is in the receivers
        receiver_funcs = [r[1]() for r in post_migrate.receivers if r[1]() is not None]
        assert handler_fn in receiver_funcs, "handle_post_migrate should be connected to post_migrate signal"
