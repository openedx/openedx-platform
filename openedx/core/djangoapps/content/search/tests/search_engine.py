"""
An in-memory openedx-search engine for the Studio search tests.

The tests go through the real openedx-search API, so documents are validated against the Studio schema and
rebuilds take the library's lease, but the documents land in dictionaries instead of a search engine.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from django.core.cache import caches
from django.test import override_settings
from openedx_search.adapters import (
    Adapter,
    CredentialScope,
    DriftStatus,
    FilterExpression,
    IndexDrift,
    RebuildTarget,
    ReconcileResult,
    SearchCredential,
    SearchQuery,
    SearchResult,
    WriteReceipt,
    register_adapter,
)

ENGINE = "in-memory"
PUBLIC_URL = "http://search.example.com"
BACKENDS = {"default": {"engine": ENGINE, "url": "http://search", "public_url": PUBLIC_URL, "api_key": "key"}}


def _values_at(document: Mapping[str, Any], path: str) -> list:
    """Return every value at a dotted path, looking inside arrays of objects."""
    values: list = [document]
    for part in path.split("."):
        found = []
        for value in values:
            items = value if isinstance(value, list) else [value]
            found.extend(item[part] for item in items if isinstance(item, Mapping) and part in item)
        values = found
    flat = []
    for value in values:
        flat.extend(value if isinstance(value, list) else [value])
    return flat


def matches(document: Mapping[str, Any], expression: FilterExpression) -> bool:
    """Whether a document matches the filter: groups are ANDed, the terms in a group ORed."""
    return all(
        any(set(_values_at(document, term.field)) & set(term.values) for term in group.terms)
        for group in expression
    )


class InMemorySearchEngine:
    """Indexes are dictionaries of documents by id; every operation is recorded in ``calls``."""

    def __init__(self):
        self.indexes: dict[str, dict[str, dict]] = {}
        self.calls: list[tuple] = []
        self.credentials: list[tuple[str, CredentialScope, timedelta]] = []

    def documents(self, index: str) -> list[dict]:
        """The documents in an index, ordered by id."""
        return [self.indexes[index][doc_id] for doc_id in sorted(self.indexes.get(index, {}))]

    def document(self, index: str, doc_id: str) -> dict | None:
        return self.indexes.get(index, {}).get(doc_id)

    def calls_named(self, name: str) -> list[tuple]:
        return [entry for entry in self.calls if entry[0] == name]


class InMemoryAdapter(Adapter):
    """The adapter for one use case on the in-memory engine."""

    store: InMemorySearchEngine

    def _name(self, target: RebuildTarget | None) -> str:
        return target.name if target is not None else self.index

    def validate_schema(self) -> None:
        pass

    def drift(self) -> IndexDrift:
        status = DriftStatus.IN_SYNC if self.index in self.store.indexes else DriftStatus.MISSING
        self.store.calls.append(("drift", self.index))
        return IndexDrift(index=self.index, version=self.schema.version, status=status)

    def reconcile(self) -> ReconcileResult:
        created = self.index not in self.store.indexes
        self.store.indexes.setdefault(self.index, {})
        self.store.calls.append(("reconcile", self.index))
        return ReconcileResult(index=self.index, version=self.schema.version, changed=created)

    def begin_rebuild(self, target: RebuildTarget) -> None:
        self.store.indexes[target.name] = {}
        self.store.calls.append(("begin_rebuild", self.index))

    def commit_rebuild(self, target: RebuildTarget) -> None:
        self.store.indexes[self.index] = self.store.indexes.pop(target.name)
        self.store.calls.append(("commit_rebuild", self.index))

    def abort_rebuild(self, target: RebuildTarget) -> None:
        self.store.indexes.pop(target.name, None)
        self.store.calls.append(("abort_rebuild", self.index))

    def upsert(self, documents, target: RebuildTarget | None = None) -> WriteReceipt:
        index = self.store.indexes.setdefault(self._name(target), {})
        for document in documents:
            index[document["id"]] = copy.deepcopy(dict(document))
        self.store.calls.append(("upsert", self._name(target), [document["id"] for document in documents]))
        # Incomplete, so the platform's wait loop checks the write the way it does on Meilisearch.
        return WriteReceipt(task_id=len(self.store.calls), complete=False)

    def delete(self, primary_keys=None, *, filter=None, target=None) -> WriteReceipt:  # pylint: disable=redefined-builtin
        name = self._name(target)
        index = self.store.indexes.setdefault(name, {})
        if primary_keys is not None:
            doomed = [doc_id for doc_id in primary_keys if doc_id in index]
        else:
            doomed = [doc_id for doc_id, document in index.items() if matches(document, filter)]
        for doc_id in doomed:
            del index[doc_id]
        self.store.calls.append(("delete", name, primary_keys, filter))
        return WriteReceipt(task_id=len(self.store.calls), complete=False)

    def check_write(self, receipt: WriteReceipt) -> WriteReceipt:
        return WriteReceipt(task_id=receipt.task_id, complete=True, unit=receipt.unit)

    def search(self, query: SearchQuery) -> SearchResult:
        hits = [document for document in self.store.documents(self.index) if matches(document, query.filters)]
        self.store.calls.append(("search", self.index, query))
        return SearchResult(
            documents=tuple(hits[query.offset:query.offset + query.limit]),
            total=len(hits),
            total_is_exact=True,
        )

    def mint_credential(self, scope: CredentialScope, expires_in: timedelta) -> SearchCredential:
        self.store.credentials.append((self.index, scope, expires_in))
        return SearchCredential(url=self.backend.public_url, index_name=self.index, api_key=f"key-for-{self.index}")


def start_in_memory_search(test_case) -> InMemorySearchEngine:
    """
    Point openedx-search at a fresh in-memory engine for the rest of the test, which enables Studio search.
    """
    store = InMemorySearchEngine()
    adapter_class = type("BoundInMemoryAdapter", (InMemoryAdapter,), {"store": store})
    register_adapter(ENGINE, adapter_class, replace=True)
    settings_override = override_settings(OPENEDX_SEARCH_BACKENDS=BACKENDS, OPENEDX_SEARCH_DEFAULT_BACKEND="default")
    settings_override.enable()
    test_case.addCleanup(settings_override.disable)
    # The rebuild lease lives in the cache; a lease left by an aborted rebuild must not leak into the next test.
    caches["default"].clear()
    test_case.addCleanup(caches["default"].clear)
    return store
