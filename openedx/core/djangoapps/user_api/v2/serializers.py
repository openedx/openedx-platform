"""Serializers for version 2 of the User API."""

from django_countries.serializer_fields import CountryField
from rest_framework import serializers


class TimeZoneSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A time zone and its display form."""

    time_zone = serializers.CharField(help_text="Name of the time zone, for example ``US/Pacific``.")
    description = serializers.CharField(
        help_text="Display form of the time zone, for example ``US/Pacific (PST, UTC-0800)``.",
    )


class TimeZoneQuerySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Query parameters the time-zone list reads."""

    country_code = CountryField(
        required=False,
        allow_blank=True,
        error_messages={"invalid_choice": "Enter a country, or its ISO 3166-1 code."},
        help_text=(
            "Country, by name or ISO 3166-1 code (alpha-2 or alpha-3, case-insensitive). "
            "Every time zone is returned when it is omitted, empty, or names a country "
            "with no time zones."
        ),
    )
