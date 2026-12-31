"""
Tests for emulate_http_request().
"""
import crum
import pytest
from django.contrib.sites.models import Site
from django.test import RequestFactory, TestCase
from edx_toggles.toggles import WaffleFlag
from waffle.models import Flag

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.lib.celery.task_utils import emulate_http_request

FLAG = WaffleFlag('test_task_utils.flag', __name__)  # pylint: disable=toggle-missing-annotation


class TaskError(Exception):
    pass


class EmulateHttpRequestTest(TestCase):
    """
    emulate_http_request() must not carry one emulated user's state into the next, or change a live request.
    """

    def setUp(self):
        super().setUp()
        self.addCleanup(crum.set_current_request, None)
        self.site = Site.objects.create(domain='one.example.com', name='one')
        self.other_site = Site.objects.create(domain='two.example.com', name='two')
        self.user = UserFactory()
        self.other_user = UserFactory()

    def test_flag_is_evaluated_for_each_emulated_user(self):
        Flag.objects.create(name=FLAG.name).users.add(self.user)

        with emulate_http_request(site=self.site, user=self.user):
            assert FLAG.is_enabled()
        with emulate_http_request(site=self.site, user=self.other_user):
            assert not FLAG.is_enabled()

    def test_live_request_is_left_as_it_was(self):
        request = RequestFactory().get('/')
        request.user = self.user
        request.site = self.site
        crum.set_current_request(request)

        with emulate_http_request(site=self.other_site, user=self.other_user) as emulated:
            assert emulated.user == self.other_user

        assert crum.get_current_request() is request
        assert request.user == self.user
        assert request.site == self.site
        assert not hasattr(request, 'site_theme')

    def test_live_request_is_left_as_it_was_after_an_error(self):
        request = RequestFactory().get('/')
        request.user = self.user
        request.site = self.site
        crum.set_current_request(request)

        with pytest.raises(TaskError):
            with emulate_http_request(site=self.other_site, user=self.other_user):
                raise TaskError

        assert crum.get_current_request() is request
        assert request.user == self.user
        assert request.site == self.site
