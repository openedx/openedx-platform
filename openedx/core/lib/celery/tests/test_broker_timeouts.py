"""
Tests for the Redis broker socket timeouts in the production settings.

Tests run with the test settings, which don't execute (lms,cms)/envs/production.py,
so these read BROKER_TRANSPORT_OPTIONS out of those files instead.
"""
import ast
import socket
import threading
from pathlib import Path

from celery import Celery
from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[5]


def _broker_transport_options(service):
    """Return (options, yaml_merge_last) from <service>/envs/production.py."""
    source = (REPO_ROOT / service / "envs" / "production.py").read_text()
    for node in ast.walk(ast.parse(source)):
        is_the_assignment = isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "BROKER_TRANSPORT_OPTIONS"
            for target in node.targets
        )
        if is_the_assignment:
            keys = node.value.keys
            options = {
                key.value: ast.literal_eval(value)
                for key, value in zip(keys, node.value.values, strict=True)
                if key is not None  # None is the **CELERY_BROKER_TRANSPORT_OPTIONS merge
            }
            return options, keys[-1] is None
    raise AssertionError(f"BROKER_TRANSPORT_OPTIONS not found in {service}/envs/production.py")


class BrokerTransportOptionsTest(SimpleTestCase):
    """Both services bound the Redis broker's socket operations."""

    def test_socket_timeouts_are_set(self):
        for service in ("lms", "cms"):
            with self.subTest(service):
                options, yaml_merge_last = _broker_transport_options(service)
                assert options["socket_connect_timeout"] == 2
                assert options["socket_timeout"] == 10
                assert options["socket_keepalive"] is True
                # The deployment's CELERY_BROKER_TRANSPORT_OPTIONS can still override.
                assert yaml_merge_last


class SilentBrokerTest(SimpleTestCase):
    """A publish to a broker that accepts the connection and never answers."""

    def test_publish_fails_within_the_timeouts(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        port = listener.getsockname()[1]

        options, _ = _broker_transport_options("lms")
        # Keep the keys that production.py sets, with short values, so that the test
        # doesn't sleep for the real socket_timeout. A timeout it doesn't set stays unset.
        options = {
            key: 0.5 if key in ("socket_connect_timeout", "socket_timeout") else value
            for key, value in options.items()
        }
        app = Celery("probe", broker=f"redis://127.0.0.1:{port}/0", set_as_current=False)
        app.conf.broker_transport_options = options
        # One attempt is enough to show the bound; retries would only repeat it.
        # kombu keeps trying to connect until broker_connection_timeout has passed,
        # so that has to be shorter than the socket timeouts, as it is in production.py.
        app.conf.broker_connection_timeout = 0.1
        app.conf.task_publish_retry = False
        app.conf.broker_connection_retry = False
        app.conf.broker_connection_retry_on_startup = False

        outcome = []
        done = threading.Event()

        def publish():
            try:
                app.send_task("probe.task")
                outcome.append("returned")
            except Exception as exc:  # pylint: disable=broad-except
                outcome.append(exc)
            done.set()

        threading.Thread(target=publish, daemon=True).start()
        # The connection is accepted at once, so the publish blocks reading the
        # reply and must give up after socket_timeout. Without the timeouts in
        # BROKER_TRANSPORT_OPTIONS it blocks forever and the wait expires. The
        # limit is generous so an overloaded CI runner doesn't flake it.
        assert done.wait(30)
        assert isinstance(outcome[0], Exception)
