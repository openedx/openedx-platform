"""
Tests for the Studio search index reconciliation.

openedx-search owns drift detection and the settings each engine needs; these tests cover what the platform
does with its result and when it runs.
"""
# pylint: disable=protected-access

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from django.apps import apps
from django.db import DEFAULT_DB_ALIAS
from django.db.models.signals import post_migrate
from django.test import TestCase
from openedx_search.adapters import AdapterError, ReconcileResult
from openedx_search.apps import reconcile_on_migrate

from openedx.core.djangolib.testing.utils import skip_unless_cms

from .search_engine import start_in_memory_search

try:
    from .. import api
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
class TestReconcileOnMigrate(TestCase):
    """openedx-search reconciles the Studio indexes after ``migrate``; the platform connects no handler of its own."""

    def setUp(self):
        super().setUp()
        self.engine = start_in_memory_search(self)

    def test_migrate_reconciles_the_studio_indexes(self):
        reconcile_on_migrate(sender=apps.get_app_config("openedx_search"), using=DEFAULT_DB_ALIAS, plan=[])

        assert self.engine.calls_named("reconcile") == [
            ("reconcile", api.STUDIO_COURSE_INDEX_NAME),
            ("reconcile", api.STUDIO_LIBRARY_INDEX_NAME),
        ]

    def test_only_openedx_search_reconciles_on_migrate(self):
        receivers = [entry[1]() for entry in post_migrate.receivers if entry[1]() is not None]

        assert reconcile_on_migrate in receivers
        platform_receivers = [r for r in receivers if r.__module__.startswith("openedx.core.djangoapps.content.search")]
        assert not platform_receivers
