"""
Warm-up steps shared by the startup code of web workers and Celery workers.

Each step loads something that a worker's first requests or tasks would otherwise load for
themselves. ``openedx/core/lib/wsgi_warmup.py`` runs them in each web server worker before its
first request, and ``openedx/core/lib/celery/worker_warmup.py`` runs them in a Celery worker's
main process before it starts its pool. Both then freeze the startup heap with ``gc.freeze()``.

A process can fork right after the steps run: a Celery worker forks its pool processes, and some
web servers load the application once and then fork their workers. So the steps must not create
connections, clients or threads.
"""
from importlib import import_module

from django.conf import settings
from django.urls import reverse


def load_urls():
    """
    Import the URLconf, if it isn't loaded yet, and build the URL reverse-lookup table for the
    default language.
    """
    reverse("heartbeat")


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
