"""
Tests for the parts of ``VersionedContentStoreShim`` that are specific to it
(see test_contract.py for the rest).
"""

import hashlib
import json
import shutil
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from tempfile import mkdtemp
from unittest import mock

import ddt
import pytest
from botocore.awsrequest import AWSResponse
from django.contrib.auth import get_user_model
from django.test import TestCase
from freezegun import freeze_time
from opaque_keys.edx.keys import CourseKey
from openedx_catalog import api as catalog_api
from openedx_content import api as content_api
from openedx_content.models_api import CourseContent, Media, PublishLog
from path import Path as LegacyPath
from storages.backends.s3 import S3Storage

from openedx.core.djangoapps.contentstore_shim.models import MediaHashShim
from openedx.core.djangoapps.contentstore_shim.mongo_query import UnsupportedQuery
from openedx.core.djangoapps.contentstore_shim.store import VersionedContentStoreShim
from xmodule.contentstore.content import StaticContent
from xmodule.modulestore.xml_importer import StaticContentImporter

COURSE_KEY = CourseKey.from_string("course-v1:OpenedX+Shim+Run1")
OTHER_COURSE_KEY = CourseKey.from_string("course-v1:OpenedX+Shim+Run2")

User = get_user_model()


class FakeS3RawResponse(BytesIO):
    """
    The body of a fake HTTP response, with the method that botocore needs.
    """

    def stream(self, **_kwargs):
        yield self.read()


class FakeS3:
    """
    An ``S3Storage`` whose HTTP requests are recorded in ``requests`` (e.g.
    ``["HEAD", "GET"]``) instead of being sent. Every object contains ``data``.
    """

    def __init__(self, data: bytes):
        self.data = data
        self.requests: list[str] = []
        self.storage = S3Storage(
            access_key="test", secret_key="test", bucket_name="test-bucket", region_name="us-east-1"
        )
        self.storage.connection.meta.client.meta.events.register("before-send.s3", self._handle_request)

    def _handle_request(self, request, **_kwargs):
        """Respond to a request. (botocore doesn't send it if this returns a response.)"""
        self.requests.append(request.method)
        body = b"" if request.method == "HEAD" else self.data
        headers = {"Content-Length": str(len(self.data)), "ETag": '"test"'}
        return AWSResponse(request.url, 200, headers, FakeS3RawResponse(body))


@ddt.ddt
class VersionedContentStoreShimTest(TestCase):
    """
    Tests for how ``VersionedContentStoreShim`` stores files in
    ``openedx_content``.
    """

    def setUp(self):
        super().setUp()
        for course_key in (COURSE_KEY, OTHER_COURSE_KEY):
            catalog_api.create_course_run_for_modulestore_course_with(course_key, title=f"Course {course_key.run}")
        self.store = VersionedContentStoreShim()

    def save(self, filename, data=b"data", content_type="image/png", course_key=COURSE_KEY, **kwargs):
        location = StaticContent.compute_location(course_key, kwargs.get("import_path") or filename)
        content = StaticContent(location, filename, content_type, data, **kwargs)
        self.store.save(content)
        return content

    def get_asset(self, path, course_key=COURSE_KEY):
        learning_package = content_api.get_learning_package_for_course_run(course_key)
        return content_api.get_asset_by_path(learning_package, path)

    def test_creates_learning_package(self):
        """
        The course's Learning Package is created when the first asset is saved,
        not when reading.
        """
        location = COURSE_KEY.make_asset_key("asset", "photo.png")
        assert self.store.find(location, throw_on_not_found=False) is None
        assert self.store.get_all_content_for_course(COURSE_KEY) == ([], 0)
        self.store.delete(location)
        assert not CourseContent.objects.exists()

        self.save("photo.png")
        assert content_api.get_course_content(COURSE_KEY).learning_package.title == "Course Run1"

    def test_asset_stored_and_published(self):
        content = self.save("photo.png", b"PNG data", import_path="images/photo.png")
        asset = self.get_asset("images/photo.png")
        assert asset.versioning.draft == asset.versioning.published
        version = asset.versioning.published
        assert version.title == "photo.png"
        assert version.media.mime_type == "image/png"
        assert version.media.read_file().read() == b"PNG data"
        assert asset.legacy_flat_path == content.location.block_id == "images_photo.png"

    def test_each_save_is_a_new_version(self):
        self.save("photo.png", b"version 1")
        self.save("photo.png", b"version 2")
        asset = self.get_asset("photo.png")
        assert asset.versioning.published.version_num == 2
        assert asset.versioning.published.media.read_file().read() == b"version 2"

    def test_identical_save_is_a_new_version(self):
        """
        By default, saving identical content updates the upload date, e.g. so
        that a file that's uploaded again becomes the first one on the "Files"
        page, when sorted by date.
        """
        with freeze_time("2026-01-01"):
            content = self.save("photo.png", b"data")
        with freeze_time("2026-01-02"):
            self.store.save(content)
        assert self.get_asset("photo.png").versioning.published.version_num == 2
        assert self.store.find(content.location).last_modified_at == datetime(2026, 1, 2, tzinfo=UTC)

    def test_skip_unchanged(self):
        with freeze_time("2026-01-01"):
            content = self.save("photo.png", b"data")
        publish_log_count = PublishLog.objects.count()
        with freeze_time("2026-01-02"):
            self.store.save(content, skip_unchanged=True)
        assert self.get_asset("photo.png").versioning.latest.version_num == 1
        assert PublishLog.objects.count() == publish_log_count
        assert self.store.find(content.location).last_modified_at == datetime(2026, 1, 1, tzinfo=UTC)

    @ddt.data(
        {"data": b"new data"},
        {"name": "New name.png"},
        {"content_type": "image/jpeg"},
    )
    def test_skip_unchanged_saves_changes(self, changes):
        location = self.save("photo.png", b"data").location
        new = {"name": "photo.png", "content_type": "image/png", "data": b"data", **changes}
        self.store.save(StaticContent(location, **new), skip_unchanged=True)
        assert self.get_asset("photo.png").versioning.published.version_num == 2
        found = self.store.find(location)
        assert {"name": found.name, "content_type": found.content_type, "data": found.data} == new

    def test_skip_unchanged_updates_locked(self):
        """Whether an asset is locked isn't versioned, so it's always saved."""
        content = self.save("photo.png")
        content.locked = True
        self.store.save(content, skip_unchanged=True)
        assert self.store.find(content.location).locked is True
        assert self.get_asset("photo.png").versioning.latest.version_num == 1

    def test_skip_unchanged_restores_deleted(self):
        content = self.save("photo.png", b"data")
        self.store.delete(content.location)
        self.store.save(content, skip_unchanged=True)
        assert self.store.find(content.location).data == b"data"

    def test_skip_unchanged_with_unpublished_draft(self):
        """
        If something other than the shim has created a draft that isn't
        published, saving always results in the saved content being published.
        """
        content = self.save("photo.png", b"data")
        now = datetime.now(tz=UTC)

        def create_draft():
            content_api.create_next_asset_version(
                self.get_asset("photo.png"), media=b"draft data", title="photo.png", created=now, created_by=None
            )

        # The content is the same as the published version, but not the draft:
        create_draft()
        self.store.save(content, skip_unchanged=True)
        assert self.store.find(content.location).data == b"data"

        # The content is the same as the draft, but not the published version:
        create_draft()
        draft = self.get_asset("photo.png").versioning.draft
        new_content = StaticContent(content.location, "photo.png", draft.media.mime_type, b"draft data")
        self.store.save(new_content, skip_unchanged=True)
        assert self.store.find(content.location).data == b"draft data"
        assert self.get_asset("photo.png").versioning.published == draft

    def test_reimport(self):
        """
        Importing a course again only creates new versions of the files that have
        changed.
        """
        course_dir = LegacyPath(mkdtemp())
        self.addCleanup(shutil.rmtree, course_dir)
        static_dir = course_dir / "static"
        (static_dir / "images").makedirs()
        (static_dir / "images" / "photo.png").write_bytes(b"photo")
        (static_dir / "notes.txt").write_bytes(b"version 1")
        importer = StaticContentImporter(self.store, course_data_path=course_dir, target_id=COURSE_KEY)

        importer.import_static_content_directory()
        (static_dir / "notes.txt").write_bytes(b"version 2")
        importer.import_static_content_directory()

        assert self.get_asset("images/photo.png").versioning.latest.version_num == 1
        assert self.get_asset("notes.txt").versioning.latest.version_num == 2
        assert self.store.find(COURSE_KEY.make_asset_key("asset", "notes.txt")).data == b"version 2"

    def test_delete_is_soft(self):
        content = self.save("photo.png", b"version 1")
        self.store.delete(content.location)
        asset = self.get_asset("photo.png")
        assert asset.versioning.draft is None
        assert asset.versioning.published is None

        # Saving it again restores it with a new version:
        self.save("photo.png", b"version 2")
        asset = self.get_asset("photo.png")
        assert asset.versioning.published.version_num == 2

    def test_restore_keeps_path(self):
        """
        A restored asset keeps its original path, even if it's saved again
        without an import_path.

        This isn't necessarily desirable (MongoContentStore would clear the
        import_path), but it's unavoidable: an Asset's path can't be changed,
        and a deleted Asset's legacy_flat_path can't be reused by a new Asset.
        """
        content = self.save("photo.png", import_path="images/photo.png")
        self.store.delete(content.location)
        # Uploading this to the "Files" page results in the same AssetKey:
        new_content = self.save("images_photo.png", b"new data")
        assert new_content.location == content.location
        assert self.store.find(content.location).import_path == "images/photo.png"

    @ddt.data(
        (False, content_api.AssetPermissions.PUBLIC),
        (True, content_api.AssetPermissions.ENROLLED),
    )
    @ddt.unpack
    def test_permissions(self, locked, expected_permissions):
        content = self.save("photo.png", locked=locked)
        assert self.get_asset("photo.png").permissions == expected_permissions
        self.store.set_attr(content.location, "locked", not locked)
        assert self.get_asset("photo.png").permissions != expected_permissions

    @ddt.data(False, True)
    def test_python_lib_is_staff_only(self, locked):
        content = self.save("python_lib.zip", content_type="application/zip", locked=locked)
        assert self.get_asset("python_lib.zip").permissions == content_api.AssetPermissions.STAFF
        # It's not reported as locked, so the contentserver applies its own python_lib.zip rules:
        assert self.store.find(content.location).locked is False
        assert self.store.get_attr(content.location, "locked") is False
        assert self.store.get_all_content_for_course(content.location.course_key)[0][0]["locked"] is False
        self.store.set_attr(content.location, "locked", False)
        assert self.get_asset("python_lib.zip").permissions == content_api.AssetPermissions.STAFF

    def save_staff_only(self):
        """Save photo.png and make it staff-only, which the shim can't do."""
        content = self.save("photo.png")
        content_api.update_asset(self.get_asset("photo.png"), permissions=content_api.AssetPermissions.STAFF)
        return content

    def test_staff_only_is_locked(self):
        """A staff-only asset is reported as locked, so that it isn't public."""
        content = self.save_staff_only()
        assert self.store.find(content.location).locked is True
        assert self.store.find(content.location, as_stream=True).locked is True
        assert self.store.get_attr(content.location, "locked") is True
        assets, _count = self.store.get_all_content_for_course(COURSE_KEY)
        assert assets[0]["locked"] is True

    @ddt.data(
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    )
    @ddt.unpack
    def test_save_keeps_staff_only(self, locked, skip_unchanged):
        """Uploading or importing a staff-only asset again keeps it staff-only."""
        content = self.save_staff_only()
        content.locked = locked
        self.store.save(content, skip_unchanged=skip_unchanged)
        assert self.get_asset("photo.png").permissions == content_api.AssetPermissions.STAFF

    def test_set_locked_on_staff_only(self):
        """Locking a staff-only asset has no effect, but it can be unlocked."""
        content = self.save_staff_only()
        self.store.set_attr(content.location, "locked", True)
        assert self.get_asset("photo.png").permissions == content_api.AssetPermissions.STAFF
        self.store.set_attr(content.location, "locked", False)
        assert self.get_asset("photo.png").permissions == content_api.AssetPermissions.PUBLIC

    def test_adopting_keeps_staff_only(self):
        """
        Saving a staff-only asset that was created without using the shim keeps
        it staff-only.
        """
        self.save("other.png")  # Creates the Learning Package
        content_api.create_asset_and_version(
            content_api.get_learning_package_for_course_run(COURSE_KEY),
            "photo.png",
            media=b"old",
            permissions=content_api.AssetPermissions.STAFF,
        )
        content = self.save("photo.png", b"new")
        assert self.get_asset("photo.png").permissions == content_api.AssetPermissions.STAFF
        assert self.store.find(content.location).locked is True

    def test_displayname_change_is_a_new_version(self):
        content = self.save("photo.png")
        self.store.set_attr(content.location, "displayname", "New name")
        asset = self.get_asset("photo.png")
        assert asset.versioning.published.version_num == 2
        assert asset.versioning.published.title == "New name"

    def test_unsupported_attr(self):
        content = self.save("photo.png")
        with pytest.raises(NotImplementedError):
            self.store.set_attr(content.location, "thumbnail_location", None)

    @ddt.data(
        # (import_path, asset key name, expected Asset.path)
        ("images/photo.png", "images_photo.png", "images/photo.png"),
        ("images/My Photo (1).png", "images_My_Photo__1_.png", "images/My Photo (1).png"),
        # Not a valid Asset.path:
        ("images//photo.png", "images__photo.png", "images__photo.png"),
        ("../photo.png", ".._photo.png", ".._photo.png"),
    )
    @ddt.unpack
    def test_asset_path(self, import_path, expected_name, expected_path):
        content = self.save("photo.png", import_path=import_path)
        assert content.location.block_id == expected_name
        assert self.get_asset(expected_path)
        found = self.store.find(content.location)
        assert found.import_path == (import_path if expected_path == import_path else None)

    def test_import_path_not_matching_asset_key(self):
        """An import_path that doesn't correspond to the AssetKey is ignored."""
        location = COURSE_KEY.make_asset_key("asset", "photo.png")
        self.store.save(StaticContent(location, "photo.png", "image/png", b"data", import_path="other/file.png"))
        assert self.get_asset("photo.png")
        assert self.store.find(location).import_path is None

    @ddt.data(
        # (uploaded filename, asset key name, expected Asset.path)
        ("photo.png", "photo.png", "photo.png"),
        ("My Photo (1).png", "My_Photo__1_.png", "My Photo (1).png"),
        ("caf\u00e9.png", "caf\u00e9.png", "caf\u00e9.png"),
        # When given a Unicode filename that's NOT normalized to NFC, the best we can do is the following ("cafe_.png").
        # In order to get a better path like 'café.png' ("caf\u00e9.png"), normalization would need to happen _before_
        # the AssetKey is created and before the contentstore APIs are invoked. (Studio's upload view does that.)
        # We can't normalize it within the contentstore API, because exporting and re-importing the file (which uses
        # its path) would then change its AssetKey, and break any links to it.
        ("cafe\u0301.png", "cafe_.png", "cafe_.png"),
    )
    @ddt.unpack
    def test_uploaded_asset_path(self, filename, expected_name, expected_path):
        """Uploaded files have no import_path, so the path is the filename."""
        content = self.save(filename)
        assert content.location.block_id == expected_name
        asset = self.get_asset(expected_path)
        assert asset.legacy_flat_path == expected_name
        assert asset.versioning.published.title == filename

    def test_displayname_not_matching_asset_key(self):
        """
        A displayname that doesn't correspond to the AssetKey is not used as the
        path.
        """
        location = COURSE_KEY.make_asset_key("asset", "moon.svg")
        self.store.save(StaticContent(location, "Orbit of the Moon", "image/svg+xml", b"data"))
        assert self.get_asset("moon.svg").versioning.published.title == "Orbit of the Moon"

    def test_copy_keeps_path(self):
        """Copying an asset keeps its path, even if its displayname has changed."""
        content = self.save("My Photo.png")
        self.store.set_attr(content.location, "displayname", "New name")
        self.store.copy_all_course_assets(COURSE_KEY, OTHER_COURSE_KEY)
        copy = self.get_asset("My Photo.png", course_key=OTHER_COURSE_KEY)
        assert copy.legacy_flat_path == "My_Photo.png"
        assert copy.versioning.published.title == "New name"

    def export(self):
        """
        Export the course's assets. Returns a dict with the data of each file,
        and the policy.

        Also checks that importing each file would create an asset with the same
        AssetKey as the original.
        """
        output_dir = Path(mkdtemp())
        self.addCleanup(shutil.rmtree, output_dir)
        static_dir = output_dir / "static"
        self.store.export_all_for_course(COURSE_KEY, str(static_dir), str(output_dir / "assets.json"))
        files = {str(f.relative_to(static_dir)): f.read_bytes() for f in static_dir.rglob("*") if f.is_file()}
        policy = json.loads((output_dir / "assets.json").read_text())
        assert {StaticContent.compute_location(COURSE_KEY, path).path for path in files} == set(policy)
        assert len(files) == len(policy)
        return files, policy

    def test_export_uploaded(self):
        self.save("My Photo.png", b"photo")
        self.save("caf\u00e9.png", b"NFC")
        self.save("cafe\u0301.png", b"NFD")
        files, policy = self.export()
        assert files == {"My Photo.png": b"photo", "caf\u00e9.png": b"NFC", "cafe_.png": b"NFD"}
        assert policy["cafe_.png"]["displayname"] == "cafe\u0301.png"

    def test_export_replaced(self):
        """
        An imported file that's replaced by uploading a file with the same
        AssetKey is exported to its original path.
        """
        self.save("photo.png", b"old", import_path="images/photo.png")
        self.save("images_photo.png", b"new")
        files, policy = self.export()
        assert files == {"images/photo.png": b"new"}
        assert policy["images_photo.png"]["displayname"] == "images_photo.png"

    def test_export_unrelated_displaynames(self):
        """
        The displayname doesn't affect the exported filename, even if it's not a
        valid filename or not unique.
        """
        for filename, displayname in [
            ("a.svg", "The Moon"),
            ("b.svg", "The Moon"),
            ("c.svg", "../Sun/Moon"),
            ("d", ""),
        ]:
            content = self.save(filename, filename.encode())
            self.store.set_attr(content.location, "displayname", displayname)
        files, policy = self.export()
        assert files == {"a.svg": b"a.svg", "b.svg": b"b.svg", "c.svg": b"c.svg", "d": b"d"}
        assert policy["a.svg"]["displayname"] == policy["b.svg"]["displayname"] == "The Moon"

    def test_invalid_name(self):
        location = COURSE_KEY.make_asset_key("asset", "..")
        with pytest.raises(ValueError, match="not a valid asset path"):
            self.store.save(StaticContent(location, "..", "image/png", b"data"))

    def test_adopts_existing_asset(self):
        """
        If an Asset with the same path was created without using the shim,
        saving adopts it.
        """
        course_content, _created = content_api.get_or_create_course_content(COURSE_KEY)
        content_api.create_asset_and_version(course_content.learning_package, "images/photo.png", media=b"old")
        location = COURSE_KEY.make_asset_key("asset", "images_photo.png")
        # Not visible until adopted:
        assert self.store.find(location, throw_on_not_found=False) is None
        assert self.store.get_all_content_for_course(COURSE_KEY) == ([], 0)

        self.save("photo.png", b"new", import_path="images/photo.png")
        asset = self.get_asset("images/photo.png")
        assert asset.versioning.published.version_num == 2
        assert asset.legacy_flat_path == "images_photo.png"
        assert self.store.find(location).data == b"new"

    def test_md5_stored(self):
        content = self.save("photo.png", b"PNG data")
        media = self.get_asset("photo.png").versioning.published.media
        assert MediaHashShim.objects.get(hash_digest=media.hash_digest).md5 == hashlib.md5(b"PNG data").hexdigest()
        assert self.store.find(content.location).content_digest == hashlib.md5(b"PNG data").hexdigest()

    def test_md5_computed_if_missing(self):
        content = self.save("photo.png", b"PNG data")
        MediaHashShim.objects.all().delete()
        assert self.store.find(content.location).content_digest == hashlib.md5(b"PNG data").hexdigest()
        assert MediaHashShim.objects.count() == 1

    def test_md5_shared_between_courses(self):
        self.save("photo.png", b"PNG data")
        self.save("photo.png", b"PNG data", course_key=OTHER_COURSE_KEY)
        assert MediaHashShim.objects.count() == 1

    def test_stream_opened_when_read(self):
        """find(as_stream=True) doesn't open the file until it's read."""
        content = self.save("notes.txt", b"0123456789")
        file = BytesIO(b"0123456789")
        with mock.patch.object(Media, "read_file", return_value=file) as read_file:
            found = self.store.find(content.location, as_stream=True)
            assert (found.name, found.length, found.locked) == ("notes.txt", 10, False)
            assert found.content_digest == hashlib.md5(b"0123456789").hexdigest()
            found.close()  # Closing it doesn't open it either
            read_file.assert_not_called()

            found = self.store.find(content.location, as_stream=True)
            assert b"".join(found.stream_data()) == b"0123456789"
            assert b"".join(found.stream_data_in_range(2, 4)) == b"234"
            assert found.copy_to_in_mem().data == b"0123456789"
            read_file.assert_called_once()  # It's only opened once

            found.close()
            assert file.closed

    def test_no_s3_requests_until_read(self):
        """
        When the files are stored in S3, getting an asset's metadata or URL
        doesn't make any requests to S3. Only reading its data does.
        """
        content = self.save("photo.png", b"PNG data")
        s3 = FakeS3(b"PNG data")
        with (
            mock.patch("openedx_content.applets.media.models.get_storage", return_value=s3.storage),
            mock.patch("xmodule.contentstore.content.contentstore", return_value=self.store),
        ):
            url = StaticContent.get_canonicalized_asset_path(COURSE_KEY, "/static/photo.png", "", [])
            assert hashlib.md5(b"PNG data").hexdigest() in url
            self.store.get_attrs(content.location)
            self.store.get_all_content_for_course(COURSE_KEY)
            found = self.store.find(content.location, as_stream=True)
            assert found.length == len(b"PNG data")
            assert not s3.requests

            assert b"".join(found.stream_data()) == b"PNG data"
            assert "GET" in s3.requests
            found.close()

    @ddt.data(
        ("image/png", "image/png"),
        ("image/svg+xml", "image/svg+xml"),
        ("text/html; charset=utf-8", "text/html"),
        (None, "application/octet-stream"),
        ("invalid", "application/octet-stream"),
        ("a/b+c+d", "application/octet-stream"),
    )
    @ddt.unpack
    def test_content_type(self, content_type, expected):
        content = self.save("file", content_type=content_type)
        assert self.store.find(content.location).content_type == expected
        assets, _count = self.store.get_all_content_for_course(COURSE_KEY)
        assert assets[0]["contentType"] == expected

    @ddt.data("image/png", "image/svg+xml")
    def test_thumbnails_not_supported(self, content_type):
        """
        No thumbnails are created, but for an image, generate_thumbnail()
        returns the image's own location.
        """
        content = self.save("photo.png", content_type=content_type)
        thumbnail, location = self.store.generate_thumbnail(content, dimensions=(10, 10))
        assert thumbnail is None
        assert location == content.location
        assert self.store.find(content.location).thumbnail_location is None
        assets, _count = self.store.get_all_content_for_course(COURSE_KEY)
        assert assets[0]["thumbnail_location"] is None
        assert not self.store.get_all_content_thumbnails_for_course(COURSE_KEY)

        thumbnail_location = COURSE_KEY.make_asset_key("thumbnail", "photo-png.jpg")
        assert self.store.find(thumbnail_location, throw_on_not_found=False) is None
        with pytest.raises(ValueError, match="can only store 'asset' content"):
            self.store.save(StaticContent(thumbnail_location, "photo-png.jpg", "image/jpeg", b"data"))

    def test_generate_thumbnail_not_image(self):
        content = self.save("notes.txt", content_type="text/plain")
        thumbnail, location = self.store.generate_thumbnail(content)
        assert thumbnail is None
        assert location == COURSE_KEY.make_asset_key("thumbnail", "notes-txt.jpg")

    def test_created_by_current_user(self):
        user = User.objects.create(username="uploader")
        with mock.patch("crum.get_current_user", return_value=user):
            self.save("photo.png")
        assert self.get_asset("photo.png").versioning.published.created_by == user

    def test_unsupported_query(self):
        self.save("photo.png")
        with pytest.raises(UnsupportedQuery):
            self.store.get_all_content_for_course(COURSE_KEY, filter_params={"filename": {"$eq": "photo.png"}})
        with pytest.raises(UnsupportedQuery):
            self.store.get_all_content_for_course(COURSE_KEY, filter_params={"displayname": {"$exists": True}})

    def test_unknown_sort_is_ignored(self):
        self.save("b.png")
        self.save("a.png")
        assets, _count = self.store.get_all_content_for_course(COURSE_KEY, sort=[("filename", 1)])
        assert [asset["displayname"] for asset in assets] == ["b.png", "a.png"]

    def test_copy_reuses_md5(self):
        self.save("photo.png", b"PNG data")
        self.store.copy_all_course_assets(COURSE_KEY, OTHER_COURSE_KEY)
        copy = self.get_asset("photo.png", course_key=OTHER_COURSE_KEY)
        assert copy.learning_package_id != self.get_asset("photo.png").learning_package_id
        assert MediaHashShim.objects.count() == 1

    def test_single_asset_query_counts(self):
        """
        Getting one asset should use few queries, since pages with many assets
        do it many times.
        """
        content = self.save("photo.png", b"PNG data")
        output_dir = mkdtemp()
        self.addCleanup(shutil.rmtree, output_dir)

        # TODO: reduce all these query counts, via select_related() within openedx_content API
        with self.assertNumQueries(5):
            found = self.store.find(content.location, as_stream=True)
        with self.assertNumQueries(1):
            assert found.copy_to_in_mem().data == b"PNG data"
        with self.assertNumQueries(6):
            assert self.store.find(content.location).data == b"PNG data"
        with self.assertNumQueries(4):
            self.store.get_attrs(content.location)
        with self.assertNumQueries(4):
            self.store.export(content.location, output_dir)

    def test_query_count(self):
        """Listing the assets of a course doesn't do a query per asset."""
        for i in range(5):
            self.save(f"file{i}.png")
        with self.assertNumQueries(3):  # Learning Package lookup, count, listing
            assets, count = self.store.get_all_content_for_course(COURSE_KEY, start=0, maxresults=50)
        assert count == len(assets) == 5
