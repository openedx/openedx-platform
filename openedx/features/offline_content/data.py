"""
Public data classes of the offline content application, which ``api.py`` returns.
"""
from datetime import datetime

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


@frozen
class GenerationResult:
    """
    An offline content generation result over a course.

    It did nothing when:
        - offline content is disabled for the course - ``enabled``
        - the course was ``published_again`` since the pass read it (the next pass does the work)
        - it is not available on mobile - ``mobile_available``

    A course that is not ``found`` loses its rows.

    ``supported`` and ``unsupported`` count the published blocks whose type has or lacks ``content_view``
    ``removed`` count the rows removed.
    ``to_render`` counts the supported blocks that a later step renders.
    """
    course_key: CourseKey
    enabled: bool
    published_again: bool = False
    found: bool = True
    mobile_available: bool | None = None
    supported: int = 0
    unsupported: int = 0
    removed: int = 0
    to_render: int = 0


@frozen
class PruneResult:
    """
    What one prune of a course did.

    ``published_again``: the course was published again since the prune read it, so nothing was removed; run the
    prune again. ``mobile_available`` is None when the prune did not read the course (offline content disabled),
    found none, or the course was published again.
    """
    course_key: CourseKey
    enabled: bool
    published_again: bool = False
    found: bool = True
    mobile_available: bool | None = None
    removed: int = 0
