"""
Test-only ROOT_URLCONF that force-mounts the staff-gated OAuth2 management views.

Used by test_restricted_oauth2_provider_urls to exercise every management view
through the real test client (routing + middleware), independent of the
ENABLE_OAUTH2_PROVIDER_MANAGEMENT_UI feature flag.
"""
from django.contrib import admin
from django.urls import include, path
from oauth2_provider import urls as dot_urls

from openedx.core.djangoapps.oauth_dispatch.restricted_oauth2_provider_urls import _staff_only

_patterns = dot_urls.base_urlpatterns + dot_urls.oidc_urlpatterns + _staff_only(dot_urls.management_urlpatterns)

urlpatterns = [
    # staff_member_required redirects non-staff users to the admin login, so the admin
    # namespace must resolve for that redirect to work (as it does in production).
    path('admin/', admin.site.urls),
    path('_o/', include((_patterns, 'oauth2_provider'), namespace='oauth2_provider')),
]
