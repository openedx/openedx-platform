"""
Tests for the API that summarizes a user's credit statuses.
"""

from django.test.utils import override_settings

from common.djangoapps.course_modes.models import CourseMode
from common.djangoapps.student.models import CourseEnrollmentAttribute
from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, UserFactory
from openedx.core.djangoapps.credit import api as credit_api
from openedx.core.djangoapps.credit.api import credit_statuses
from openedx.core.djangoapps.credit.models import CreditCourse, CreditProvider
from openedx.core.djangolib.testing.utils import skip_unless_lms
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory


@skip_unless_lms
@override_settings(
    CREDIT_PROVIDER_SECRET_KEYS={'hogwarts': '931433d583c84ca7ba41784bad3232e6'},
    ENABLE_CREDIT_ELIGIBILITY=True,
)
class TestCreditStatuses(ModuleStoreTestCase):
    """
    Tests for credit_statuses
    """
    PROVIDER_ID = 'hogwarts'
    PROVIDER_NAME = 'Hogwarts School of Witchcraft and Wizardry'
    PROVIDER_STATUS_URL = 'http://credit.example.com/status'

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create()
        self.course = CourseFactory.create()
        CreditCourse.objects.create(course_key=self.course.id, enabled=True)
        CreditProvider.objects.create(
            provider_id=self.PROVIDER_ID,
            display_name=self.PROVIDER_NAME,
            provider_status_url=self.PROVIDER_STATUS_URL,
            enable_integration=True,
        )
        credit_api.set_credit_requirements(self.course.id, [{
            'namespace': 'grade',
            'name': 'grade',
            'display_name': 'Final Grade',
            'criteria': {'min_grade': 0.8},
        }])
        self.enrollment = CourseEnrollmentFactory(user=self.user, course_id=self.course.id, mode=CourseMode.VERIFIED)

    def _make_eligible(self):
        """Make the user eligible for credit in the course."""
        credit_api.set_credit_requirement_status(
            self.user, self.course.id, 'grade', 'grade', status='satisfied', reason={'final_grade': 0.95}
        )

    def _purchase_credit(self):
        """Move the user to the credit mode, recording the provider."""
        self.enrollment.mode = CourseMode.CREDIT_MODE
        self.enrollment.save()
        CourseEnrollmentAttribute.objects.create(
            enrollment=self.enrollment, namespace='credit', name='provider_id', value=self.PROVIDER_ID
        )

    def _status(self):
        """Return the credit status for the course."""
        return credit_statuses(self.user, [self.enrollment])[self.course.id]

    def test_not_eligible(self):
        assert not credit_statuses(self.user, [self.enrollment])

    def test_feature_disabled(self):
        self._make_eligible()
        with override_settings(ENABLE_CREDIT_ELIGIBILITY=False):
            assert not credit_statuses(self.user, [self.enrollment])

    def test_eligible(self):
        self._make_eligible()
        status = self._status()
        assert status['eligible']
        assert not status['purchased']
        assert not status['error']
        assert status['provider_id'] is None
        assert status['request_status'] is None
        assert status['credit_btn_href'].endswith(f'/credit/checkout/{self.course.id}/')

    def test_purchased_and_requested(self):
        self._make_eligible()
        self._purchase_credit()
        status = self._status()
        assert status['purchased']
        assert not status['error']
        assert status['provider_id'] == self.PROVIDER_ID
        assert status['provider_name'] == self.PROVIDER_NAME
        assert status['provider_status_url'] == self.PROVIDER_STATUS_URL
        assert status['request_status'] is None

        request = credit_api.create_credit_request(self.course.id, self.PROVIDER_ID, self.user.username)
        assert self._status()['request_status'] == 'pending'

        credit_api.update_credit_request_status(
            request['parameters']['request_uuid'], self.PROVIDER_ID, 'approved'
        )
        assert self._status()['request_status'] == 'approved'

    def test_purchased_without_provider_is_an_error(self):
        self._make_eligible()
        self._purchase_credit()
        CourseEnrollmentAttribute.objects.all().delete()
        assert self._status()['error']
