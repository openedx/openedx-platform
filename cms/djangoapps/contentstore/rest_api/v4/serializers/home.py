"""API serializers for course home V4. Re-exports V2 serializers under V4 names."""
from rest_framework import serializers

from cms.djangoapps.contentstore.rest_api.v2.serializers.home import (
    CourseCommonSerializerV2,
    CourseHomeTabSerializerV2,
    UnsucceededCourseSerializerV2,
)


class CourseHomeTabSerializerV4(CourseHomeTabSerializerV2):
    """Course home v4 response; picker mode adds visible organizations."""

    visible_orgs = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Readable organization names for picker mode, independent of course "
            "filters and the current page."
        ),
    )


CourseCommonSerializerV4 = CourseCommonSerializerV2
UnsucceededCourseSerializerV4 = UnsucceededCourseSerializerV2

__all__ = [
    "CourseCommonSerializerV4",
    "CourseHomeTabSerializerV4",
    "UnsucceededCourseSerializerV4",
]
