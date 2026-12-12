"""
Unit tests for the calendar sync plugins.
"""


import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import crum
import ddt
from django.test import RequestFactory
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from lms.djangoapps.course_home_api.outline.serializers import CourseToolSerializer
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


class TestCalendarSyncToggleToolThreads(TestCase):
    """
    Test the calendar sync toggle tool across concurrent requests.
    """
    def test_title_is_per_learner(self):
        key = CourseKey.from_string('course-v1:edX+Test+2024')
        x_checked, y_checked, titles = threading.Event(), threading.Event(), []

        def request_for(subscribed):
            return Mock(user=SimpleNamespace(subscribed=subscribed), build_absolute_uri=lambda url: url)

        def learner_x():
            request = request_for(True)
            CalendarSyncToggleTool.is_enabled(request, key)
            x_checked.set()
            y_checked.wait(5)
            context = {'request': request, 'course_overview': Mock(id=key)}
            titles.append(CourseToolSerializer(CalendarSyncToggleTool, context=context).data['title'])

        def learner_y():
            x_checked.wait(5)
            CalendarSyncToggleTool.is_enabled(request_for(False), key)
            y_checked.set()

        threads = [threading.Thread(target=learner_x), threading.Thread(target=learner_y)]
        with (
            patch.object(CALENDAR_SYNC_FLAG, 'is_enabled', return_value=True),
            patch.object(RELATIVE_DATES_FLAG, 'is_enabled', return_value=True),
            patch('openedx.features.calendar_sync.plugins.CourseEnrollment.is_enrolled', return_value=True),
            patch(
                'openedx.features.calendar_sync.plugins.UserCalendarSyncConfig.is_enabled_for_course',
                side_effect=lambda user, key: user.subscribed,
            ),
        ):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        assert titles == ['Unsubscribe from calendar updates']
