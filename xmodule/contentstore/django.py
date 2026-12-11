"""Django integration utilities for loading and accessing the content store."""

import threading
from importlib import import_module

from django.conf import settings

_CONTENTSTORE = {}
# Held while a store is built, so that request threads that ask for it at the same time share one.
_CONTENTSTORE_LOCK = threading.Lock()


def load_function(path):
    """
    Load a function by name.

    path is a string of the form "path.to.module.function"
    returns the imported python object `function` from `path.to.module`
    """
    module_path, _, name = path.rpartition(".")
    return getattr(import_module(module_path), name)


def contentstore(name="default"):
    """Return a contentstore instance by name, creating and caching it if not already initialized."""
    store = _CONTENTSTORE.get(name)
    if store is None:
        with _CONTENTSTORE_LOCK:
            store = _CONTENTSTORE.get(name)
            if store is None:
                class_ = load_function(settings.CONTENTSTORE["ENGINE"])
                options = {}
                options.update(settings.CONTENTSTORE["DOC_STORE_CONFIG"])
                if "ADDITIONAL_OPTIONS" in settings.CONTENTSTORE:
                    if name in settings.CONTENTSTORE["ADDITIONAL_OPTIONS"]:
                        options.update(settings.CONTENTSTORE["ADDITIONAL_OPTIONS"][name])
                store = _CONTENTSTORE[name] = class_(**options)
    return store
