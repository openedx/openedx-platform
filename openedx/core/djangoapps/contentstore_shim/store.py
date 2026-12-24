"""
A ``ContentStore`` that stores course "Files" as ``openedx_content`` Assets.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from io import BytesIO
from typing import IO, Any, Literal, overload

import crum
from django.db.models import BooleanField, Case, CharField, F, QuerySet, Value, When
from django.db.models.functions import Concat
from django.db.transaction import atomic
from opaque_keys.edx.keys import AssetKey, CourseKey
from openedx_content import api as content_api
from openedx_content.api import AssetPermissions
from openedx_content.models_api import Asset, AssetVersion, LearningPackage, Media, MediaType

from xmodule.contentstore.content import ContentStore, ContentStoreAsset, StaticContent, StaticContentStream
from xmodule.contentstore.routing import copy_course_assets_between_stores
from xmodule.exceptions import NotFoundError
from xmodule.modulestore.django import ASSET_IGNORE_REGEX
from xmodule.util.sandboxing import course_code_library_asset_name

from .models import MediaHashShim
from .mongo_query import QueryField, mongo_filter_to_q, mongo_sort_to_order_by

log = logging.getLogger(__name__)

# Relations from Asset to its published version and that version's Media
_PUBLISHED_VERSION = "publishable_entity__published__version"
_PUBLISHED_MEDIA = f"{_PUBLISHED_VERSION}__assetversion__media"

# The fields of ContentStoreAsset that can be used to filter and sort get_all_content_for_course(), and the
# annotations on the queryset from _listing_queryset() that hold their values.
_LISTING_FIELDS = {
    "displayname": QueryField("shim_displayname", case_insensitive_sort=True),
    "contentType": QueryField("shim_content_type"),
    "uploadDate": QueryField("shim_upload_date"),
    "length": QueryField("shim_length"),
    "locked": QueryField("shim_locked"),
}

# Attributes which can't be changed using set_attrs(). (Same as MongoContentStore.)
_PROTECTED_ATTRS = {"_id", "md5", "uploadDate", "length"}
# Attributes which can be changed using set_attrs(). Unlike MongoContentStore, we can't store arbitrary attributes.
_WRITABLE_ATTRS = {"locked", "displayname"}

# Keys of ContentStoreAsset which are not included in the policy file written by export_all_for_course().
# (Same as MongoContentStore.)
_EXCLUDED_POLICY_KEYS = {"uploadDate", "length", "asset_key"}

_FALLBACK_MEDIA_TYPE = "application/octet-stream"
_MEDIA_TYPE_RE = re.compile(r"[\w.-]+/[\w.-]+(\+[\w.-]+)?")


class VersionedContentStoreShim(ContentStore):
    """
    A ``ContentStore`` that stores each course's Files as Assets in the course's
    ``openedx_content`` Learning Package.

    This implements the legacy ``ContentStore`` API, which has no concept of
    versioning, drafts, or publishing, so:

    * Every change is published immediately.
    * Reads return the published version of each asset.
    * Every save creates a new version, even if nothing has changed, so that the
      upload date shown on the "Files" page is updated. The exception is
      importing a course (``skip_unchanged=True``), so that importing it many
      times doesn't create many identical versions of each file.
    * Deleting an asset soft-deletes it (and publishes the deletion), so its
      history is kept, and saving an asset with the same ``AssetKey`` later will
      restore it with a new version.

    The legacy names of each asset are stored as follows:

    ================================ ========================== ====================
    Legacy                           ``openedx_content``        Example
    ================================ ========================== ====================
    ``AssetKey`` name [1]_           ``Asset.legacy_flat_path`` ``images_photo.png``
    ``displayname`` (``.name``)      ``AssetVersion.title``     ``photo.png``
    ``import_path`` (approximately)  ``Asset.path``             ``images/photo.png``
    ================================ ========================== ====================

    .. [1] ``AssetKey.path``, a.k.a. ``AssetLocator.block_id``

    * ``legacy_flat_path`` is exactly the ``AssetKey`` name, and never changes.
    * ``title`` is exactly the ``displayname``, with no Unicode normalization.
      Each save can change it. (Studio's upload view does NFC-normalize the
      names of uploaded files, before saving them.)
    * ``path`` is set when the asset is first saved, and never changes. It's the
      first of these which is a valid ``Asset.path`` and corresponds to the
      ``AssetKey``:

      1. the ``import_path``, e.g. ``images/photo.png``. Files uploaded to the
         "Files" page don't have one.
      2. the ``displayname``, which is usually the original filename, e.g.
         ``My Photo.png``
      3. the ``AssetKey`` name, e.g. ``My_Photo.png``

    The MD5 hash of each asset's data is stored in
    :class:`~.models.MediaHashShim`. The shim ignores any Assets that don't have
    a ``legacy_flat_path`` (e.g. which were created without using the shim),
    until it saves an asset with the same path.

    Differences from ``MongoContentStore``:

    * Re-importing a course doesn't change the upload date of files that haven't
      changed.
    * Thumbnails are not stored, and there are never any ``thumbnail``-type
      assets. For an image, ``generate_thumbnail()`` returns the image's own
      ``AssetKey`` as the thumbnail location, so that callers which use that
      location without checking whether a thumbnail was created get the full
      image.
    * Only the ``locked`` and ``displayname`` attributes can be changed with
      ``set_attr()``/``set_attrs()``.
    * ``locked`` assets are restricted to enrolled users
      (``AssetPermissions.ENROLLED``), except for the course's Python code
      library (``python_lib.zip``), which is always restricted to staff
      (``AssetPermissions.STAFF``), and can't be locked. It's reported as not
      ``locked``, which is its default in the legacy store, so that the
      contentserver applies its own rules for ``python_lib.zip`` (which allow
      course staff, including organization staff who aren't enrolled in the
      course) instead of requiring enrollment.
    * Any other ``AssetPermissions.STAFF`` assets are reported as ``locked``. The
      shim never creates these, but they can be created using the
      ``openedx_content`` API. Saving or locking one doesn't change its
      permissions, but explicitly setting ``locked`` to False makes it public.
      See the first warning below.
    * ``get_all_content_for_course()`` only supports the subset of MongoDB query
      syntax described in :mod:`.mongo_query`, and ignores the ``user_language``
      filter param.
    * Filtering by ``displayname`` is not exact, because it uses the collation of
      the ``title`` column. On MySQL, that ignores case, accents, and Unicode
      normalization, so ``Photo.png`` also matches ``photo.png``. See the
      second warning below.
    * The ``import_path`` of an asset is its ``path``, or ``None`` if that's the
      same as the ``AssetKey`` name. So an ``import_path`` that can't be used as
      the ``path`` (see above) is not kept. For example, a path that is not
      NFC-normalized is not valid, so ``"cafe\\u0301.txt"`` gets the path
      ``"cafe_.txt"``. On the other hand, a file that was uploaded as
      ``My Photo.png`` has that as its ``import_path``, instead of ``None``.
    * Saving an existing asset again doesn't change its ``import_path``, but
      ``MongoContentStore`` replaces it (or clears it, if the new file was
      uploaded to the "Files" page).
    * Files are exported to their ``path``, so that importing the export creates
      assets with the same ``AssetKey`` names. ``MongoContentStore``
      uses the folder of the ``import_path``, and the ``displayname`` as the
      filename. That's usually the same, but if the ``displayname`` doesn't
      correspond to the ``AssetKey``, importing the export creates an asset with
      a different ``AssetKey``, and if two assets in the same folder have the
      same ``displayname``, one overwrites the other. In both stores, the
      ``displayname`` itself is preserved by the policy file
      (``policies/assets.json``).

    .. warning::
        The legacy APIs can't fully represent ``AssetPermissions.STAFF`` assets,
        except for ``python_lib.zip``. The contentserver treats them like any
        other ``locked`` asset, so it serves them to enrolled learners. And
        copying a course's assets, or exporting and importing them, creates
        assets that are only restricted to enrolled users. These must be fixed
        before Studio lets users choose to make an asset staff-only.

    .. warning::
        Because ``displayname`` filters are not exact, the Authoring MFE's
        "Files" page can overwrite a file without asking for confirmation.

        Before uploading N files, the MFE requests the assets with those names
        (``?display_name=...&page_size=N``), and only asks for confirmation if
        the ``displayname`` of a returned asset is exactly the same as the name
        of a new file. If ``Photo.png`` and ``photo.png`` both exist, and the
        user uploads ``photo.png``, the only result may be ``Photo.png``. Then
        the MFE finds no conflict, and the upload replaces ``photo.png``. (The
        old version is still in the asset's history.)

        The same happens if the user's file has a name that isn't NFC-normalized,
        like ``"cafe\\u0301.txt"``: the upload view normalizes the name before
        saving it, so it's never exactly the same as the ``displayname``. Only
        option 2 below fixes this case (or the MFE could normalize the names).

        Options for fixing this:

        1. In the MFE, don't limit the results to the number of files (and load
           all the pages, if there's more than one). It already ignores any
           results that aren't an exact match. This is the simplest fix, and it
           works with both stores.
        2. Check for conflicts using the ``AssetKey`` instead of the
           ``displayname``, since that's what determines which file is replaced.
           This also fixes a problem that both stores have: uploading
           ``My_Photo.png`` replaces ``My Photo.png`` without confirmation. The
           MFE doesn't know what ``AssetKey`` a new file will get, so this needs
           a change to the REST API too.
        3. In the shim, use a case-sensitive collation to compare the
           ``displayname``, so that it matches exactly like MongoDB does.

        We plan to fix this using option 2.
    """

    # Methods that act on a single asset

    def save(self, content: StaticContent, *, skip_unchanged: bool = False) -> StaticContent:
        location = content.location
        if location.asset_type != "asset":
            raise ValueError(f"VersionedContentStoreShim can only store 'asset' content, not {location}")
        name = location.path  # e.g. "photo.png" or "images_photo.png"
        data = _get_content_bytes(content)
        permissions = self._get_permissions(name, locked=getattr(content, "locked", False))
        now = datetime.now(tz=UTC)
        user_id = _get_current_user_id()

        with atomic():
            learning_package_id = self._get_learning_package_id(location.course_key, create=True)
            assert learning_package_id is not None
            media = content_api.get_or_create_file_media(
                learning_package_id, _get_media_type(content.content_type).id, data=data, created=now
            )
            asset = self._get_asset(learning_package_id, name)
            if asset is None:
                asset = self._create_asset(
                    learning_package_id,
                    location,
                    import_path=content.import_path,
                    title=content.name,
                    media=media,
                    permissions=permissions,
                    created=now,
                    created_by=user_id,
                )
            else:
                content_api.update_asset(asset, permissions=_keep_staff_only(asset, permissions))
                # Compare with the draft, because that's what we're about to publish. It's only different from the
                # published version if something other than the shim has changed it.
                draft = asset.versioning.draft  # None if it's been deleted
                is_changed = draft is None or draft.media_id != media.id or draft.title != content.name
                if is_changed or not skip_unchanged:
                    content_api.create_next_asset_version(
                        asset, media=media, title=content.name, created=now, created_by=user_id
                    )
            # If there's nothing to publish, this does nothing.
            content_api.publish_entities(learning_package_id, [asset.id], published_at=now, published_by=user_id)
            _save_md5(media.hash_digest, hashlib.md5(data, usedforsecurity=False).hexdigest())

        return content

    @overload
    def find(
        self, location: AssetKey, throw_on_not_found: Literal[True] = True, as_stream: Literal[False] = False
    ) -> StaticContent: ...

    @overload
    def find(  # pylint: disable=arguments-differ  # (false positive with @overload)
        self, location: AssetKey, throw_on_not_found: Literal[True] = True, *, as_stream: Literal[True]
    ) -> StaticContentStream: ...

    @overload
    def find(
        self, location: AssetKey, throw_on_not_found: bool = True, as_stream: bool = False
    ) -> StaticContent | None: ...

    def find(
        self, location: AssetKey, throw_on_not_found: bool = True, as_stream: bool = False
    ) -> StaticContent | None:
        asset, version = self._get_published_asset(location)
        if asset is None or version is None:
            if throw_on_not_found:
                raise NotFoundError(location)
            return None

        media = version.media
        kwargs: dict[str, Any] = {
            "last_modified_at": version.created,
            "thumbnail_location": None,
            "import_path": _get_import_path(asset, location.path),
            "length": media.size,
            "locked": _is_locked(asset),
            "content_digest": _get_md5(media),
        }
        if as_stream:
            return StaticContentStream(location, version.title, media.mime_type, _LazyMediaFile(media), **kwargs)
        with _open_media(media) as f:
            data = f.read()
        return StaticContent(location, version.title, media.mime_type, data, **kwargs)

    def delete(self, location: AssetKey) -> None:
        if location.asset_type != "asset":
            return  # We never store anything else (e.g. thumbnails)
        learning_package_id = self._get_learning_package_id(location.course_key)
        if learning_package_id is None:
            return
        asset = self._get_asset(learning_package_id, location.path)
        if asset is None:
            return
        self._delete_assets(learning_package_id, [asset])

    def get_attrs(self, location: AssetKey) -> dict[str, Any]:
        asset, version = self._get_published_asset(location)
        if asset is None or version is None:
            raise NotFoundError(location)
        media = version.media
        info: ContentStoreAsset = {
            "asset_key": location,
            "displayname": version.title,
            "contentType": media.mime_type,
            "uploadDate": version.created,
            "length": media.size,
            "locked": _is_locked(asset),
            "thumbnail_location": None,
            "import_path": _get_import_path(asset, location.path),
        }
        return dict(info)

    def set_attrs(self, location: AssetKey, attr_dict: dict[str, Any]) -> None:
        for attr in attr_dict:
            if attr in _PROTECTED_ATTRS:
                raise AttributeError(f"{attr} is a protected attribute.")
            if attr not in _WRITABLE_ATTRS:
                raise NotImplementedError(f"VersionedContentStoreShim does not support setting the {attr!r} attribute.")
        asset, version = self._get_published_asset(location)
        if asset is None or version is None:
            raise NotFoundError(location)

        with atomic():
            if "locked" in attr_dict:
                permissions = self._get_permissions(location.path, locked=bool(attr_dict["locked"]))
                if attr_dict["locked"]:
                    permissions = _keep_staff_only(asset, permissions)
                content_api.update_asset(asset, permissions=permissions)
            if "displayname" in attr_dict and attr_dict["displayname"] != version.title:
                now = datetime.now(tz=UTC)
                user_id = _get_current_user_id()
                content_api.create_next_asset_version(
                    asset, media=None, title=attr_dict["displayname"], created=now, created_by=user_id
                )
                content_api.publish_entities(
                    asset.learning_package_id, [asset.id], published_at=now, published_by=user_id
                )

    def export(self, location: AssetKey, output_directory: str) -> None:  # output_directory e.g. "/tmp/abc/static"
        asset, version = self._get_published_asset(location)
        if asset is None or version is None:
            raise NotFoundError(location)
        # Unlike MongoContentStore, don't use the display name as the filename, because it may not correspond to the
        # AssetKey. The path does, so importing this file will create an asset with the same AssetKey name.
        export_path = os.path.join(output_directory, asset.path)  # e.g. "/tmp/abc/static/images/photo.png"
        os.makedirs(os.path.dirname(export_path), exist_ok=True)
        with _open_media(version.media) as source, open(export_path, "wb") as dest:
            shutil.copyfileobj(source, dest)

    def generate_thumbnail(
        self,
        content: StaticContent,
        tempfile_path: str | None = None,
        dimensions: tuple[int, int] | None = None,
    ) -> tuple[StaticContent | None, AssetKey]:
        """
        Thumbnails are not yet supported, so this does not create a thumbnail.

        It still returns a location, as callers may use it without checking
        whether a thumbnail was created. For an image, it's the location of the
        image itself, e.g. so that ``create_course_image_thumbnail()`` returns
        the URL of the full image instead of one that doesn't exist. For other
        files, which never have thumbnails, it's the same placeholder location
        that ``ContentStore.generate_thumbnail()`` returns: a
        ``thumbnail``-type ``AssetKey`` derived from the filename, at which
        nothing is stored.
        """
        if content.content_type is not None and content.content_type.split("/")[0] == "image":
            return None, content.location
        _name, thumbnail_location = self._get_thumbnail_name_and_location(content, dimensions)
        return None, thumbnail_location

    # Methods that act on all the assets of a course

    def get_all_content_for_course(
        self,
        course_key: CourseKey,
        start: int = 0,
        maxresults: int = -1,
        sort: Sequence[tuple[str, int]] | None = None,
        filter_params: dict[str, Any] | None = None,
    ) -> tuple[list[ContentStoreAsset], int]:
        learning_package_id = self._get_learning_package_id(course_key)
        if learning_package_id is None:
            return [], 0

        qs = self._listing_queryset(learning_package_id)
        filter_params = dict(filter_params or {})
        # MongoContentStore uses this for case-insensitive sorting by displayname. We sort case-insensitively in all
        # languages, so we don't need it. Note that unlike MongoContentStore, we don't modify the caller's dict.
        filter_params.pop("user_language", None)
        if filter_params:
            qs = qs.filter(mongo_filter_to_q(filter_params, _LISTING_FIELDS))
        count = qs.count()

        # Like MongoContentStore, the default order is the order in which the assets were last saved. "path" breaks
        # ties, so that the order is stable for pagination.
        order_by = mongo_sort_to_order_by(sort, _LISTING_FIELDS) or [F("shim_upload_date").asc()]
        qs = qs.order_by(*order_by, "path")
        start = max(start, 0)
        rows = qs.values(  # type: ignore[misc]  # (mypy can't see the annotations from _listing_queryset)
            "path",
            "legacy_flat_path",
            "shim_displayname",
            "shim_content_type",
            "shim_upload_date",
            "shim_length",
            "shim_locked",
        )
        rows = rows[start : start + maxresults] if maxresults > 0 else rows[start:]

        assets: list[ContentStoreAsset] = []
        for row in rows:
            name = row["legacy_flat_path"]  # e.g. "photo.png" or "images_photo.png"
            assets.append({
                "asset_key": course_key.make_asset_key("asset", name),
                "displayname": row["shim_displayname"],
                "contentType": row["shim_content_type"],
                "uploadDate": row["shim_upload_date"],
                "length": row["shim_length"],
                "locked": row["shim_locked"],
                "thumbnail_location": None,
                "import_path": row["path"] if row["path"] != name else None,
            })
        return assets, count

    def get_all_content_thumbnails_for_course(self, course_key: CourseKey) -> list[ContentStoreAsset]:
        return []  # Thumbnails are not yet supported.

    def export_all_for_course(self, course_key: CourseKey, output_directory: str, assets_policy_file: str) -> None:
        policy: dict[str, dict[str, Any]] = {}
        assets, _count = self.get_all_content_for_course(course_key)
        for asset in assets:
            self.export(asset["asset_key"], output_directory)
            policy[asset["asset_key"].path] = {
                key: value for key, value in asset.items() if key not in _EXCLUDED_POLICY_KEYS
            }
        with open(assets_policy_file, "w") as f:
            json.dump(policy, f, sort_keys=True, indent=4)

    def delete_all_course_assets(self, course_key: CourseKey) -> None:
        learning_package_id = self._get_learning_package_id(course_key)
        if learning_package_id is None:
            return
        # _delete_assets() skips any that are already deleted
        assets = content_api.get_assets(learning_package_id).filter(legacy_flat_path__isnull=False)
        self._delete_assets(learning_package_id, assets)

    def copy_all_course_assets(self, source_course_key: CourseKey, dest_course_key: CourseKey) -> None:
        copy_course_assets_between_stores(self, source_course_key, self, dest_course_key)

    # Methods that act on all courses

    def remove_redundant_content_for_courses(self) -> int:
        """
        Delete redundant files from all courses, i.e. Assets whose legacy
        ``AssetKey`` name matches ``ASSET_IGNORE_REGEX`` (by default,
        ``.DS_Store``, macOS ``._*`` metadata files, and ``*~`` editor backups).
        These usually come from importing a course that was zipped on a Mac.

        Like ``MongoContentStore``, this matches the flat asset key name
        (``Asset.legacy_flat_path``), not the real path. So e.g.
        ``images/._photo.png`` (``images_._photo.png``) is not deleted.

        Unlike ``MongoContentStore``, which deletes the files permanently, this
        soft-deletes the Assets and publishes the deletions, like ``delete()``.

        Returns the number of assets deleted (excluding any that were already
        deleted).
        """
        # There's no API for querying the Assets of every Learning Package at once, so use the model directly.
        learning_package_ids = (
            Asset.objects
            .filter(legacy_flat_path__regex=ASSET_IGNORE_REGEX)
            .order_by("learning_package_id")
            .values_list("learning_package_id", flat=True)
            .distinct()
        )
        return sum(
            self._delete_assets(
                learning_package_id,
                # _delete_assets() skips any that are already deleted
                content_api.get_assets(learning_package_id).filter(
                    legacy_flat_path__regex=ASSET_IGNORE_REGEX,
                ),
            )
            for learning_package_id in learning_package_ids
        )

    # Helper methods

    @staticmethod
    def _get_learning_package_id(course_key: CourseKey, *, create: bool = False) -> LearningPackage.ID | None:
        """
        Get the ID of the Learning Package that holds the given course's Files.

        If the course doesn't have one yet, returns ``None``, or creates one if
        ``create`` is True.
        """
        if create:
            course_content, _created = content_api.get_or_create_course_content(course_key)
            return course_content.learning_package_id
        try:
            return content_api.get_learning_package_for_course_run(course_key).id
        except LearningPackage.DoesNotExist:
            return None

    @staticmethod
    def _get_asset(learning_package_id: LearningPackage.ID, name: str) -> Asset | None:
        """
        Get the Asset with the given legacy ``AssetKey`` name, whether or not
        it's deleted.

        ``name`` is e.g. ``"photo.png"``, or ``"images_photo.png"`` for a file
        that was imported as ``images/photo.png``.
        """
        # This includes deleted assets.
        try:
            return content_api.get_asset_by_legacy_flat_path(learning_package_id, name)
        except Asset.DoesNotExist:
            return None

    def _get_published_asset(self, location: AssetKey) -> tuple[Asset | None, AssetVersion | None]:
        """
        Get the Asset for the given ``AssetKey``, and its published version.

        Returns ``(None, None)`` if there's no such asset, or ``(asset, None)``
        if it's been deleted.
        """
        if location.asset_type != "asset":
            return None, None
        learning_package_id = self._get_learning_package_id(location.course_key)
        if learning_package_id is None:
            return None, None
        # TODO: openedx_content should give us an API to load this with
        # select_related() to load media type and learning package too.
        # Aim to reduce the counts in `test_single_asset_query_counts`.
        asset = self._get_asset(learning_package_id, location.path)
        if asset is None:
            return None, None
        return asset, asset.versioning.published

    @staticmethod
    def _create_asset(
        learning_package_id: LearningPackage.ID,
        location: AssetKey,
        *,
        import_path: str | None,
        title: str,
        media: Media,
        permissions: AssetPermissions,
        created: datetime,
        created_by: int | None,
    ) -> Asset:
        """
        Create the Asset for a new ``AssetKey`` (or restore a deleted one).

        The Asset's path is the file's real path if possible: the
        ``import_path``, or else the ``title``. If neither of them is a valid
        path that corresponds to the ``AssetKey``, it's the ``AssetKey`` name.

        ``import_path`` is the path that the file was imported from, e.g.
        ``"images/photo.png"``, or ``None`` if it was uploaded (e.g. to the
        "Files" page). In that case, the ``title`` is the original filename,
        e.g. ``"My Photo.png"``.
        """
        name = location.path  # e.g. "photo.png", "images_photo.png", or "My_Photo.png"
        path = name
        for candidate in (import_path, title):
            if not candidate:
                continue
            if StaticContent.compute_location(location.course_key, candidate).path != name:
                log.info("Not using %r as the path of %s, because it doesn't match the asset key", candidate, location)
            elif not content_api.is_valid_asset_path(candidate):
                log.info("Not using %r as the path of %s, because it's not a valid asset path", candidate, location)
            else:
                path = candidate
                break
        if not content_api.is_valid_asset_path(path):
            raise ValueError(f"Cannot store {location}: its name is not a valid asset path")

        try:
            asset, _version = content_api.create_asset_and_version(
                learning_package_id,
                path,
                title=title,
                media=media,
                permissions=permissions,
                created=created,
                created_by=created_by,
                legacy_flat_path=name,
            )
        except content_api.AssetAlreadyExists:
            # There's an Asset with this path that wasn't created by the shim (or else we would have found it using its
            # legacy_flat_path). Since the asset key name is derived from the path, it must be the Asset for this
            # AssetKey, so adopt it.
            asset = content_api.get_asset_by_path(learning_package_id, path)
            content_api.update_asset(
                asset, permissions=_keep_staff_only(asset, permissions), legacy_flat_path=name
            )
            content_api.create_next_asset_version(
                asset, media=media, title=title, created=created, created_by=created_by
            )
        return asset

    @staticmethod
    def _get_permissions(name: str, *, locked: bool) -> AssetPermissions:
        """
        Get the permissions for the asset with the given ``AssetKey`` name,
        e.g. ``"photo.png"`` or ``"python_lib.zip"``.
        """
        if name == course_code_library_asset_name():
            # The course's Python code library is used by the code sandbox, and should never be served to learners.
            return AssetPermissions.STAFF
        return AssetPermissions.ENROLLED if locked else AssetPermissions.PUBLIC

    def _delete_assets(self, learning_package_id: LearningPackage.ID, assets: Iterable[Asset]) -> int:
        """
        Soft-delete the given assets and publish the deletions.

        Returns the number of assets deleted (excluding those that were already
        deleted).
        """
        asset_ids = [
            asset.id for asset in assets if asset.versioning.draft is not None or asset.versioning.published is not None
        ]
        if not asset_ids:
            return 0
        now = datetime.now(tz=UTC)
        user_id = _get_current_user_id()
        with atomic():
            with content_api.bulk_draft_changes_for(learning_package_id, changed_by=user_id, changed_at=now):
                for asset_id in asset_ids:
                    content_api.soft_delete_draft(asset_id, deleted_by=user_id)
            content_api.publish_entities(learning_package_id, asset_ids, published_at=now, published_by=user_id)
        return len(asset_ids)

    @staticmethod
    def _listing_queryset(learning_package_id: LearningPackage.ID) -> QuerySet[Asset]:
        """
        Get a queryset of the course's (published, non-deleted) assets,
        annotated with the fields that ``get_all_content_for_course()`` returns
        and can filter/sort on.
        """
        media_type = f"{_PUBLISHED_MEDIA}__media_type"
        return (
            content_api
            .get_assets(learning_package_id, published=True)
            .filter(
                legacy_flat_path__isnull=False,
            )
            .annotate(
                shim_displayname=F(f"{_PUBLISHED_VERSION}__title"),
                shim_upload_date=F(f"{_PUBLISHED_VERSION}__created"),
                shim_length=F(f"{_PUBLISHED_MEDIA}__size"),
                # Same as str(MediaType)
                shim_content_type=Concat(
                    f"{media_type}__type",
                    Value("/"),
                    f"{media_type}__sub_type",
                    Case(
                        When(**{f"{media_type}__suffix": ""}, then=Value("")),
                        default=Concat(Value("+"), f"{media_type}__suffix", output_field=CharField()),
                    ),
                    output_field=CharField(),
                ),
                # Same as _is_locked()
                shim_locked=Case(
                    When(permissions=AssetPermissions.PUBLIC, then=Value(False)),
                    When(legacy_flat_path=course_code_library_asset_name(), then=Value(False)),
                    default=Value(True),
                    output_field=BooleanField(),
                ),
            )
        )


def _is_locked(asset: Asset) -> bool:
    """
    Get the legacy ``locked`` attribute of the given asset.

    This is True for any asset that isn't public, so that the contentserver
    never serves a restricted asset to everyone. The exception is the course's
    Python code library, which the contentserver has separate rules for.

    ``_listing_queryset()`` has the same logic.
    """
    return asset.permissions != AssetPermissions.PUBLIC and asset.legacy_flat_path != course_code_library_asset_name()


def _keep_staff_only(asset: Asset, permissions: AssetPermissions) -> AssetPermissions:
    """
    Get the permissions to use when changing the given asset's permissions to
    ``permissions``, without giving learners access to a staff-only asset.

    Callers of the legacy API only know whether an asset is ``locked``, so they
    can't tell that it's staff-only.
    """
    return AssetPermissions.STAFF if asset.permissions == AssetPermissions.STAFF else permissions


def _get_current_user_id() -> int | None:
    user = crum.get_current_user()
    if user is not None and user.is_authenticated:
        return user.id
    return None


def _get_content_bytes(content: StaticContent) -> bytes:
    """
    Get the data of the given ``StaticContent`` as bytes.

    Like ``MongoContentStore``, this accepts data in the various forms that
    callers provide.
    """
    if isinstance(content, StaticContentStream):
        return b"".join(content.stream_data())
    data = content.data
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    if hasattr(data, "read"):  # A file-like object, e.g. BytesIO
        return data.read()
    if data is None:
        raise ValueError(f"No data provided for {content.location}")
    return b"".join(data)  # An iterable of chunks, e.g. UploadedFile.chunks()


def _get_media_type(content_type: str | None) -> MediaType:
    """
    Get the openedx_content ``MediaType`` for the given ``content_type`` (e.g.
    ``"image/png"`` or ``"text/html; charset=utf-8"``). Any parameters (e.g.
    ``; charset=utf-8``) are dropped, and unrecognized content types are stored
    as ``application/octet-stream``.
    """
    media_type = (content_type or "").split(";")[0].strip()
    if not _MEDIA_TYPE_RE.fullmatch(media_type):
        media_type = _FALLBACK_MEDIA_TYPE
    return content_api.get_or_create_media_type(media_type)


def _get_import_path(asset: Asset, name: str) -> str | None:
    """
    Get the legacy ``import_path`` of the given asset. That's its path, unless
    it's the same as its ``AssetKey`` name (in which case, it was not imported
    from a subdirectory, or its import path was not valid).

    This includes paths that came from the ``displayname`` of an uploaded file,
    e.g. ``"My Photo.png"``, so that copying an asset to another course keeps
    its path.

    For example, if ``asset.path`` is ``"images/photo.png"`` and ``name`` is
    ``"images_photo.png"``, this returns ``"images/photo.png"``. If both are
    ``"photo.png"``, it returns ``None``.
    """
    return asset.path if asset.path != name else None


def _open_media(media: Media) -> IO[bytes]:
    """
    Open the data of the given ``Media`` for reading.
    """
    if media.has_file:
        return media.read_file()
    # Media created by the shim always have a file, but Assets adopted by the shim may have text-only Media.
    return BytesIO((media.text or "").encode("utf-8"))


class _LazyMediaFile:
    """
    A read-only file with the data of the given ``Media``, which isn't opened
    until it's first used.

    Many callers of ``find(as_stream=True)`` only need the metadata, e.g.
    ``get_canonicalized_asset_path()``, which is called for each ``/static/``
    URL in a block's HTML. Opening a file can be slow (e.g. for S3, it makes a
    ``HEAD`` request), and those callers never close it.
    """

    def __init__(self, media: Media):
        self._media = media
        self._file: IO[bytes] | None = None

    def _open(self) -> IO[bytes]:
        if self._file is None:
            self._file = _open_media(self._media)
        return self._file

    def read(self, size: int = -1) -> bytes:
        return self._open().read(size)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self._open().seek(offset, whence)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()


def _get_md5(media: Media) -> str:
    """
    Get the MD5 hash of the data in the given ``Media``, computing it if it
    hasn't been stored yet.
    """
    try:
        return MediaHashShim.objects.get(hash_digest=media.hash_digest).md5
    except MediaHashShim.DoesNotExist:
        pass
    md5 = hashlib.md5(usedforsecurity=False)
    with _open_media(media) as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            md5.update(chunk)
    return _save_md5(media.hash_digest, md5.hexdigest())


def _save_md5(hash_digest: str, md5: str) -> str:
    """
    Store the MD5 hash of the data with the given ``Media.hash_digest``. Returns
    the stored MD5 hash.

    ``hash_digest`` is 40 hex digits (BLAKE2b), and ``md5`` is 32 hex digits,
    e.g. ``"8d777f385d3dfec8815d20f7496026dc"``.
    """
    row, _created = MediaHashShim.objects.get_or_create(hash_digest=hash_digest, defaults={"md5": md5})
    return row.md5
