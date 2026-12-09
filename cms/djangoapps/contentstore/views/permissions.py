"""
Custom permissions for the content store views.
"""

from django.core.exceptions import ImproperlyConfigured
from openedx_authz.authz import COURSES_VIEW_CERTIFICATES, COURSES_VIEW_COURSE, COURSES_VIEW_PAGES_AND_RESOURCES
from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission

from common.djangoapps.student.auth import has_studio_read_access, has_studio_write_access
from openedx.core.djangoapps.authz.constants import LegacyAuthoringPermission
from openedx.core.djangoapps.authz.decorators import user_has_course_permission
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.lib.api.view_utils import validate_course_key

COURSE_NOT_FOUND_MESSAGE = "The requested course does not exist."


class HasStudioWriteAccess(BasePermission):
    """
    Check if the user has write access to studio.
    """

    def has_permission(self, request, view):
        """
        Check if the user has write access to studio.
        """
        course_key_string = view.kwargs.get("course_key_string")
        course_key = validate_course_key(course_key_string)
        return has_studio_write_access(request.user, course_key)


class CanViewPagesAndResources(BasePermission):
    """
    Allow callers who may view the pages and resources of the course in the path.

    Reads the parsed ``course_key`` URL argument. On courses where
    policy-based authoring permissions are enabled, only that policy is
    consulted; elsewhere the caller needs Studio read access to the course.
    """

    def has_permission(self, request, view):
        course_key = view.kwargs.get("course_key")
        if course_key is None:
            return False
        return user_has_course_permission(
            request.user,
            COURSES_VIEW_PAGES_AND_RESOURCES.identifier,
            course_key,
            LegacyAuthoringPermission.READ,
        )


class CanViewCertificates(BasePermission):
    """
    Allow callers who may view the certificate configuration of the course in the path.

    Reads the parsed ``course_key`` URL argument. On courses where
    policy-based authoring permissions are enabled, only that policy is
    consulted; elsewhere the caller needs Studio read access to the course.
    A key that names only a version has no course run behind it and the
    permission lookup raises for one, so it is answered as a missing course.
    """

    def has_permission(self, request, view):
        course_key = view.kwargs.get("course_key")
        if course_key is None:
            return False
        if course_key.org is None:
            raise NotFound(COURSE_NOT_FOUND_MESSAGE)
        return user_has_course_permission(
            request.user,
            COURSES_VIEW_CERTIFICATES.identifier,
            course_key,
            LegacyAuthoringPermission.READ,
        )


class HasStudioReadAccess(BasePermission):
    """
    Allow callers with Studio read access to the course in the path.

    Reads the parsed ``course_key`` URL argument.
    """

    def has_permission(self, request, view):
        course_key = view.kwargs.get("course_key")
        if course_key is None:
            return False
        return has_studio_read_access(request.user, course_key)


class HasAuthzReadAccess(BasePermission):
    """
    Allow callers who hold the AuthZ permission the view declares on the course in the path.

    The AuthZ counterpart of ``HasStudioReadAccess``: reads the parsed ``course_key``
    URL argument and the permission from the view's ``authz_permission`` attribute.
    On courses where policy-based authoring permissions are enabled, only that
    policy is consulted; elsewhere the caller needs Studio read access to the course.
    """

    def has_permission(self, request, view):
        """
        Check that the user holds the view's AuthZ permission on the course.

        Args:
            request (Request): The request being checked.
            view (APIView): The view handling it; must define ``authz_permission``,
                the permission constant to check, such as ``COURSES_VIEW_FILES``.

        Returns:
            bool: True if the user holds the permission on the course.

        Raises:
            ImproperlyConfigured: If the view does not define ``authz_permission``.
        """
        authz_permission = getattr(view, "authz_permission", None)
        if authz_permission is None:
            raise ImproperlyConfigured(f"{type(view).__name__} must define 'authz_permission'.")
        course_key = view.kwargs.get("course_key")
        if course_key is None:
            return False
        return user_has_course_permission(
            request.user,
            authz_permission.identifier,
            course_key,
            LegacyAuthoringPermission.READ,
        )


class CanViewCourse(BasePermission):
    """
    Allow callers who may view the course in the path in Studio.

    Reads the parsed ``course_key`` URL argument. A course that does not exist
    is answered with 404 before permission is checked, so a signed-in caller
    learns that a course is missing before being refused. It must follow
    ``IsAuthenticated`` in ``permission_classes``; ahead of it, anonymous
    callers would learn which courses exist.

    On courses where policy-based authoring permissions are enabled, only that
    policy is consulted; elsewhere the caller needs Studio read access to the
    course.
    """

    def has_permission(self, request, view):
        course_key = view.kwargs.get("course_key")
        if course_key is None:
            return False
        # A key naming only a version has no course run behind it, and the
        # existence lookup raises for one.
        if course_key.org is None or not CourseOverview.course_exists(course_key):
            raise NotFound(COURSE_NOT_FOUND_MESSAGE)
        return user_has_course_permission(
            request.user,
            COURSES_VIEW_COURSE.identifier,
            course_key,
            LegacyAuthoringPermission.READ,
        )
