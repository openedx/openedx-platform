"""
Public data classes of the offline content application, which ``api.py`` returns.
"""
from datetime import datetime
from enum import StrEnum

from attrs import frozen
from opaque_keys.edx.keys import CourseKey, UsageKey


@frozen
class GeneratedArchive:
    """
    The offline archive of one block.

    Attributes:
        usage_key: the block.
        path: its name in the offline content storage.
        size: its size in bytes.
        last_modified: its generation time, which the mobile applications compare as an opaque value.
    """
    usage_key: UsageKey
    path: str
    size: int
    last_modified: datetime


class Outcome(StrEnum):
    """
    How a pass over a course ended: ``done``, or why it did not do all of its work.

    ``published again``: the course was published again since the pass read it, so nothing was removed; the next
    generation pass does the work, and a prune must be run again.
    """
    DONE = "done"
    DISABLED = "disabled"  # offline content is disabled for the course
    NOT_FOUND = "not found"
    NOT_AVAILABLE_ON_MOBILE = "not available on mobile"
    PUBLISHED_AGAIN = "published again"


@frozen
class PassResult:
    """
    What a generation pass or a prune did over a course.

    Only a generation pass that is done counts the published leaf blocks (``supported``, ``unsupported``,
    ``to_render``).

    Attributes:
        course_key: the course.
        outcome: how the pass ended.
        supported: how many published leaf blocks have a type with ``content_view``.
        unsupported: how many have a type without it.
        removed: how many rows were removed.
        to_render: how many supported leaf blocks a later step renders.
    """
    course_key: CourseKey
    outcome: Outcome
    supported: int = 0
    unsupported: int = 0
    removed: int = 0
    to_render: int = 0
