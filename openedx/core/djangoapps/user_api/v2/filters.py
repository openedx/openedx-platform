"""Query-parameter filters for version 2 of the User API."""

from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django_filters import rest_framework as filters
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey
from rest_framework.exceptions import ValidationError

from openedx.core.djangoapps.user_api.models import UserPreference


class UserFilterSet(filters.FilterSet):
    """
    Narrows the user directory.

    ``forum_role`` and ``course_key`` name a role within one course and only
    mean something together, so either alone is refused.
    """

    preference_key = filters.CharFilter(
        field_name="preferences__key",
        help_text="Return only users who have stored a preference with this key.",
    )
    forum_role = filters.CharFilter(
        method="filter_forum_role",
        help_text="Return only users holding this forum role in the course named by `course_key`.",
    )
    course_key = filters.CharFilter(
        method="filter_noop",
        help_text="Course the forum role belongs to, percent-encoded. Requires `forum_role`.",
    )

    class Meta:
        model = User
        fields = ("preference_key", "forum_role", "course_key")

    def filter_queryset(self, queryset):
        """Refuse a forum role without its course, and a course without its role."""
        cleaned = self.form.cleaned_data
        if bool(cleaned.get("forum_role")) != bool(cleaned.get("course_key")):
            missing = "course_key" if cleaned.get("forum_role") else "forum_role"
            raise ValidationError({missing: ["This parameter is required."]})
        return super().filter_queryset(queryset)

    def filter_forum_role(self, queryset, name, value):  # pylint: disable=unused-argument
        """Keep users holding the role in the course; a user may hold it under several rows."""
        raw_course_key = self.form.cleaned_data.get("course_key")
        try:
            course_key = CourseKey.from_string(raw_course_key)
        except InvalidKeyError as exc:
            raise ValidationError({"course_key": ["Enter a valid course key."]}) from exc
        return queryset.filter(roles__name=value, roles__course_id=course_key).distinct()

    def filter_noop(self, queryset, name, value):  # pylint: disable=unused-argument
        """Narrowing happens in ``filter_forum_role``, which needs both values at once."""
        return queryset


class UserPreferenceFilterSet(filters.FilterSet):
    """Narrows the stored-preference list by name or owner."""

    username = filters.CharFilter(
        field_name="user__username",
        help_text="Return only this user's preferences.",
    )

    class Meta:
        model = UserPreference
        fields = ("key", "username")
