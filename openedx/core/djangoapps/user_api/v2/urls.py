"""URLs for version 2 of the User API."""

from django.urls import path

from .views import CountryTimeZoneListView

app_name = "user_v2"

urlpatterns = [
    path("time_zones/", CountryTimeZoneListView.as_view(), name="time_zone_list"),
]
