"""
Python API of the offline content application: the only module other code imports, besides ``data.py``.

The read functions are the LMS's read-only access to the manifest (ADR-003, decisions 1 and 6): one query each.
A key with a branch or a version stands for the key without them, the form in which the manifest's key columns
store and compare keys.
"""
from collections.abc import Iterable

from opaque_keys.edx.keys import CourseKey, UsageKey

from . import manifest as _manifest
from .data import GeneratedArchive


def get_course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the offline content versions of ``course_keys`` by course; a course without a version is left out.
    """
    return _manifest.course_versions(course_keys)


def get_generated_archives(usage_keys: Iterable[UsageKey]) -> dict[UsageKey, GeneratedArchive]:
    """
    Return the archives of the blocks of ``usage_keys`` that have a generated one, by usage key without branch and
    version; the other blocks are left out.
    """
    return {archive.usage_key: archive for archive in _manifest.generated_archives(usage_keys)}
