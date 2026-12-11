"""
Tests for the process-wide stores that modulestore() and contentstore() build on first use.
"""
import threading
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

from xmodule.contentstore import django as contentstore_django
from xmodule.modulestore import django as modulestore_django


class PausedBuild:
    """
    Pauses the first build on its thread until release() is called. Later builds return at once.
    """

    def __init__(self):
        self.calls = 0
        self.building = threading.Event()
        self.released = threading.Event()

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.calls == 1:
            self.building.set()
            assert self.released.wait(5)
        return object()

    def release(self):
        self.released.set()


def first_call_on_two_threads(func, build):
    """
    Call func on thread A, then on thread B while A is paused inside build, and return what each got.
    """
    results = {}

    def target(name):
        results[name] = func()

    thread_a = threading.Thread(target=target, args=("A",))
    thread_a.start()
    assert build.building.wait(5)
    thread_b = threading.Thread(target=target, args=("B",))
    thread_b.start()
    # B either waits for A's build or finishes on its own; give it the chance to finish.
    thread_b.join(0.5)
    build.release()
    thread_a.join(5)
    thread_b.join(5)
    return results


class ModulestoreThreadsTest(TestCase):
    """
    Threads that call modulestore() before it is built must all get the same store.
    """

    def setUp(self):
        super().setUp()
        for patcher in (
            patch.object(modulestore_django, "_MIXED_MODULESTORE", None),
            patch.object(modulestore_django, "contentstore"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @override_settings(CUSTOM_COURSES_EDX=False)
    def test_builds_once(self):
        build = PausedBuild()
        with patch.object(modulestore_django, "create_modulestore_instance", build):
            results = first_call_on_two_threads(modulestore_django.modulestore, build)

        assert build.calls == 1
        assert results["A"] is results["B"]

    @override_settings(CUSTOM_COURSES_EDX=True)
    def test_never_returns_the_unwrapped_store(self):
        build = PausedBuild()
        with patch.object(modulestore_django, "create_modulestore_instance"), patch(
            "lms.djangoapps.ccx.modulestore.CCXModulestoreWrapper", build
        ):
            results = first_call_on_two_threads(modulestore_django.modulestore, build)

        assert build.calls == 1
        assert results["A"] is results["B"]


class ContentstoreThreadsTest(TestCase):
    """
    Threads that call contentstore() before it is built must all get the same store.
    """

    def test_builds_once(self):
        build = PausedBuild()
        with patch.dict(contentstore_django._CONTENTSTORE, clear=True), patch.object(  # pylint: disable=protected-access
            contentstore_django, "load_function", return_value=build
        ):
            results = first_call_on_two_threads(contentstore_django.contentstore, build)

        assert build.calls == 1
        assert results["A"] is results["B"]
