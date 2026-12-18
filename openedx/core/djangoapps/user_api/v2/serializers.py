"""Serializers for version 2 of the User API."""

from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from openedx.core.djangoapps.user_api.models import UserPreference


class UserDirectorySerializer(serializers.ModelSerializer):
    """A directory entry: one user and their stored preferences."""

    id = serializers.IntegerField(
        read_only=True,
        help_text="Database identifier of the user. Addresses in this API use the username instead.",
    )
    url = serializers.HyperlinkedIdentityField(
        view_name="user_v2:user-detail",
        lookup_field="username",
        help_text="Address of this entry.",
    )
    email = serializers.EmailField(read_only=True, help_text="Registered email address of the user.")
    username = serializers.CharField(read_only=True, help_text="Unique name the user is addressed by.")
    name = serializers.SerializerMethodField(
        help_text="Full name on the user's profile, or null for a user without one.",
    )
    preferences = serializers.SerializerMethodField(
        help_text="The user's stored preferences, as a key-to-value mapping.",
    )

    class Meta:
        model = User
        fields = ("id", "url", "email", "name", "username", "preferences")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_name(self, user):
        """Return the profile name, or None for a user without a profile row."""
        profile = getattr(user, "profile", None)
        return profile.name if profile is not None else None

    @extend_schema_field(serializers.DictField(child=serializers.CharField()))
    def get_preferences(self, user):
        """Return the user's preferences as a key-to-value mapping."""
        return UserPreference.get_all_preferences(user)


class UserPreferenceRecordSerializer(serializers.ModelSerializer):
    """A stored preference, identified by its owner and its key together."""

    username = serializers.CharField(
        source="user.username",
        read_only=True,
        help_text="User the preference belongs to.",
    )
    key = serializers.CharField(read_only=True, help_text="Name of the preference.")
    value = serializers.CharField(read_only=True, help_text="Stored value of the preference.")

    class Meta:
        model = UserPreference
        fields = ("username", "key", "value")


class TimeZoneSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A time zone and its display form."""

    time_zone = serializers.CharField(help_text="Name of the time zone, for example ``US/Pacific``.")
    description = serializers.CharField(
        help_text="Display form of the time zone, for example ``US/Pacific (PST, UTC-0800)``.",
    )


class TimeZoneQuerySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Query parameters the time-zone list reads."""

    country_code = serializers.RegexField(
        r"^[A-Za-z]{2}$",
        required=False,
        allow_blank=True,
        error_messages={"invalid": "Enter a two-letter ISO 3166-1 alpha-2 country code, for example FR."},
        help_text=(
            "Two-letter ISO 3166-1 alpha-2 country code, case-insensitive. Every time zone "
            "is returned when it is omitted, empty, or names a country with no time zones."
        ),
    )
