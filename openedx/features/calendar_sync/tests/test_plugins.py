"""
Unit tests for the calendar sync plugins.
"""


import crum
import ddt
from django.test import RequestFactory
from edx_toggles.toggles.testutils import override_waffle_flag

from openedx.features.calendar_sync.plugins import CalendarSyncToggleTool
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
        """
        enrolled_user = self.create_user_for_course(self.course, CourseUserType.ENROLLED)

        # Request A: enrolled user (subscription state depends on DB, but title
        # must be stored on the request object, not the class).
        request_a = RequestFactory().request()
        request_a.user = enrolled_user
        crum.set_current_request(request_a)
        self.addCleanup(crum.set_current_request, None)
        CalendarSyncToggleTool.is_enabled(request_a, self.course.id)
        title_a = CalendarSyncToggleTool.get_title(request_a)

        # Request B: a different request object — simulates a concurrent request.
        request_b = RequestFactory().request()
        request_b.user = enrolled_user
        crum.set_current_request(request_b)
        CalendarSyncToggleTool.is_enabled(request_b, self.course.id)

        # After request B's is_enabled(), request A's title must be unchanged
        # because the state is stored on request_a, not on the class.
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
        assert CalendarSyncToggleTool.get_data(request) == {}
