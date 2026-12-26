"""Tests for the v2 time-zone endpoint."""

import ddt
import yaml
from django.urls import reverse
from rest_framework.test import APITestCase

from openedx.core.djangolib.testing.utils import skip_unless_lms

PAGE_KEYS = {"next", "previous", "count", "num_pages", "current_page", "start", "results"}
V1_URL = "/api/user/v1/preferences/time_zones/"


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
        assert body["count"] == len(self.client.get(V1_URL).json())

    def test_rows_match_v1(self):
        rows = self.get(page_size=100).json()["results"]
        assert rows == self.client.get(V1_URL).json()[:100]

    @ddt.data("FR", "fr")
    def test_filters_by_country_in_either_case(self, code):
        body = self.get(country_code=code).json()
        v1_rows = self.client.get(V1_URL, {"country_code": "FR"}).json()
        assert body["count"] == len(v1_rows)
        assert body["results"] == v1_rows[:10]

    @ddt.data("", "BV")
    def test_a_code_narrowing_nothing_returns_every_zone(self, code):
        """An empty code narrows nothing; BV names a country with no time zones of its own."""
        body = self.get(country_code=code).json()
        assert body["count"] == len(self.client.get(V1_URL).json())

    def test_a_malformed_country_code_is_refused(self):
        response = self.get(country_code="FRA")
        assert response.status_code == 400
        body = response.json()
        assert body["status"] == 400
        assert body["errors"]["country_code"] == [
            "Enter a two-letter ISO 3166-1 alpha-2 country code, for example FR.",
        ]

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
        assert V1_URL not in document["paths"]
