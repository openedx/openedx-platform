"""
Public rest API endpoints for contentstore API video assets (outside authoring API)
"""
import logging

from django.conf import settings
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from opaque_keys.edx.keys import CourseKey
from openedx_authz.authz import COURSES_VIEW_FILES
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

import cms.djangoapps.contentstore.toggles as contentstore_toggles
from cms.djangoapps.contentstore.rest_api.v1.serializers import (
    CourseVideosSerializer,
    VideoDownloadSerializer,
    VideoUsageSerializer,
)
from cms.djangoapps.contentstore.video_storage_handlers import create_video_zip, get_video_usage_path
from openedx.core.djangoapps.authz.constants import LegacyAuthoringPermission
from openedx.core.djangoapps.authz.decorators import user_has_course_permission
from openedx.core.lib.api.view_utils import DeveloperErrorViewMixin, verify_course_exists, view_auth_classes

from ....utils import get_course_videos_context

log = logging.getLogger(__name__)
toggles = contentstore_toggles


@view_auth_classes(is_authenticated=True)
class CourseVideosView(DeveloperErrorViewMixin, APIView):
    """
    View for course videos.
    """
    @extend_schema(
        parameters=[
            OpenApiParameter("course_id", OpenApiTypes.STR, OpenApiParameter.PATH, description="Course ID"),
        ],
        responses={
            200: CourseVideosSerializer,
            401: OpenApiResponse(description="The requester is not authenticated"),
            403: OpenApiResponse(description="The requester cannot access the specified course"),
            404: OpenApiResponse(description="The requested course does not exist"),
        },
    )
    @verify_course_exists()
    def get(self, request: Request, course_id: str):
        """
        Get an object containing course videos.
        **Example Request**
            GET /api/contentstore/v1/videos/{course_id}/{edx_video_id}
        **Response Values**
        If the request is successful, an HTTP 200 "OK" response is returned.
        The HTTP 200 response contains a single dict that contains keys that
        are the course's videos.
        **Example Response**
        ```json
        {
            image_upload_url: '/video_images/course_id',
            video_handler_url: '/videos/course_id',
            encodings_download_url: '/video_encodings_download/course_id',
            default_video_image_url: '/static/studio/images/video-images/default_video_image.png',
            previous_uploads: [
                {
                    edx_video_id: 'mOckID1',
                    clientVideoId: 'mOckID1.mp4',
                    created: '',
                    courseVideoImageUrl: '/video',
                    transcripts: [],
                    status: 'Imported',
                    file_size: 123,
                    download_link: 'http:/download_video.com'
                },
                {
                    edx_video_id: 'mOckID5',
                    clientVideoId: 'mOckID5.mp4',
                    created: '',
                    courseVideoImageUrl: 'http:/video',
                    transcripts: ['en'],
                    status: 'Failed',
                    file_size: 0,
                    download_link: ''
                },
                {
                    edx_video_id: 'mOckID3',
                    clientVideoId: 'mOckID3.mp4',
                    created: '',
                    courseVideoImageUrl: null,
                    transcripts: ['en'],
                    status: 'Ready',
                    file_size: 123,
                    download_link: 'http:/download_video.com'
                },
            ],
            concurrent_upload_limit: 4,
            video_supported_file_formats: ['.mp4', '.mov'],
            video_upload_max_file_size: '5',
            video_image_settings: {
                video_image_upload_enabled: false,
                max_size: 2097152,
                min_size: 2048,
                max_width: 1280,
                max_height: 720,
                supported_file_formats: {
                    '.bmp': 'image/bmp',
                    '.bmp2': 'image/x-ms-bmp',
                    '.gif': 'image/gif',
                    '.jpg': 'image/jpeg',
                    '.jpeg': 'image/jpeg',
                    '.png': 'image/png',
                },
            },
            is_video_transcript_enabled: false,
            active_transcript_preferences: null,
            transcript_credentials: {},
            transcript_available_languages: [{ language_code: 'ab', language_text: 'Abkhazian' }],
            video_transcript_settings: {
                transcript_download_handler_url: '/transcript_download/',
                transcript_upload_handler_url: '/transcript_upload/',
                transcript_delete_handler_url: '/transcript_delete/course_id',
                trancript_download_file_format: 'srt',
            },
            pagination_context: {},
        }
        ```
        """
        course_key = CourseKey.from_string(course_id)

        if not user_has_course_permission(
            request.user, COURSES_VIEW_FILES.identifier, course_key, LegacyAuthoringPermission.READ
        ):
            self.permission_denied(request)

        course_videos_context = get_course_videos_context(
            None,
            None,
            course_key,
        )
        serializer = CourseVideosSerializer(course_videos_context)
        return Response(serializer.data)


@view_auth_classes(is_authenticated=True)
class VideoUsageView(DeveloperErrorViewMixin, APIView):
    """
    View for course video usage locations.
    """
    @extend_schema(
        parameters=[
            OpenApiParameter("course_id", OpenApiTypes.STR, OpenApiParameter.PATH, description="Course ID"),
            OpenApiParameter("edx_video_id", OpenApiTypes.STR, OpenApiParameter.PATH, description="edX Video ID"),
        ],
        responses={
            200: VideoUsageSerializer,
            401: OpenApiResponse(description="The requester is not authenticated"),
            403: OpenApiResponse(description="The requester cannot access the specified course"),
            404: OpenApiResponse(description="The requested course does not exist"),
        },
    )
    @verify_course_exists()
    def get(self, request: Request, course_id: str, edx_video_id: str):
        """
        Get an object containing course videos.
        **Example Request**
            GET /api/contentstore/v1/videos/{course_id}/{edx_video_id}
        **Response Values**
        If the request is successful, an HTTP 200 "OK" response is returned.
        The HTTP 200 response contains a single dict that contains keys that
        are the course's videos.
        **Example Response**
        ```json
        {
            "usage_locations": ["subsection - unit/xblock"],
        }
        ```
        """
        course_key = CourseKey.from_string(course_id)

        if not user_has_course_permission(
            request.user, COURSES_VIEW_FILES.identifier, course_key, LegacyAuthoringPermission.READ
        ):
            self.permission_denied(request)

        usage_locations = get_video_usage_path(course_key, edx_video_id)
        serializer = VideoUsageSerializer(usage_locations)
        return Response(serializer.data)


class VideoDownloadThrottle(UserRateThrottle):
    """
    Per-user rate limit on the Studio video-download endpoint.

    The download endpoint streams a multi-video zip into the response, which
    keeps a uWSGI worker busy for the duration. Rate-limiting per user keeps
    a single course author from initiating many overlapping streams.

    It has its own scope so that its request history is kept apart from other
    throttles that keep DRF's default ``user`` scope (and its cache key
    ``throttle_user_<id>``), which would otherwise count against this limit
    and trim its history to their own, shorter windows.
    """
    scope = 'video_download'
    rate = settings.VIDEO_DOWNLOAD_RATE_LIMIT


@view_auth_classes(is_authenticated=True)
class VideoDownloadView(DeveloperErrorViewMixin, APIView):
    """
    View for course video downloads.
    """
    throttle_classes = (VideoDownloadThrottle,)

    @extend_schema(
        request=VideoDownloadSerializer,
        parameters=[
            OpenApiParameter("course_id", OpenApiTypes.STR, OpenApiParameter.PATH, description="Course ID"),
        ],
        responses={
            200: OpenApiResponse(description="In case of success, a 200."),
            401: OpenApiResponse(description="The requester is not authenticated"),
            403: OpenApiResponse(description="The requester cannot access the specified course"),
            404: OpenApiResponse(description="The requested course does not exist"),
            429: OpenApiResponse(description="The requester has exceeded the per-user rate limit"),
        },
    )
    @verify_course_exists()
    def put(self, request: Request, course_id: str) -> Response:
        """
        Get an object containing course videos.
        **Example Request**
            PUT /api/contentstore/v1/videos/{course_id}/download, {
                "files": [
                    {"url": 'someUrl.com', "name": 'test.mp4'}
                ]
            }
        **Response Values**
        If the request is successful, an HTTP 200 "OK" response is returned.
        The HTTP 200 response contains a zip file attachment containing all the
        requested videos. The returned file's name will be {course_id}_videos_{random_id}.zip.
        """
        course_key = CourseKey.from_string(course_id)

        if not user_has_course_permission(
            request.user, COURSES_VIEW_FILES.identifier, course_key, LegacyAuthoringPermission.READ
        ):
            self.permission_denied(request)
        files = request.data['files']
        return create_video_zip(course_id, files)
