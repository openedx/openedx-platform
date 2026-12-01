"""
Utility functions for third_party_auth
"""

import datetime
import logging
from uuid import UUID

import dateutil.parser
import pytz
from django.conf import settings
from django.contrib.auth.models import User  # lint-amnesty, pylint: disable=imported-auth-user
from django.utils.timezone import now
from enterprise.models import EnterpriseCustomerIdentityProvider, EnterpriseCustomerUser
from lxml import etree
from onelogin.saml2.utils import OneLogin_Saml2_Utils
from requests import exceptions
from social_core.pipeline.social_auth import associate_by_email
from common.djangoapps.student.models import (
    email_exists_or_retired,
    username_exists_or_retired
)

from common.djangoapps.third_party_auth.models import OAuth2ProviderConfig, SAMLProviderData
from openedx.core.djangolib.markup import Text
from openedx.core.lib.url_utils import UnsafeURLError, safe_get, validate_safe_url

from . import provider

SAML_XML_NS = 'urn:oasis:names:tc:SAML:2.0:metadata'  # The SAML Metadata XML namespace

log = logging.getLogger(__name__)

# Key in a provider's ``other_settings`` JSON that tells us the provider only
# ever sends e-mail addresses it has verified, so an e-mail match may link an
# SSO identity to an existing account even without a verified-e-mail claim.
TRUST_EMAIL_FOR_LINKING_SETTING = 'TRUST_EMAIL_FOR_LINKING'

# Claims providers use to say the e-mail address they sent has been verified:
# ``email_verified`` is the OpenID Connect claim (Google, Apple, Okta, Auth0,
# Keycloak); ``verified_email`` is Google's older userinfo field.
#   OpenID Connect Core 1.0, Standard Claims:
#     https://openid.net/specs/openid-connect-core-1_0.html#StandardClaims
#   Google's ID token claims (its sample payload sends ``"email_verified": "true"``
#   as a string, which is why strings are accepted below):
#     https://developers.google.com/identity/openid-connect/openid-connect#obtainuserinfo
#   Google OAuth2 v2 userinfo ``verified_email``:
#     https://www.googleapis.com/discovery/v1/apis/oauth2/v2/rest
VERIFIED_EMAIL_CLAIMS = ('email_verified', 'verified_email')

# safe_get follows redirects itself so that it can validate each hop. This is
# the same number requests uses; it is more than any IdP needs, the point is
# only that there is a limit.
SAML_METADATA_MAX_REDIRECTS = 30


class MetadataParseError(Exception):
    """ An error occurred while parsing the SAML metadata from an IdP """
    pass  # lint-amnesty, pylint: disable=unnecessary-pass


class SAMLMetadataURLError(UnsafeURLError):
    """ A SAML metadata URL failed security validation """
    pass  # lint-amnesty, pylint: disable=unnecessary-pass


def _saml_metadata_url_error(error):
    """
    Wrap an UnsafeURLError from url_utils as a SAMLMetadataURLError that names the setting.
    """
    message = f"SAML metadata {error}"
    if error.reason == 'private':
        message += " Set SAML_METADATA_URL_ALLOW_PRIVATE_IPS = True in Django settings to allow this."
    return SAMLMetadataURLError(message, reason=error.reason)


def validate_saml_metadata_url(url):
    """
    Validate that a SAML metadata URL is safe to fetch.

    Enforces HTTPS and applies the checks in
    ``openedx.core.lib.url_utils.validate_safe_url``: loopback, link-local,
    reserved, unspecified, multicast and cloud metadata addresses are blocked,
    and hostnames are resolved and every address checked.

    Private IP ranges (RFC 1918: 10.x, 172.16.x, 192.168.x) are also blocked by
    default, since most Open edX deployments fetch SAML metadata from public IdPs.
    Operators running in a private network where the SAML IdP has a private IP can
    opt out by setting SAML_METADATA_URL_ALLOW_PRIVATE_IPS = True in Django settings.

    This only checks one URL. Use fetch_saml_metadata_response to fetch, which
    also checks every redirect.

    Raises SAMLMetadataURLError if the URL fails validation.
    """
    try:
        validate_safe_url(
            url,
            require_https=True,
            allow_private_ips=settings.SAML_METADATA_URL_ALLOW_PRIVATE_IPS,
        )
    except UnsafeURLError as error:
        raise _saml_metadata_url_error(error) from error


def fetch_saml_metadata_response(url):
    """
    Fetch a SAML metadata URL, validating it and every redirect it follows.

    Raises SAMLMetadataURLError if any URL fails validation or there are too
    many redirects, and the requests exceptions for network errors. The caller
    checks the status of the returned response.
    """
    try:
        return safe_get(
            url,
            require_https=True,
            allow_private_ips=settings.SAML_METADATA_URL_ALLOW_PRIVATE_IPS,
            max_redirects=SAML_METADATA_MAX_REDIRECTS,
            timeout=30,
            verify=True,
        )
    except UnsafeURLError as error:
        raise _saml_metadata_url_error(error) from error


def fetch_metadata_xml(url):
    """
    Fetches IDP metadata from provider url
    Returns: xml document
    """
    try:
        log.info("Fetching %s", url)
        # Validates the URL and every redirect. May raise SAMLMetadataURLError, SSLError or ConnectionError
        response = fetch_saml_metadata_response(url)
        response.raise_for_status()  # May raise an HTTPError

        try:
            parser = etree.XMLParser(remove_comments=True)
            xml = etree.fromstring(response.content, parser)
        except etree.XMLSyntaxError:  # lint-amnesty, pylint: disable=try-except-raise
            raise
        # TODO: Can use OneLogin_Saml2_Utils to validate signed XML if anyone is using that
        return xml
    except (exceptions.SSLError, exceptions.HTTPError, exceptions.RequestException,
            MetadataParseError, SAMLMetadataURLError) as error:
        # Catch and process exception in case of errors during fetching and processing saml metadata.
        # Here is a description of each exception.
        # SSLError is raised in case of errors caused by SSL (e.g. SSL cer verification failure etc.)
        # HTTPError is raised in case of unexpected status code (e.g. 500 error etc.)
        # RequestException is the base exception for any request related error that "requests" lib raises.
        # MetadataParseError is raised if there is error in the fetched meta data (e.g. missing @entityID etc.)
        # SAMLMetadataURLError is raised if the URL fails security validation.
        log.exception(str(error), exc_info=error)
        raise error
    except etree.XMLSyntaxError as error:
        log.exception(str(error), exc_info=error)
        raise error


def parse_metadata_xml(xml, entity_id):
    """
    Given an XML document containing SAML 2.0 metadata, parse it and return a tuple of
    (public_key, sso_url, expires_at) for the specified entityID.

    Raises MetadataParseError if anything is wrong.
    """

    if xml.tag == etree.QName(SAML_XML_NS, 'EntityDescriptor'):
        entity_desc = xml
    else:
        if xml.tag != etree.QName(SAML_XML_NS, 'EntitiesDescriptor'):
            raise MetadataParseError(Text("Expected root element to be <EntitiesDescriptor>, not {}").format(xml.tag))
        entity_desc = xml.find(
            ".//{}[@entityID='{}']".format(etree.QName(SAML_XML_NS, 'EntityDescriptor'), entity_id)
        )
        if entity_desc is None:
            raise MetadataParseError(f"Can't find EntityDescriptor for entityID {entity_id}")

    expires_at = None
    if "validUntil" in xml.attrib:
        expires_at = dateutil.parser.parse(xml.attrib["validUntil"])
    if "cacheDuration" in xml.attrib:
        cache_expires = OneLogin_Saml2_Utils.parse_duration(xml.attrib["cacheDuration"])
        cache_expires = datetime.datetime.fromtimestamp(cache_expires, tz=pytz.utc)
        if expires_at is None or cache_expires < expires_at:
            expires_at = cache_expires

    sso_desc = entity_desc.find(etree.QName(SAML_XML_NS, "IDPSSODescriptor"))
    if sso_desc is None:
        raise MetadataParseError("IDPSSODescriptor missing")
    if 'urn:oasis:names:tc:SAML:2.0:protocol' not in sso_desc.get("protocolSupportEnumeration"):
        raise MetadataParseError("This IdP does not support SAML 2.0")

    # Now we just need to get the public_key and sso_url
    # We want the use='signing' cert, not the 'encryption' one
    # There may be multiple signing certs returned by the server so create one record per signing cert found.
    certs = sso_desc.findall("./{}[@use='signing']//{}".format(
        etree.QName(SAML_XML_NS, "KeyDescriptor"), "{http://www.w3.org/2000/09/xmldsig#}X509Certificate"
    ))

    if not certs:
        # it's possible that there is just one keyDescription with no use attribute
        # that is a shortcut for both signing and encryption combined. So we can use that as fallback.
        certs = sso_desc.findall("./{}//{}".format(
            etree.QName(SAML_XML_NS, "KeyDescriptor"), "{http://www.w3.org/2000/09/xmldsig#}X509Certificate"
        ))
        if not certs:
            raise MetadataParseError("Public Key missing. Expected an <X509Certificate>")

    public_keys = []
    for key in certs:
        public_keys.append(key.text.replace(" ", ""))

    binding_elements = sso_desc.iterfind("./{}".format(etree.QName(SAML_XML_NS, "SingleSignOnService")))
    sso_bindings = {element.get('Binding'): element.get('Location') for element in binding_elements}
    try:
        # The only binding supported by python-saml and python-social-auth is HTTP-Redirect:
        sso_url = sso_bindings['urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect']
    except KeyError:
        raise MetadataParseError("Unable to find SSO URL with HTTP-Redirect binding.")  # lint-amnesty, pylint: disable=raise-missing-from
    return public_keys, sso_url, expires_at


def user_exists(details):
    """
    Return True if user with given details exist in the system.

    Arguments:
        details (dict): dictionary containing user infor like email, username etc.

    Returns:
        (bool): True if user with given details exists, `False` otherwise.
    """
    email = details.get('email')
    username = details.get('username')
    if email:
        return email_exists_or_retired(email)
    elif username:
        # username__iexact preserves the original case insensitivity
        return User.objects.filter(username__iexact=username).exists() or username_exists_or_retired(username)

    return False


def get_user_from_email(details):
    """
    Return user with given details exist in the system.∂i

    Arguments:
        details (dict): dictionary containing user email.

    Returns:
        User: if user with given details exists, None otherwise.
    """
    email = details.get('email')
    if email:
        return User.objects.filter(email=email).first()

    return None


def create_or_update_bulk_saml_provider_data(entity_id, public_keys, sso_url, expires_at):
    """
    Method to bulk update or create provider data entries
    """
    fetched_at = now()
    new_records_created = False
    # Create a data record for each of the public keys provided
    for key in public_keys:
        existing_data_objects = SAMLProviderData.objects.filter(public_key=key, entity_id=entity_id)
        if len(existing_data_objects) > 1:
            for obj in existing_data_objects:
                obj.sso_url = sso_url
                obj.expires_at = expires_at
                obj.fetched_at = fetched_at
            SAMLProviderData.objects.bulk_update(existing_data_objects, ['sso_url', 'expires_at', 'fetched_at'])
            return True
        else:
            _, created = SAMLProviderData.objects.update_or_create(
                public_key=key, entity_id=entity_id,
                defaults={'sso_url': sso_url, 'expires_at': expires_at, 'fetched_at': fetched_at},
            )
        if created:
            new_records_created = True

    return new_records_created


def convert_saml_slug_provider_id(provider):  # lint-amnesty, pylint: disable=redefined-outer-name
    """
    Provider id is stored with the backend type prefixed to it (ie "saml-")
    Slug is stored without this prefix.
    This just converts between them whenever you expect the opposite of what you currently have.

    Arguments:
        provider (string): provider_id or slug

    Returns:
        (string): Opposite of what you inputted (slug -> provider_id; provider_id -> slug)
    """
    if provider.startswith('saml-'):
        return provider[5:]
    else:
        return 'saml-' + provider


def validate_uuid4_string(uuid_string):
    """
    Returns True if valid uuid4 string, or False
    """
    try:
        UUID(uuid_string, version=4)
    except ValueError:
        return False
    return True


def is_saml_provider(backend, kwargs):
    """ Verify that the third party provider uses SAML """
    current_provider = provider.Registry.get_from_pipeline({'backend': backend, 'kwargs': kwargs})
    saml_providers_list = list(provider.Registry.get_enabled_by_backend_name('tpa-saml'))
    return (current_provider and
            current_provider.slug in [saml_provider.slug for saml_provider in saml_providers_list]), current_provider


def is_enterprise_customer_user(provider_id, user):
    """ Verify that the user linked to enterprise customer of current identity provider"""
    enterprise_idp = EnterpriseCustomerIdentityProvider.objects.get(provider_id=provider_id)

    return EnterpriseCustomerUser.objects.filter(enterprise_customer=enterprise_idp.enterprise_customer,
                                                 user_id=user.id).exists()


def is_oauth_provider(backend_name, **kwargs):
    """
    Verify that the third party provider uses oauth
    """
    current_provider = provider.Registry.get_from_pipeline({'backend': backend_name, 'kwargs': kwargs})
    if current_provider:
        return current_provider.provider_id.startswith(OAuth2ProviderConfig.prefix)

    return False


def _is_true(value):
    """ True for a boolean True or the string "true" (any case). """
    return value is True or (isinstance(value, str) and value.lower() == 'true')


def email_verified_claim(response):
    """
    Return what the provider's response says about the e-mail address it sent.

    True if a verified-e-mail claim says it is verified, False if a claim is present
    and says anything else (an explicit "not verified" always wins over another
    claim saying verified), None if the response carries no such claim.  The claim
    can arrive as the string "true" rather than a boolean (Google's documented ID
    token sample does this).
    """
    if not isinstance(response, dict):
        return None
    values = [response[claim] for claim in VERIFIED_EMAIL_CLAIMS if claim in response]
    if not values:
        return None
    return all(_is_true(value) for value in values)


def is_email_verified_by_provider(response):
    """
    Return True if the provider's response says the e-mail address it sent is verified.
    """
    return email_verified_claim(response) is True


def provider_trusts_email_for_linking(current_provider):
    """
    Return True if the operator marked this provider as one whose e-mail addresses can be trusted for linking.

    Set with ``{"TRUST_EMAIL_FOR_LINKING": true}`` in the provider configuration's
    "Other settings" JSON.  Only use it for an identity provider that verifies, or
    tightly controls, the e-mail addresses it sends.  It applies only when the
    provider sends no verified-e-mail claim; an explicit "not verified" about the
    address being matched is refused.
    """
    if current_provider is None:
        return False
    try:
        return _is_true(current_provider.get_setting(TRUST_EMAIL_FOR_LINKING_SETTING))
    except (KeyError, AttributeError):
        return False


def get_associated_user_by_email_response_for_saml(backend, details, user, *args, **kwargs):
    """
    Gets the user associated by the `associate_by_email` social auth method, for the
    enterprise SAML step only.

    This keeps the SAML step's linking as it was: SAML assertions carry no
    verified-e-mail claim, and the step already limits linking to learners of the
    enterprise customer tied to the identity provider.  On master this step lives in
    edx-enterprise and links the same way.
    """
    association_response = associate_by_email(backend, details, user, *args, **kwargs)

    if (
        association_response and
        association_response.get('user')
    ):
        # Only return the user matched by email if their email has been activated.
        # Otherwise, an illegitimate user can create an account with another user's
        # email address and the legitimate user would now login to the illegitimate
        # account.
        return (association_response, association_response['user'].is_active)

    return (None, False)


def get_associated_user_by_email_response(backend, details, user, *args, **kwargs):
    """
    Gets the user associated by the `associate_by_email` social auth method.

    An SSO identity is only linked to an existing account by e-mail when the
    provider says the address is verified, or sends no verified-e-mail claim and
    the operator has marked the provider as trusted for linking.  This helper never
    links staff or superuser accounts; they link by signing in with their password
    once.  (The enterprise SAML step in edx-enterprise does its own linking.)

    Returns a tuple of the association response (or None) and whether it may be used.
    """
    # Nothing to link: the pipeline already has a user, or there is no e-mail to match.
    if user or not (details or {}).get('email'):
        return (None, False)

    current_provider = provider.Registry.get_from_pipeline({'backend': backend.name, 'kwargs': kwargs})
    provider_name = current_provider.provider_id if current_provider else backend.name

    # Only trust the e-mail if the provider says it verified it, or it sends no claim
    # and the operator has vouched for the provider.  An explicit "not verified" about
    # the address being matched is never overridden.
    response = kwargs.get('response')
    claim = email_verified_claim(response)
    # The claim is about the response's own ``email``; it says nothing about an
    # address the backend took from another field (eg. identityserver3's
    # ``email_claim_key``), so such a match is treated as if there were no claim.
    response_email = response.get('email') if isinstance(response, dict) else None
    if claim is not None and (
        not isinstance(response_email, str) or response_email.lower() != details['email'].lower()
    ):
        claim = None
    if not (claim is True or (claim is None and provider_trusts_email_for_linking(current_provider))):
        log.info(
            '[THIRD_PARTY_AUTH] Not linking by e-mail: provider %s did not say the e-mail is verified '
            '(claim: %s, %s: %s).',
            provider_name, claim, TRUST_EMAIL_FOR_LINKING_SETTING, provider_trusts_email_for_linking(current_provider),
        )
        return (None, False)

    # None when the pipeline already has a user, the provider sent no e-mail,
    # or no account has that e-mail.  Raises if several accounts share it.
    association_response = associate_by_email(backend, details, user, *args, **kwargs)

    # No account to link: nothing matched, or the pipeline already had a user.
    if not (association_response and association_response.get('user')):
        return (None, False)

    matched_user = association_response['user']

    # Only return the user matched by email if their email has been activated.
    # Otherwise, an illegitimate user can create an account with another user's
    # email address and the legitimate user would now login to the illegitimate
    # account.
    if not matched_user.is_active:
        return (None, False)

    # Never auto link the accounts that run the instance by e-mail alone.
    if matched_user.is_staff or matched_user.is_superuser:
        log.info(
            '[THIRD_PARTY_AUTH] Not linking by e-mail: matched account %s is staff or superuser; it must sign in '
            'with its password to link provider %s.', matched_user.id, provider_name,
        )
        return (None, False)

    return (association_response, True)
