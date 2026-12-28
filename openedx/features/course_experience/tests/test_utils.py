"""
Tests for the course experience utilities.
"""

from datetime import timedelta
from html import unescape
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from edx_toggles.toggles.testutils import override_waffle_flag
from edx_when.api import set_dates_for_course

from common.djangoapps.student.models import CourseEnrollment
from common.djangoapps.student.tests.factories import UserFactory
from openedx.features.course_experience import RELATIVE_DATES_FLAG, utils
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory


@override_waffle_flag(RELATIVE_DATES_FLAG, active=True)
class TestDatesBannerShouldDisplay(ModuleStoreTestCase):
    """
    Tests for dates_banner_should_display in a self-paced course, with an exam that is due after one week.
    """

    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create(self_paced=True, start=timezone.now() - timedelta(days=1000))
        chapter = BlockFactory.create(parent=self.course, category='chapter')
        exam = BlockFactory.create(parent=chapter, category='sequential', graded=True, format='Exam')
        self.unit = BlockFactory.create(parent=exam, category='vertical')
        self.problems = [BlockFactory.create(parent=self.unit, category='problem') for _ in range(3)]
        set_dates_for_course(self.course.id, [(exam.location, {'due': timedelta(weeks=1)})])

    def create_learner(self, days_enrolled):
        """
        Enroll and log in a learner who started the course the given number of days ago.
        """
        learner = UserFactory.create(password=self.TEST_PASSWORD)
        schedule = CourseEnrollment.enroll(learner, self.course.id).schedule
        schedule.start_date = timezone.now() - timedelta(days=days_enrolled)
        schedule.save()
        self.client.login(username=learner.username, password=self.TEST_PASSWORD)
        return learner

    def test_course_is_not_loaded_for_every_problem(self):
        """
        Every past due problem in a unit asks for the missed deadlines, but only the first one loads the course.
        """
        self.create_learner(days_enrolled=100)

        with patch.object(utils, 'get_course_blocks', wraps=utils.get_course_blocks) as load_course:
            response = self.client.get(reverse('render_xblock', args=[str(self.unit.location)]))

        # Each problem offers to shift the due dates, and so does the banner of the unit.
        assert unescape(response.content.decode()).count('Shift due dates') == len(self.problems) + 1
        # The page itself asks with other arguments than the offers, so the course is loaded once for each.
        assert load_course.call_count == 2

    def test_learners_do_not_share_result(self):
        """
        Two learners get their own results, even in the same request.
        """
        late = self.create_learner(days_enrolled=100)
        on_time = self.create_learner(days_enrolled=0)

        assert utils.dates_banner_should_display(self.course.id, late) == (True, False)
        assert utils.dates_banner_should_display(self.course.id, on_time) == (False, False)

    def test_result_is_not_kept_for_next_request(self):
        """
        After the learner shifts the due dates, the next request does not report missed deadlines any more.
        """
        self.create_learner(days_enrolled=100)
        deadlines_url = reverse('course-experience-course-deadlines-mobile', args=[self.course.id])
        assert self.client.get(deadlines_url).data['dates_banner_info']['missed_deadlines']

        self.client.post(reverse('course-experience-reset-course-deadlines'), {'course_key': self.course.id})

        assert not self.client.get(deadlines_url).data['dates_banner_info']['missed_deadlines']
