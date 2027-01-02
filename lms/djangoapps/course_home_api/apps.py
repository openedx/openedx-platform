"""
Course home api application configuration
"""

from django.apps import AppConfig


class CourseHomeApiConfig(AppConfig):
    """
    Application configuration for the course home API.
    """

    name = 'lms.djangoapps.course_home_api'

    def ready(self):
        """
        Register the resolver openedx-core uses to pick the learner whose data a request may read.
        """
        # Can't import models at module level in AppConfigs, and utils imports them.
        from openedx_learning.api import set_learner_resolver

        from lms.djangoapps.course_home_api.utils import resolve_course_learner

        set_learner_resolver(resolve_course_learner)
