"""
Tests for url_utils module.
"""

import io
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import pytest
import requests
from ddt import data, ddt, unpack
from django.test import TestCase
from requests.models import Response

from openedx.core.lib.url_utils import UnsafeURLError, quote_slashes, safe_get, unquote_slashes, validate_safe_url

TEST_STRINGS = [
    '',
    'foobar',
    'foo/bar',
    'foo/bar;',
    'foo;;bar',
    'foo;_bar',
    'foo/',
    '/bar',
    'foo//bar',
    'foo;;;bar',
]


@ddt
class TestQuoteSlashes(TestCase):
    """Test the quote_slashes and unquote_slashes functions"""

    @data(*TEST_STRINGS)
    def test_inverse(self, test_string):
        assert test_string == unquote_slashes(quote_slashes(test_string))

    @data(*TEST_STRINGS)
    def test_escaped(self, test_string):
        assert '/' not in quote_slashes(test_string)


def _dns(*addresses):
    """Patch the hostname lookup in url_utils to resolve everything to ``addresses``."""
    return mock.patch(
        'openedx.core.lib.url_utils.getaddrinfo',
        return_value=[
            (socket.AF_INET6 if ':' in address else socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '',
             (address, 443))
            for address in addresses
        ],
    )


def _response(status_code=200, location=None):
    """Build a requests Response, optionally redirecting to ``location``."""
    response = Response()
    response.status_code = status_code
    response._content = b'body'  # pylint: disable=protected-access
    response.raw = io.BytesIO()
    if location is not None:
        response.headers['Location'] = location
    return response


@ddt
class TestValidateSafeUrl(TestCase):
    """Tests for validate_safe_url."""

    @data(
        'https://example.com/file',
        'https://1.1.1.1/file',
        'https://[2606:4700:4700::1111]/file',
    )
    def test_public_urls_pass(self, url):
        with _dns('93.184.215.14'):
            validate_safe_url(url)

    @data(
        ('http://example.com/file', 'must use HTTPS'),
        ('ftp://example.com/file', 'must use HTTPS'),
        ('https://', 'No host'),
    )
    @unpack
    def test_scheme_and_hostname(self, url, fragment):
        with pytest.raises(UnsafeURLError, match=fragment):
            validate_safe_url(url)

    def test_http_allowed_when_https_not_required(self):
        with _dns('93.184.215.14'):
            validate_safe_url('http://example.com/file', require_https=False)
        with pytest.raises(UnsafeURLError, match='must use HTTP or HTTPS'):
            validate_safe_url('ftp://example.com/file', require_https=False)

    @data(
        '169.254.169.254',   # AWS / GCP / Azure instance metadata
        '127.0.0.1',
        '::1',
        'fd00:ec2::254',     # AWS instance metadata over IPv6
        'fd20:ce::254',      # Google Cloud instance metadata over IPv6
        '192.0.0.192',       # Oracle Cloud instance metadata
        '168.63.129.16',     # Azure host endpoint, a public address
        '100.100.100.200',   # Alibaba Cloud metadata, in shared address space
        '0.0.0.0',
        '224.0.0.1',
        '240.0.0.1',
        '::ffff:169.254.169.254',
        '::ffff:127.0.0.1',
        'fec0::1',            # deprecated IPv6 site-local, which ipaddress reports as global
        '64:ff9b::7f00:1',    # NAT64 mapping of 127.0.0.1
    )
    def test_forbidden_addresses_rejected_regardless_of_policy(self, address):
        host = f'[{address}]' if ':' in address else address
        for allow_private_ips in (False, True):
            with pytest.raises(UnsafeURLError, match='forbidden|publicly routable'):
                validate_safe_url(f'https://{host}/file', allow_private_ips=allow_private_ips)
            with _dns(address), pytest.raises(UnsafeURLError, match='forbidden|publicly routable'):
                validate_safe_url('https://example.com/file', allow_private_ips=allow_private_ips)

    @data('10.0.0.5', '172.16.0.5', '192.168.1.5', 'fc00::5')
    def test_private_addresses_follow_policy(self, address):
        host = f'[{address}]' if ':' in address else address
        with pytest.raises(UnsafeURLError, match='private IP address'):
            validate_safe_url(f'https://{host}/file')
        with _dns(address), pytest.raises(UnsafeURLError, match='private IP address'):
            validate_safe_url('https://example.com/file')
        validate_safe_url(f'https://{host}/file', allow_private_ips=True)
        with _dns(address):
            validate_safe_url('https://example.com/file', allow_private_ips=True)

    def test_every_resolved_address_is_checked(self):
        with _dns('93.184.215.14', '169.254.169.254'), pytest.raises(UnsafeURLError, match='forbidden'):
            validate_safe_url('https://example.com/file')

    @data(
        ('http://example.com/file', 'scheme'),
        ('https://user@example.com/file', 'userinfo'),
        ('https://127.0.0.1/file', 'forbidden'),
        ('https://10.0.0.5/file', 'private'),
        ('https://100.64.0.1/file', 'not_routable'),
        ('https://example.com:port/file', 'invalid'),
    )
    @unpack
    def test_error_carries_the_reason(self, url, reason):
        with pytest.raises(UnsafeURLError) as excinfo:
            validate_safe_url(url)
        assert excinfo.value.reason == reason

    def test_zone_index_is_stripped_before_checking(self):
        with _dns('fd00:ec2::254%eth0'), pytest.raises(UnsafeURLError, match='forbidden'):
            validate_safe_url('https://example.com/file')

    def test_unresolvable_hostname_rejected(self):
        with mock.patch('openedx.core.lib.url_utils.getaddrinfo', side_effect=socket.gaierror):
            with pytest.raises(UnsafeURLError, match='could not be resolved'):
                validate_safe_url('https://example.com/file')

    @data(
        # urllib.parse reads the host of each of these as example.com; requests
        # ends the authority at the backslash and connects to the address.
        'https://127.0.0.1\\@example.com/',
        'https://127.0.0.1:443\\@example.com/',
        'https://[::1]\\@example.com/',
        'http://169.254.169.254\\@example.com/../latest/meta-data/',
        'http://127.0.0.1:8000\\@example.com/../heartbeat',
    )
    def test_checks_the_host_requests_connects_to(self, url):
        # If the check read the wrong host it would resolve example.com; keep
        # that off the network so a regression fails cleanly.
        with _dns('93.184.215.14'), pytest.raises(UnsafeURLError, match='forbidden'):
            validate_safe_url(url, require_https=False)

    @data(
        'https://user:password@example.com/file',
        'https://user@example.com/file',
        'https://127.0.0.1%5C@example.com/',
        'https://example.com%2F@127.0.0.1/',
    )
    def test_userinfo_rejected(self, url):
        with _dns('93.184.215.14'), pytest.raises(UnsafeURLError, match='username or password'):
            validate_safe_url(url)

    @data(
        'https://example.com\t/file',
        'https://exam ple.com/file',
        'https://example.com%09/file',
        'https://example.com%25.attacker.example/file',
        'https://example.com:port/file',
        'example.com/file',
    )
    def test_unparsable_url_rejected(self, url):
        with pytest.raises(UnsafeURLError, match='could not be parsed'):
            validate_safe_url(url)

    def test_ipv6_zone_index_in_literal_is_checked(self):
        with pytest.raises(UnsafeURLError, match='forbidden'):
            validate_safe_url('https://[fe80::1%25eth0]/file')

    def test_returns_the_normalised_url(self):
        with _dns('93.184.215.14'):
            url = validate_safe_url('https://EXAMPLE.com/a/../file\\name?q=1')
            assert url == 'https://example.com/file%5Cname?q=1'
            assert validate_safe_url(url) == url


@ddt
@mock.patch('openedx.core.lib.url_utils.requests.get')
class TestSafeGet(TestCase):
    """Tests for safe_get."""

    def setUp(self):
        super().setUp()
        dns_patch = _dns('93.184.215.14')
        dns_patch.start()
        self.addCleanup(dns_patch.stop)

    def test_fetches_without_letting_requests_follow_redirects(self, mock_get):
        mock_get.return_value = _response()
        response = safe_get('https://example.com/file', stream=True)
        assert response.status_code == 200
        mock_get.assert_called_once_with(
            'https://example.com/file', allow_redirects=False, timeout=30, stream=True,
        )

    @data('headers', 'auth', 'cookies', 'params')
    def test_per_request_credentials_are_refused(self, name, mock_get):
        with pytest.raises(TypeError, match=name):
            safe_get('https://example.com/file', **{name: {}})
        mock_get.assert_not_called()

    def test_fetches_the_url_that_was_checked(self, mock_get):
        mock_get.return_value = _response()
        safe_get('https://EXAMPLE.com/a/../file')
        mock_get.assert_called_once_with('https://example.com/file', allow_redirects=False, timeout=30)

    def test_redirect_with_parser_differential_is_not_fetched(self, mock_get):
        mock_get.return_value = _response(302, 'https://169.254.169.254\\@example.com/../latest/')
        with pytest.raises(UnsafeURLError, match='forbidden'):
            safe_get('https://example.com/file')
        mock_get.assert_called_once()

    @data(
        ('https://other.example.com/file', 'https://other.example.com/file'),
        ('//other.example.com/file', 'https://other.example.com/file'),
        ('/elsewhere', 'https://example.com/elsewhere'),
    )
    @unpack
    def test_follows_safe_redirects(self, location, expected, mock_get):
        mock_get.side_effect = [_response(302, location), _response()]
        response = safe_get('https://example.com/file')
        assert response.status_code == 200
        assert [call.args[0] for call in mock_get.call_args_list] == ['https://example.com/file', expected]

    @data(
        'http://example.com/file',
        'https://169.254.169.254/latest/meta-data/',
        'https://[fd00:ec2::254]/',
        'https://10.0.0.5/',
    )
    def test_redirect_to_unsafe_url_is_not_fetched(self, location, mock_get):
        mock_get.return_value = _response(302, location)
        with pytest.raises(UnsafeURLError):
            safe_get('https://example.com/file')
        mock_get.assert_called_once()

    def test_redirect_to_hostname_resolving_internally_is_not_fetched(self, mock_get):
        mock_get.side_effect = [_response(302, 'https://internal.example.com/'), _response()]

        def resolve(hostname, port, **kwargs):
            address = '169.254.169.254' if hostname == 'internal.example.com' else '93.184.215.14'
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (address, port))]

        with mock.patch('openedx.core.lib.url_utils.getaddrinfo', side_effect=resolve):
            with pytest.raises(UnsafeURLError, match='forbidden'):
                safe_get('https://example.com/file')
        mock_get.assert_called_once()

    def test_redirect_policy_matches_fetch_policy(self, mock_get):
        mock_get.side_effect = [_response(302, 'http://10.0.0.5/file'), _response()]
        response = safe_get('https://example.com/file', require_https=False, allow_private_ips=True)
        assert response.status_code == 200
        assert mock_get.call_count == 2

    def test_too_many_redirects(self, mock_get):
        mock_get.side_effect = [_response(302, f'https://example.com/{hop}') for hop in range(7)]
        with pytest.raises(UnsafeURLError, match='redirected more than 5'):
            safe_get('https://example.com/file')
        assert mock_get.call_count == 6


class _LoopbackHandler(BaseHTTPRequestHandler):
    """Records every path requested of the test server and answers 200."""
    paths = []

    def do_GET(self):  # pylint: disable=invalid-name
        """Record the path and answer 200."""
        self.paths.append(self.path)
        body = b'ok'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args, **kwargs):
        pass


@ddt
class TestSafeGetAgainstLoopbackServer(TestCase):
    """
    safe_get with a real HTTP server on 127.0.0.1 and nothing mocked between
    the check and the socket: the server must never see a request. This is
    how a difference between the host that is checked and the host that is
    connected to shows up.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = HTTPServer(('127.0.0.1', 0), _LoopbackHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        _LoopbackHandler.paths.clear()

    def test_server_is_reachable_without_the_check(self):
        """The control: a plain requests.get reaches the server, so the tests below mean something."""
        response = requests.get(f'http://127.0.0.1:{self.port}/control', timeout=5)
        assert response.text == 'ok'
        assert _LoopbackHandler.paths == ['/control']

    @data(
        'http://127.0.0.1:{port}/direct',
        'http://localhost:{port}/by-name',
        'http://127.0.0.1:{port}\\@example.com/differential',
        'http://127.0.0.1:{port}\\@example.com/../differential',
        'http://[::ffff:127.0.0.1]:{port}/mapped',
    )
    def test_loopback_is_not_reached(self, template):
        url = template.format(port=self.port)
        with pytest.raises(UnsafeURLError):
            safe_get(url, require_https=False, allow_private_ips=True)
        assert not _LoopbackHandler.paths
