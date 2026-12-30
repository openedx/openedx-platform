"""
Views related to content libraries.
A content library is a structure containing XBlocks which can be re-used in the
multiple courses.
"""


import logging

from django.conf import settings

from cms.djangoapps.course_creators.views import get_course_creator_status
from common.djangoapps.student.roles import (
    CourseInstructorRole,
    CourseStaffRole,
    OrgStaffRole,
    UserBasedRole,
)

from ..toggles import libraries_v1_enabled

# The legacy (v1) library views were removed. Only the permission helpers for the legacy
# "New library" button remain, because Studio Home still returns `show_new_library_button`.
# They go away together with that field.
__all__ = []

log = logging.getLogger(__name__)


def _user_can_create_library_for_org(user, org=None):
    """
    Helper method for returning the library creation status for a particular user,
    taking into account the libraries_v1_enabled toggle.

    if the ENABLE_CREATOR_GROUP value is False, then any user can create a library (in any org),
    if library creation is enabled.

    if the ENABLE_CREATOR_GROUP value is true, then what a user can do varies by thier role.

    Global Staff: can make libraries in any org.
    Course Creator Group Members: can make libraries in any org.
    Organization Staff: Can make libraries in the organization for which they are staff.
    Course Staff: Can make libraries in the organization which has courses of which they are staff.
    Course Admin: Can make libraries in the organization which has courses of which they are Admin.
    """
    if not libraries_v1_enabled():
        return False
    elif user.is_staff:
        return True
    elif getattr(settings, 'ENABLE_CREATOR_GROUP', False):
        is_course_creator = get_course_creator_status(user) == 'granted'
        if is_course_creator:
            return True

        has_org_staff_role = OrgStaffRole().has_org_for_user(user, org)
        if has_org_staff_role:
            return True

        has_course_staff_role = UserBasedRole(user=user, role=CourseStaffRole.ROLE).has_courses_with_role(org)
        if has_course_staff_role:
            return True

        has_course_admin_role = UserBasedRole(user=user, role=CourseInstructorRole.ROLE).has_courses_with_role(org)
        if has_course_admin_role:
            return True

        return False
    else:
        # EDUCATOR-1924: DISABLE_LIBRARY_CREATION overrides DISABLE_COURSE_CREATION, if present.
        disable_library_creation = settings.DISABLE_LIBRARY_CREATION
        disable_course_creation = getattr(settings, 'DISABLE_COURSE_CREATION', False)
        if disable_library_creation is not None:
            return not disable_library_creation
        else:
            return not disable_course_creation


def user_can_view_create_library_button(user):
    """
    Helper method for displaying the visibilty of the create_library_button.
    """
    return _user_can_create_library_for_org(user)
