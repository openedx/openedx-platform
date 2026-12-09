""" Tests for the Calendar Sync signal handler """
from threading import Event, Thread
from unittest.mock import DEFAULT, Mock, patch

from django.db.models.signals import post_save
from django.test import TestCase
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from common.djangoapps.student.tests.factories import UserFactory
from openedx.features.calendar_sync.api import subscribe_user_to_calendar
from openedx.features.calendar_sync.models import UserCalendarSyncConfig
from openedx.features.course_experience import CALENDAR_SYNC_FLAG, RELATIVE_DATES_FLAG


class TestCalendarSyncSignals(TestCase):
    """ Tests for handle_calendar_sync_email """

    @patch.multiple(
        'openedx.features.calendar_sync.signals',
        CALENDAR_SYNC_FLAG=DEFAULT,
        RELATIVE_DATES_FLAG=DEFAULT,
        CourseOverview=DEFAULT,
        generate_ics_files_for_user_course=DEFAULT,
        send_email_with_attachment=DEFAULT,
    )
    def test_concurrent_subscribers_are_both_emailed(self, send_email_with_attachment, **_):
        """
        A learner who subscribes while the handler is saving another learner's config still gets the email.
        """
        entered, release = Event(), Event()

        def block():
            entered.set()
            assert release.wait(5)

        def config(email, save=None):
            # django-simple-history's receiver gets this signal too, and must not write a row for a Mock.
            return Mock(
                user=Mock(email=email), ics_sequence=0, save=Mock(side_effect=save), skip_history_when_saving=True,
            )

        def send(instance):
            post_save.send(UserCalendarSyncConfig, instance=instance, created=True)

        def subscribe_b():
            try:
                assert entered.wait(5)
                send(config('b@example.com'))
            finally:
                release.set()

        thread = Thread(target=subscribe_b)
        thread.start()
        send(config('a@example.com', block))
        thread.join(5)

        emailed = {call.args[0][0] for call in send_email_with_attachment.call_args_list}
        assert emailed == {'a@example.com', 'b@example.com'}

    @override_waffle_flag(CALENDAR_SYNC_FLAG, True)
    @override_waffle_flag(RELATIVE_DATES_FLAG, True)
    @patch.multiple(
        'openedx.features.calendar_sync.signals',
        CourseOverview=DEFAULT,
        generate_ics_files_for_user_course=DEFAULT,
        send_email_with_attachment=DEFAULT,
    )
    def test_subscribing_sends_one_email(self, send_email_with_attachment, **_):
        user = UserFactory()
        subscribe_user_to_calendar(user, CourseKey.from_string('course-v1:edX+Test+2024'))
        send_email_with_attachment.assert_called_once()
        assert UserCalendarSyncConfig.objects.get(user=user).ics_sequence == 1
