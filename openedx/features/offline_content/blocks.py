"""
The rules about one block of the published course.

Whether its type has ``content_view``, why not every learner may see it, the hash of the settings its archive is
built with, and its key as the manifest stores it.
"""
import hashlib
import json
from collections.abc import Iterator

from opaque_keys.edx.keys import CourseKey, UsageKey
from xblock.core import XBlock

from xmodule.modulestore.inheritance import InheritanceMixin

CONTENT_VIEW = "content_view"
STAFF_ONLY = "The block is visible to staff only."
GROUP_ACCESS = "The block is restricted to groups of learners."
CONTENT_EXPERIMENT = "The block is in a content experiment."
TIMED_OR_PROCTORED = "The block is in a timed or proctored subsection."


def supports_offline_content(block: XBlock) -> bool:
    """
    Return whether ``block`` can have an offline archive, which is when its class implements ``content_view``.

    Blocks opt in by implementing the view.
    """
    return callable(getattr(block, CONTENT_VIEW, None))


def audience(block: XBlock) -> str:
    """
    Return why not every learner of the course may see ``block``.

    The LMS merges staff-only and group access over the ancestors, so each one's own value counts, and gives a learner
    the children of one group of a content experiment.

    Returns:
        The reason, or "" when every learner may see the block.
    """
    ancestors = list(_ancestors(block))
    subsection = next((each for each in ancestors if each.scope_ids.block_type == "sequential"), None)

    if any(each.visible_to_staff_only for each in (block, *ancestors)):
        return STAFF_ONLY

    if any(any(each.group_access.values()) for each in (block, *ancestors)):
        return GROUP_ACCESS

    if any(each.scope_ids.block_type == "split_test" for each in ancestors):
        return CONTENT_EXPERIMENT

    if subsection is not None and (subsection.is_time_limited or subsection.is_proctored_enabled):
        return TIMED_OR_PROCTORED

    return ""


def settings_hash(block: XBlock, course: XBlock) -> str:
    """
    Return the hash of the settings an archive of ``block`` is built with.

    They are every inheritable field's value as the block sees it, its :func:`audience`, which an ancestor's own value
    can change unseen by the block, the language of ``course``, in which archives are rendered, and its custom CSS and
    JavaScript lists (Advanced Settings), which the packager adds to the archive page.
    """
    values = {name: field.to_json(field.read_from(block)) for name, field in block.fields.items()
              if name in InheritanceMixin.fields}  # pylint: disable=unsupported-membership-test
    values.update(
        audience=audience(block),
        course_language=course.language, course_wide_css=course.course_wide_css, course_wide_js=course.course_wide_js,
    )

    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def canonical(key: CourseKey | UsageKey) -> CourseKey | UsageKey:
    """
    Return the course or usage ``key`` without branch and version, the form the manifest stores and compares.
    """
    return key.for_branch(None).version_agnostic()


def _ancestors(block: XBlock) -> Iterator[XBlock]:
    """
    Yield the ancestors of ``block``, nearest first, through the one parent the store keeps for each block.
    """
    while (block := block.get_parent()) is not None:
        yield block
