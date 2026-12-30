"""Tests for the v1 file upload checks endpoint."""

import ddt
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from edx_rest_framework_extensions.testing import assert_error_envelope
from openedx_authz.authz import COURSES_CREATE_FILES, COURSES_VIEW_FILES
from rest_framework.test import APIClient

from cms.djangoapps.contentstore.tests.utils import CourseTestCase
from cms.djangoapps.contentstore.utils import reverse_course_url
from cms.djangoapps.contentstore.views.tests.test_video_authz_permissions import authz_enabled
from openedx.core.djangoapps.contentstore_shim.tests.utils import set_course_asset_backend_status_for_test

NFC_NAME = "café.txt"
NFD_NAME = "café.txt"


@ddt.ddt
class CourseFileUploadChecksViewSetTest(CourseTestCase):
    """Tests for checking which files an upload would replace."""

    # Set to True in subclasses to store the course's Files in openedx_content instead of the legacy contentstore.
    MIGRATED_COURSE = False

    def setUp(self):
        super().setUp()
        if self.MIGRATED_COURSE:
            set_course_asset_backend_status_for_test(self.course.id)
        self.url = self.get_url(self.course.id)
        self.assets_url = reverse_course_url("assets_handler", self.course.id)

    @staticmethod
    def get_url(course_key) -> str:
        return reverse("authoring_v1:course_file_upload_check_list", kwargs={"course_key": str(course_key)})

    def upload(self, name: str) -> dict:
        """Upload a file to the course, like the Files page does."""
        response = self.client.post(self.assets_url, {"file": SimpleUploadedFile(name, b"data")})
        assert response.status_code == 200
        return response.json()["asset"]

    def post(self, data, client=None):
        return (client or self.client).post(self.url, data=data, content_type="application/json")

    def check(self, *file_names: str) -> list[dict]:
        """Check the given names, and return the results."""
        response = self.post({"file_names": file_names})
        assert response.status_code == 200
        files = response.json()["files"]
        assert [file["file_name"] for file in files] == list(file_names)
        return files

    def existing_names(self, *file_names: str) -> list[str | None]:
        return [file["existing_display_name"] for file in self.check(*file_names)]

    def test_conflicts(self):
        """
        A file conflicts with the one that has the same AssetKey, even if their
        names are different.
        """
        self.upload("My Photo.png")
        assert self.existing_names("new.png", "My_Photo.png", "My Photo.png") == [None, "My Photo.png", "My Photo.png"]

    def test_case_sensitive(self):
        """Names that differ only by case are different files."""
        self.upload("Photo.png")
        assert self.existing_names("photo.png", "Photo.png") == [None, "Photo.png"]
        self.upload("photo.png")
        assert self.existing_names("photo.png", "Photo.png") == ["photo.png", "Photo.png"]

    def test_unicode_normalization(self):
        """
        Names are only NFC-normalized if the course's Files are stored in
        openedx_content, as when uploading a file.
        """
        self.upload(NFC_NAME)
        assert self.existing_names(NFC_NAME, NFD_NAME) == [NFC_NAME, NFC_NAME if self.MIGRATED_COURSE else None]

    def test_deleted_file(self):
        """A deleted file is not a conflict."""
        asset = self.upload("photo.png")
        delete_url = reverse_course_url("assets_handler", self.course.id, kwargs={"asset_key_string": asset["id"]})
        assert self.client.delete(delete_url, HTTP_ACCEPT="application/json").status_code == 204
        assert self.existing_names("photo.png") == [None]

    @ddt.data(
        "photo.png",
        "My  Photo (1).png",
        " leading space.txt",
        NFC_NAME,
        NFD_NAME,
        "R&amp;D.txt",  # Django unescapes HTML entities
        "100%22.txt",  # Browsers send double quotes as %22
        "control\u0007char.txt",
        "x" * 300 + ".txt",  # Django truncates long names
    )
    def test_same_key_as_upload(self, name):
        """The returned asset_key is the one that the uploaded file gets."""
        [before] = self.check(name)
        assert before["existing_display_name"] is None
        # SimpleUploadedFile would truncate the name before it's sent, so set it directly
        file = SimpleUploadedFile("temp", b"data")
        file._name = name  # pylint: disable=protected-access
        response = self.client.post(self.assets_url, {"file": file})
        assert response.status_code == 200
        asset = response.json()["asset"]
        assert before["asset_key"] == asset["id"]
        assert self.existing_names(name) == [asset["display_name"]]

    @ddt.data(
        {},
        {"file_names": []},
        {"file_names": "photo.png"},
        {"file_names": [""]},
        {"file_names": ["photo.png", ".."]},
        {"file_names": ["photo.png"], "other": 1},
    )
    def test_invalid_request(self, data):
        response = self.post(data)
        assert response.status_code == 400
        assert_error_envelope(response, 400)

    def test_nonexistent_course(self):
        url = self.get_url("course-v1:no+such+course")
        response = self.client.post(url, data={"file_names": ["a.txt"]}, content_type="application/json")
        assert response.status_code == 404

    def test_permissions(self):
        """Only users who can upload files can use this API."""
        data = {"file_names": ["photo.png"]}
        assert APIClient().post(self.url, data, format="json").status_code == 401
        non_staff_client, _user = self.create_non_staff_authed_user_client()
        assert self.post(data, client=non_staff_client).status_code == 403
        with authz_enabled(COURSES_VIEW_FILES):
            assert self.post(data).status_code == 403
        with authz_enabled(COURSES_VIEW_FILES, COURSES_CREATE_FILES):
            assert self.post(data).status_code == 200


class MigratedCourseFileUploadChecksViewSetTest(  # pylint: disable=test-inherits-tests
    CourseFileUploadChecksViewSetTest
):
    """
    The same tests, for a course whose Files are stored in openedx_content.
    """

    MIGRATED_COURSE = True
