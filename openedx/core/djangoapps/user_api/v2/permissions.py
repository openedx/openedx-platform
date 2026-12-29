"""Permission classes for version 2 of the User API."""

from rest_framework.exceptions import NotFound
from rest_framework.permissions import SAFE_METHODS, BasePermission

from openedx.core.djangoapps.user_api.accounts.permissions import CanCancelUserRetirement, CanRetireUser

#: Name a signed-in caller may use to address their own account.
OWN_ACCOUNT_NAME = "me"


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


class IsAccountOwnerOrStaffReader(BasePermission):
    """
    Admits the owner of the account the address names, and staff who only read it.

    Staff whose own account is inactive are refused. The username is compared
    exactly and taken from the address alone.
    """

    def has_permission(self, request, view):
        """Return whether the caller owns the addressed account, or is active staff reading it."""
        if view.kwargs["username"] in (OWN_ACCOUNT_NAME, request.user.username):
            return True
        return request.method in SAFE_METHODS and request.user.is_staff and request.user.is_active


class HasRetirementCapability(BasePermission):
    """
    Admits callers who may retire accounts, except to cancel a retirement.

    Cancelling is a capability of its own, as on v1.
    """

    def has_permission(self, request, view):
        """Ask for the capability the action needs."""
        capability = CanCancelUserRetirement if view.action == "destroy" else CanRetireUser
        return capability().has_permission(request, view)
