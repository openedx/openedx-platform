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

# Request attribute used to store per-request calendar sync state.
_CALENDAR_SYNC_STATE_ATTR = '_calendar_sync_toggle_state'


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

        if CourseEnrollment.is_enrolled(request.user, course_key):
            if UserCalendarSyncConfig.is_enabled_for_course(request.user, course_key):
                link_title = _('Unsubscribe from calendar updates')
                toggle_action = UNSUBSCRIBE
            else:
                link_title = _('Subscribe to calendar updates')
                toggle_action = SUBSCRIBE
            # Store per-request so concurrent threads don't share state.
            setattr(request, _CALENDAR_SYNC_STATE_ATTR, {
                'link_title': link_title,
                'toggle_action': toggle_action,
            })
            return True
        return False

    @classmethod
    def title(cls, course_key=None):  # pylint: disable=arguments-differ
        """
        Returns the title of this tool.

        When called without a request (e.g. for sorting), returns the generic label.
        Per-request title is read by CourseToolSerializer via get_title().
        """
        return _('Calendar Sync')

    @classmethod
    def get_title(cls, request):
        """
        Returns the per-request title, computed during is_enabled().
        """
        state = getattr(request, _CALENDAR_SYNC_STATE_ATTR, None)
        if state:
            return state['link_title']
        return cls.title()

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
    def get_data(cls, request):
        """
        Returns per-request toggle data, computed during is_enabled().
        """
        state = getattr(request, _CALENDAR_SYNC_STATE_ATTR, None)
        if state:
            return {'toggle_data': state['toggle_action']}
        return {}

    @classmethod
    def data(cls):
        """
        Additional data to send with a form submission.

        Use get_data(request) when a request is available to get the
        per-user subscribe/unsubscribe action instead of an empty dict.
        """
        return {}
