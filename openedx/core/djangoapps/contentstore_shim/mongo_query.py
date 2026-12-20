"""
Translate the subset of MongoDB query syntax used with
``ContentStore.get_all_content_for_course()`` to Django ORM.

Callers of the legacy ``ContentStore`` API pass MongoDB filter documents and
sort specifications directly to ``get_all_content_for_course()`` (see
``cms/djangoapps/contentstore/asset_storage_handlers.py``). This module converts
them to a ``Q`` object and an ``order_by()`` list, so that the shim can apply
them to a queryset.

It only supports the syntax that the asset handlers use:

* Filters: a dict of conditions, which must all match. Each condition is one of:

  - ``{"$and": [filter, ...]}`` or ``{"$or": [filter, ...]}``
  - ``{field: {"$eq": value}}``
  - ``{field: {"$in": [value, ...]}}`` or ``{field: {"$nin": [value, ...]}}``
  - ``{field: {"$regex": re.escape(text), "$options": "i"}}``, i.e. a
    case-insensitive search for some text. Other regexes are not supported.

* Sorts: a sequence of ``(field, direction)`` pairs, where direction is ``1``
  (ascending) or ``-1`` (descending).

Any other filter raises :class:`UnsupportedQuery`.
"""

from __future__ import annotations

import operator
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import reduce
from typing import Any

from django.db.models import F, OrderBy, Q
from django.db.models.functions import Lower


class UnsupportedQuery(NotImplementedError):
    """
    Raised for MongoDB query syntax that the shim doesn't support.
    """


@dataclass(frozen=True)
class QueryField:
    """
    A field that can be used in MongoDB-style queries, and the Django
    field/annotation that it corresponds to.
    """

    lookup: str
    """The Django field or annotation name to filter and sort on."""
    case_insensitive_sort: bool = False
    """
    Sort case-insensitively, like the legacy store's sort on ``displayname``.
    """


def mongo_filter_to_q(filter_doc: Mapping[str, Any], fields: Mapping[str, QueryField]) -> Q:
    """
    Convert a MongoDB filter document to a ``Q`` object.

    ``fields`` maps the names of the fields that may be used in the filter to
    their Django equivalents.
    """
    q = Q()
    for key, value in filter_doc.items():
        if key in ("$and", "$or"):
            if not value:
                raise UnsupportedQuery(f"{key} must not be empty")  # This is an error in MongoDB too.
            sub_qs = [mongo_filter_to_q(sub_filter, fields) for sub_filter in value]
            q &= reduce(operator.and_ if key == "$and" else operator.or_, sub_qs)
        elif key in fields:
            q &= _condition_to_q(fields[key].lookup, value)
        else:
            raise UnsupportedQuery(f"Unsupported field or operator {key!r}")
    return q


def _condition_to_q(lookup: str, condition: Any) -> Q:
    """
    Convert the condition for a single field, e.g. ``{"$in": [...]}``, to a
    ``Q`` object.

    ``lookup`` is the name of the Django field or annotation.
    """
    operators = set(condition) if isinstance(condition, Mapping) else set()
    if operators == {"$eq"}:
        return Q(**{f"{lookup}__exact": condition["$eq"]})
    if operators == {"$in"}:
        return Q(**{f"{lookup}__in": condition["$in"]})
    if operators == {"$nin"}:
        return ~Q(**{f"{lookup}__in": condition["$nin"]})
    if operators == {"$regex", "$options"} and condition["$options"] == "i":
        pattern = condition["$regex"]
        text = re.sub(r"\\(.)", r"\1", pattern, flags=re.DOTALL)  # Undo re.escape()
        if re.escape(text) == pattern:
            return Q(**{f"{lookup}__icontains": text})
    raise UnsupportedQuery(f"Unsupported condition {condition!r}")


def mongo_sort_to_order_by(
    sort: Sequence[tuple[str, int]] | None, fields: Mapping[str, QueryField]
) -> list[OrderBy]:
    """
    Convert a MongoDB sort specification to a list of expressions for
    ``QuerySet.order_by()``.

    Sorting on a field that's not in ``fields`` is ignored, like sorting on a
    field that doesn't exist in MongoDB.
    """
    order_by: list[OrderBy] = []
    for name, direction in sort or []:
        field = fields.get(name)
        if field is None:
            continue
        expression = Lower(field.lookup) if field.case_insensitive_sort else F(field.lookup)
        order_by.append(expression.asc() if direction == 1 else expression.desc())
    return order_by
