"""Tests for the v2 time-zone endpoint."""

import ddt
import yaml
from django.urls import reverse
from rest_framework.test import APITestCase

from openedx.core.djangoapps.user_api.preferences.api import get_country_time_zones
from openedx.core.djangolib.testing.utils import skip_unless_lms

from ..serializers import TimeZoneSerializer

PAGE_KEYS = {"next", "previous", "count", "num_pages", "current_page", "start", "results"}


def stored_zones(country_code=None):
    """Return the rows the API is expected to serve, straight from the stored data."""
    return TimeZoneSerializer(get_country_time_zones(country_code), many=True).data


@ddt.ddt
@skip_unless_lms
class CountryTimeZoneListTests(APITestCase):
    """Behaviour of GET /api/user/v2/time_zones/."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.url = reverse("user_v2:time_zone_list")

    def get(self, **params):
        """Issue an anonymous GET with ``params`` as the query string."""
        return self.client.get(self.url, params)

    def test_pages_every_time_zone(self):
        response = self.get()
        assert response.status_code == 200
        body = response.json()
        assert set(body) == PAGE_KEYS
        assert len(body["results"]) == 10
        assert body["count"] == len(stored_zones())

    def test_rows_match_the_stored_time_zones(self):
        rows = self.get(page_size=100).json()["results"]
        assert rows == stored_zones()[:100]

    @ddt.data("FR", "fr", "FRA", "France")
    def test_filters_by_country_in_any_spelling(self, code):
        body = self.get(country_code=code).json()
        assert body["count"] == len(stored_zones("FR"))
        assert body["results"] == stored_zones("FR")[:10]

    @ddt.data("", "BV")
    def test_a_code_narrowing_nothing_returns_every_zone(self, code):
        """An empty code narrows nothing; BV names a country with no time zones of its own."""
        body = self.get(country_code=code).json()
        assert body["count"] == len(stored_zones())

    def test_an_unknown_country_is_refused(self):
        response = self.get(country_code="ZZ")
        assert response.status_code == 400
        body = response.json()
        assert body["status"] == 400
        assert body["errors"]["country_code"] == ["Enter a country, or its ISO 3166-1 code."]

    def test_page_size_is_capped(self):
        assert len(self.get(page_size=7).json()["results"]) == 7
        assert len(self.get(page_size=500).json()["results"]) == 100

    def test_a_page_past_the_end_is_not_found(self):
        assert self.get(page=99999).status_code == 404

    def test_the_lms_schema_documents_the_operation(self):
        document = yaml.safe_load(self.client.get("/lms-api/schema/").content)
        operation = document["paths"]["/api/user/v2/time_zones/"]["get"]
        assert operation["operationId"] == "v2_time_zones_list"
        assert "deprecated" not in operation
        assert not any(path.startswith("/api/user/v1/") for path in document["paths"])
