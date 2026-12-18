"""
Handlers for Content Tagging
"""

import logging

from django.dispatch import receiver
from openedx_events.content_authoring.data import DuplicatedXBlockData, LibraryBlockData, XBlockData
from openedx_events.content_authoring.signals import (
    LIBRARY_BLOCK_DELETED,
    XBLOCK_DELETED,
    XBLOCK_DUPLICATED,
)

from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import SignalHandler, modulestore
from xmodule.modulestore.exceptions import ItemNotFoundError

from . import api
from .api import (
    _delete_object_tags_of_each_object,
    _get_object_ids_of_course_with_object_tags,
    _get_object_ids_with_object_tags,
)
from .types import ContentKey

log = logging.getLogger(__name__)

def _delete_object_tags(content_object: ContentKey) -> None:
    """Delete all object tags of the given XBlock/course/etc."""
    log.info("Deleting tags for %s", content_object)
    # This is super fast; no need to do it from a celery task.
    api.delete_object_tags(str(content_object))


@receiver(XBLOCK_DELETED)
def delete_tag_xblock(**kwargs):
    """
    Delete an XBlock's tags when the block itself is deleted.
    """
    xblock_info = kwargs.get("xblock_info", None)
    if not xblock_info or not isinstance(xblock_info, XBlockData):
        log.error("Received null or incorrect data for event")
        return

    if xblock_info.block_type == "course":
        # The course root block is the course itself, so the object tags of the course key go too.
        _delete_object_tags(xblock_info.usage_key.course_key)

    _delete_object_tags(xblock_info.usage_key)


@receiver(SignalHandler.pre_item_delete)
def delete_object_tags_of_descendant_blocks(**kwargs):
    """
    Delete the object tags of every descendant block of a block that is about to be deleted from draft.

    ``delete_tag_xblock`` removes the deleted block's own object tags, but it runs on XBLOCK_DELETED,
    after the descendant blocks can no longer be read. This receiver runs on the modulestore's
    ``pre_item_delete`` signal, while the descendant blocks can still be loaded.

    A block has one set of object tags, shared by its draft and published copies, because the object id is
    the block's key without a branch. So the cleanup runs once, when the block is deleted from draft. It is
    skipped when the block is removed from the published copy, which happens on an unpublish and as the
    first of the two deletions of a section or subsection.

    Deleting a block from draft removes its descendant blocks' object tags even while the published copy
    still holds those blocks, so a later "discard changes" restores the content without its object tags.
    This matches what ``delete_tag_xblock`` does for the deleted block itself.

    A descendant block whose object tags other data protects keeps them, and a warning is logged. Any other
    failure is logged and ends the cleanup. Neither blocks the deletion.
    """
    usage_key = kwargs.get("usage_key")
    if not usage_key or usage_key.block_type == "course":
        # Deleting a whole course goes through ``delete_course``, which emits ``course_deleted``;
        # the ``delete_object_tags_of_deleted_course`` receiver handles it.
        return
    if usage_key.branch == ModuleStoreEnum.BranchName.published:
        return

    usage_key = usage_key.for_branch(None)
    try:
        deleted_block = modulestore().get_item(usage_key, depth=None)
        descendant_block_ids = []
        stack = list(deleted_block.get_children())
        while stack:
            block = stack.pop()
            descendant_block_ids.append(str(block.usage_key))
            stack.extend(block.get_children())
        # Most blocks have no object tags. One query finds the ones that do, so that the cleanup below only opens
        # a savepoint for those.
        tagged_block_ids = _get_object_ids_with_object_tags(descendant_block_ids)
        deleted_count = _delete_object_tags_of_each_object(tagged_block_ids)
        log.info(
            "Deleted the object tags of %d of %d tagged descendant blocks of deleted block %s",
            deleted_count,
            len(tagged_block_ids),
            usage_key,
        )
    except ItemNotFoundError:
        # The block is already gone, so there is nothing to walk.
        log.debug("XBlock %s not found, skipping the object tag cleanup of its descendant blocks", usage_key)
    # A failure cleaning up object tags must never block the deletion itself, whatever raised it.
    except Exception:  # pylint: disable=broad-except
        log.warning("Unable to delete the object tags of the descendant blocks of %s", usage_key, exc_info=True)


@receiver(SignalHandler.course_deleted)
def delete_object_tags_of_deleted_course(sender, course_key, **kwargs):
    """
    Delete the object tags of a deleted course, of the course key itself and of every block in the course.

    ``delete_course`` sends only ``SignalHandler.course_deleted``, never ``XBLOCK_DELETED``, and sends it
    after the course structure is gone. The blocks can no longer be listed, and the tagging API has no lookup
    by course, so the object ids are found by matching the object ids of the existing object tags against the
    course key. An object whose object tags other data protects keeps them, and a warning is logged. Any other
    failure is logged and ends the cleanup. Neither blocks the deletion.
    """
    try:
        object_ids = _get_object_ids_of_course_with_object_tags(course_key)
        deleted_count = _delete_object_tags_of_each_object(object_ids)
        log.info(
            "Deleted the object tags of %d of %d objects of deleted course %s",
            deleted_count,
            len(object_ids),
            course_key,
        )
    # A failure cleaning up object tags must never block the deletion itself, whatever raised it.
    except Exception:  # pylint: disable=broad-except
        log.warning("Unable to delete the object tags of deleted course %s", course_key, exc_info=True)


@receiver(XBLOCK_DUPLICATED)
def duplicate_tags(**kwargs):
    """
    Duplicates tags associated with an XBlock whenever the block is duplicated to a new location.
    """
    xblock_data = kwargs.get("xblock_info", None)
    if not xblock_data or not isinstance(xblock_data, DuplicatedXBlockData):
        log.error("Received null or incorrect data for event")
        return

    api.copy_object_tags(
        xblock_data.source_usage_key,
        xblock_data.usage_key,
    )


@receiver(LIBRARY_BLOCK_DELETED)
def library_block_deleted(**kwargs) -> None:
    """
    Delete an XBlock's tags when the block itself is deleted.
    """
    library_block_data = kwargs.get("library_block", None)
    if not library_block_data or not isinstance(library_block_data, LibraryBlockData):  # pragma: no cover
        log.error("Received null or incorrect data for event")
        return

    _delete_object_tags(library_block_data.usage_key)
