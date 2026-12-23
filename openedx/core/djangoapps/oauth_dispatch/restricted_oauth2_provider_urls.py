"""
Restricted URL configuration for django-oauth-toolkit, mounted at ``/_o/``.

django-oauth-toolkit's own urlconf bundles three groups of views:

* protocol endpoints (``authorize``, ``token``, ``revoke_token``, ``introspect``),
* OIDC endpoints (discovery, JWKS, userinfo), and
* self-service *management* views (``applications/``, ``applications/register/``,
  the application detail/update/delete views, and ``authorized_tokens/``).

The management views are gated by login only, so mounting them lets any
authenticated user register an OAuth2 application and mint tokens that act as
the consenting user (see GHSA-877g-9m6g-mqrf). Open edX does not link to or
document these views -- operators manage applications through Django admin, and
approved API users register through ``/api-admin/`` -- so by default we mount
only the protocol and OIDC endpoints and omit the management group.

Operators who rely on the toolkit's management UI can re-enable it by setting
``ENABLE_OAUTH2_PROVIDER_MANAGEMENT_UI`` to ``True``. When enabled, the
management views are mounted but wrapped so that only staff users may reach
them; the original login-only behavior is never restored.

The ``oauth2_provider`` application namespace is preserved so existing
``reverse('oauth2_provider:...')`` calls to the protocol and OIDC endpoints
(e.g. from the OIDC discovery view) keep working. The management names
(``list``, ``register``, ``detail``, ``update``, ``delete``,
``authorized-token-list`` and ``authorized-token-delete``) do not reverse
unless the management UI is enabled, so ``Application.get_absolute_url``
raises ``NoReverseMatch`` by default.
"""
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.urls import URLPattern
from oauth2_provider import urls as dot_urls

app_name = "oauth2_provider"


def _staff_only(patterns):
    """
    Return copies of ``patterns`` whose views require an active staff user.

    New ``URLPattern`` objects are returned so the toolkit's shared pattern
    list is left unmodified.
    """
    return [
        URLPattern(pattern.pattern, staff_member_required(pattern.callback), pattern.default_args, pattern.name)
        for pattern in patterns
    ]


def _build_urlpatterns():
    """
    Build the ``/_o/`` urlpatterns, honoring the management-UI feature flag.
    """
    patterns = dot_urls.base_urlpatterns + dot_urls.oidc_urlpatterns
    if getattr(settings, "ENABLE_OAUTH2_PROVIDER_MANAGEMENT_UI", False):
        patterns = patterns + _staff_only(dot_urls.management_urlpatterns)
    return patterns


urlpatterns = _build_urlpatterns()
