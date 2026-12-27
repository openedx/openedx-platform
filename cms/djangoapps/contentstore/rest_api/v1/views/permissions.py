"""
Permission classes for v1 contentstore API views (ADR 0026).
"""
import logging

from openedx_authz.authz import COURSES_VIEW_FILES
from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission

from common.djangoapps.student.auth import has_course_author_access
from openedx.core.djangoapps.authz.constants import LegacyAuthoringPermission
from openedx.core.djangoapps.authz.decorators import user_has_course_permission

log = logging.getLogger(__name__)


class HasCourseAuthorAccess(BasePermission):
    """
    ADR 0026: replaces the @course_author_access_required decorator.

    Reads ``view.course_key`` (a CourseKey instance), which the view sets in
    ``initial()`` before DRF runs permission checks.
    Returns 403 if the authenticated user lacks authoring rights on that
    course, or if no course key could be derived, and 404 for a key that
    names only a version, which has no course run to grant access to.
    """

    def has_permission(self, request, view):
        course_key = getattr(view, "course_key", None)
        if not course_key:
            return False
        # A key that names only a version has no course run behind it, so the
        # role lookup raises InvalidKeyError instead of refusing it. There is
        # nothing to grant access to, so the address holds no course.
        if course_key.org is None:
            raise NotFound(f"Course {course_key} not found.")
        return has_course_author_access(request.user, course_key)


class HasCourseActionPermission(BasePermission):
    """
    Check the AuthZ permission a view action requires on the course.

    Like ``HasCourseAuthorAccess``, reads ``view.course_key`` and answers 404 for a
    key that names only a version. The permission is looked up in the view's
    ``authz_permission_by_action`` mapping, keyed by action name. Actions missing
    from the mapping, such as ``OPTIONS`` requests, only need ``COURSES_VIEW_FILES``.

    When AuthZ is disabled for the course, the user needs Studio write access, which
    is what ``HasCourseAuthorAccess`` checked.
    """

    def has_permission(self, request, view):
        """
        Check that the user holds the permission the requested action requires.

        Args:
            request (Request): The request being checked.
            view (APIView): The view handling it; must define ``course_key`` and
                ``authz_permission_by_action``.

        Returns:
            bool: True if the user may perform the action on the course.

        Raises:
            NotFound: If the course key names only a version, with no course run.
        """
        course_key = getattr(view, "course_key", None)
        if not course_key:
            return False
        if course_key.org is None:
            raise NotFound(f"Course {course_key} not found.")
        authz_permission = view.authz_permission_by_action.get(getattr(view, "action", None), COURSES_VIEW_FILES)
        return user_has_course_permission(
            request.user,
            authz_permission.identifier,
            course_key,
            LegacyAuthoringPermission.WRITE,
        )
