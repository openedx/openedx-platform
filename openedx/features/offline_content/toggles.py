"""
Feature toggles for offline content.
"""
from opaque_keys.edx.keys import CourseKey

from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag

WAFFLE_NAMESPACE = "offline_content"

# .. toggle_name: offline_content.enable_offline_content
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: Enables offline content: the CMS generates offline archives of a course's blocks when
#   the course is published, and in the design (ADR-003) the LMS announces them to the mobile applications. A course
#   waffle flag: the flag is the site-wide switch, and an organisation or a course override turns it on or off for
#   the courses of one organisation or for one course. Generation also needs the course's "Mobile Course
#   Available" setting, so a course that is not available on mobile gets no archives. With the flag off nothing is
#   generated and nothing is announced. Archives that already exist stay in the storage until they are pruned.
#   Generation runs in a Celery task, without a request, so only the flag's Everyone setting and the course and
#   organisation overrides turn it on there - its Staff, Superusers, Testing and percentage settings never do.
# .. toggle_use_cases: opt_in
# .. toggle_creation_date: 2026-11-25
# .. toggle_target_removal_date: None
# .. toggle_tickets: https://github.com/openedx/wg-mobile/issues/55
ENABLE_OFFLINE_CONTENT = CourseWaffleFlag(f"{WAFFLE_NAMESPACE}.enable_offline_content", __name__)


def is_offline_content_enabled(course_key: CourseKey) -> bool:
    """
    Return whether offline content is enabled for ``course_key``.
    """
    return ENABLE_OFFLINE_CONTENT.is_enabled(course_key)
