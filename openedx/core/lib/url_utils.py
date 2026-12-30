"""
URL utilities: escaping, and checks for URLs the server fetches on a user's behalf.
"""

import ipaddress
import re
import socket
from socket import getaddrinfo
from urllib.parse import urljoin

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

# Cloud instance metadata addresses that are not link-local, so the link-local
# check does not cover them.
CLOUD_METADATA_IP_ADDRESSES = frozenset({
    ipaddress.ip_address('fd00:ec2::254'),   # AWS metadata service over IPv6
    ipaddress.ip_address('fd20:ce::254'),    # Google Cloud metadata service over IPv6
    ipaddress.ip_address('192.0.0.192'),     # Oracle Cloud metadata service
    ipaddress.ip_address('168.63.129.16'),   # Azure host endpoint (WireServer), a public address
})


class UnsafeURLError(Exception):
    """
    A URL failed the checks that keep a server-side fetch away from internal addresses.

    ``reason`` says which check failed, for callers that want to add advice
    without matching the message text: ``'invalid'``, ``'scheme'``,
    ``'userinfo'``, ``'hostname'``, ``'unresolvable'``, ``'forbidden'``,
    ``'private'``, ``'not_routable'`` or ``'redirects'``.
    """

    def __init__(self, message, reason=None):
        super().__init__(message)
        self.reason = reason


def validate_safe_url(url, *, require_https=True, allow_private_ips=False):
    """
    Validate that a URL supplied by a user is safe for the server to fetch.

    Blocks loopback, link-local, reserved, unspecified and multicast addresses
    and known cloud metadata addresses. Link-local covers cloud instance
    metadata endpoints (169.254.0.0/16, e.g. the AWS metadata service at
    169.254.169.254). Reserved addresses (e.g. 240.0.0.0/4) are IETF-assigned
    ranges that are never routable on real networks.

    ``require_https`` (default True) rejects any scheme but https; when False,
    http is accepted too. ``allow_private_ips`` (default False) accepts RFC 1918
    and other private addresses (10.x, 172.16.x, 192.168.x, fc00::/7); pass True
    for a sink that legitimately reaches services on the deployment's own
    network.

    Hostnames are resolved and every address they resolve to is checked. The
    HTTP client resolves the hostname again when it connects, so a DNS record
    that changes between the two lookups (DNS rebinding) is not caught here.
    Over HTTPS with certificate verification such a connection fails the TLS
    handshake; a plain-HTTP fetch, where ``require_https`` is False, has no
    such protection and reaches whatever the second lookup returns.
    Operators are still encouraged to complement this with network-level
    egress filtering that blocks outbound connections from the Open edX
    servers to link-local (169.254.0.0/16) and RFC 1918 private address ranges.
    Deployments that route outbound requests through an HTTP proxy
    (``HTTPS_PROXY``) resolve hostnames on the proxy, where this check does
    not run.

    This only checks one URL. Use ``safe_get`` to fetch, which also checks
    every redirect.

    Returns the URL in the normalised form ``requests`` fetches, which is the
    form that was checked. Fetch that, not the URL passed in: ``requests``
    parses the authority differently from ``urllib.parse`` (a backslash ends
    it, so ``https://127.0.0.1\\@example.com/`` connects to 127.0.0.1 while
    ``urlparse`` reports ``example.com``), so the check runs on the normalised
    URL with the parser the connection uses, and a URL with a username or
    password is refused outright.

    Raises UnsafeURLError if the URL fails validation.
    """
    url = _normalize_url(url)
    try:
        parsed = parse_url(url)
    except LocationParseError as error:
        raise UnsafeURLError(f"URL could not be parsed: {error}", reason='invalid') from error

    if require_https:
        if parsed.scheme != 'https':
            raise UnsafeURLError(f"URL must use HTTPS, got scheme: {parsed.scheme!r}", reason='scheme')
    elif parsed.scheme not in ('http', 'https'):
        raise UnsafeURLError(f"URL must use HTTP or HTTPS, got scheme: {parsed.scheme!r}", reason='scheme')

    if parsed.auth is not None:
        raise UnsafeURLError("URL must not contain a username or password", reason='userinfo')

    hostname = parsed.host
    if not hostname:
        raise UnsafeURLError("URL has no hostname", reason='hostname')
    if hostname.startswith('['):
        # urllib3 keeps the brackets on an IPv6 literal, and a zone index on a
        # link-local one ("[fe80::1%eth0]"); the connection strips both.
        hostname = hostname.strip('[]').split('%', 1)[0]
    elif '%' in hostname:
        # Older urllib3 releases percent-encode a character that is not valid
        # in a hostname instead of refusing it, so the host the connection
        # would use is not one this check can resolve.
        raise UnsafeURLError(f"URL could not be parsed: invalid hostname {hostname!r}", reason='invalid')

    try:
        addrs = [ipaddress.ip_address(hostname)]
    except ValueError:
        # hostname is a domain name, not a numeric IP literal; resolve it.
        default_port = 443 if parsed.scheme == 'https' else 80
        addrs = _resolve_hostname(hostname, parsed.port or default_port)

    for addr in addrs:
        _check_address(addr, allow_private_ips=allow_private_ips)

    return url


def _normalize_url(url):
    """
    Return ``url`` as ``requests`` will send it: percent-encoded, with dot
    segments removed and the hostname lower-cased and IDNA-encoded.

    Raises UnsafeURLError if ``requests`` cannot parse it.
    """
    try:
        return requests.Request('GET', url).prepare().url
    except requests.exceptions.RequestException as error:
        raise UnsafeURLError(f"URL could not be parsed: {error}", reason='invalid') from error


def _check_address(addr, *, allow_private_ips):
    """
    Raise UnsafeURLError if an IP address is not safe for the server to fetch from.
    """
    # An IPv4-mapped IPv6 address (::ffff:a.b.c.d) reaches the IPv4 address.
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped

    # Loopback, link-local, reserved, unspecified and multicast ranges are never
    # legitimate targets regardless of deployment topology. The deprecated IPv6
    # site-local range (fec0::/10) reports is_global, so it needs its own check.
    if any([
        addr.is_loopback,
        addr.is_link_local,
        addr.is_reserved,
        addr.is_unspecified,
        addr.is_multicast,
        addr.version == 6 and addr.is_site_local,
        addr in CLOUD_METADATA_IP_ADDRESSES,
    ]):
        raise UnsafeURLError(f"URL hostname is a forbidden IP address: {addr}", reason='forbidden')

    if addr.is_global:
        return

    if addr.is_private:
        if allow_private_ips:
            return
        raise UnsafeURLError(f"URL hostname is a private IP address: {addr}.", reason='private')

    # Anything else (e.g. shared address space 100.64.0.0/10) is not publicly routable.
    raise UnsafeURLError(f"URL hostname is not a publicly routable IP address: {addr}", reason='not_routable')


def _resolve_hostname(hostname, port):
    """
    Resolve a URL's hostname to the list of IP addresses it points at.

    Raises UnsafeURLError if the hostname does not resolve or resolves to
    something that is not an IP address.
    """
    try:
        addrinfo = getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as error:
        raise UnsafeURLError(f"URL hostname could not be resolved: {hostname}", reason='unresolvable') from error

    addrs = []
    for *_, sockaddr in addrinfo:
        # A link-local IPv6 result can carry a zone index ("fe80::1%eth0").
        # ipaddress accepts that, but an address with a zone compares unequal to
        # the same address without one, so "fd00:ec2::254%eth0" would get past
        # the CLOUD_METADATA_IP_ADDRESSES check. Strip the zone before checking.
        address = str(sockaddr[0]).split('%', 1)[0]
        try:
            addrs.append(ipaddress.ip_address(address))
        except ValueError as error:
            raise UnsafeURLError(
                f"URL hostname resolved to an invalid address: {address!r}", reason='unresolvable',
            ) from error
    return addrs


def safe_get(url, *, require_https=True, allow_private_ips=False, max_redirects=5, timeout=30, **kwargs):
    """
    GET a user-supplied URL, validating it and every redirect it follows.

    Redirects are followed by hand so that each Location is checked with
    ``validate_safe_url`` before it is requested; this keeps a redirect from
    reaching a plain-HTTP or internal address. ``require_https`` and
    ``allow_private_ips`` are passed to ``validate_safe_url`` for every hop.
    Any other keyword argument (``stream``, ``verify``...) goes to
    ``requests.get``; ``allow_redirects`` is always False. ``headers``,
    ``auth``, ``cookies`` and ``params`` are refused: they would be sent again
    on every hop, including to a different host after a redirect, where
    ``requests`` itself would drop the credentials.

    Raises UnsafeURLError if any URL fails validation or there are more than
    ``max_redirects`` redirects, and the requests exceptions for network
    errors. The caller checks the status of the returned response.
    """
    for name in ('headers', 'auth', 'cookies', 'params'):
        if name in kwargs:
            raise TypeError(f"safe_get() does not accept {name!r}: it would be re-sent on every redirect hop")

    for _ in range(max_redirects + 1):
        # Fetch the normalised URL that was checked, not the one passed in.
        url = validate_safe_url(url, require_https=require_https, allow_private_ips=allow_private_ips)
        response = requests.get(url, allow_redirects=False, timeout=timeout, **kwargs)
        if not response.is_redirect:
            return response
        location = response.headers['Location']
        response.close()
        # urljoin keeps an absolute Location as is, gives a "//host" one the
        # current scheme, and resolves a relative one against the current URL,
        # so every way of naming a new host goes through validate_safe_url.
        url = urljoin(url, location)

    raise UnsafeURLError(f"URL redirected more than {max_redirects} times", reason='redirects')


def quote_slashes(text):
    """
    Quote '/' characters so that they aren't visible to
    django's url quoting, unquoting, or url regex matching.

    Escapes '/'' to the sequence ';_', and ';' to the sequence
    ';;'. By making the escape sequence fixed length, and escaping
    identifier character ';', we are able to reverse the escaping.
    """
    return re.sub(r'[;/]', _quote_slashes, text)


def unquote_slashes(text):
    """
    Unquote slashes quoted by `quote_slashes`
    """
    return re.sub(r'(;;|;_)', _unquote_slashes, text)


def _quote_slashes(match):
    """
    Helper function for `quote_slashes`
    """
    matched = match.group(0)
    # We have to escape ';', because that is our
    # escape sequence identifier (otherwise, the escaping)
    # couldn't distinguish between us adding ';_' to the string
    # and ';_' appearing naturally in the string
    if matched == ';':
        return ';;'
    elif matched == '/':
        return ';_'
    else:
        return matched


def _unquote_slashes(match):
    """
    Helper function for `unquote_slashes`
    """
    matched = match.group(0)
    if matched == ';;':
        return ';'
    elif matched == ';_':
        return '/'
    else:
        return matched
