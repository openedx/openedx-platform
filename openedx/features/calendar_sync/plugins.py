"""
Platform plugins to support Calendar Sync toggle.
"""


from django.urls import reverse
from django.utils.translation import gettext as _

from common.djangoapps.student.models import CourseEnrollment
from openedx.features.calendar_sync.api import SUBSCRIBE, UNSUBSCRIBE
from openedx.features.calendar_sync.models import UserCalendarSyncConfig
from openedx.features.course_experience import CALENDAR_SYNC_FLAG, RELATIVE_DATES_FLAG
from openedx.features.course_experience.course_tools import CourseTool, HttpMethod


class CalendarSyncToggleTool(CourseTool):
    """
    The Calendar Sync toggle tool.
    """
    http_method = HttpMethod.POST

    @classmethod
    def analytics_id(cls):
        """
        Returns an id to uniquely identify this tool in analytics events.
        """
        return 'edx.calendar-sync'

    @classmethod
    def is_enabled(cls, request, course_key):
        """
        The Calendar Sync toggle tool is limited to user enabled through a waffle flag.
        Staff always has access.
        """
        if not (CALENDAR_SYNC_FLAG.is_enabled(course_key) and RELATIVE_DATES_FLAG.is_enabled(course_key)):
            return False

        return CourseEnrollment.is_enrolled(request.user, course_key)

    @classmethod
    def title(cls):  # pylint: disable=arguments-differ
        """
        Returns the title of this tool.
        """
        return _('Calendar Sync')

    @classmethod
    def title_for(cls, request, course_key):
        """
        Returns the title of this tool for the request's user.
        """
        if UserCalendarSyncConfig.is_enabled_for_course(request.user, course_key):
            return _('Unsubscribe from calendar updates')
        return _('Subscribe to calendar updates')

    @classmethod
    def icon_classes(cls):  # pylint: disable=arguments-differ
        """
        Returns the icon classes needed to represent this tool.
        """
        return 'fa fa-calendar'

    @classmethod
    def url(cls, course_key):
        """
        Returns the URL for this tool for the specified course key.
        """
        return reverse('openedx.calendar_sync', args=[course_key])

    @classmethod
    def data(cls, request, course_key):  # pylint: disable=arguments-differ
        """
        Additional data to send with a form submission
        """
        subscribed = UserCalendarSyncConfig.is_enabled_for_course(request.user, course_key)
        return {'toggle_data': UNSUBSCRIBE if subscribed else SUBSCRIBE}
