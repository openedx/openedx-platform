"""
Celery tasks of the offline content application, run by the CMS workers.
"""
from celery import shared_task
from opaque_keys.edx.keys import CourseKey

from . import api


@shared_task
def generate_for_course(course_key_str: str) -> None:
    """
    Generate the offline content of one course; enqueued on publish.
    """
    api.generate_course(CourseKey.from_string(course_key_str))
