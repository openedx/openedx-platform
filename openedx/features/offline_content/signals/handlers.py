"""
Signal receivers of the offline content application, connected in ``apps.py``: a thin layer over the task.
"""
import logging

from django.conf import settings
from django.db import transaction
from django.dispatch import receiver
from opaque_keys.edx.keys import CourseKey

from xmodule.modulestore.django import SignalHandler

from ..tasks import generate_for_course
from ..toggles import is_offline_content_enabled

log = logging.getLogger(__name__)


@receiver(SignalHandler.course_published)
def enqueue_generation_on_publish(sender, course_key: CourseKey, **kwargs):  # pylint: disable=unused-argument
    """
    Enqueue one generation task for a published course, once the publish commits, when offline content is enabled
    for it.

    The receiver acts only in the CMS: the LMS also sends the signal, for CCX courses, and those have no offline
    content (ADR-003, decision 1). The task checks that the course is available on mobile: checking it here would
    read the course from the modulestore inside the publish request.

    Libraries publish through the same signal and are ignored. Block deletions need no receiver: generation
    reconciles the manifest with the published branch, so a block removed from a unit loses its row and its
    archive when the unit is published (ADR-003, decision 2).
    """
    if settings.SERVICE_VARIANT != "cms" or not course_key.is_course:
        return
    if not is_offline_content_enabled(course_key):
        return
    def enqueue():
        generate_for_course.delay(str(course_key))
        log.info("Offline content for %s: published; generation enqueued.", course_key)

    transaction.on_commit(enqueue)
