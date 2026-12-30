"""Registration views for version 2 of the User API."""

from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.permissions import AllowAny

from openedx.core.djangoapps.user_authn.views import register

from . import authn_schemas

# A view here answers with the inherited handlers of the authentication app. It
# keeps the name of the class it extends: the limit on how often a request may
# be sent is counted under the class and handler names, so a renamed class would
# be counted apart from the older addresses.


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
