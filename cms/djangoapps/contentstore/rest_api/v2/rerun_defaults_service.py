"""Service layer for the v2 course rerun defaults endpoint."""

import logging

from django.conf import settings
from rest_framework.exceptions import NotFound

from cms.djangoapps.contentstore.views.permissions import COURSE_NOT_FOUND_MESSAGE
from xmodule.modulestore.django import modulestore

log = logging.getLogger(__name__)


def get_rerun_defaults(course_key):
    """
    Return the values a rerun of the course ``course_key`` starts from.

    Raises ``NotFound`` when the modulestore has no course ``course_key``.
    """
    store = modulestore()
    with store.bulk_operations(course_key):
        course = store.get_course(course_key)
        if course is None:
            log.info("Rerun defaults requested for course %s, which is not in the modulestore.", course_key)
            raise NotFound(COURSE_NOT_FOUND_MESSAGE)
        display_name = course.display_name
    return {
        "allow_unicode_course_id": settings.ALLOW_UNICODE_COURSE_ID,
        "display_name": display_name,
        "number": course_key.course,
        "org": course_key.org,
        "run": course_key.run,
    }
