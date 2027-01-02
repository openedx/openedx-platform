"""Contentstore API v2 authoring URLs."""

from django.urls import path, register_converter
from edx_rest_framework_extensions.url_converters import UsageKeyConverter

from cms.djangoapps.contentstore.rest_api.v2.views.certificates import CourseCertificateSettingsViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.container_children import CourseContainerChildrenViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.containers import CourseContainerViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.course_outline import CourseOutlineViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.course_settings import CourseSettingsViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.help_urls import HelpUrlsView
from cms.djangoapps.contentstore.rest_api.v2.views.rerun_defaults import CourseRerunDefaultsViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.textbooks import CourseTextbooksViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.video_archives import CourseVideoArchiveView
from cms.djangoapps.contentstore.rest_api.v2.views.video_settings import CourseVideoSettingsViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.video_usages import CourseVideoUsageViewSet

register_converter(UsageKeyConverter, "usage_key")

app_name = "authoring_v2"

urlpatterns = [
    path(
        "courses/<course_key:course_key>/textbooks/",
        CourseTextbooksViewSet.as_view({"get": "list"}),
        name="course_textbook_list",
    ),
    path(
        "courses/<course_key:course_key>/video_settings/",
        CourseVideoSettingsViewSet.as_view({"get": "retrieve"}),
        name="course_video_settings",
    ),
    path("help_urls/", HelpUrlsView.as_view(), name="help_url_list"),
    path(
        "courses/<course_key:course_key>/outline/",
        CourseOutlineViewSet.as_view({"get": "retrieve"}),
        name="course_outline",
    ),
    path(
        "courses/<course_key:course_key>/certificate_settings/",
        CourseCertificateSettingsViewSet.as_view({"get": "retrieve"}),
        name="course_certificate_settings",
    ),
    path(
        "courses/<course_key:course_key>/rerun_defaults/",
        CourseRerunDefaultsViewSet.as_view({"get": "retrieve"}),
        name="course_rerun_defaults",
    ),
    path(
        "courses/<course_key:course_key>/settings/",
        CourseSettingsViewSet.as_view({"get": "retrieve"}),
        name="course_settings",
    ),
    path(
        "courses/<course_key:course_key>/video_usages/<str:edx_video_id>/",
        CourseVideoUsageViewSet.as_view({"get": "retrieve"}),
        name="course_video_usage_detail",
    ),
    path(
        "courses/<course_key:course_key>/videos_archive/",
        CourseVideoArchiveView.as_view(),
        name="course_videos_archive",
    ),
    path(
        "containers/<usage_key:usage_key>/",
        CourseContainerViewSet.as_view({"get": "retrieve"}),
        name="container_detail",
    ),
    path(
        "containers/<usage_key:usage_key>/children/",
        CourseContainerChildrenViewSet.as_view({"get": "list"}),
        name="container_child_list",
    ),
]
