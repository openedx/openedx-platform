"""
Celery tasks of the offline content application, run by the CMS workers.
"""
from celery import shared_task
from django.db import OperationalError
from opaque_keys.edx.keys import CourseKey

from . import api

# MySQL's error for a deadlock, which first passes over a new course can meet on its course row's unique key.
DEADLOCK = 1213
DEADLOCK_RETRIES = 3
DEADLOCK_RETRY_DELAY = 10  # seconds


@shared_task(bind=True, max_retries=DEADLOCK_RETRIES, default_retry_delay=DEADLOCK_RETRY_DELAY)
def generate_for_course(self, course_key_str: str) -> None:
    """
    Generate the offline content of one course.

    A pass that deadlocked is run again, up to ``DEADLOCK_RETRIES`` times; any other error fails the task.
    """
    try:
        api.generate_course(CourseKey.from_string(course_key_str))
    except OperationalError as exc:
        if exc.args[:1] != (DEADLOCK,):
            raise

        raise self.retry(exc=exc) from exc
