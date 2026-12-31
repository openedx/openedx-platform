"""
    Middleware utilities
"""

from contextlib import contextmanager

import crum
from crum import CurrentRequestUserMiddleware
from django.http import HttpResponse
from edx_django_utils.cache import RequestCache

from openedx.core.djangoapps.theming.middleware import CurrentSiteThemeMiddleware
from openedx.core.lib.request_utils import get_request_or_stub


@contextmanager
def emulate_http_request(site=None, user=None, middleware_classes=None):
    """
    Generate a fake HTTP request and run selected middleware on it.

    This is used to enable features that assume they are running as part of an HTTP request handler. Many of these
    features retrieve the "current" request from a thread local managed by crum. They will make a call like
    crum.get_current_request() or something similar.

    Since some tasks are kicked off by a management commands (which does not have an HTTP request) and then executed
    in celery workers there is no "current HTTP request". Instead we just populate the global state that is most
    commonly used on request objects.

    Without a current request, the request cache is cleared on entry and on exit, so that nothing cached for one
    emulated user or site is used for the next. If a request is current, it is used, and its user, site and theme
    are put back on exit, and it is made current again.

    Arguments:
        site (Site): The site that this request should emulate. Defaults to None.
        user (User): The user that initiated this fake request. Defaults to None
        middleware_classes (list): A list of classes that implement Django's middleware interface.
            Defaults to [CurrentRequestUserMiddleware, CurrentSiteThemeMiddleware] if None.
    """
    current_request = crum.get_current_request()
    request = get_request_or_stub()
    if current_request is None:
        RequestCache.clear_all_namespaces()
        saved = None
    else:
        saved = {name: request.__dict__[name] for name in _RESTORED_ATTRIBUTES if name in request.__dict__}
    try:
        request.site = site
        request.user = user

        # TODO: define the default middleware_classes in settings.py
        middleware_classes = middleware_classes or [
            CurrentRequestUserMiddleware,
            CurrentSiteThemeMiddleware,
        ]
        middleware_instances = [klass(get_response=lambda request: None) for klass in middleware_classes]
        response = HttpResponse()

        for middleware in middleware_instances:
            _run_method_if_implemented(middleware, 'process_request', request)

        try:
            yield request
        except Exception as exc:
            for middleware in reversed(middleware_instances):
                _run_method_if_implemented(middleware, 'process_exception', request, exc)
            raise
        for middleware in reversed(middleware_instances):
            _run_method_if_implemented(middleware, 'process_response', request, response)
    finally:
        if saved is None:
            RequestCache.clear_all_namespaces()
        else:
            for name in _RESTORED_ATTRIBUTES:
                if name in saved:
                    request.__dict__[name] = saved[name]
                else:
                    request.__dict__.pop(name, None)
            crum.set_current_request(current_request)


# The attributes that emulate_http_request() and its default middleware set on the request.
_RESTORED_ATTRIBUTES = ('site', 'user', 'site_theme')


def _run_method_if_implemented(instance, method_name, *args, **kwargs):
    if hasattr(instance, method_name):
        return getattr(instance, method_name)(*args, **kwargs)
    else:
        return None
