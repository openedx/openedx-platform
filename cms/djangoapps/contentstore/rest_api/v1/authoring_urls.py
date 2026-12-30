"""Contentstore API v1 authoring URLs."""

from django.urls import path

from cms.djangoapps.contentstore.rest_api.v1.views import (
    XblockViewSet,
    YoutubeTranscriptChecksViewSet,
    YoutubeTranscriptImportsViewSet,
)
from cms.djangoapps.contentstore.rest_api.v1.views.advanced_settings import CourseAdvancedSettingsViewSet
from cms.djangoapps.contentstore.rest_api.v1.views.course_optimizer import (
    CourseLinkCheckViewSet,
    CoursePreviousRunLinkUpdateViewSet,
)
from cms.djangoapps.contentstore.rest_api.v1.views.custom_pages import (
    CourseCustomPageOrderViewSet,
    CourseCustomPagesViewSet,
)
from cms.djangoapps.contentstore.rest_api.v1.views.file_upload_checks import CourseFileUploadChecksViewSet
from cms.djangoapps.contentstore.rest_api.v1.views.video_uploads import CourseVideoUploadsViewSet

app_name = "authoring_v1"

urlpatterns = [
    path(
        "courses/<course_key:course_key>/youtube_transcript_checks/",
        YoutubeTranscriptChecksViewSet.as_view({"get": "retrieve"}),
        name="youtube_transcript_check_list",
    ),
    path(
        "courses/<course_key:course_key>/youtube_transcript_imports/",
        YoutubeTranscriptImportsViewSet.as_view({"post": "create"}),
        name="youtube_transcript_import_list",
    ),
    path(
        "courses/<course_key:course_key>/videos/",
        CourseVideoUploadsViewSet.as_view({"get": "list", "post": "create"}),
        name="course_video_list",
    ),
    path(
        "courses/<course_key:course_key>/videos/<str:edx_video_id>/",
        CourseVideoUploadsViewSet.as_view({"get": "retrieve", "delete": "destroy"}),
        name="course_video_detail",
    ),
    path(
        "courses/<course_key:course_key>/file_upload_checks/",
        CourseFileUploadChecksViewSet.as_view({"post": "create"}),
        name="course_file_upload_check_list",
    ),
    # The viewset has no ``list`` action, so the collection accepts POST only.
    path(
        "xblocks/",
        XblockViewSet.as_view({"post": "create"}),
        name="xblock_list",
    ),
    path(
        "xblocks/<usage_key:usage_key_string>/",
        XblockViewSet.as_view(
            {
                "get": "retrieve",
                "put": "update",
                "patch": "partial_update",
                "delete": "destroy",
            }
        ),
        name="xblock_detail",
    ),
    path(
        "courses/<course_key:course_key>/advanced_settings/",
        CourseAdvancedSettingsViewSet.as_view({"get": "retrieve", "patch": "partial_update"}),
        name="course_advanced_settings",
    ),
    path(
        "courses/<course_key:course_key>/link_check/",
        CourseLinkCheckViewSet.as_view({"get": "retrieve", "post": "create"}),
        name="course_link_check",
    ),
    path(
        "courses/<course_key:course_key>/previous_run_link_update/",
        CoursePreviousRunLinkUpdateViewSet.as_view({"get": "retrieve", "post": "create"}),
        name="course_previous_run_link_update",
    ),
    # The course is named by the required course_key query parameter.
    path(
        "custom_pages/",
        CourseCustomPagesViewSet.as_view({"get": "list"}),
        name="custom_page_list",
    ),
    path(
        "courses/<course_key:course_key>/custom_page_order/",
        CourseCustomPageOrderViewSet.as_view({"put": "update"}),
        name="course_custom_page_order",
    ),
]
