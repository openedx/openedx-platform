"""
Tests for the survey report banner on the LMS admin site.
"""

from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import get_ns_resolver, reverse
from django.utils import timezone

from common.djangoapps.student.tests.factories import TEST_PASSWORD, UserFactory
from openedx.features.survey_report.models import SurveyReport

BANNER_TEXT = 'Join the Open edX Data Sharing Initiative'


@override_settings(SURVEY_REPORT_ENABLE=True, SURVEY_REPORT_CHECK_THRESHOLD=6)
class TestSurveyReportAdminBanner(TestCase):
    """
    Tests for when the admin site shows the banner that asks operators to send a survey report.
    """

    def get_page(self, url_name, **user_kwargs):
        """
        Get a page as a new user, and return the response and its survey report queries.
        """
        user = UserFactory.create(**user_kwargs)
        self.client.login(username=user.username, password=TEST_PASSWORD)
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(reverse(url_name))
        assert response.status_code == 200
        table = SurveyReport._meta.db_table
        return response, [query['sql'] for query in context.captured_queries if table in query['sql']]

    def get_admin_page(self):
        return self.get_page('admin:index', is_staff=True, is_superuser=True)

    def create_report(self, age):
        """
        Create a report with the given age.
        """
        report = SurveyReport.objects.create()
        # created_at has auto_now, so saving the report would overwrite the date.
        SurveyReport.objects.filter(id=report.id).update(created_at=timezone.now() - age)

    def test_shown_without_reports(self):
        response, queries = self.get_admin_page()

        self.assertContains(response, BANNER_TEXT)
        assert len(queries) == 1

    def test_shown_if_latest_report_is_old(self):
        self.create_report(age=timedelta(days=300))
        self.create_report(age=timedelta(days=200))

        response, _ = self.get_admin_page()

        self.assertContains(response, BANNER_TEXT)

    def test_hidden_if_latest_report_is_recent(self):
        self.create_report(age=timedelta(days=100))
        self.create_report(age=timedelta(days=200))

        response, _ = self.get_admin_page()

        self.assertNotContains(response, BANNER_TEXT)

    @override_settings(SURVEY_REPORT_ENABLE=False)
    def test_hidden_if_disabled(self):
        response, queries = self.get_admin_page()

        self.assertNotContains(response, BANNER_TEXT)
        assert not queries

    def test_learner_page(self):
        """
        Pages outside the admin site don't query for reports or build the admin's URL tables.
        """
        with patch('django.urls.base.get_ns_resolver', wraps=get_ns_resolver) as mock_get_ns_resolver:
            response, queries = self.get_page('dashboard')

        self.assertNotContains(response, BANNER_TEXT)
        assert not queries
        url_prefixes = [call.args[0] for call in mock_get_ns_resolver.call_args_list]
        assert 'admin/' not in url_prefixes
