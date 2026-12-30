"""API Views for checking which of a course's files an upload would replace."""

from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from edx_rest_framework_extensions.auth.session.authentication import SessionAuthenticationAllowInactiveUser
from edx_rest_framework_extensions.errors import ErrorResponseSerializer
from edx_rest_framework_extensions.mixins import StandardizedErrorMixin
from opaque_keys.edx.keys import CourseKey
from openedx_authz.authz import COURSES_CREATE_FILES
from rest_framework import viewsets
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from cms.djangoapps.contentstore.asset_storage_handlers import get_asset_key_for_upload
from cms.djangoapps.contentstore.rest_api.v1.serializers.file_upload_checks import (
    FileUploadCheckRequestSerializer,
    FileUploadCheckResponseSerializer,
)
from cms.djangoapps.contentstore.rest_api.v1.views.permissions import HasCourseActionPermission
from xmodule.contentstore.django import contentstore
from xmodule.exceptions import NotFoundError
from xmodule.modulestore.django import modulestore


@extend_schema(tags=["openedx-platform-sdk"])
class CourseFileUploadChecksViewSet(StandardizedErrorMixin, viewsets.ViewSet):
    """
    Checks of which existing files would be replaced by uploading new ones.

    An upload replaces the file that has the same ``AssetKey``, if any. The key
    is derived from the name of the uploaded file, but different names can have
    the same key (e.g. "My Photo.png" and "My_Photo.png"), so clients can't tell
    what would be replaced by comparing names.
    """

    # Studio authors reach this endpoint from the authoring UI while their
    # account is still inactive, which the default session class rejects.
    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (IsAuthenticated, HasCourseActionPermission)
    authz_permission_by_action = {"create": COURSES_CREATE_FILES}

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.course_key = None

    def initial(self, request, *args, **kwargs):
        """Expose the course key for the permission check that runs next."""
        self.course_key = kwargs.get("course_key")
        super().initial(request, *args, **kwargs)

    @extend_schema(
        summary="Check which existing files an upload would replace",
        description=(
            "Reports the key that each of the given files will have once it's uploaded to the course, and the "
            "existing file that it would replace, if any. This changes nothing. It's a POST request only because "
            "the list of file names may be too long for a URL."
        ),
        parameters=[
            OpenApiParameter(
                name="course_key",
                description="Key of the course, for example course-v1:edX+DemoX+Demo_Course.",
                required=True,
                type=str,
                location=OpenApiParameter.PATH,
            ),
        ],
        request=FileUploadCheckRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=FileUploadCheckResponseSerializer,
                description="The results, one per requested file name, in request order.",
            ),
            400: OpenApiResponse(response=ErrorResponseSerializer, description="The request body is invalid."),
            401: OpenApiResponse(response=ErrorResponseSerializer, description="The requester is not authenticated."),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description="The requester cannot upload files to the course.",
            ),
            404: OpenApiResponse(response=ErrorResponseSerializer, description="The course does not exist."),
        },
        examples=[
            OpenApiExample(
                "Two files",
                value={"file_names": ["My_Photo.png", "syllabus.pdf"]},
                request_only=True,
            ),
            OpenApiExample(
                "The first file would replace an existing one",
                value={
                    "files": [
                        {
                            "file_name": "My_Photo.png",
                            "asset_key": "asset-v1:edX+DemoX+Demo_Course+type@asset+block@My_Photo.png",
                            "existing_display_name": "My Photo.png",
                        },
                        {
                            "file_name": "syllabus.pdf",
                            "asset_key": "asset-v1:edX+DemoX+Demo_Course+type@asset+block@syllabus.pdf",
                            "existing_display_name": None,
                        },
                    ]
                },
                response_only=True,
            ),
        ],
    )
    def create(self, request: Request, course_key: CourseKey) -> Response:
        """Report what uploading each of the given files would replace."""
        request_serializer = FileUploadCheckRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        if not modulestore().has_course(course_key):
            raise NotFound(f"Course {course_key} not found.")
        files = [
            self._check_file_name(course_key, file_name)
            for file_name in request_serializer.validated_data["file_names"]
        ]
        return Response(FileUploadCheckResponseSerializer({"files": files}).data)

    @staticmethod
    def _check_file_name(course_key: CourseKey, file_name: str) -> dict[str, str | None]:
        """Report what uploading a file with the given name would replace."""
        try:
            asset_key = get_asset_key_for_upload(course_key, file_name)
        except ValueError as exc:
            raise ValidationError({"file_names": [f"Invalid file name: {file_name!r}"]}) from exc
        try:
            existing_display_name = contentstore().get_attrs(asset_key)["displayname"]
        except NotFoundError:
            existing_display_name = None
        return {
            "file_name": file_name,
            "asset_key": str(asset_key),
            "existing_display_name": existing_display_name,
        }
