"""URLs for version 2 of the User API."""

from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import AccountViewSet, CountryTimeZoneListView

app_name = "user_v2"

router = SimpleRouter()
router.register("accounts", AccountViewSet, basename="account")

urlpatterns = [
    path("time_zones/", CountryTimeZoneListView.as_view(), name="time_zone_list"),
    *router.urls,
]
