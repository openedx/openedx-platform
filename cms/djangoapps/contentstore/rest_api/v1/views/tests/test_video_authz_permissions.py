"""
Tests for the AuthZ permissions enforced by the REST API v1 video endpoints.

With AuthZ enabled for the course, listing and reading videos requires the view-files permission,
creating upload slots requires create-files and deleting a video requires delete-files. With AuthZ
disabled, the legacy Studio access checks apply, exactly as they did before AuthZ.
"""

import json
from unittest.mock import patch

import ddt
from django.http import HttpResponse
from django.test import Client
from django.test.utils import override_settings
from django.urls import reverse
from edxval.api import create_video
from openedx_authz.authz import COURSES_CREATE_FILES, COURSES_DELETE_FILES, COURSES_VIEW_FILES
from rest_framework.exceptions import PermissionDenied

from cms.djangoapps.contentstore.rest_api.v1.video_uploads_service import get_course_for_uploads
from cms.djangoapps.contentstore.tests.utils import CourseTestCase
from cms.djangoapps.contentstore.views.tests.test_video_authz_permissions import VIDEO_PIPELINE, authz_enabled
from cms.djangoapps.contentstore.views.tests.test_videos import setup_s3_mocks

VIDEO_ID = "some-video"
LIST_URL_NAME = "authoring_v1:course_video_list"
DETAIL_URL_NAME = "authoring_v1:course_video_detail"
V1_VIDEOS = "cms.djangoapps.contentstore:v1:course_videos"
V1_VIDEO_USAGE = "cms.djangoapps.contentstore:v1:video_usage"


@ddt.ddt
@override_settings(ENABLE_VIDEO_UPLOAD_PIPELINE=True, VIDEO_UPLOAD_PIPELINE=VIDEO_PIPELINE)
class CourseVideoUploadsViewSetAuthzTest(CourseTestCase):
    """
    Permission checks of the authoring API v1 course video endpoints.
    """

    # (method, URL name, whether it addresses one video, permission required beyond viewing or None)
    OPERATIONS = (
        ("GET", LIST_URL_NAME, False, None),
        ("GET", DETAIL_URL_NAME, True, None),
        ("POST", LIST_URL_NAME, False, COURSES_CREATE_FILES),
        ("DELETE", DETAIL_URL_NAME, True, COURSES_DELETE_FILES),
    )

    def setUp(self) -> None:
        """Configure the course for video uploads and create one video."""
        super().setUp()
        self.course.video_upload_pipeline = {"course_video_upload_token": "test_token"}
        self.save_course()
        self.non_staff_client, _ = self.create_non_staff_authed_user_client()
        patcher = patch("cms.djangoapps.contentstore.video_storage_handlers.boto3.resource")
        s3_client, *_ = setup_s3_mocks(patcher.start())
        s3_client.generate_presigned_url.return_value = "http://example.com/put_video"
        self.addCleanup(patcher.stop)
        create_video(
            {
                "edx_video_id": VIDEO_ID,
                "status": "upload",
                "client_video_id": "a.mp4",
                "duration": 0,
                "encoded_videos": [],
                "courses": [str(self.course.id)],
            }
        )

    def request(self, client: Client, method: str, url_name: str, single: bool) -> HttpResponse:
        """Send a request of the given kind to a video endpoint of the test course."""
        kwargs = {"course_key": str(self.course.id)}
        if single:
            kwargs["edx_video_id"] = VIDEO_ID
        url = reverse(url_name, kwargs=kwargs)
        if method == "GET":
            return client.get(url)
        if method == "DELETE":
            return client.delete(url)
        body = {"files": [{"file_name": "a.mp4", "content_type": "video/mp4"}]}
        return client.post(url, data=json.dumps(body), content_type="application/json")

    @ddt.data(*OPERATIONS)
    @ddt.unpack
    def test_authz_without_permission_forbidden(self, method, url_name, single, *_) -> None:
        """A user with no permission in an AuthZ-enabled course is denied on every endpoint."""
        with authz_enabled():
            assert self.request(self.client, method, url_name, single).status_code == 403

    @ddt.data(*OPERATIONS)
    @ddt.unpack
    def test_authz_view_only(self, method, url_name, single, extra) -> None:
        """An auditor (view only) can read, but cannot create or delete videos."""
        with authz_enabled(COURSES_VIEW_FILES):
            response = self.request(self.client, method, url_name, single)
        assert (response.status_code == 403) == (extra is not None)

    @ddt.data(*(op for op in OPERATIONS if op[3] is not None))
    @ddt.unpack
    def test_authz_with_matching_permission_allowed(self, method, url_name, single, extra) -> None:
        """A user holding only the permission an operation requires is not denied."""
        with authz_enabled(extra, COURSES_VIEW_FILES):
            response = self.request(self.client, method, url_name, single)
        assert response.status_code in (200, 201, 204)

    @ddt.data(*OPERATIONS)
    @ddt.unpack
    def test_legacy_non_staff_forbidden(self, method, url_name, single, *_) -> None:
        """With AuthZ disabled, a user without Studio access to the course is denied."""
        assert self.request(self.non_staff_client, method, url_name, single).status_code == 403

    @ddt.data(*OPERATIONS)
    @ddt.unpack
    def test_legacy_staff_allowed(self, method, url_name, single, *_) -> None:
        """With AuthZ disabled, a user with Studio access keeps full access, as before."""
        assert self.request(self.client, method, url_name, single).status_code in (200, 201, 204)

    def test_course_lookup_defaults_to_the_view_permission(self) -> None:
        """Without a permission argument, the service requires only that the user can view the files."""
        with authz_enabled(COURSES_VIEW_FILES):
            assert get_course_for_uploads(self.course.id, self.user) is not None
        with authz_enabled(COURSES_CREATE_FILES, COURSES_DELETE_FILES):
            with self.assertRaises(PermissionDenied):  # noqa: PT027
                get_course_for_uploads(self.course.id, self.user)

    def test_course_lookup_denies_view_only_user_a_write_permission(self) -> None:
        """A user who can only view files is refused when the operation requires another permission."""
        for permission in (COURSES_CREATE_FILES, COURSES_DELETE_FILES):
            with authz_enabled(COURSES_VIEW_FILES):
                with self.assertRaises(PermissionDenied):  # noqa: PT027
                    get_course_for_uploads(self.course.id, self.user, permission.identifier)


@ddt.ddt
@override_settings(ENABLE_VIDEO_UPLOAD_PIPELINE=True, VIDEO_UPLOAD_PIPELINE=VIDEO_PIPELINE)
class CourseVideosViewsAuthzTest(CourseTestCase):
    """
    Permission checks of the views the Authoring MFE videos page loads from.
    """

    def setUp(self) -> None:
        """Create a client without Studio access to the course."""
        super().setUp()
        self.non_staff_client, _ = self.create_non_staff_authed_user_client()
        create_video(
            {
                "edx_video_id": VIDEO_ID,
                "status": "upload",
                "client_video_id": "a.mp4",
                "duration": 0,
                "encoded_videos": [],
                "courses": [str(self.course.id)],
            }
        )

    def get(self, client: Client, url_name: str, **kwargs: str) -> HttpResponse:
        """Send a GET request to a view of the test course."""
        url = reverse(url_name, kwargs={"course_id": str(self.course.id), **kwargs})
        return client.get(url)

    def put_download(self, client: Client) -> HttpResponse:
        """Ask for the download of a video of the test course."""
        url = f"/api/contentstore/v1/videos/{self.course.id}/download"
        body = {"files": [{"url": "http://example.com/a.mp4", "name": "a"}]}
        return client.put(url, data=json.dumps(body), content_type="application/json")

    VIEWS = (
        (V1_VIDEOS, {}),
        (V1_VIDEO_USAGE, {"edx_video_id": VIDEO_ID}),
    )

    @ddt.data(*VIEWS)
    @ddt.unpack
    def test_authz_view_permission_allowed(self, url_name, kwargs) -> None:
        """A user holding only the view-files permission can load the videos page and its data."""
        with authz_enabled(COURSES_VIEW_FILES):
            assert self.get(self.non_staff_client, url_name, **kwargs).status_code == 200

    @ddt.data(*VIEWS)
    @ddt.unpack
    def test_authz_without_permission_forbidden(self, url_name, kwargs) -> None:
        """A user without the view-files permission is denied, whatever their legacy roles."""
        with authz_enabled(COURSES_CREATE_FILES, COURSES_DELETE_FILES):
            assert self.get(self.client, url_name, **kwargs).status_code == 403

    @ddt.data(*VIEWS)
    @ddt.unpack
    def test_legacy_non_staff_forbidden(self, url_name, kwargs) -> None:
        """With AuthZ disabled, a user without Studio access to the course is denied."""
        assert self.get(self.non_staff_client, url_name, **kwargs).status_code == 403

    @ddt.data(*VIEWS)
    @ddt.unpack
    def test_legacy_staff_allowed(self, url_name, kwargs) -> None:
        """With AuthZ disabled, a user with Studio access keeps access, as before."""
        assert self.get(self.client, url_name, **kwargs).status_code == 200

    def test_download_authz(self) -> None:
        """Downloading videos needs the view-files permission when AuthZ is enabled."""
        with authz_enabled():
            assert self.put_download(self.client).status_code == 403
        with authz_enabled(COURSES_VIEW_FILES):
            assert self.put_download(self.non_staff_client).status_code != 403

    def test_download_legacy_non_staff_forbidden(self) -> None:
        """With AuthZ disabled, a user without Studio access cannot download videos."""
        assert self.put_download(self.non_staff_client).status_code == 403
