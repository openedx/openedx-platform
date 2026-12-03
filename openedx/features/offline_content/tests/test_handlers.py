"""
Tests of the publish receiver, reached through the signal, and of the generation task.

This module does not import the receiver: ``apps.py`` connects it, and an import here would connect it too.
"""
from unittest import mock

import pytest
from django.db import OperationalError, transaction
from django.test import override_settings
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.locator import LibraryLocator

from xmodule.modulestore.django import SignalHandler
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory

from .. import api
from ..tasks import DEADLOCK, DEADLOCK_RETRIES, generate_for_course
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import OfflineContentTestCase, canonical

RECEIVER_LOG = "openedx.features.offline_content.signals.handlers"


@override_settings(SERVICE_VARIANT="cms")
@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class PublishReceiverTest(ModuleStoreTestCase):
    """
    One generation task per published, enabled course, after the publish commits, in the CMS only.
    """
    ENABLED_SIGNALS = ["course_published"]

    def setUp(self):
        super().setUp()
        self.course_key = CourseFactory.create().id
        patcher = mock.patch.object(generate_for_course, "delay")
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def publish(self, course_key):
        """
        Send the publish signal for ``course_key`` and run what its receivers left for the commit.
        """
        with self.captureOnCommitCallbacks(execute=True):
            SignalHandler.course_published.send(sender=None, course_key=course_key)

    def test_publish_enqueues_one_task_after_the_commit(self):
        with self.assertLogs(RECEIVER_LOG, "INFO") as logs, self.captureOnCommitCallbacks(execute=True):
            SignalHandler.course_published.send(sender=None, course_key=self.course_key)
            self.delay.assert_not_called()

        self.delay.assert_called_once_with(str(self.course_key))
        assert [record.getMessage() for record in logs.records] == [
            f"Offline content for {self.course_key}: published; generation enqueued."
        ]

    def test_a_rolled_back_publish_logs_and_enqueues_nothing(self):
        with self.assertNoLogs(RECEIVER_LOG, "INFO"), self.captureOnCommitCallbacks(execute=True), \
                transaction.atomic():
            SignalHandler.course_published.send(sender=None, course_key=self.course_key)
            transaction.set_rollback(True)

        self.delay.assert_not_called()

    def test_a_failed_enqueue_logs_no_enqueue(self):
        self.delay.side_effect = OSError("broker")

        with self.assertNoLogs(RECEIVER_LOG, "INFO"), pytest.raises(OSError, match="broker"):
            self.publish(self.course_key)

    def test_course_not_available_on_mobile_is_enqueued(self):
        course_key = CourseFactory.create(mobile_available=False).id

        self.publish(course_key)

        self.delay.assert_called_once_with(str(course_key))

    @override_settings(SERVICE_VARIANT="lms")
    def test_nothing_is_enqueued_outside_the_cms(self):
        self.publish(self.course_key)

        self.delay.assert_not_called()

    def test_disabled_course_is_ignored(self):
        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, False):
            self.publish(self.course_key)

        self.delay.assert_not_called()

    def test_library_is_ignored(self):
        # Sent robustly: other receivers of the platform fail on a key that is not a course.
        with self.captureOnCommitCallbacks(execute=True):
            SignalHandler.course_published.send_robust(sender=None, course_key=LibraryLocator("TestOrg", "lib"))

        self.delay.assert_not_called()


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class GenerationTaskTest(OfflineContentTestCase):
    """
    The task runs the pass for its course, again when it deadlocked.
    """

    def test_task_runs_the_pass_for_its_course(self):
        result = generate_for_course.apply(args=[str(self.course_key)])

        assert result.successful()
        assert set(self.rows()) == {canonical(leaf) for leaf in self.leaves}

    def run_failing(self, error):
        """
        Run the task as a worker would, with every pass failing with ``error``; return the result and the passes.
        """
        with mock.patch.object(api, "generate_course", side_effect=error) as generate:
            result = generate_for_course.apply(args=[str(self.course_key)])

        return result, generate.call_count

    def test_a_pass_that_deadlocked_is_run_again_a_few_times(self):
        deadlock = OperationalError(DEADLOCK, "Deadlock found when trying to get lock; try restarting transaction")

        result, passes = self.run_failing(deadlock)

        assert (result.failed(), result.result, passes) == (True, deadlock, 1 + DEADLOCK_RETRIES)

    def test_a_pass_that_failed_otherwise_is_not_run_again(self):
        gone = OperationalError(2006, "MySQL server has gone away")

        result, passes = self.run_failing(gone)

        assert (result.failed(), result.result, passes) == (True, gone, 1)
