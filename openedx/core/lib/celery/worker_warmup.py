"""
Startup work for Celery workers, done in a worker's main process before it starts its pool.

``celery worker`` loads the whole application in its main process: settings, every installed
app, and every task module. With the default prefork pool, it then forks the pool processes
that run tasks. It forks a new one whenever it replaces one (``--max-tasks-per-child``,
``--autoscale``), so every pool process starts as a copy of the main process. That makes the
main process, just before the pool starts, the place to do two things:

* Warm up: load what each pool process would otherwise load for itself (the URL reverse-lookup
  table, and the modulestore classes along with every installed XBlock class).
* Freeze the startup heap: startup leaves roughly 650,000 long-lived objects behind. With
  default settings, every full collection in every pool process walks all of them again, and
  writes to each one as it does. Each write to a page the pool process still shares with the
  main process makes the kernel copy that page, so within a few tasks every pool process holds
  its own copy of most of the main process's heap. Freezing takes these objects out of every
  later collection, so pool processes keep sharing them.

``warm_up_worker_and_freeze_gc()`` receives Celery's ``celeryd_after_setup`` signal, which
``celery worker`` sends once the application is loaded and before the pool starts. Nothing else
sends it, so web servers, management commands, ``celery beat`` and tests are unaffected.

Set ``CELERY_WORKER_WARM_UP_AND_FREEZE_GC = False`` to turn this off.
"""
import gc
import logging
from importlib import import_module

log = logging.getLogger(__name__)


def warm_up_worker_and_freeze_gc(**kwargs):  # pylint: disable=unused-argument
    """
    Warm up a Celery worker's main process, then freeze its heap.

    This receives Celery's ``celeryd_after_setup`` signal. Pool processes forked afterwards
    inherit the warmed-up code and the frozen objects.

    This leaves the collection thresholds at Python's defaults. Unlike in the web workers,
    raising them saved no collection time in pool processes, and it used more memory.

    Warm-up failures are logged, not raised: warming up is an optimization, and the same code
    will run again in the first task that needs it.

    If ``settings.CELERY_WORKER_WARM_UP_AND_FREEZE_GC`` is False, this does nothing.
    """
    from django.conf import settings  # pylint: disable=import-outside-toplevel

    if not settings.CELERY_WORKER_WARM_UP_AND_FREEZE_GC:
        log.info("CELERY_WORKER_WARM_UP_AND_FREEZE_GC is off: skipping the worker warm-up and GC freeze.")
        return

    for step in (_load_urls, _import_stores):
        try:
            step()
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("Celery worker warm-up step %s failed; tasks will do this when they need it.", step.__name__)

    # Free startup garbage first, so that it doesn't get frozen with everything else.
    gc.collect()
    gc.freeze()


def _load_urls():
    """
    Build the URL reverse-lookup table for the default language.

    Django's system checks have usually imported the URLconf already by this point.
    """
    from django.urls import reverse  # pylint: disable=import-outside-toplevel

    reverse("heartbeat")


def _import_stores():
    """
    Import the modulestore and contentstore classes named in settings.

    Importing the modulestore loads every installed XBlock class. This only imports the classes
    and doesn't create the stores, because MongoDB clients shouldn't be created before a fork.
    Each pool process creates its own stores when its first task needs them.
    """
    from django.conf import settings  # pylint: disable=import-outside-toplevel

    modulestore_settings = settings.MODULESTORE["default"]
    engines = [modulestore_settings["ENGINE"], settings.CONTENTSTORE["ENGINE"]]
    engines += [store["ENGINE"] for store in modulestore_settings.get("OPTIONS", {}).get("stores", [])]
    for engine in engines:
        import_module(engine.rsplit(".", 1)[0])
