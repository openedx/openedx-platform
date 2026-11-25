"""
Tests of the offline content toggle.
"""
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from openedx.core.djangoapps.waffle_utils.models import WaffleFlagCourseOverrideModel, WaffleFlagOrgOverrideModel
from openedx.core.djangolib.testing.utils import CacheIsolationTestCase

from ..toggles import ENABLE_OFFLINE_CONTENT, is_offline_content_enabled


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, active=False)
class OfflineContentToggleTest(CacheIsolationTestCase):
    """
    With the flag off site-wide, an override turns it on for one course or for the courses of one organisation.
    """
    course_key = CourseKey.from_string("course-v1:Org+Course+Run")

    def test_course_override(self):
        WaffleFlagCourseOverrideModel.objects.create(
            waffle_flag=ENABLE_OFFLINE_CONTENT.name, course_id=self.course_key, enabled=True
        )

        assert is_offline_content_enabled(self.course_key)
        assert not is_offline_content_enabled(CourseKey.from_string("course-v1:Org+Other+Run"))

    def test_organisation_override(self):
        WaffleFlagOrgOverrideModel.objects.create(waffle_flag=ENABLE_OFFLINE_CONTENT.name, org="Org", enabled=True)

        assert is_offline_content_enabled(self.course_key)
        assert not is_offline_content_enabled(CourseKey.from_string("course-v1:Other+Course+Run"))
