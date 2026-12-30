"""Registration, sign-in and password reset views for version 2 of the User API."""

from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.permissions import AllowAny

from openedx.core.djangoapps.user_authn.views import login, password_reset, register

from . import authn_schemas

# A view here answers with the inherited handlers of the authentication app. It
# keeps the name of the class it extends: a limit on how often a request may be
# sent that a handler carries is counted under the class and handler names, so a
# renamed class would be counted apart from the older addresses.


@extend_schema_view(
    get=extend_schema(
        tags=["user"],
        summary="Describe the registration form",
        description=(
            "Returns the fields an account is registered with on this site, in the order to show them, with the "
            "label, kind, limits and choices of each. Sets the CSRF cookie. The form names "
            "`/api/user/v2/account/registration/` as the address to submit to, which takes the same body as this "
            "one. A query string containing `v1`, such as a `course-v1:` key, gets the version 1 form, which "
            "has no `confirm_email` and names the version 1 address."
        ),
        responses=authn_schemas.REGISTRATION_FORM_RESPONSES,
    ),
    post=extend_schema(
        tags=["user"],
        summary="Register an account",
        description=(
            "Creates an account from the fields the registration form lists and signs the caller in as it, "
            "setting the session cookies. A `confirm_email` field the site is configured to require is required "
            "here, unless the query string contains `v1`, as a `course-v1:` key does. The body is read as a "
            "submitted form; a body sent as JSON is read as an empty one. No CSRF "
            "token is needed, and no credentials are read. Refused once too many requests to register were sent "
            "from the address the request comes from, whether or not they created an account."
        ),
        request=authn_schemas.REGISTRATION_REQUEST,
        responses=authn_schemas.REGISTRATION_RESPONSES,
    ),
)
class RegistrationView(register.RegistrationView):
    """
    Describes the registration form and registers an account from it.

    Open to any caller. The checks on who may register are made by the handlers,
    inherited unchanged from the older addresses.
    """

    permission_classes = (AllowAny,)


@extend_schema_view(
    post=extend_schema(
        tags=["user"],
        summary="Check registration values",
        description=(
            "Checks the values a person is about to register with and answers with a decision for each field "
            "sent: an empty string where the value is acceptable, otherwise the message to show. A "
            "`form_field_key` naming a field checks that field alone, whether or not a value for it was sent; one "
            "naming no field is ignored. No CSRF token is needed, and no credentials are read. Refused once too "
            "many checks were sent from the address the request comes from."
        ),
        request=authn_schemas.REGISTRATION_VALIDATION_REQUEST,
        responses=authn_schemas.REGISTRATION_VALIDATION_RESPONSES,
    ),
)
class RegistrationValidationView(register.RegistrationValidationView):
    """
    Checks the values a person is about to register with.

    Open to any caller. How often it may be asked is limited by the handler,
    inherited unchanged from the older address.
    """

    permission_classes = (AllowAny,)


@extend_schema_view(
    get=extend_schema(
        tags=["user"],
        summary="Describe the sign-in form",
        description=(
            "Returns the fields the site's sign-in page is built from, with the label, kind and limits of each. "
            "Sets the CSRF cookie that signing in needs. The form is the one the older addresses return: it names "
            "`/api/user/v1/account/login_session/` as the address to submit to, which reads the account from "
            "`email`. Signing in here takes `email_or_username` instead."
        ),
        responses=authn_schemas.LOGIN_FORM_RESPONSES,
    ),
    post=extend_schema(
        tags=["user"],
        summary="Sign in",
        description=(
            "Signs the caller in with an account's password and sets the session cookies. The account is named "
            "in `email_or_username`, by its email address or its username. A request carrying neither a name nor "
            "a password completes a sign-in through another provider under way in the caller's session. The body "
            "is read as a submitted form; a body sent as JSON is read as an empty one. A CSRF token is needed, "
            "in the `X-CSRFToken` header or the `csrfmiddlewaretoken` field, together with the cookie the "
            "sign-in form sets. Signing in by password is refused once too many sign-ins were sent from the "
            "address the request comes from, or under the same name, whether or not they succeeded."
        ),
        request=authn_schemas.LOGIN_REQUEST,
        responses=authn_schemas.LOGIN_RESPONSES,
    ),
)
class LoginSessionView(login.LoginSessionView):
    """
    Describes the sign-in form and signs a caller in.

    Open to any caller. The checks on who may sign in are made by the handlers,
    inherited unchanged from the older addresses. They answer by the version 2
    rules because the URL pattern passes them that version.
    """

    permission_classes = (AllowAny,)


@extend_schema_view(
    get=extend_schema(
        tags=["user"],
        summary="Describe the password reset form",
        description=(
            "Returns the form a password reset is asked for with, which has one field, the email address of the "
            "account. Sets the CSRF cookie that submitting it needs. The form is the one the older address returns: "
            "it names `/account/password` as the address to submit to, which is not part of this API and takes the "
            "email as a submitted form, with the CSRF token. No credentials are read."
        ),
        responses=authn_schemas.PASSWORD_RESET_FORM_RESPONSES,
    ),
)
class PasswordResetView(password_reset.PasswordResetView):
    """
    Describes the form a password reset is asked for with.

    Open to any caller. No credentials are read, as inherited unchanged from the
    older address.
    """

    permission_classes = (AllowAny,)


@extend_schema_view(
    post=extend_schema(
        tags=["user"],
        summary="Check a password reset token",
        description=(
            "Says whether the token a password reset email carries is still valid. A token that cannot be read, has "
            "expired or has been used, or whose account has asked to be retired, is answered as not valid. A "
            "caller who is signed in is told a token is valid only when it belongs to their own account. A valid "
            "token for an inactive account activates the account. Callers who are not signed in may check only a few "
            "tokens in each period, counted by the address the request comes from. A caller signed in with a "
            "session sends the CSRF token."
        ),
        request=authn_schemas.TOKEN_VALIDATION_REQUEST,
        responses=authn_schemas.TOKEN_VALIDATION_RESPONSES,
    ),
)
class PasswordResetTokenValidation(password_reset.PasswordResetTokenValidation):
    """
    Says whether a password reset token is valid.

    Open to any caller. Whose token a signed-in caller may learn about, and how
    often a caller who is not signed in may ask, are decided by the handler and
    its throttle, inherited unchanged from the older address. So is how a caller
    is identified.
    """

    permission_classes = (AllowAny,)
