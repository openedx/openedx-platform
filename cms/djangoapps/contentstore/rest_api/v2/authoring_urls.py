"""Contentstore API v2 authoring URLs."""

from django.urls import path

from cms.djangoapps.contentstore.rest_api.v2.views.certificates import CourseCertificateSettingsViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.course_outline import CourseOutlineViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.group_configurations import CourseGroupConfigurationsViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.help_urls import HelpUrlsView
from cms.djangoapps.contentstore.rest_api.v2.views.textbooks import CourseTextbooksViewSet
from cms.djangoapps.contentstore.rest_api.v2.views.video_settings import CourseVideoSettingsViewSet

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
        "courses/<course_key:course_key>/group_configurations/",
        CourseGroupConfigurationsViewSet.as_view({"get": "list"}),
        name="course_group_configuration_list",
    ),
]
