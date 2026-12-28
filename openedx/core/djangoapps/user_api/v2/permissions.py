"""Permission classes for version 2 of the User API."""

from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission


class IsStaffOrAbsent(BasePermission):
    """
    Admits a platform administrator; reports the address as absent to anyone else.

    The guarded endpoints answer questions about other people's accounts, so a
    plain refusal would confirm what the address is for. v1 answers the same 404.
    """

    def has_permission(self, request, view):
        """Admit an administrator, and report the address as absent to every other caller."""
        if request.user and request.user.is_staff:
            return True
        raise NotFound
