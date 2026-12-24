"""
LegacyLibraryContent: The XBlock used to randomly select a subset of blocks from a "v1" (modulestore-backed) library.

In Studio, it's called the "Randomized Content Module".

In the long-term, this block is deprecated in favor of "v2" (openedx_content-backed) library references:
https://github.com/openedx/edx-platform/issues/32457

We need to retain backwards-compatibility, but please do not build any new features into this.
"""
from __future__ import annotations

import logging
import typing as t

from crum import get_current_user
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from opaque_keys.edx.locator import LibraryLocator, LibraryUsageLocatorV2
from web_fragments.fragment import Fragment
from webob import Response
from xblock.core import XBlock
from xblock.fields import Boolean, Scope, String

from openedx.core.lib import ensure_cms
from xmodule.item_bank_block import ItemBankMixin
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.exceptions import ItemNotFoundError
from xmodule.validation import StudioValidation, StudioValidationMessage
from xmodule.x_module import XModuleToXBlockMixin

if t.TYPE_CHECKING:
    from xmodule.modulestore.mixed import MixedModuleStore


_ = lambda text: text

logger = logging.getLogger(__name__)

ANY_CAPA_TYPE_VALUE = 'any'


def _filter_child(store, usage_key, capa_type):
    """
    Return whether this block is both a problem and has a `capa_type` which is included in the filter.
    """
    from xblock_problem import ProblemBlock  # pylint: disable=import-outside-toplevel

    if usage_key.block_type != "problem":
        return False

    descriptor = store.get_item(usage_key, depth=0)
    assert isinstance(descriptor, ProblemBlock)
    return capa_type in descriptor.problem_types


def _problem_type_filter(store, library, capa_type):
    """ Filters library children by capa type."""
    return [key for key in library.children if _filter_child(store, key, capa_type)]


def _sync_children(
    store: MixedModuleStore,
    user_id: int | None,
    dest_block: LegacyLibraryContentBlock,
    library_version: str | None,
) -> None:
    """
    Copy the children of `dest_block` from its source library, at `library_version` or latest (`None`).

    Raises ObjectDoesNotExist if the library or version cannot be found.
    """
    source_blocks = []
    library_key = dest_block.source_library_key.for_branch(
        ModuleStoreEnum.BranchName.library
    ).for_version(library_version)
    try:
        library = store.get_library(library_key, remove_version=False, remove_branch=False, head_validation=False)
    except ItemNotFoundError as exc:
        if library_version:
            raise ObjectDoesNotExist(f"Version {library_version} of library {library_key} not found.") from exc
        raise ObjectDoesNotExist(f"Library {library_key} not found.") from exc
    filter_children = (dest_block.capa_type != ANY_CAPA_TYPE_VALUE)
    if filter_children:
        # Apply simple filtering based on CAPA problem types:
        source_blocks.extend(_problem_type_filter(store, library, dest_block.capa_type))
    else:
        source_blocks.extend(library.children)
    with store.bulk_operations(dest_block.scope_ids.usage_id.context_key):
        dest_block.source_library_version = str(library.location.library_key.version_guid)
        store.update_item(dest_block, user_id)
        dest_block.children = store.copy_from_template(
            source_blocks, dest_block.location, user_id, head_validation=True
        )
        # ^-- copy_from_template updates the children in the DB
        # but we must also set .children here to avoid overwriting the DB again


def _copy_overrides(
    store: MixedModuleStore,
    user_id: int | None,
    source_block: LegacyLibraryContentBlock,
    dest_block: LegacyLibraryContentBlock
) -> None:
    """
    Copy any overrides the user has made on children of `source` over to the children of `dest_block`, recursively.
    """
    for field in source_block.fields.values():
        if field.scope == Scope.settings and field.is_set_on(source_block):
            setattr(dest_block, field.name, field.read_from(source_block))
    if source_block.has_children:
        for source_child_key, dest_child_key in zip(source_block.children, dest_block.children):  # noqa: B905
            _copy_overrides(
                store=store,
                user_id=user_id,
                source_block=store.get_item(source_child_key),
                dest_block=store.get_item(dest_child_key),
            )
    store.update_item(dest_block, user_id)


def _current_user_id() -> int | None:
    """
    The id of the user making the current request, if any.
    """
    user = get_current_user()
    return user.id if user else None


@XBlock.wants('studio_user_permissions')  # Only available in CMS.
class LegacyLibraryContentBlock(ItemBankMixin, XModuleToXBlockMixin, XBlock):
    """
    An XBlock whose children are chosen dynamically from a legacy (v1) content library.
    Can be used to create randomized assessments among other things.

    Note: technically, all matching blocks from the content library are added
    as children of this block, but only a subset of those children are shown to
    any particular student.

    Legacy libraries are deprecated, so this block only supports what existing courses need:

    * Supported: rendering for learners, its remaining settings (``max_count``,
      ``allow_resetting_children``, ``display_name``), and migration to a Problem Bank once its source
      library has been migrated to a Content Library ("Update reference").
    * Not supported: picking or changing the source library or problem type, and syncing new
      content from the legacy library. Use a Problem Bank instead.

    This block will be removed in the Yucca release.
    """
    display_name = String(
        display_name=_("Display Name"),
        help=_("The display name for this component."),
        default="Randomized Content Block",
        scope=Scope.settings,
    )
    source_library_id = String(
        display_name=_("Library"),
        help=_("Select the library from which you want to draw content."),
        scope=Scope.settings,
    )
    source_library_version = String(
        # This is a hidden field that stores the version of source_library when we last pulled content from it
        display_name=_("Library Version"),
        scope=Scope.settings,
    )
    capa_type = String(
        display_name=_("Problem Type"),
        help=_('Choose a problem type to fetch from the library. If "Any Type" is selected no filtering is applied.'),
        default=ANY_CAPA_TYPE_VALUE,
        scope=Scope.settings,
    )
    # This is a hidden field that stores whether child blocks are migrated to v2, i.e., whether they have an upstream.
    # We can never completely remove the legacy library_content block; otherwise, we'd lose student data,
    # (such as selected fields), which tracks the children selected for each user.
    # However, once all legacy libraries are migrated to v2 and removed, this block can be converted into a very thin
    # compatibility wrapper around ItemBankBlock. All other aspects of LegacyLibraryContentBlock (the editor, the child
    # viewer, the block picker, the legacy syncing mechanism, etc.) can then be removed.
    is_migrated_to_v2 = Boolean(
        display_name=_("Is Migrated to library v2"),
        scope=Scope.settings,
        default=False,
    )

    @property
    def source_library_key(self):
        """
        Convenience method to get the library ID as a LibraryLocator and not just a string.
        """
        return LibraryLocator.from_string(self.source_library_id)

    @property
    def is_source_lib_migrated_to_v2(self) -> bool:
        """
        Determines whether the source library has been migrated to v2.
        """
        from cms.djangoapps.modulestore_migrator.api import is_forwarded

        return (
            self.source_library_id
            and self.source_library_version
            and is_forwarded(self.source_library_key)
        )

    @property
    def is_ready_to_migrate_to_v2(self) -> bool:
        """
        Returns whether the block can be migrated to v2.
        """
        return self.is_source_lib_migrated_to_v2 and not self.is_migrated_to_v2

    def author_view(self, context):
        """
        Renders the Studio views.
        Normal studio view: If block is properly configured, displays library status summary
        Studio container view: displays a preview of all possible children.
        """
        if self.is_migrated_to_v2:
            # Show ItemBank UI in this case
            return super().author_view(context)
        fragment = Fragment()
        root_xblock = context.get('root_xblock')
        is_root = root_xblock and root_xblock.location == self.location
        if is_root:
            # User has clicked the "View" link. Show a preview of all possible children:
            if self.children:  # pylint: disable=no-member
                max_count = self.max_count
                if max_count < 0:
                    max_count = len(self.children)

                fragment.add_content(self.runtime.service(self, 'mako').render_cms_template(
                    "library-block-author-preview-header.html", {
                        'max_count': max_count,
                        'display_name': self.display_name or self.url_name,
                    }))
                context['can_edit_visibility'] = False
                context['can_move'] = False
                context['can_collapse'] = True
                self.render_children(context, fragment, can_reorder=False, can_add=False)
        # else: When shown on a unit page, don't show any sort of preview -
        # just the status of this block in the validation area.

        # The following JS is used to make the "Update reference" button work on the unit page and the container view:
        if root_xblock and 'library' in root_xblock.category:
            if root_xblock.source_library_id and len(root_xblock.children) > 0:
                fragment.add_javascript_url(self.runtime.local_resource_url(self, 'public/js/library_content_edit.js'))
        else:
            fragment.add_javascript_url(self.runtime.local_resource_url(self, 'public/js/library_content_edit.js'))

        fragment.initialize_js('LibraryContentAuthorView', {"is_root": is_root})
        return fragment

    @property
    def non_editable_metadata_fields(self):
        non_editable_fields = super().non_editable_metadata_fields
        non_editable_fields.extend([
            LegacyLibraryContentBlock.source_library_version,
            LegacyLibraryContentBlock.is_migrated_to_v2,
            LegacyLibraryContentBlock.capa_type,
            LegacyLibraryContentBlock.source_library_id,
        ])
        return non_editable_fields

    def _validate_sync_permissions(self):
        """
        Raises PermissionDenied() if we can't confirm that user has write on this block and read on source library.

        If source library isn't set, then that's OK.
        """
        if not (user_perms := self.runtime.service(self, 'studio_user_permissions')):
            raise PermissionDenied("Access cannot be validated in the current runtime.")
        if not user_perms.can_write(self.scope_ids.usage_id.context_key):
            raise PermissionDenied(f"Cannot write to block at {self.scope_ids.usage_id}")
        if self.source_library_key:
            if not user_perms.can_read(self.source_library_key):
                raise PermissionDenied(f"Cannot read library at {self.source_library_key}")

    def sync_from_library(self, upgrade_to_latest: bool = False) -> None:
        """
        Synchronize children with source library.

        If `upgrade_to_latest==True` or if source library version is unset, update library version to latest.
        Otherwise, use current source library version.

        Raises ObjectDoesNotExist if library or version is missing.
        """
        ensure_cms("library_content block children may only be synced in a CMS context")
        if not self.source_library_id:
            self.source_library_version = ""
            return
        store = modulestore()
        _sync_children(
            store=store,
            user_id=_current_user_id(),
            dest_block=store.get_item(self.scope_ids.usage_id),
            library_version=(None if upgrade_to_latest else self.source_library_version),
        )

    def studio_post_duplicate(self, store, source_block):
        """
        Used by the studio after basic duplication of a source block. We handle the children
        ourselves, because we have to properly reference the library upstream and set the overrides.

        Otherwise we'll end up losing data on the next refresh.
        """
        if hasattr(super(), 'studio_post_duplicate'):
            super().studio_post_duplicate(store, source_block)

        if self.is_migrated_to_v2:
            # If the block is already migrated to behave like ItemBankBlock
            return False  # Children have not been handled

        self._validate_sync_permissions()
        ensure_cms("library_content block children may only be duplicated in a CMS context")
        if source_block.scope_ids.usage_id.context_key != source_block.scope_ids.usage_id.context_key:
            raise ValueError(
                "Cannot duplicate_children across different learning contexts "
                f"(source={source_block.scope_ids.usage_id}, dest={self.scope_ids.usage_id})"
            )
        if source_block.source_library_key != self.source_library_key:
            raise ValueError(
                "Cannot duplicate_children across different source libraries or versions thereof "
                f"({source_block.source_library_key=}, {self.source_library_key=})."
            )
        # Copy the children at the version pinned on this block (someone may be duplicating an out-of-date block),
        # then copy over any overridden settings the course author applied to the source block's children.
        # As when this ran in a background task, a failure here does not fail the duplication itself.
        user_id = _current_user_id()
        dest_block = store.get_item(self.scope_ids.usage_id)
        try:
            _sync_children(
                store=store, user_id=user_id, dest_block=dest_block, library_version=dest_block.source_library_version
            )
        except Exception:  # pylint: disable=broad-except
            logger.exception('Error importing children for %s', self.scope_ids.usage_id)
            return True
        source_block = store.get_item(source_block.scope_ids.usage_id)
        with store.bulk_operations(source_block.scope_ids.usage_id.context_key):
            try:
                logger.info('Copying Overrides from %s to %s', source_block.scope_ids.usage_id, self.scope_ids.usage_id)
                _copy_overrides(store=store, user_id=user_id, source_block=source_block, dest_block=dest_block)
            except Exception:  # pylint: disable=broad-except
                logger.exception(
                    'Error Copying Overrides from %s to %s', source_block.scope_ids.usage_id, self.scope_ids.usage_id
                )
        return True  # Children have been handled.

    def studio_post_paste(self, store, source_node) -> bool:
        """
        Pull the children from the library, at the version pinned on this block.
        """
        if hasattr(super(), 'studio_post_paste'):
            super().studio_post_paste(store, source_node)

        if self.is_migrated_to_v2:
            # If the block is already migrated to behave like ItemBankBlock
            return False  # Children have not been handled

        self.sync_from_library(upgrade_to_latest=False)
        return True  # Children have been handled

    def v2_update_children_upstream_version(self, user_id=None, persist_publish_state=False):
        """
        Update the upstream and upstream version fields of all children to point to library v2 version of the legacy
        library blocks. This essentially converts this legacy block to new ItemBankBlock.

        If `persist_publish_state` is True, and this block was published prior to the migration
        (with no unpublished changes), it is re-published afterward so that the
        upstream/upstream_version changes reach LMS.
        """
        from cms.djangoapps.modulestore_migrator import api as migrator_api
        store = modulestore()
        with store.bulk_operations(self.course_id):
            was_published = persist_publish_state and not store.has_changes(self)
            children = self.get_children()
            # These are the v1 library item upstream UsageKeys
            child_old_upstream_keys = [
                self.runtime.modulestore.get_block_original_usage(child.usage_key)[0]
                for child in children
            ]
            child_migrations = migrator_api.get_forwarding_for_blocks(child_old_upstream_keys)
            for child, old_upstream_key in zip(children, child_old_upstream_keys):  # noqa: B905
                upstream_migration = child_migrations.get(old_upstream_key)
                if upstream_migration and isinstance(upstream_migration.target_key, LibraryUsageLocatorV2):
                    child.upstream = str(upstream_migration.target_key)
                    if upstream_migration.target_version_num:
                        child.upstream_version = upstream_migration.target_version_num
                else:
                    child.upstream = ""
                # Use `modulestore()` instead of `self.runtime.modulestore` to make sure that the XBLOCK_UPDATED signal
                # is triggered
                store.update_item(child, user_id)
            self.is_migrated_to_v2 = True
            self.save()
            store.update_item(self, user_id)
            if was_published:
                store.publish(self.location, user_id)

    @XBlock.handler
    def upgrade_to_v2_library(self, request=None, suffix=None):
        """
        Upgrate this legacy block to a mode where it behaves like the new ItemBankBlock which uses library v2 blocks as
        children.
        """
        if not self.is_source_lib_migrated_to_v2:
            return Response(_("The source library has not been migrated to version 2"), status=400)
        if self.is_migrated_to_v2:
            return Response(_("The block has already been upgraded to version 2"), status=400)
        # If the source library is migrated but this block still depends on legacy library
        # Migrate the block by setting upstream field to all children blocks
        self.v2_update_children_upstream_version()
        return Response()

    def validate(self):
        """
        Validates the state of this Library Content Block Instance.
        """
        if self.is_migrated_to_v2:
            # If the block is already migrated to v2 i.e. ItemBankBlock
            # super() will call ItemBankMixin.validate() as it is first in inheritance order
            return super().validate()

        # We cannot use `super()` here because we do not want to invoke `ItemBankMixin.validate()`.
        # Instead, we want to use `XBlock.validate`.
        validation = XBlock.validate(self)
        if not isinstance(validation, StudioValidation):
            validation = StudioValidation.copy(validation)
        if not self.source_library_id:
            validation.set_summary(
                StudioValidationMessage(
                    StudioValidationMessage.ERROR,
                    _(
                        "The Randomized Content Block is no longer supported. "
                        "Please delete this component and create a Problem Bank instead."
                    ),
                )
            )
        elif self.is_ready_to_migrate_to_v2:
            validation.set_summary(
                StudioValidationMessage(
                    StudioValidationMessage.WARNING,
                    _(
                        'This legacy library reference is no longer supported, and'
                        ' needs to be updated to receive future changes'
                    ),
                    # TODO: change this to action_runtime_event='...' once the unit page supports that feature.
                    # See https://openedx.atlassian.net/browse/TNL-993
                    action_class='library-block-migrate-btn',
                    # Translators: {refresh_icon} placeholder is substituted to "↻" (without double quotes)
                    action_label=_('{refresh_icon} Update reference').format(refresh_icon='↻'),
                )
            )
        else:
            validation.set_summary(
                StudioValidationMessage(
                    StudioValidationMessage.WARNING,
                    _(
                        "This component uses a legacy library. "
                        "Migrate the library to a Content Library to keep receiving updates."
                    ),
                )
            )
        return validation

    def format_block_keys_for_analytics(self, block_keys: list[tuple[str, str]]) -> list[dict]:
        """
        Implement format_block_keys_for_analytics using the modulestore-specific legacy library original-usage system.
        """
        if self.is_migrated_to_v2:
            return super().format_block_keys_for_analytics(block_keys)

        def summarize_block(usage_key):
            """ Basic information about the given block """
            orig_key, orig_version = self.runtime.modulestore.get_block_original_usage(usage_key)
            return {
                "usage_key": str(usage_key),
                "original_usage_key": str(orig_key.replace(version=None, branch=None)) if orig_key else None,
                "original_usage_version": str(orig_version) if orig_version else None,
            }

        result_json = []
        for block_key in block_keys:
            key = self.context_key.make_usage_key(*block_key)
            info = summarize_block(key)
            info['descendants'] = []
            try:
                block = self.runtime.modulestore.get_item(key, depth=None)  # Load the item and all descendants
                children = list(getattr(block, "children", []))
                while children:
                    child_key = children.pop().replace(version=None, branch=None)
                    child = self.runtime.modulestore.get_item(child_key)
                    info['descendants'].append(summarize_block(child_key))
                    children.extend(getattr(child, "children", []))
            except ItemNotFoundError:
                pass  # The block has been deleted
            result_json.append(info)
        return result_json

    @classmethod
    def get_selected_event_prefix(cls) -> str:
        """
        Prefix for events on `self.selected`.

        We use librarycontent rather than legacylibrarycontent for backwards compatibility (this wasn't always the
        "legacy" library content block :)
        """
        return "edx.librarycontentblock.content"


class LegacyLibrarySummary:
    """
    A library summary object which contains the fields required for library listing on studio.
    """

    def __init__(self, library_locator, display_name):
        """
        Initialize LegacyLibrarySummary

        Arguments:
        library_locator (LibraryLocator):  LibraryLocator object of the library.

        display_name (unicode): display name of the library.
        """
        self.display_name = display_name if display_name else _("Empty")

        self.id = library_locator  # pylint: disable=invalid-name
        self.location = library_locator.make_usage_key('library', 'library')

    @property
    def display_org_with_default(self):
        """
        Org display names are not implemented. This just provides API compatibility with CourseBlock.
        Always returns the raw 'org' field from the key.
        """
        return self.location.library_key.org

    @property
    def display_number_with_default(self):
        """
        Display numbers are not implemented. This just provides API compatibility with CourseBlock.
        Always returns the raw 'library' field from the key.
        """
        return self.location.library_key.library
