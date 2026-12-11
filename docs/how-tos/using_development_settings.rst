Using the ``development.py`` settings (experimental)
####################################################
.. contents::

Overview
========

This guide describes an **experimental** way to run the LMS and CMS for local
development. Instead of the legacy ``devstack.py`` settings (which build on top
of ``production.py``), it uses a dedicated ``development.py`` settings module for
each service that builds directly on top of the ``common.py`` defaults.

Two things differ from the older bare-metal / devstack instructions:

* **Settings module:** you pass ``--settings=development`` to ``manage.py``
  instead of relying on ``devstack.py``.
* **Domains:** services are addressed through ``local.openedx.io`` subdomains
  (which resolve to ``127.0.0.1``) rather than ``localhost:<port>``. This gives
  nicer, production-like hostnames and lets cookie, CORS, and CSRF behavior be
  exercised more realistically across services and MFEs.

.. warning::

   This workflow is under active development and is **not** yet the recommended
   default. Some steps may change. If you want a supported development
   environment today, use `Tutor's development mode`_.

Prerequisites
=============

Follow the **System Dependencies** and initial **Build Steps** from the
``Bare Metal (Advanced)`` section of the `openedx-platform README`_ (Python
3.12, Node, MySQL, Mongo, Memcached, Meilisearch, ``npm clean-install``, and ``make
requirements``, which runs ``uv sync``).
The steps below replace only the "Run the
Platform" portion of those instructions.

Create the virtualenv with Python 3.12 explicitly. ``pyproject.toml`` allows
``>=3.12``, so ``uv`` otherwise picks the newest Python it can find, and the
settings do not load on 3.13 (a dependency imports ``imghdr``, which 3.13
removed)::

  uv venv --python 3.12 .venv
  make requirements
  source .venv/bin/activate

Domain names
============

``local.openedx.io`` and its subdomains resolve to the loopback address
(``127.0.0.1``), so no web server or proxy is required. This guide uses:

* ``local.openedx.io`` — LMS
* ``studio.local.openedx.io`` — CMS / Studio
* ``apps.local.openedx.io`` — Micro-frontends (MFEs)

Database and migrations
=======================

Studio content search is on by default (backed by `Meilisearch`_), and its index
is created during ``cms migrate`` by a post-migrate step -- so start Meilisearch
before migrating: run it at ``http://localhost:7700`` with ``MEILI_MASTER_KEY``
matching ``MEILISEARCH_MASTER_KEY`` in ``cms/envs/development.py``, and create the
backend API key once (a ready-to-run ``curl`` is in the "Studio Search" section of
that file).

Create the databases and run the one-time setup, passing ``--settings=development``::

  python manage.py lms --settings=development migrate
  python manage.py lms --settings=development migrate --database=student_module_history
  python manage.py cms --settings=development migrate
  python manage.py cms --settings=development reindex_studio   # populate the Studio search index

If Meilisearch was not reachable during ``cms migrate``, the search index is not
created and content indexing later fails with "primary key inference failed";
re-run ``cms migrate`` with Meilisearch up and then ``reindex_studio`` to fix it.

Build frontend assets
======================

Build the webpack bundles once (or run the watcher for a live edit/rebuild
loop). The Sass step runs ``uv run --active``, so do this with the virtualenv
activated::

  npm run build-dev      # one-time build
  # or, for an auto-rebuilding dev loop:
  npm run watch

You do **not** need to run ``collectstatic``. With ``DEBUG = True`` the
staticfiles finders serve assets directly from their source directories. The
``development.py`` settings point ``STATIC_ROOT`` at ``test_root/staticfiles``
only so that the webpack stats manifest (``webpack-stats.json``) can be located.

Run the LMS and CMS
===================

First, ensure MySQL, Mongo, Memcached, and Meilisearch are running. Then start each service
with the ``development`` settings, bound to its ``local.openedx.io`` host:

Start the LMS::

  python manage.py lms --settings=development runserver local.openedx.io:8000

Start the CMS::

  python manage.py cms --settings=development runserver studio.local.openedx.io:8001

Set up CMS SSO
==============

Studio authenticates against the LMS via OAuth. ``cms/envs/development.py``
already holds the client settings (``SOCIAL_AUTH_EDX_OAUTH2_*``); create the
matching worker user and OAuth application in the LMS once, using the Studio
``local.openedx.io`` redirect URI::

  python manage.py lms --settings=development manage_user studio_worker studio_worker@example.com --unusable-password
  # DO NOT DO THIS IN PRODUCTION. It will make your auth insecure.
  python manage.py lms --settings=development create_dot_application studio-sso-id studio_worker \
      --grant-type authorization-code \
      --skip-authorization \
      --redirect-uris 'http://studio.local.openedx.io:8001/complete/edx-oauth2/' \
      --scopes user_id \
      --client-id 'studio-sso-key' \
      --client-secret 'studio-sso-secret'

Turn on the waffle flags for the frontend site
==============================================

The learner dashboard and discussions only send users to the frontend site when
their waffle flags are on. Waffle flags are stored in the database rather than
in settings, so turn them on once::

  python manage.py lms --settings=development waffle_flag --create --everyone learner_home_mfe.enabled
  python manage.py lms --settings=development waffle_flag --create --everyone discussions.enable_discussions_mfe

``discussions.enable_discussions_mfe`` is a course waffle flag; turned on for
everyone, it applies to every course that has no override of its own.

Run the MFEs
============

Most of the UI now lives in Micro-frontends, which run separately from the LMS
and CMS. Apps that have moved to `frontend-base`_ all run together in one
*frontend site*, each under its own path. MFEs that have not moved yet still run
on their own, one port each. The ``development.py`` settings expect:

.. list-table::
   :header-rows: 1

   * - Frontend
     - Location
     - Setting
   * - Frontend site (all frontend-base apps)
     - apps.local.openedx.io:8080
     - ``FRONTEND_SITE_URL``
   * - frontend-app-authoring
     - apps.local.openedx.io:2001/authoring
     - ``COURSE_AUTHORING_MICROFRONTEND_URL``
   * - frontend-app-ora-grading
     - apps.local.openedx.io:1993/ora-grading
     - ``ORA_GRADING_MICROFRONTEND_URL``

At a minimum you will want the frontend site and the Authoring MFE.

The frontend site
-----------------

`frontend-template-site`_ is a ready-made site with the default set of apps.
Clone it next to ``openedx-platform``, use the Node version in its ``.nvmrc``,
install dependencies, and start its dev server, which listens on port 8080::

  npm clean-install
  npm run dev

``development.py`` sets ``FRONTEND_SITE_URL`` to the site's origin, and each
app's URL setting defaults to the app's path on it, so they all follow it if it
changes. Setting an app's URL directly overrides its default:

.. list-table::
   :header-rows: 1

   * - App
     - Path in the site
     - Setting
   * - account
     - ``/account/``
     - ``ACCOUNT_MICROFRONTEND_URL``
   * - admin-console
     - ``/admin-console``
     - ``ADMIN_CONSOLE_MICROFRONTEND_URL``
   * - authn
     - ``/authn``
     - ``AUTHN_MICROFRONTEND_URL``, ``AUTHN_MICROFRONTEND_DOMAIN``
   * - catalog
     - ``/catalog``
     - ``CATALOG_MICROFRONTEND_URL``
   * - communications
     - ``/communications``
     - ``COMMUNICATIONS_MICROFRONTEND_URL``
   * - discussions
     - ``/discussions``
     - ``DISCUSSIONS_MICROFRONTEND_URL``
   * - gradebook
     - ``/gradebook``
     - ``WRITABLE_GRADEBOOK_URL``
   * - instructor-dashboard
     - ``/instructor-dashboard``, ``/ccx-coach``
     - ``INSTRUCTOR_MICROFRONTEND_URL``, ``CCX_COACH_MICROFRONTEND_URL``
   * - learner-dashboard
     - ``/learner-dashboard/``
     - ``LEARNER_HOME_MICROFRONTEND_URL``
   * - learning
     - ``/learning``
     - ``LEARNING_MICROFRONTEND_URL``
   * - profile
     - ``/profile/u/``
     - ``PROFILE_MICROFRONTEND_URL``

The site's origin is also in the LMS ``CORS_ORIGIN_WHITELIST``,
``LOGIN_REDIRECT_WHITELIST`` and ``CSRF_TRUSTED_ORIGINS``.

MFEs not yet on frontend-base
-----------------------------

Clone the MFE repo next to ``openedx-platform``, install dependencies (``npm
clean-install``), and start it with its ``dev`` script. For Authoring, that
script serves the MFE at ``apps.local.openedx.io:2001/authoring`` and points
``MFE_CONFIG_API_URL`` at the LMS MFE Config API
(``http://local.openedx.io:8000/api/mfe_config/v1``), so the MFE fetches its
runtime configuration (LMS/Studio URLs, etc.) from the running LMS::

  npm run dev

Changing the settings locally
-----------------------------

To change something for your own setup, such as running the frontend site on
another port, build a settings file on top of ``development.py`` instead of
editing it. ``lms/envs/private.py`` and ``cms/envs/private.py`` are ignored by
git. For example, ``lms/envs/private.py``::

  from edx_django_utils.plugins import add_plugins

  from openedx.core.djangoapps.plugins.constants import ProjectType, SettingsType
  from openedx.core.lib.derived import derive_settings

  from .development import *  # noqa: F403

  FRONTEND_SITE_URL = "http://apps.local.openedx.io:3000"

  derive_settings(__name__)
  add_plugins(__name__, ProjectType.LMS, SettingsType.DEVSTACK)

Then pass ``--settings=private`` instead of ``--settings=development``. The file
must end with the ``derive_settings`` and ``add_plugins`` calls:
``development.py`` makes them only when it is the settings module Django was
given, so that values Derived from settings you override (like every frontend
site URL above) are computed after your overrides.

Notes and differences from devstack
===================================

* **No broker required.** ``CELERY_ALWAYS_EAGER = True`` runs Celery tasks
  in-process, so you do not need to run a message broker or worker.
* **MFE configuration is served by the LMS.** The MFE Config API
  (``/api/mfe_config/v1``) is enabled and populated so MFEs that read it pick up
  the ``local.openedx.io`` URLs instead of their built-in ``localhost``
  defaults.
* **CORS / CSRF / login redirects** for the frontend site and the MFEs that
  still run on their own port are pre-declared in the ``development.py`` files.
* **Separate session cookies.** The LMS and Studio share the
  ``.local.openedx.io`` cookie domain, so their session cookies are named
  ``lms_sessionid`` and ``studio_sessionid``.

.. _Tutor's development mode: https://docs.tutor.edly.io/dev.html
.. _openedx-platform README: https://github.com/openedx/openedx-platform/blob/master/README.rst
.. _Meilisearch: https://www.meilisearch.com/
.. _frontend-base: https://github.com/openedx/frontend-base
.. _frontend-template-site: https://github.com/openedx/frontend-template-site
