"""
Unit tests for the calendar sync plugins.
"""


import crum
import ddt
from django.db.models.signals import post_save
from django.test import RequestFactory
from edx_toggles.toggles.testutils import override_waffle_flag

from openedx.features.calendar_sync.models import UserCalendarSyncConfig
from openedx.features.calendar_sync.plugins import CalendarSyncToggleTool
from openedx.features.calendar_sync.signals import handle_calendar_sync_email
from openedx.features.course_experience import CALENDAR_SYNC_FLAG, RELATIVE_DATES_FLAG
from xmodule.modulestore.tests.django_utils import (  # pylint: disable=wrong-import-order
    CourseUserType,
    SharedModuleStoreTestCase,
)
from xmodule.modulestore.tests.factories import CourseFactory  # pylint: disable=wrong-import-order


@ddt.ddt
class TestCalendarSyncToggleTool(SharedModuleStoreTestCase):
    """
    Test the calendar sync toggle tool.
    """
    @classmethod
    def setUpClass(cls):
        """ Set up any course data """
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    @ddt.data(
        [CourseUserType.ANONYMOUS, False],
        [CourseUserType.ENROLLED, True],
        [CourseUserType.UNENROLLED, False],
        [CourseUserType.UNENROLLED_STAFF, False],
    )
    @ddt.unpack
    @override_waffle_flag(CALENDAR_SYNC_FLAG, active=True)
    @override_waffle_flag(RELATIVE_DATES_FLAG, active=True)
    def test_calendar_sync_toggle_tool_is_enabled(self, user_type, should_be_enabled):
        request = RequestFactory().request()
        request.user = self.create_user_for_course(self.course, user_type)
        self.addCleanup(crum.set_current_request, None)
        crum.set_current_request(request)
        assert CalendarSyncToggleTool.is_enabled(request, self.course.id) == should_be_enabled

    @override_waffle_flag(CALENDAR_SYNC_FLAG, active=True)
    @override_waffle_flag(RELATIVE_DATES_FLAG, active=True)
    def test_per_request_state_does_not_bleed_between_requests(self):
        """
        Regression test for #39492: CalendarSyncToggleTool must store per-user
        state on the request object, NOT on the class.

        Before the fix, is_enabled() wrote to class attributes (cls.link_title,
        cls.toggle_data). A second request from a different user (subscribed vs.
        unsubscribed) overwrote those class attributes, so the first user would
        see the wrong title and toggle action on a concurrent server.

        Uses TWO users with DIFFERENT subscription states so the test
        discriminates between class-level storage (bleed) and request-level
        storage (isolation): if state is on the class, user_a's title changes
        to user_b's title after B's is_enabled() call.
        """
        # User A: enrolled and already subscribed → should see "Unsubscribe"
        user_a = self.create_user_for_course(self.course, CourseUserType.ENROLLED)
        post_save.disconnect(handle_calendar_sync_email, sender=UserCalendarSyncConfig)
        try:
            UserCalendarSyncConfig.objects.create(user=user_a, course_key=self.course.id, enabled=True)
        finally:
            post_save.connect(handle_calendar_sync_email, sender=UserCalendarSyncConfig)

        # User B: enrolled but NOT subscribed → should see "Subscribe"
        user_b = self.create_user_for_course(self.course, CourseUserType.ENROLLED)

        request_a = RequestFactory().request()
        request_a.user = user_a
        crum.set_current_request(request_a)
        self.addCleanup(crum.set_current_request, None)
        CalendarSyncToggleTool.is_enabled(request_a, self.course.id)
        title_a = CalendarSyncToggleTool.get_title(request_a)
        assert 'Unsubscribe' in title_a, f"User A (subscribed) should see Unsubscribe, got: {title_a}"

        # Now simulate a concurrent request for user B (not subscribed)
        request_b = RequestFactory().request()
        request_b.user = user_b
        crum.set_current_request(request_b)
        CalendarSyncToggleTool.is_enabled(request_b, self.course.id)
        title_b = CalendarSyncToggleTool.get_title(request_b)
        assert 'Subscribe' in title_b, f"User B (not subscribed) should see Subscribe, got: {title_b}"
        assert 'Unsubscribe' not in title_b, f"User B should NOT see Unsubscribe, got: {title_b}"

        # After B's is_enabled(), A's request still holds its own state.
        assert CalendarSyncToggleTool.get_title(request_a) == title_a, (
            "Request A's title changed after request B's is_enabled() call — "
            "state is being stored on the class, not per-request."
        )

    def test_generic_title_requires_no_request(self):
        """title() returns a generic label used for tool sorting — no request needed."""
        assert CalendarSyncToggleTool.title() == 'Calendar Sync'

    def test_get_title_and_get_data_safe_without_prior_is_enabled(self):
        """get_title/get_data return safe defaults when is_enabled was never called."""
        request = RequestFactory().request()
        assert CalendarSyncToggleTool.get_title(request) == 'Calendar Sync'
        assert not CalendarSyncToggleTool.get_data(request)
