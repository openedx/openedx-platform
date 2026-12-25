"""
Makes split modulestore runtimes let go of their course structures when the web request that created them ends.

A runtime holds a whole course structure, which can be tens of thousands of objects. Runtimes and blocks are easily
caught in reference cycles (a block and its children, a serializer and its fields, a template's context), and one such
cycle is enough to keep the structure in memory until the garbage collector finds it. Releasing the structure when the
request ends frees it right away, and leaves only small objects for the collector.

Only runtimes created between the ``request_started`` and ``request_finished`` signals are released. Celery tasks and
management commands don't send those signals, so nothing changes for them.
"""
import threading
import weakref

from django.core.signals import request_finished, request_started
from django.dispatch import receiver

_current_request = threading.local()


def release_after_request(runtime):
    """
    Call ``runtime.release_structure()`` when this thread's current request ends. Does nothing outside a request.
    """
    runtimes = getattr(_current_request, 'runtimes', None)
    if runtimes is not None:
        runtimes.add(runtime)


@receiver(request_started, dispatch_uid='split_modulestore_track_runtimes')
def _track_runtimes(**_kwargs):
    """
    Start with an empty set, so that runtimes from before the request, or from one that never finished, are left alone.
    """
    _current_request.runtimes = weakref.WeakSet()


@receiver(request_finished, dispatch_uid='split_modulestore_release_runtimes')
def _release_runtimes(**_kwargs):
    """
    Release the structures of this request's runtimes. Django sends this signal after a streaming response's last chunk.
    """
    runtimes = getattr(_current_request, 'runtimes', None)
    _current_request.runtimes = None
    for runtime in runtimes or ():
        runtime.release_structure()
