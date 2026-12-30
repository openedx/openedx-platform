"""URLs for version 2 of the User API."""

from django.conf import settings
from django.urls import path, re_path
from rest_framework.routers import SimpleRouter

from .authn_views import (
    LoginSessionView,
    PasswordResetTokenValidation,
    PasswordResetView,
    RegistrationValidationView,
    RegistrationView,
)
from .views import (
    AccountDeactivationView,
    AccountPreferencesView,
    AccountViewSet,
    CountryTimeZoneListView,
    EmailOptInViewSet,
    EmailSearchViewSet,
    IDVerificationListView,
    IDVerificationStatusView,
    NameChangeViewSet,
    ProfileImageView,
    RetirementCleanupViewSet,
    RetirementPartnerReportCleanupViewSet,
    RetirementPartnerReportViewSet,
    RetirementViewSet,
    UsernameReplacementViewSet,
)

app_name = "user_v2"

router = SimpleRouter()
router.register("accounts", AccountViewSet, basename="account")
router.register("email_opt_ins", EmailOptInViewSet, basename="email-opt-in")
router.register("email_searches", EmailSearchViewSet, basename="email-search")
router.register("name_changes", NameChangeViewSet, basename="name-change")
# A retirement record is its own resource, addressed by the name the account was registered under.
router.register("retirements", RetirementViewSet, basename="retirement")
# A queue of its own: an entry outlives the retirement record it was made from.
router.register("retirement_partner_reports", RetirementPartnerReportViewSet, basename="retirement-partner-report")
# A batch disposal has no single resource to address, so each has a collection to post to.
router.register("retirement_cleanups", RetirementCleanupViewSet, basename="retirement-cleanup")
router.register(
    "retirement_partner_report_cleanups",
    RetirementPartnerReportCleanupViewSet,
    basename="retirement-partner-report-cleanup",
)
# A replacement acts on a batch of names, so it too has a collection to post to.
router.register("username_replacements", UsernameReplacementViewSet, basename="username-replacement")

urlpatterns = [
    path("time_zones/", CountryTimeZoneListView.as_view(), name="time_zone_list"),
    path("registrations/", RegistrationView.as_view(), name="registration_list"),
    path("registration_validations/", RegistrationValidationView.as_view(), name="registration_validation_list"),
    # The sign-in handlers read the version of their contract from the path's arguments, which the older addresses
    # fill from the path itself.
    path("login_sessions/", LoginSessionView.as_view(), {"api_version": "v2"}, name="login_session_list"),
    path("password_resets/", PasswordResetView.as_view(), name="password_reset_list"),
    path(
        "password_reset_token_validations/",
        PasswordResetTokenValidation.as_view(),
        name="password_reset_token_validation_list",
    ),
    re_path(
        rf"^accounts/(?P<username>{settings.USERNAME_REGEX_PARTIAL})/deactivation/$",
        AccountDeactivationView.as_view(),
        name="account_deactivation",
    ),
    re_path(
        rf"^accounts/(?P<username>{settings.USERNAME_REGEX_PARTIAL})/preferences/$",
        AccountPreferencesView.as_view(),
        name="account_preferences",
    ),
    re_path(
        rf"^accounts/(?P<username>{settings.USERNAME_REGEX_PARTIAL})/verification_status/$",
        IDVerificationStatusView.as_view(),
        name="verification_status",
    ),
    re_path(
        rf"^accounts/(?P<username>{settings.USERNAME_REGEX_PARTIAL})/verifications/$",
        IDVerificationListView.as_view(),
        name="verification_list",
    ),
    re_path(
        rf"^accounts/(?P<username>{settings.USERNAME_REGEX_PARTIAL})/profile_image/$",
        ProfileImageView.as_view(),
        name="profile_image",
    ),
    *router.urls,
]
