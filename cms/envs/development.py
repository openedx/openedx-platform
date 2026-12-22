"""
This settings file is optimized for local development.  It should work equally well for bare-metal development and for
running inside of development environments such as tutor.

WARNING: THIS FILE IS EXPERIMENTAL
These settings are currently in development themselves. They may not work for everyone out of the box.
More updates, including updated documentation will be added as we get closer to removing devstack.py.
Breaking changes are likely.
"""

import hashlib
import hmac
import os

#Helpers for loading plugins and their settings.
from edx_django_utils.plugins import add_plugins

from openedx.core.djangoapps.plugins.constants import ProjectType, SettingsType
from openedx.core.lib.derived import derive_settings

# Use the common file as the starting point.
# pylint: disable=wildcard-import
from .common import *  # noqa: F403

DEBUG = True

STORAGES['default']['BACKEND'] = 'django.core.files.storage.FileSystemStorage'  # noqa: F405
STORAGES['staticfiles']['BACKEND'] = 'openedx.core.storage.DevelopmentStorage'  # noqa: F405

# Disable pipeline compression in development
PIPELINE['PIPELINE_ENABLED'] = False  # noqa: F405

# Revert to the default set of finders as we don't want the production pipeline
STATICFILES_FINDERS = [
    'openedx.core.djangoapps.theming.finders.ThemeFilesFinder',
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'django.contrib.staticfiles.finders.AppDirectoriesFinder',
    'pipeline.finders.PipelineFinder',
]

# Point STATIC_ROOT at test_root/staticfiles/studio so that WEBPACK_LOADER's STATS_FILE resolves
# here. STATS_FILE is derived from STATIC_ROOT (see openedx/envs/common.py), and this is the
# directory that `npm run build-dev` / `npm run watch` write the Studio webpack-stats.json into by
# default (see webpack.common.config.js, whose staticRootCms falls back to
# ./test_root/staticfiles/studio when STATIC_ROOT_CMS is unset). The base default of
# ENV_ROOT/staticfiles/studio points *outside* the repo and does not match where webpack writes,
# so the loader can't find the stats file.
#
# NOTE: This is purely so the webpack stats manifest can be located. You are NOT expected to run
# collectstatic in development -- with DEBUG=True the staticfiles finders serve assets directly
# from their source dirs (e.g. the bundles in common/static/bundles). The '/studio' suffix mirrors
# the production convention (cms/envs/production.py).
STATIC_ROOT = REPO_ROOT / 'test_root' / 'staticfiles' / 'studio'  # noqa: F405

# Whether to run django-require in debug mode.
REQUIRE_DEBUG = DEBUG

# Run Celery tasks synchronously in-process so local development needs no message broker or worker.
# The base default (CELERY_ALWAYS_EAGER = False, openedx/envs/common.py) makes task-enqueuing code
# paths -- e.g. the event fired on xblock creation -- try to reach a broker and 500 with
# "Connection refused". This matches the old devstack behavior.
CELERY_ALWAYS_EAGER = True

# The base DOC_STORE_CONFIG (openedx/envs/common.py) sets a Mongo user but no password, and
# xmodule/mongo_utils.py only sends credentials when both are set, so without this Studio connects
# to Mongo anonymously and fails against a Mongo that requires auth. The LMS gets the same password
# from lms/envs/common.py. This is an insecure, dev-only value.
DOC_STORE_CONFIG['password'] = 'password'  # noqa: F405

LMS_BASE = 'local.openedx.io:8000'
LMS_ROOT_URL = f'http://{LMS_BASE}'

CMS_BASE = 'studio.local.openedx.io:8001'
CMS_ROOT_URL = f'http://{CMS_BASE}'
ALLOWED_HOSTS = ['studio.local.openedx.io']

# Dealing with CORS
CORS_ALLOW_CREDENTIALS = True
# In practice the CMS only needs to accept cross-origin requests from the authoring MFE (Studio's
# frontend); the apps in the frontend site talk to the LMS, not Studio. The site is listed but
# commented out -- uncomment it if one of its apps turns out to need to call Studio APIs directly.
CORS_ORIGIN_WHITELIST = (
    "http://apps.local.openedx.io:2001",  # authoring (Studio)
    # Derived(lambda settings: settings.FRONTEND_SITE_URL),  # frontend-base site (all migrated apps)
)

# Unsafe (POST/PUT/DELETE) requests from the authoring MFE undergo Django's CSRF origin check, so
# the MFE origin must be trusted here or Studio rejects writes with a 403 ("Origin checking
# failed"). Scoped to the authoring MFE for the same reason as CORS_ORIGIN_WHITELIST above;
# uncomment the site if one of its apps needs to make write requests to Studio.
CSRF_TRUSTED_ORIGINS = [
    "http://apps.local.openedx.io:2001",  # authoring (Studio)
    # Derived(lambda settings: settings.FRONTEND_SITE_URL),  # frontend-base site (all migrated apps)
]

# Cookie Related Settings
SESSION_COOKIE_DOMAIN = '.local.openedx.io'
# The LMS and Studio share SESSION_COOKIE_DOMAIN, so they need different session cookie names or
# each one overwrites the other's session (logging in to Studio would log you out of the LMS).
SESSION_COOKIE_NAME = 'studio_sessionid'

################ Using LMS SSO for login to Studio ################
# Studio logs users in through the LMS as an OAuth2 provider. The key and secret must match the
# `studio-sso` application created in the LMS with `create_dot_application` (see
# docs/how-tos/using_development_settings.rst). These are insecure, dev-only values.
SOCIAL_AUTH_EDX_OAUTH2_KEY = 'studio-sso-key'
SOCIAL_AUTH_EDX_OAUTH2_SECRET = 'studio-sso-secret'
# The LMS is reached at the same URL server-to-server and from the browser on a bare-metal setup.
SOCIAL_AUTH_EDX_OAUTH2_URL_ROOT = LMS_ROOT_URL
SOCIAL_AUTH_EDX_OAUTH2_PUBLIC_URL_ROOT = LMS_ROOT_URL
# runserver speaks plain HTTP, so the OAuth return URL must not be built with https.
SOCIAL_AUTH_REDIRECT_IS_HTTPS = False

# The LMS signs JWTs (including the JWT cookie the MFEs send to Studio) with the private key in
# lms/envs/development.py, so Studio needs the matching public key set to verify them. These are
# insecure, dev-only values; keep them in step with the LMS's JWT_PUBLIC_SIGNING_JWK_SET.
JWT_AUTH.update({  # noqa: F405
    'JWT_PUBLIC_SIGNING_JWK_SET': (
        '{"keys": [{"kid": "devstack_key", "e": "AQAB", "kty": "RSA", "n": "smKFSYowG6nNUAdeqH1jQQnH1PmIHphzBmwJ5vRf1vu'
        '48BUI5VcVtUWIPqzRK_LDSlZYh9D0YFL0ZTxIrlb6Tn3Xz7pYvpIAeYuQv3_H5p8tbz7Fb8r63c1828wXPITVTv8f7oxx5W3lFFgpFAyYMmROC'
        '4Ee9qG5T38LFe8_oAuFCEntimWxN9F3P-FJQy43TL7wG54WodgiM0EgzkeLr5K6cDnyckWjTuZbWI-4ffcTgTZsL_Kq1owa_J2ngEfxMCObnzG'
        'y5ZLcTUomo4rZLjghVpq6KZxfS6I1Vz79ZsMVUWEdXOYePCKKsrQG20ogQEkmTf9FT_SouC6jPcHLXw"}]}'
    ),
})

# MFE Development URLs
# Apps built on frontend-base are all served by one frontend site at apps.local.openedx.io:8080,
# each under its own path, as in lms/envs/development.py. Their URLs default to their path on
# FRONTEND_SITE_URL (see openedx/envs/common.py), so a settings file built on this one only has to
# change FRONTEND_SITE_URL.
FRONTEND_SITE_URL = "http://apps.local.openedx.io:8080"

# The course-authoring MFE (frontend-app-authoring) now serves Studio's course outline, pages &
# resources, etc. The base default is None (openedx/envs/common.py), so Studio's course_index view
# builds a redirect to None and 500s (`get_course_outline_url` -> `redirect(None)`). Point it at
# the authoring MFE, which runs on port 2001 under /authoring.
COURSE_AUTHORING_MICROFRONTEND_URL = "http://apps.local.openedx.io:2001/authoring"

#################### Studio Search (Meilisearch) ####################
# Enable Studio/library content search (the content.search app behind /api/content_search),
# pointing at a local Meilisearch on :7700. MEILISEARCH_URL is used by the Python backend;
# MEILISEARCH_PUBLIC_URL is the URL the browser uses to query Meilisearch directly.
MEILISEARCH_ENABLED = True
MEILISEARCH_URL = "http://localhost:7700"
MEILISEARCH_PUBLIC_URL = "http://localhost:7700"

# Namespace Meilisearch indexes so a dev instance doesn't collide with other indexes on a shared
# Meilisearch. "openedx_" is a sensible default; the base default in cms/envs/common.py is "".
# TODO: long term this default should move up to cms/envs/common.py, but changing it there is a
# breaking change for existing deployments (their unprefixed indexes would need a reindex), so we
# set it here for development only until that migration is handled separately.
MEILISEARCH_INDEX_PREFIX = "openedx_"

# Meilisearch derives every API key's value as HMAC-SHA256(master_key, key_uid): you choose the
# UID, and Meilisearch determines the key value. By fixing both the master key and the UID as shared
# dev constants, the derived key is the same for everyone, so we compute it here -- rather than each
# developer having to fetch a randomly-generated key from their own Meilisearch and paste a
# per-person value into this shared file. MEILISEARCH_MASTER_KEY must match the MEILI_MASTER_KEY of
# whatever Meilisearch instance you run locally.
#
# Meilisearch cannot declare a key at boot, so a key with this UID must also be created once in your
# Meilisearch (this is idempotent -- Meilisearch returns an error if the UID already exists, which
# you can ignore):
#
#   curl -X POST "http://localhost:7700/keys" \
#     -H "Authorization: Bearer openedx-insecure-meilisearch-master-key" \
#     -H "Content-Type: application/json" \
#     --data-binary '{"uid": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", "name": "Open edX backend",
#                     "actions": ["*"], "indexes": ["openedx_*"], "expiresAt": null}'
#
# These are insecure, dev-only values.
MEILISEARCH_MASTER_KEY = "openedx-insecure-meilisearch-master-key"
MEILISEARCH_API_KEY_UID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
MEILISEARCH_API_KEY = hmac.new(
    MEILISEARCH_MASTER_KEY.encode(), MEILISEARCH_API_KEY_UID.encode(), hashlib.sha256
).hexdigest()

#######################################################################################################################
#### DERIVE ANY DERIVED SETTINGS
####
# derive_settings replaces every Derived value in this module with its result, and a value can only
# be derived once. So derive (and add plugin settings, which may read derived values) only when
# Django was pointed at this file directly. A settings file that builds on this one with
# `from cms.envs.development import *` still gets the Derived values, can override what they are
# derived from (e.g. FRONTEND_SITE_URL), and must end with these same two calls itself.

if os.environ.get("DJANGO_SETTINGS_MODULE") == __name__:
    derive_settings(__name__)
    add_plugins(__name__, ProjectType.CMS, SettingsType.DEVSTACK)
