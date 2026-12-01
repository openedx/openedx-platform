"""
Public data classes of the offline content application, which ``api.py`` returns.

They are frozen and hold no logic, and this module imports nothing from the application: only the standard
library, attrs and opaque keys.
"""
from datetime import datetime

from attrs import frozen
from opaque_keys.edx.keys import CourseKey, UsageKey


@frozen
class GeneratedArchive:
    """
    The offline archive of one block: its name in the offline content storage, its size in bytes, and its
    generation time, which the mobile applications compare as an opaque ``last_modified``.
    """
    usage_key: UsageKey
    path: str
    size: int
    last_modified: datetime


@frozen
class GenerationResult:
    """
    What one generation pass over a course did. It did nothing when offline content is disabled for the course
    (``enabled``), the course was ``published_again`` since the pass read it (the next pass does the work) or it is
    not available on mobile (``mobile_available``, None when the pass did not read the course). A course that is not
    ``found`` loses its rows. ``supported`` and ``unsupported`` count the published leaf blocks whose type has or
    lacks ``content_view``, ``removed`` the rows removed, and ``to_render`` the supported leaves that a later step
    renders: those whose row is new, ``pending`` or ``failed``, or out of date with the block's publish or settings.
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
    What one prune of a course did: ``removed`` rows went, with their archives. All of the course's rows go when
    offline content is disabled for it (``enabled``), it is not ``found`` or it is not available on mobile
    (``mobile_available``, None when the prune did not read the course), and otherwise those of blocks that are no
    longer published. Nothing goes when the course was ``published_again`` since the prune read it, and the prune
    is run again: no pass is sure to follow that publish.
    """
    course_key: CourseKey
    enabled: bool
    published_again: bool = False
    found: bool = True
    mobile_available: bool | None = None
    removed: int = 0
