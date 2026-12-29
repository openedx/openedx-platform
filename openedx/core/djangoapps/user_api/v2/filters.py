"""Filtering and sorting of the retirement records in version 2 of the User API."""

from datetime import UTC, datetime, timedelta

from django import forms
from django.utils import timezone
from django_filters import rest_framework as filters
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter

from openedx.core.djangoapps.user_api.models import RetirementState, UserRetirementStatus

#: A century, which reaches further back than any retirement a deployment holds.
MAX_COOL_OFF_DAYS = 36500


class StrictOrderingFilter(OrderingFilter):
    """Refuses a sort field the view does not offer, and makes the sort it accepts total."""

    def get_ordering(self, request, queryset, view):
        """Return the sort in force, ending on the identifier so that pages never overlap."""
        return [*super().get_ordering(request, queryset, view), "id"]

    def remove_invalid_fields(self, queryset, fields, view, request):
        """Return the requested sort fields, refusing the request when one is not offered."""
        allowed = super().remove_invalid_fields(queryset, fields, view, request)
        if len(allowed) != len(fields):
            offered = ", ".join(view.ordering_fields)
            raise ValidationError({"ordering": [f"Sort by any of: {offered}, each optionally prefixed with '-'."]})
        return allowed


class _RepeatedValuesWidget(forms.TextInput):
    """Joins every value sent under one name, where the default widget keeps only the last."""

    def value_from_datadict(self, data, files, name):
        """Return the values sent under this name as one comma-separated list."""
        return ",".join(data.getlist(name))


class _UTCDateTimeField(forms.DateTimeField):
    """Reads a date or time as UTC when it names no offset, whatever the site's time zone."""

    def to_python(self, value):
        """Return the moment in UTC, refusing one an offset carries outside the calendar."""
        with timezone.override(UTC):
            moment = super().to_python(value)
        try:
            return moment and moment.astimezone(UTC)
        except OverflowError as error:
            raise forms.ValidationError(self.error_messages["invalid"], code="invalid") from error


class _UTCDateTimeFilter(filters.DateTimeFilter):
    """A date and time filter read in UTC."""

    field_class = _UTCDateTimeField


@extend_schema_field(OpenApiTypes.INT)
class _WholeNumberFilter(filters.NumberFilter):
    """Reads a count of whole units, refusing a fraction."""

    field_class = forms.IntegerField


class RetirementFilterSet(filters.FilterSet):
    """Narrows the retirement records."""

    state = filters.CharFilter(
        method="filter_states",
        widget=_RepeatedValuesWidget,
        help_text=(
            "Names of pipeline steps, comma-separated or by repeating the parameter. Only "
            "retirements standing at one of them are returned; an unknown name is refused."
        ),
    )
    created_after = _UTCDateTimeFilter(
        field_name="created",
        lookup_expr="gte",
        help_text=(
            "Only retirements requested at or after this date or date and time. A date alone "
            "means the start of that day, and a time without an offset is UTC."
        ),
    )
    created_before = _UTCDateTimeFilter(
        field_name="created",
        lookup_expr="lt",
        help_text=(
            "Only retirements requested before this date or date and time. A date alone means "
            "the start of that day, so that day is left out, and a time without an offset is UTC."
        ),
    )
    cool_off_days = _WholeNumberFilter(
        method="filter_cool_off_days",
        min_value=0,
        max_value=MAX_COOL_OFF_DAYS,
        help_text=f"Only retirements requested more than this many days ago, from 0 to {MAX_COOL_OFF_DAYS}.",
    )

    class Meta:
        model = UserRetirementStatus
        fields = ("state", "created_after", "created_before", "cool_off_days")

    def filter_states(self, queryset, name, value):  # pylint: disable=unused-argument
        """Keep the retirements standing at one of the steps the value names."""
        names = [part.strip() for part in value.split(",") if part.strip()]
        if not names:
            return queryset
        configured = set(RetirementState.get_state_names_list())
        unknown = [step for step in names if step not in configured]
        if unknown:
            raise ValidationError({"state": [f"No such pipeline step: {', '.join(unknown)}."]})
        return queryset.filter(current_state__state_name__in=names)

    def filter_cool_off_days(self, queryset, name, value):  # pylint: disable=unused-argument
        """Keep the retirements requested more than ``value`` days ago."""
        return queryset.filter(created__lt=datetime.now(UTC) - timedelta(days=value))
