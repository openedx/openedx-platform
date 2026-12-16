"""
Unit tests for course settings views.
"""
import io
import os
import socket
import tempfile
import zipfile
from datetime import datetime
from unittest.mock import MagicMock, patch

import ddt
import pytest
import pytz
from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.test import override_settings
from django.urls import reverse
from edx_toggles.toggles import WaffleSwitch
from edx_toggles.toggles.testutils import override_waffle_switch
from edxval.api import (
    create_profile,
    create_video,
    get_3rd_party_transcription_plans,
    get_transcript_credentials_state_for_org,
    get_transcript_preferences,
)
from rest_framework import status
from rest_framework.test import APIClient

from cms.djangoapps.contentstore.tests.utils import CourseTestCase
from cms.djangoapps.contentstore.utils import reverse_course_url
from cms.djangoapps.contentstore.video_storage_handlers import (
    VIDEO_DOWNLOAD_MAX_REDIRECTS,
    get_all_transcript_languages,
    get_course_video_download_urls,
)
from openedx.core.lib.url_utils import UnsafeURLError
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.xml_importer import import_course_from_xml

from ...mixins import PermissionAccessMixin


@ddt.ddt
class CourseVideosViewTest(CourseTestCase, PermissionAccessMixin):
    """
    Tests for CourseVideosView.
    """

    def setUp(self):
        super().setUp()
        self.url = reverse(
            "cms.djangoapps.contentstore:v1:course_videos",
            kwargs={"course_id": self.course.id},
        )

    def test_course_videos_response(self):
        """Check successful response content"""
        response = self.client.get(self.url)
        expected_response = {
            "image_upload_url": reverse_course_url("video_images_handler", str(self.course.id)),
            "video_handler_url": reverse_course_url("videos_handler", str(self.course.id)),
            "encodings_download_url": reverse_course_url("video_encodings_download", str(self.course.id)),
            "default_video_image_url": staticfiles_storage.url(settings.VIDEO_IMAGE_DEFAULT_FILENAME),
            "previous_uploads": [],
            "concurrent_upload_limit": settings.VIDEO_UPLOAD_PIPELINE.get("CONCURRENT_UPLOAD_LIMIT", 0),
            "video_supported_file_formats": [".mp4", ".mov"],
            "video_upload_max_file_size": "5",
            "video_image_settings": {
                "video_image_upload_enabled": False,
                "max_size": settings.VIDEO_IMAGE_SETTINGS["VIDEO_IMAGE_MAX_BYTES"],
                "min_size": settings.VIDEO_IMAGE_SETTINGS["VIDEO_IMAGE_MIN_BYTES"],
                "max_width": settings.VIDEO_IMAGE_MAX_WIDTH,
                "max_height": settings.VIDEO_IMAGE_MAX_HEIGHT,
                "supported_file_formats": settings.VIDEO_IMAGE_SUPPORTED_FILE_FORMATS
            },
            "is_video_transcript_enabled": False,
            "is_ai_translations_enabled": False,
            "active_transcript_preferences": None,
            "transcript_credentials": None,
            "transcript_available_languages": get_all_transcript_languages(),
            "video_transcript_settings": {
                "transcript_download_handler_url": reverse('transcript_download_handler'),
                "transcript_upload_handler_url": reverse('transcript_upload_handler'),
                "transcript_delete_handler_url": reverse_course_url("transcript_delete_handler", str(self.course.id)),
                "trancript_download_file_format": "srt",
                "transcript_preferences_handler_url": None,
                "transcript_credentials_handler_url": None,
                "transcription_plans": None
            },
            "pagination_context": {}
        }

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertDictEqual(expected_response, response.data)  # noqa: PT009

    @override_waffle_switch(WaffleSwitch(  # pylint: disable=toggle-missing-annotation
        'videos.video_image_upload_enabled', __name__
    ), True)
    def test_video_image_upload_enabled(self):
        """
        Make sure if the feature flag is enabled we have updated the dict keys in response.
        """
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        self.assertIn("video_image_settings", response.data)  # noqa: PT009

        imageSettings = response.data["video_image_settings"]
        self.assertIn("video_image_upload_enabled", imageSettings)  # noqa: PT009
        self.assertTrue(imageSettings["video_image_upload_enabled"])  # noqa: PT009

    def test_VideoTranscriptEnabledFlag_enabled(self):
        """
        Make sure if the feature flags are enabled we have updated the dict keys in response.
        """
        with patch('openedx.core.djangoapps.video_config.models.VideoTranscriptEnabledFlag.feature_enabled') as feature:
            feature.return_value = True
            response = self.client.get(self.url)
            self.assertIn("is_video_transcript_enabled", response.data)  # noqa: PT009
            self.assertTrue(response.data["is_video_transcript_enabled"])  # noqa: PT009

            expect_active_preferences = get_transcript_preferences(str(self.course.id))
            self.assertIn("active_transcript_preferences", response.data)  # noqa: PT009
            self.assertEqual(expect_active_preferences, response.data["active_transcript_preferences"])  # noqa: PT009

            expected_credentials = get_transcript_credentials_state_for_org(self.course.id.org)
            self.assertIn("transcript_credentials", response.data)  # noqa: PT009
            self.assertDictEqual(expected_credentials, response.data["transcript_credentials"])  # noqa: PT009

            transcript_settings = response.data["video_transcript_settings"]

            expected_plans = get_3rd_party_transcription_plans()
            self.assertIn("transcription_plans", transcript_settings)  # noqa: PT009
            self.assertDictEqual(expected_plans, transcript_settings["transcription_plans"])  # noqa: PT009

            expected_preference_handler = reverse_course_url(
                'transcript_preferences_handler',
                str(self.course.id)
            )
            self.assertIn("transcript_preferences_handler_url", transcript_settings)  # noqa: PT009
            self.assertEqual(expected_preference_handler, transcript_settings["transcript_preferences_handler_url"])  # noqa: PT009  # pylint: disable=line-too-long

            expected_credentials_handler = reverse_course_url(
                'transcript_credentials_handler',
                str(self.course.id)
            )
            self.assertIn("transcript_credentials_handler_url", transcript_settings)  # noqa: PT009
            self.assertEqual(expected_credentials_handler, transcript_settings["transcript_credentials_handler_url"])  # noqa: PT009  # pylint: disable=line-too-long
        with patch(
            'openedx.core.djangoapps.video_config.toggles.XPERT_TRANSLATIONS_UI.is_enabled'
        ) as xpertTranslationfeature:
            xpertTranslationfeature.return_value = True
            response = self.client.get(self.url)
            self.assertIn("is_ai_translations_enabled", response.data)  # noqa: PT009
            self.assertTrue(response.data["is_ai_translations_enabled"])  # noqa: PT009


@ddt.ddt
class VideoDownloadViewTest(CourseTestCase):
    """
    Tests for VideoDownloadView.

    The download endpoint fetches each requested ``files[].url`` server-side and
    returns the bytes inside a zip. Those URLs must therefore be restricted to
    the course's own video URLs, otherwise the endpoint is an SSRF primitive
    (see GHSA-fpf9-9rpr-jvrx). Course staff can put any URL into VAL through
    course import, so each URL is also checked against the deployment's
    fetch policy before it is requested.
    """

    ALLOWED_URL = "https://example.com/profile1/test.mp4"
    # An internal address an attacker might try to reach via SSRF.
    SSRF_URL = "http://169.254.169.254/latest/meta-data/"
    # A public address for the made-up hostnames in these tests to resolve to.
    PUBLIC_IP = "93.184.215.14"
    # Opt into the default-cache isolation provided by CacheIsolationMixin
    # (inherited via CourseTestCase) so DRF's UserRateThrottle counter
    # doesn't bleed across tests.
    ENABLED_CACHES = ["default"]

    def setUp(self):
        super().setUp()
        # reverse() with only course_id resolves to the download route (the
        # usage route with the same name additionally requires edx_video_id).
        self.url = reverse(
            "cms.djangoapps.contentstore:v1:video_usage",
            kwargs={"course_id": self.course.id},
        )
        self.api_client = APIClient()
        self.api_client.force_authenticate(user=self.user)
        create_profile("profile1")
        self._add_course_video("test-video", self.ALLOWED_URL)
        # Hostnames in these tests are made up; resolve them to a public
        # address instead of going to the network.
        dns_patch = self._mock_dns(self.PUBLIC_IP)
        dns_patch.start()
        self.addCleanup(dns_patch.stop)

    def _add_course_video(self, edx_video_id, url):
        """
        Record a video with the given encoded-video URL in VAL for this course,
        as course import does with ``encoded_video@url`` from the OLX.
        """
        create_video({
            "edx_video_id": edx_video_id,
            "client_video_id": f"{edx_video_id}.mp4",
            "duration": 42.0,
            "status": "file_complete",
            "courses": [str(self.course.id)],
            "created": datetime.now(pytz.utc),
            "encoded_videos": [
                {
                    "profile": "profile1",
                    "url": url,
                    "file_size": 1600,
                    "bitrate": 100,
                },
            ],
        })

    @staticmethod
    def _mock_dns(address):
        """Patch the hostname lookup in url_utils to resolve everything to ``address``."""
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return patch(
            "openedx.core.lib.url_utils.getaddrinfo",
            return_value=[(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))],
        )

    @staticmethod
    def _stream_response_mock(payload=b"video-bytes", content_type="video/mp4", location=None):
        """
        Build a MagicMock that mimics a streamed requests.Response: iter_content
        yields the given payload in one chunk, raise_for_status / close are
        no-ops, and headers expose the upstream Content-Type so the zip-entry
        extension logic can resolve. With ``location`` it is a redirect there.
        """
        mock_response = MagicMock()
        mock_response.iter_content = lambda chunk_size=None: iter([payload])
        mock_response.raise_for_status = MagicMock()
        mock_response.close = MagicMock()
        mock_response.headers = {"Content-Type": content_type}
        mock_response.is_redirect = location is not None
        if location is not None:
            mock_response.headers["Location"] = location
        return mock_response

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_download_allowed_url(self, mock_get):
        """A URL that belongs to the course's videos is fetched and zipped."""
        mock_get.return_value = self._stream_response_mock(b"video-bytes", "video/mp4")
        response = self.api_client.put(
            self.url,
            data={"files": [{"url": self.ALLOWED_URL, "name": "test.mp4"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        # The response body is a streamed zip; force the generator to run by
        # consuming streaming_content so the mocked requests.get is invoked.
        list(response.streaming_content)
        mock_get.assert_called_once_with(
            self.ALLOWED_URL, stream=True, allow_redirects=False, timeout=(10, 60),
        )

    def _put_download(self, url, client=None):
        """PUT a single-file download request for ``url``."""
        return (client or self.api_client).put(
            self.url,
            data={"files": [{"url": url, "name": "video"}]},
            format="json",
        )

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_rejects_course_video_on_internal_address(self, mock_get):
        """
        A URL that is in VAL for the course (as course import would put it
        there) but points at an internal address is rejected before any
        request is made.
        """
        for index, url in enumerate((
            "https://169.254.169.254/latest/meta-data/",
            "https://127.0.0.1/",
            "https://[fd00:ec2::254]/",
            "https://10.0.0.5/",
        )):
            with self.subTest(url=url):
                self._add_course_video(f"internal-{index}", url)
                response = self._put_download(url)
                assert response.status_code == status.HTTP_400_BAD_REQUEST
                mock_get.assert_not_called()

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_rejects_course_video_hostname_resolving_internally(self, mock_get):
        """A course video URL whose hostname resolves to an internal address is rejected."""
        url = "https://videos.example.com/internal.mp4"
        self._add_course_video("internal-host", url)
        for address in ("169.254.169.254", "10.0.0.5", "::ffff:169.254.169.254"):
            with self.subTest(address=address), self._mock_dns(address):
                response = self._put_download(url)
                assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_get.assert_not_called()

    @ddt.data("on", "off", "", None)
    @patch("openedx.core.lib.url_utils.requests.get")
    def test_rejects_http_course_video_by_default(self, https, mock_get):
        """A plain-HTTP course video URL is rejected by default, whatever HTTPS is set to."""
        url = "http://example.com/profile1/plain.mp4"
        self._add_course_video("plain-http", url)
        with override_settings(HTTPS=https):
            response = self._put_download(url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_get.assert_not_called()

    @override_settings(VIDEO_DOWNLOAD_URL_ALLOW_HTTP=True)
    @patch("openedx.core.lib.url_utils.requests.get")
    def test_allow_http_setting_allows_http_but_not_private(self, mock_get):
        """VIDEO_DOWNLOAD_URL_ALLOW_HTTP allows plain-HTTP URLs; private addresses stay refused."""
        mock_get.return_value = self._stream_response_mock()
        public_url = "http://example.com/profile1/plain.mp4"
        private_url = "http://10.0.0.5/profile1/dev.mp4"
        self._add_course_video("plain-http", public_url)
        self._add_course_video("private", private_url)

        response = self._put_download(public_url)
        assert response.status_code == status.HTTP_200_OK
        list(response.streaming_content)
        mock_get.assert_called_once_with(public_url, stream=True, allow_redirects=False, timeout=(10, 60))

        response = self._put_download(private_url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_get.assert_called_once()

    @override_settings(VIDEO_DOWNLOAD_URL_ALLOW_PRIVATE_IPS=True)
    @patch("openedx.core.lib.url_utils.requests.get")
    def test_allow_private_ips_setting_allows_private_but_not_http(self, mock_get):
        """VIDEO_DOWNLOAD_URL_ALLOW_PRIVATE_IPS allows private addresses; plain HTTP stays refused."""
        mock_get.return_value = self._stream_response_mock()
        private_url = "https://10.0.0.5/profile1/dev.mp4"
        http_url = "http://10.0.0.5/profile1/dev.mp4"
        self._add_course_video("private", private_url)
        self._add_course_video("plain-http", http_url)

        response = self._put_download(private_url)
        assert response.status_code == status.HTTP_200_OK
        list(response.streaming_content)
        mock_get.assert_called_once_with(private_url, stream=True, allow_redirects=False, timeout=(10, 60))

        response = self._put_download(http_url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_get.assert_called_once()

    @override_settings(VIDEO_DOWNLOAD_URL_ALLOW_HTTP=True, VIDEO_DOWNLOAD_URL_ALLOW_PRIVATE_IPS=True)
    @patch("openedx.core.lib.url_utils.requests.get")
    def test_both_settings_still_refuse_loopback(self, mock_get):
        """With both settings on (devstack), loopback is still refused."""
        url = "http://127.0.0.1/profile1/dev.mp4"
        self._add_course_video("loopback", url)
        response = self._put_download(url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_get.assert_not_called()

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_redirect_to_internal_address_is_not_followed(self, mock_get):
        """
        A course video URL that redirects to an internal address is not
        fetched there; the stream fails instead of returning the body.
        """
        mock_get.return_value = self._stream_response_mock(location="https://169.254.169.254/latest/meta-data/")
        response = self._put_download(self.ALLOWED_URL)
        assert response.status_code == status.HTTP_200_OK
        with self.assertRaises(UnsafeURLError):  # noqa: PT027
            list(response.streaming_content)
        mock_get.assert_called_once_with(self.ALLOWED_URL, stream=True, allow_redirects=False, timeout=(10, 60))

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_redirect_chain_is_limited(self, mock_get):
        """A course video URL that keeps redirecting is given up on after a few hops."""
        mock_get.return_value = self._stream_response_mock(location=self.ALLOWED_URL)
        response = self._put_download(self.ALLOWED_URL)
        assert response.status_code == status.HTTP_200_OK
        with pytest.raises(UnsafeURLError, match="redirected more than"):
            list(response.streaming_content)
        assert mock_get.call_count == VIDEO_DOWNLOAD_MAX_REDIRECTS + 1

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_rejects_hostile_url_imported_from_olx(self, mock_get):
        """
        The attack in the advisory end to end: a course import whose OLX names
        an internal address as a video's ``encoded_video@url`` puts that URL
        in VAL for the course, and the download endpoint then refuses it.
        """
        hostile_urls = [
            "https://169.254.169.254/latest/meta-data/iam/security-credentials/",
            # urllib.parse reads this host as example.com; requests connects to 127.0.0.1.
            "https://127.0.0.1\\@example.com/../heartbeat",
        ]
        videos = "".join(
            f'<video url_name="hostile_{index}" edx_video_id="hostile-{index}" display_name="Hostile {index}">'
            f'<video_asset client_video_id="hostile-{index}.mp4" duration="1.0">'
            f'<encoded_video profile="profile1" url="{url}" file_size="1" bitrate="1"/>'
            f"</video_asset></video>"
            for index, url in enumerate(hostile_urls)
        )
        olx = (
            f'<course org="{self.course.id.org}" course="{self.course.id.course}" url_name="{self.course.id.run}">'
            f'<chapter url_name="chapter"><sequential url_name="sequential"><vertical url_name="vertical">'
            f"{videos}</vertical></sequential></chapter></course>"
        )
        with tempfile.TemporaryDirectory() as data_dir:
            os.mkdir(os.path.join(data_dir, "hostile"))
            with open(os.path.join(data_dir, "hostile", "course.xml"), "w", encoding="utf-8") as course_xml:
                course_xml.write(olx)
            import_course_from_xml(modulestore(), self.user.id, data_dir, ["hostile"], target_id=self.course.id)

        allowed_urls = get_course_video_download_urls(str(self.course.id))
        for url in hostile_urls:
            with self.subTest(url=url):
                assert url in allowed_urls, "the import did not put the URL on the course's allowlist"
                response = self._put_download(url)
                assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_get.assert_not_called()

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_rejects_url_not_belonging_to_course(self, mock_get):
        """
        A URL that is not one of the course's video URLs is rejected before any
        server-side request is made (SSRF protection).
        """
        response = self.api_client.put(
            self.url,
            data={"files": [{"url": self.SSRF_URL, "name": "evil.txt"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)  # noqa: PT009
        mock_get.assert_not_called()

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_rejects_when_any_url_is_disallowed(self, mock_get):
        """
        A request mixing an allowed URL with a disallowed one is rejected
        outright, without fetching the allowed URL either.
        """
        response = self.api_client.put(
            self.url,
            data={"files": [
                {"url": self.ALLOWED_URL, "name": "test.mp4"},
                {"url": self.SSRF_URL, "name": "evil.txt"},
            ]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)  # noqa: PT009
        mock_get.assert_not_called()

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_non_staff_user_denied(self, mock_get):
        """A user without studio read access cannot reach the fetch path."""
        __, nonstaff_user = self.create_non_staff_authed_user_client()
        client = APIClient()
        client.force_authenticate(user=nonstaff_user)
        response = client.put(
            self.url,
            data={"files": [{"url": self.ALLOWED_URL, "name": "test.mp4"}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)  # noqa: PT009
        mock_get.assert_not_called()

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_zip_entry_uses_supplied_name_when_extension_present(self, mock_get):
        """
        When the caller-supplied name already has an extension matching the
        upstream Content-Type, the zip entry's name is left exactly as given.
        """
        mock_get.return_value = self._stream_response_mock(b"video-bytes", "video/mp4")
        response = self.api_client.put(
            self.url,
            data={"files": [{"url": self.ALLOWED_URL, "name": "test.mp4"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        zip_bytes = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            assert zf.namelist() == ["test.mp4"]

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_zip_entry_appends_extension_from_content_type(self, mock_get):
        """
        When the caller-supplied name lacks an extension, the upstream
        Content-Type's extension (resolved via mimetypes) is appended.
        """
        mock_get.return_value = self._stream_response_mock(b"video-bytes", "video/mp4")
        response = self.api_client.put(
            self.url,
            data={"files": [{"url": self.ALLOWED_URL, "name": "intro"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        zip_bytes = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            assert zf.namelist() == ["intro.mp4"]

    def test_view_is_rate_limited(self):
        """
        ``VideoDownloadView`` is wired up with a per-user rate-limiting
        throttle, sourced from the ``VIDEO_DOWNLOAD_RATE_LIMIT`` setting.
        The throttle behaviour itself is DRF's responsibility; we just
        confirm the throttle is attached and the rate is non-null.
        """
        from cms.djangoapps.contentstore.rest_api.v1.views.videos import (
            VideoDownloadThrottle,
            VideoDownloadView,
        )
        assert VideoDownloadThrottle in VideoDownloadView.throttle_classes
        assert VideoDownloadThrottle.rate is not None

    def test_rate_limit_not_shared_with_other_user_throttles(self):
        """
        The download throttle keeps its own request history. Requests counted
        by another throttle in DRF's default ``user`` scope don't use up the
        download limit, and that throttle's shorter window doesn't trim the
        download history.
        """
        from django.core.cache import cache
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from rest_framework.throttling import UserRateThrottle

        from cms.djangoapps.contentstore.rest_api.v1.views.videos import VideoDownloadThrottle

        class OtherUserThrottle(UserRateThrottle):
            rate = '1000/minute'

        request = Request(APIRequestFactory().put(self.url))
        request.user = self.user
        download_throttle = VideoDownloadThrottle()
        other_throttle = OtherUserThrottle()
        assert download_throttle.get_cache_key(request, None) != other_throttle.get_cache_key(request, None)

        cache.clear()
        for _ in range(download_throttle.num_requests):
            assert other_throttle.allow_request(request, None)
        assert VideoDownloadThrottle().allow_request(request, None)

    @patch("openedx.core.lib.url_utils.requests.get")
    def test_zip_entry_left_alone_when_content_type_unknown(self, mock_get):
        """
        An unknown / non-standard Content-Type from the upstream fetch leaves
        the supplied name untouched -- we don't invent an extension.
        """
        mock_get.return_value = self._stream_response_mock(b"bytes", "application/x-not-a-real-type")
        response = self.api_client.put(
            self.url,
            data={"files": [{"url": self.ALLOWED_URL, "name": "intro"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        zip_bytes = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            assert zf.namelist() == ["intro"]
