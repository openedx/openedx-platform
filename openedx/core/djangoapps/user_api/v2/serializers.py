"""Serializers for version 2 of the User API."""

from rest_framework import serializers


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
