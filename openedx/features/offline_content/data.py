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

    Its name in the offline content storage, its size in bytes, and its
    generation time, which the mobile applications compare as an opaque ``last_modified``.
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

    ``removed`` counts the rows removed. A generation pass that is done also counts the published leaf blocks whose
    type has or lacks ``content_view`` (``supported``, ``unsupported``) and the supported ones a later step renders
    (``to_render``).
    """
    course_key: CourseKey
    outcome: Outcome
    supported: int = 0
    unsupported: int = 0
    removed: int = 0
    to_render: int = 0
