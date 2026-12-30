"""Permission classes for version 2 of the User API."""

from django.conf import settings
from edx_rest_framework_extensions.errors import register_error_type
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission

from openedx.core.djangoapps.site_configuration import helpers as configuration_helpers
from openedx.core.djangoapps.user_api.accounts.permissions import CanCancelUserRetirement, CanRetireUser

#: Name a signed-in caller may use to address their own account.
OWN_ACCOUNT_NAME = "me"


class AccountDeletionUnavailable(PermissionDenied):
    """The site does not let learners delete their accounts."""

    default_detail = "Account deletion is not available."
    default_code = "account_deletion_unavailable"


register_error_type(AccountDeletionUnavailable, "user/account-deletion-unavailable", "Account Deletion Unavailable")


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


class IsAccountDeletionEnabled(BasePermission):
    """Admits any caller while the site lets learners delete their accounts."""

    def has_permission(self, request, view):
        """Refuse with a reason of its own while the site has account deletion switched off."""
        if not configuration_helpers.get_value("ENABLE_ACCOUNT_DELETION", settings.ENABLE_ACCOUNT_DELETION):
            raise AccountDeletionUnavailable
        return True


class HasRetirementCapability(BasePermission):
    """
    Admits callers who may retire accounts, except to cancel a retirement.

    Cancelling is a capability of its own, as on v1.
    """

    def has_permission(self, request, view):
        """Ask for the capability the action needs."""
        capability = CanCancelUserRetirement if view.action == "destroy" else CanRetireUser
        return capability().has_permission(request, view)


class HasRetirementRecordCapability(HasRetirementCapability):
    """
    The capabilities of the retirement records, whose ``create`` is an account owner's own request.

    Anyone signed in may request their own account's retirement while the site offers it.
    """

    def has_permission(self, request, view):
        """Ask for the capability the action needs."""
        if view.action == "create":
            return IsAccountDeletionEnabled().has_permission(request, view)
        return super().has_permission(request, view)
