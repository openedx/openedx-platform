"""
Warm-up steps for the startup code of web workers and Celery workers.

Each step loads something that a worker's first requests or tasks would otherwise load for
themselves. ``openedx/core/lib/wsgi_warmup.py`` runs them in each web server worker before its
first request, and ``openedx/core/lib/celery/worker_warmup.py`` runs them in a Celery worker's
main process before it starts its pool. Both then freeze the startup heap with ``gc.freeze()``.
Only web workers run ``load_admin_urls()``, because tasks rarely need the admin's URLs.

A process can fork right after the steps run: a Celery worker forks its pool processes, and some
web servers load the application once and then fork their workers. So the steps must not create
connections, clients or threads.
"""
import logging
from importlib import import_module

from django.conf import settings
from django.urls import get_resolver, reverse
from xblock.core import XBlock, XBlockAside
from xblock.runtime import Mixologist

log = logging.getLogger(__name__)


def load_urls():
    """
    Import the URLconf, if it isn't loaded yet, and build the URL reverse-lookup table for the
    default language.
    """
    reverse("heartbeat")


def load_admin_urls():
    """
    Build the URL reverse-lookup tables for the Django admin, if the URLconf includes it.

    Django builds a namespace's tables the first time something reverses a URL in it, so
    load_urls() doesn't build these. In the LMS, the survey report's context processor reverses
    ``admin:index`` whenever a page is rendered, for learners too. If that happens after the
    startup heap is frozen, every full garbage collection has to scan the tables: about 46,000
    objects in the LMS.
    """
    # The LMS leaves the admin out when ENABLE_DJANGO_ADMIN_SITE is False.
    if "admin" in get_resolver().namespace_dict:
        reverse("admin:index")


def import_stores():
    """
    Import the modulestore and contentstore classes named in settings.

    Importing the modulestore loads every installed XBlock class. This only imports the classes
    and doesn't create the stores, because MongoDB clients shouldn't be created before a fork.
    Each process creates its stores when it first needs them, which takes a few milliseconds
    once the classes are loaded.
    """
    modulestore_settings = settings.MODULESTORE["default"]
    engines = [modulestore_settings["ENGINE"], settings.CONTENTSTORE["ENGINE"]]
    engines += [store["ENGINE"] for store in modulestore_settings.get("OPTIONS", {}).get("stores", [])]
    for engine in engines:
        import_module(engine.rsplit(".", 1)[0])


def mix_xblock_classes():
    """
    Mix every XBlock class and build its lazy class properties, which aren't thread-safe.
    """
    # These two can't be imported at the top of the module: lms/__init__.py and cms/__init__.py
    # load it, by way of openedx.core.lib.celery, before the Django apps are ready.
    from openedx.core.djangoapps.xblock.api import get_runtime  # pylint: disable=import-outside-toplevel
    from xmodule.modulestore.django import get_xblock_mixins  # pylint: disable=import-outside-toplevel

    # Both come from the code that serves requests, so the classes mixed here are the ones the
    # runtimes ask for: create_modulestore_instance() gives the stores get_xblock_mixins(), and
    # get_runtime() builds the openedx_content runtime itself.
    mixologists = [Mixologist(get_xblock_mixins()), get_runtime(user=None).mixologist]
    # load_class() also picks up classes registered as overrides; asides aren't mixed.
    plugins = [(XBlock, name, mixologists) for name, _ in XBlock.load_classes()]
    plugins += [(XBlockAside, name, [None]) for name, _ in XBlockAside.load_classes()]
    for plugin, name, mixes in plugins:
        try:
            cls = plugin.load_class(name)
            for mixologist in mixes:
                mixed = mixologist.mix(cls) if mixologist else cls
                for prop in ("fields", "_combined_services", "_class_tags", "_combined_asides"):
                    getattr(mixed, prop, None)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("Warm-up couldn't mix XBlock class %s.", name)
