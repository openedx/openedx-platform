"""
Tests for third_party_auth utility functions.
"""

import io
import json
import socket
from unittest import mock
from unittest.mock import MagicMock

import ddt
import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import override_settings
from django.test.client import RequestFactory
from lxml import etree
from requests.models import Response
from social_django import utils as social_utils

from common.djangoapps.student.tests.factories import UserFactory
from common.djangoapps.third_party_auth.models import SAMLProviderData
from common.djangoapps.third_party_auth.tests.testutil import TestCase, mock_saml_metadata_dns
from common.djangoapps.third_party_auth.utils import (
    SAML_METADATA_MAX_REDIRECTS,
    SAMLMetadataURLError,
    create_or_update_bulk_saml_provider_data,
    email_verified_claim,
    fetch_saml_metadata_response,
    get_associated_user_by_email_response,
    get_user_from_email,
    is_email_verified_by_provider,
    is_enterprise_customer_user,
    is_oauth_provider,
    parse_metadata_xml,
    provider_trusts_email_for_linking,
    user_exists,
    validate_saml_metadata_url,
)
from openedx.core.djangolib.testing.utils import skip_unless_lms
from openedx.features.enterprise_support.tests.factories import (
    EnterpriseCustomerIdentityProviderFactory,
    EnterpriseCustomerUserFactory,
)


@ddt.ddt
@skip_unless_lms
class TestUtils(TestCase):
    """
    Test the utility functions.
    """

    def test_user_exists(self):
        """
        Verify that user_exists function returns correct response.
        """
        # Create users from factory
        UserFactory(username='test_user', email='test_user@example.com')
        assert user_exists({'username': 'test_user', 'email': 'test_user@example.com'})
        assert user_exists({'username': 'test_user'})
        assert user_exists({'email': 'test_user@example.com'})
        assert not user_exists({'username': 'invalid_user'})
        assert user_exists({'username': 'TesT_User'})

    def test_get_user(self):
        """
        Match the email and return user if exists.
        """
        # Create users from factory
        UserFactory(username='test_user', email='test_user@example.com')
        assert get_user_from_email({'email': 'test_user@example.com'})
        assert not get_user_from_email({'email': 'invalid@example.com'})

    def test_is_enterprise_customer_user(self):
        """
        Verify that if user is an enterprise learner.
        """
        # Create users from factory

        user = UserFactory(username='test_user', email='test_user@example.com')
        other_user = UserFactory(username='other_user', email='other_user@example.com')
        customer_idp = EnterpriseCustomerIdentityProviderFactory.create(
            provider_id='the-provider',
        )
        customer = customer_idp.enterprise_customer
        EnterpriseCustomerUserFactory.create(
            enterprise_customer=customer,
            user_id=user.id,
        )

        assert is_enterprise_customer_user('the-provider', user)
        assert not is_enterprise_customer_user('the-provider', other_user)

    @ddt.data(
        ('saml-farkle', False),
        ('oa2-fergus', True),
        ('oa2-felicia', True),
    )
    @ddt.unpack
    def test_is_oauth_provider(self, provider_id, oauth_provider):
        """
        Tests if the backend name is that of an auth provider or not
        """
        with mock.patch(
            'common.djangoapps.third_party_auth.utils.provider.Registry.get_from_pipeline'
        ) as get_from_pipeline:
            get_from_pipeline.return_value.provider_id = provider_id

            self.assertEqual(is_oauth_provider('backend_name'), oauth_provider)  # noqa: PT009

    def _associate(self, matched_user, response=None, trusted=False):
        """
        Run get_associated_user_by_email_response for a Google login asserting
        ``matched_user``'s e-mail (or one no account has), with ``response`` as the
        provider response and the provider marked trusted for linking or not.  A
        dict ``response`` carries the asserted e-mail as ``email`` unless it sets
        its own, as a provider's response does.

        Nothing is mocked: the provider configuration, the registry lookup, the
        backend and python-social-auth's associate_by_email are all real.
        """
        self.configure_google_provider(
            enabled=True, visible=True, key='google_oauth2_key', secret='google_oauth2_secret',
            other_settings=json.dumps({'TRUST_EMAIL_FOR_LINKING': True}) if trusted else '',
        )
        request = RequestFactory().get('/')
        SessionMiddleware(get_response=lambda request: None).process_request(request)
        strategy = social_utils.load_strategy(request)
        backend = social_utils.load_backend(strategy, 'google-oauth2', redirect_uri=None)
        email = matched_user.email if matched_user else 'nobody@example.com'
        if isinstance(response, dict):
            response = {'email': email, **response}
        return get_associated_user_by_email_response(
            backend, {'email': email}, None, response=response,
        )

    @staticmethod
    def _account(is_active=True, is_staff=False, is_superuser=False):
        return UserFactory(is_active=is_active, is_staff=is_staff, is_superuser=is_superuser)

    @ddt.data(
        {'email_verified': True},
        {'email_verified': 'true'},
        {'email_verified': 'True'},
        {'verified_email': True},
    )
    def test_links_when_provider_verified_email(self, response):
        account = self._account()
        association_response, usable = self._associate(account, response=response)
        assert usable is True
        assert association_response['user'] == account

    @ddt.data(
        None,
        {},
        {'email_verified': False},
        {'email_verified': 'false'},
        {'verified_email': False},
        {'email_verified': 1},
    )
    def test_does_not_link_unverified_email(self, response):
        assert self._associate(self._account(), response=response) == (None, False)

    @ddt.data(
        {'email_verified': False},
        {'email_verified': 'false'},
        {'verified_email': False},
    )
    def test_trusted_provider_does_not_override_explicit_not_verified(self, response):
        assert self._associate(self._account(), response=response, trusted=True) == (None, False)

    @ddt.data(
        {'email_verified': True, 'verified_email': False},
        {'email_verified': 'false', 'verified_email': True},
    )
    def test_conflicting_claims_do_not_link(self, response):
        assert self._associate(self._account(), response=response) == (None, False)

    @ddt.data(
        (None, None),
        ({}, None),
        ({'email_verified': True}, True),
        ({'email_verified': 'TRUE'}, True),
        ({'email_verified': False}, False),
        ({'email_verified': 1}, False),
        ({'email_verified': True, 'verified_email': False}, False),
    )
    @ddt.unpack
    def test_email_verified_claim(self, response, expected):
        assert email_verified_claim(response) is expected

    def test_no_lookup_when_pipeline_already_has_a_user(self):
        backend = MagicMock()
        backend.name = 'test-backend'
        with mock.patch(
            'common.djangoapps.third_party_auth.utils.provider.Registry.get_from_pipeline',
        ) as get_from_pipeline, mock.patch(
            'common.djangoapps.third_party_auth.utils.associate_by_email',
        ) as associate:
            result = get_associated_user_by_email_response(
                backend=backend, details={'email': 'someone@example.com'}, user=self._account(),
                response={'email_verified': True},
            )
        assert result == (None, False)
        get_from_pipeline.assert_not_called()
        associate.assert_not_called()

    @ddt.data(
        {'email_verified': True, 'email': 'attacker@example.org'},
        {'verified_email': True, 'email': 'attacker@example.org'},
        {'email_verified': True},
    )
    def test_claim_about_another_address_does_not_link(self, response):
        """
        The claim describes the response's own ``email``.  When the backend matched
        on an address from another field, the claim does not vouch for it.
        """
        account = self._account()
        if 'email' not in response:
            response = {**response, 'email': None}
        assert self._associate(account, response=response) == (None, False)

    @ddt.data(
        {'email_verified': True, 'email': 'attacker@example.org'},
        {'email_verified': False, 'email': 'attacker@example.org'},
    )
    def test_trusted_provider_decides_when_claim_is_about_another_address(self, response):
        account = self._account()
        association_response, usable = self._associate(account, response=response, trusted=True)
        assert usable is True
        assert association_response['user'] == account

    def test_claim_matches_address_case_insensitively(self):
        account = self._account()
        response = {'email_verified': True, 'email': account.email.upper()}
        association_response, usable = self._associate(account, response=response)
        assert usable is True
        assert association_response['user'] == account

    def test_trusted_provider_links_without_claim(self):
        account = self._account()
        association_response, usable = self._associate(account, response={}, trusted=True)
        assert usable is True
        assert association_response['user'] == account

    @ddt.data(
        {'is_staff': True},
        {'is_superuser': True},
    )
    def test_never_links_staff_or_superuser(self, flags):
        account = self._account(**flags)
        assert self._associate(account, response={'email_verified': True}) == (None, False)
        assert self._associate(account, response={'email_verified': True}, trusted=True) == (None, False)

    def test_never_links_inactive_account(self):
        account = self._account(is_active=False)
        assert self._associate(account, response={'email_verified': True}) == (None, False)

    def test_no_match(self):
        assert self._associate(None, response={'email_verified': True}) == (None, False)

    @ddt.data(
        (True, True),
        ('true', True),
        ('True', True),
        (False, False),
        ('yes', False),
    )
    @ddt.unpack
    def test_provider_trusts_email_for_linking(self, value, expected):
        current_provider = self.configure_google_provider(
            enabled=True, other_settings=json.dumps({'TRUST_EMAIL_FOR_LINKING': value}),
        )
        assert provider_trusts_email_for_linking(current_provider) is expected

    @ddt.data('', '{}', '{"OTHER_SETTING": 1}')
    def test_provider_trust_defaults_off(self, other_settings):
        current_provider = self.configure_google_provider(enabled=True, other_settings=other_settings)
        assert provider_trusts_email_for_linking(current_provider) is False

    def test_no_provider_is_not_trusted(self):
        assert provider_trusts_email_for_linking(None) is False

    def test_no_email_in_details_does_not_link(self):
        account = self._account()
        self.configure_google_provider(enabled=True, visible=True, key='k', secret='s')
        request = RequestFactory().get('/')
        SessionMiddleware(get_response=lambda request: None).process_request(request)
        backend = social_utils.load_backend(social_utils.load_strategy(request), 'google-oauth2', redirect_uri=None)
        assert get_associated_user_by_email_response(
            backend, {'email': ''}, None, response={'email_verified': True},
        ) == (None, False)
        assert account.social_auth.count() == 0

    def test_is_email_verified_by_provider_ignores_non_dict(self):
        assert is_email_verified_by_provider('email_verified') is False

    def test_parse_metadata_uses_signing_cert(self):
        entity_id = 'http://testid'
        parser = etree.XMLParser(remove_comments=True)
        xml_text = '''<?xml version="1.0"?>
            <md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="http://testid">
                <md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
                    <md:KeyDescriptor use="signing">
                        <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                            <ds:X509Data>
                            <ds:X509Certificate>abc+hkIuUktxkg=</ds:X509Certificate>
                            </ds:X509Data>
                        </ds:KeyInfo>
                    </md:KeyDescriptor>
                    <md:KeyDescriptor use="encryption">
                        <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                            <ds:X509Data>
                            <ds:X509Certificate>blachabc+hkIuUktxkg=blaal;skdjf;ksd</ds:X509Certificate>
                            </ds:X509Data>
                        </ds:KeyInfo>
                    </md:KeyDescriptor>
                    <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="https://idp/SSOService.php"/>
                </md:IDPSSODescriptor>
            </md:EntityDescriptor>
        '''
        xml = etree.fromstring(xml_text, parser)
        public_keys, sso_url, _ = parse_metadata_xml(xml, entity_id)
        assert public_keys == ['abc+hkIuUktxkg=']
        assert sso_url == 'https://idp/SSOService.php'

    def test_parse_metadata_uses_multiple_signing_cert(self):
        entity_id = 'http://testid'
        parser = etree.XMLParser(remove_comments=True)
        xml_text = '''<?xml version="1.0"?>
            <md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="http://testid">
                <md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
                    <md:KeyDescriptor use="signing">
                        <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                            <ds:X509Data>
                            <ds:X509Certificate>abc+hkIuUktxkg=</ds:X509Certificate>
                            </ds:X509Data>
                        </ds:KeyInfo>
                    </md:KeyDescriptor>
                    <md:KeyDescriptor use="signing">
                        <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                            <ds:X509Data>
                            <ds:X509Certificate>xyz+ayylmao=</ds:X509Certificate>
                            </ds:X509Data>
                        </ds:KeyInfo>
                    </md:KeyDescriptor>
                    <md:KeyDescriptor use="encryption">
                        <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                            <ds:X509Data>
                            <ds:X509Certificate>blachabc+hkIuUktxkg=blaal;skdjf;ksd</ds:X509Certificate>
                            </ds:X509Data>
                        </ds:KeyInfo>
                    </md:KeyDescriptor>
                    <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="https://idp/SSOService.php"/>
                </md:IDPSSODescriptor>
            </md:EntityDescriptor>
        '''
        xml = etree.fromstring(xml_text, parser)
        public_keys, sso_url, _ = parse_metadata_xml(xml, entity_id)
        assert public_keys == ['abc+hkIuUktxkg=', 'xyz+ayylmao=']
        assert sso_url == 'https://idp/SSOService.php'

    def test_parse_metadata_with_use_attribute_missing(self):
        entity_id = 'http://testid'
        parser = etree.XMLParser(remove_comments=True)
        xml_text = '''<?xml version="1.0"?>
            <md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="http://testid">
                <md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
                    <md:KeyDescriptor>
                        <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
                            <ds:X509Data>
                            <ds:X509Certificate>abc+hkIuUktxkg=</ds:X509Certificate>
                            </ds:X509Data>
                        </ds:KeyInfo>
                    </md:KeyDescriptor>
                    <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="https://idp/SSOService.php"/>
                </md:IDPSSODescriptor>
            </md:EntityDescriptor>
        '''
        xml = etree.fromstring(xml_text, parser)
        public_keys, sso_url, _ = parse_metadata_xml(xml, entity_id)
        assert public_keys == ['abc+hkIuUktxkg=']
        assert sso_url == 'https://idp/SSOService.php'


@skip_unless_lms
class TestCreateOrUpdateBulkSAMLProviderData(TestCase):
    """Tests for create_or_update_bulk_saml_provider_data."""

    def test_creates_new_record(self):
        result = create_or_update_bulk_saml_provider_data(
            'http://entity1', ['pubkey1'],
            'https://sso.example.com', None,
        )
        assert result is True
        assert SAMLProviderData.objects.filter(
            entity_id='http://entity1', public_key='pubkey1',
        ).exists()

    def test_updates_existing_record(self):
        create_or_update_bulk_saml_provider_data(
            'http://entity1', ['pubkey1'],
            'https://sso.example.com', None,
        )
        result = create_or_update_bulk_saml_provider_data(
            'http://entity1', ['pubkey1'],
            'https://sso2.example.com', None,
        )
        assert result is False
        data = SAMLProviderData.objects.get(
            entity_id='http://entity1', public_key='pubkey1',
        )
        assert data.sso_url == 'https://sso2.example.com'

    def test_bulk_updates_multiple_existing(self):
        from django.utils.timezone import now
        SAMLProviderData.objects.create(
            entity_id='http://entity1',
            public_key='pubkey1',
            sso_url='https://old.example.com',
            fetched_at=now(),
        )
        SAMLProviderData.objects.create(
            entity_id='http://entity1',
            public_key='pubkey1',
            sso_url='https://old.example.com',
            fetched_at=now(),
        )
        result = create_or_update_bulk_saml_provider_data(
            'http://entity1', ['pubkey1'],
            'https://new.example.com', None,
        )
        assert result is True
        qs = SAMLProviderData.objects.filter(
            entity_id='http://entity1', public_key='pubkey1',
        )
        for obj in qs:
            assert obj.sso_url == 'https://new.example.com'

    def test_multiple_keys(self):
        result = create_or_update_bulk_saml_provider_data(
            'http://entity1', ['key1', 'key2'],
            'https://sso.example.com', None,
        )
        assert result is True
        count = SAMLProviderData.objects.filter(
            entity_id='http://entity1',
        ).count()
        assert count == 2


@ddt.ddt
@skip_unless_lms
class TestValidateSAMLMetadataURL(TestCase):
    """Tests for validate_saml_metadata_url."""

    @ddt.data(
        'https://idp.example.com/metadata',
        'https://1.1.1.1/metadata',
    )
    def test_valid_urls_pass(self, url):
        with mock_saml_metadata_dns():
            validate_saml_metadata_url(url)  # should not raise

    @ddt.data(
        ('http://idp.example.com/metadata', 'must use HTTPS'),
        ('ftp://idp.example.com/metadata', 'must use HTTPS'),
        ('https://', 'No host'),
    )
    @ddt.unpack
    def test_invalid_scheme_or_missing_hostname(self, url, expected_fragment):
        with pytest.raises(SAMLMetadataURLError, match=expected_fragment):
            validate_saml_metadata_url(url)

    @ddt.data(
        'https://127.0.0.1/metadata',       # IPv4 loopback
        'https://[::1]/metadata',            # IPv6 loopback
        'https://169.254.169.254/latest',    # AWS metadata endpoint
        'https://169.254.0.1/metadata',      # other link-local
        'https://[fe80::1]/metadata',        # IPv6 link-local
        'https://240.0.0.1/metadata',        # reserved (Class E)
    )
    def test_always_blocked_regardless_of_setting(self, url):
        for allow_private in (False, True):
            with override_settings(SAML_METADATA_URL_ALLOW_PRIVATE_IPS=allow_private):
                with pytest.raises(SAMLMetadataURLError):
                    validate_saml_metadata_url(url)

    @ddt.data(
        'https://10.0.0.1/metadata',
        'https://172.16.0.1/metadata',
        'https://192.168.1.1/metadata',
        'https://[fc00::1]/metadata',        # IPv6 unique local
    )
    def test_private_ip_blocked_by_default(self, url):
        with pytest.raises(SAMLMetadataURLError):
            validate_saml_metadata_url(url)

    @ddt.data(
        'https://10.0.0.1/metadata',
        'https://172.16.0.1/metadata',
        'https://192.168.1.1/metadata',
        'https://[fc00::1]/metadata',        # IPv6 unique local
    )
    @override_settings(SAML_METADATA_URL_ALLOW_PRIVATE_IPS=True)
    def test_private_ip_allowed_when_setting_enabled(self, url):
        validate_saml_metadata_url(url)  # should not raise

    @ddt.data(
        'https://0.0.0.0/metadata',                    # unspecified
        'https://224.0.0.1/metadata',                  # multicast
        'https://100.100.100.200/metadata',            # shared address space (Alibaba Cloud metadata)
        'https://[fd00:ec2::254]/metadata',            # AWS metadata endpoint over IPv6
        'https://[::ffff:169.254.169.254]/metadata',   # IPv4-mapped AWS metadata endpoint
    )
    def test_more_ip_literals_always_blocked(self, url):
        for allow_private in (False, True):
            with override_settings(SAML_METADATA_URL_ALLOW_PRIVATE_IPS=allow_private):
                with pytest.raises(SAMLMetadataURLError):
                    validate_saml_metadata_url(url)

    @ddt.data(
        '169.254.169.254',
        '127.0.0.1',
        '::1',
        'fd00:ec2::254',
        '0.0.0.0',
        '100.100.100.200',
        '::ffff:169.254.169.254',
        'fe80::1%eth0',
    )
    def test_hostname_resolving_to_forbidden_address_blocked(self, address):
        for allow_private in (False, True):
            with override_settings(SAML_METADATA_URL_ALLOW_PRIVATE_IPS=allow_private):
                with mock_saml_metadata_dns(address):
                    with pytest.raises(SAMLMetadataURLError, match='forbidden|publicly routable'):
                        validate_saml_metadata_url('https://idp.example.com/metadata')

    @ddt.data('10.0.0.5', '192.168.1.1', 'fc00::1')
    def test_hostname_resolving_to_private_address(self, address):
        with mock_saml_metadata_dns(address):
            with pytest.raises(SAMLMetadataURLError, match='private IP address') as excinfo:
                validate_saml_metadata_url('https://idp.example.com/metadata')
            assert excinfo.value.reason == 'private'
            assert 'Set SAML_METADATA_URL_ALLOW_PRIVATE_IPS = True' in str(excinfo.value)
            with override_settings(SAML_METADATA_URL_ALLOW_PRIVATE_IPS=True):
                validate_saml_metadata_url('https://idp.example.com/metadata')  # should not raise

    def test_every_resolved_address_is_checked(self):
        with mock_saml_metadata_dns('93.184.215.14', '169.254.169.254'):
            with pytest.raises(SAMLMetadataURLError, match='forbidden'):
                validate_saml_metadata_url('https://idp.example.com/metadata')

    def test_unresolvable_hostname_blocked(self):
        with mock.patch(
            'openedx.core.lib.url_utils.getaddrinfo',
            side_effect=socket.gaierror('Name or service not known'),
        ):
            with pytest.raises(SAMLMetadataURLError, match='could not be resolved'):
                validate_saml_metadata_url('https://idp.example.com/metadata')


def _metadata_response(status_code=200, location=None):
    """Build a requests Response, optionally redirecting to `location`."""
    response = Response()
    response.status_code = status_code
    response._content = b'<EntityDescriptor/>'  # pylint: disable=protected-access
    response.raw = io.BytesIO()
    if location is not None:
        response.headers['Location'] = location
    return response


@skip_unless_lms
@mock.patch('openedx.core.lib.url_utils.requests.get')
class TestFetchSAMLMetadataResponse(TestCase):
    """Tests for fetch_saml_metadata_response."""

    def setUp(self):
        super().setUp()
        dns_patch = mock_saml_metadata_dns()
        dns_patch.start()
        self.addCleanup(dns_patch.stop)

    def test_returns_response_without_following_redirects_itself(self, mock_get):
        mock_get.return_value = _metadata_response()
        response = fetch_saml_metadata_response('https://idp.example.com/metadata')
        assert response.status_code == 200
        mock_get.assert_called_once_with(
            'https://idp.example.com/metadata', verify=True, timeout=30, allow_redirects=False,
        )

    def test_follows_valid_redirects(self, mock_get):
        mock_get.side_effect = [
            _metadata_response(302, '/v2/metadata'),
            _metadata_response(301, 'https://cdn.example.com/metadata.xml'),
            _metadata_response(),
        ]
        response = fetch_saml_metadata_response('https://idp.example.com/metadata')
        assert response.status_code == 200
        assert [call.args[0] for call in mock_get.call_args_list] == [
            'https://idp.example.com/metadata',
            'https://idp.example.com/v2/metadata',
            'https://cdn.example.com/metadata.xml',
        ]

    def test_redirect_to_unsafe_url_is_not_fetched(self, mock_get):
        for location in (
            'http://169.254.169.254/latest/meta-data/',
            'http://internal.example.com/',
            'https://169.254.169.254/latest/meta-data/',
            '//169.254.169.254/latest/meta-data/',
            'https://10.0.0.5/admin',
        ):
            mock_get.reset_mock()
            mock_get.side_effect = [_metadata_response(302, location)]
            with pytest.raises(SAMLMetadataURLError):
                fetch_saml_metadata_response('https://idp.example.com/metadata')
            assert mock_get.call_count == 1

    def test_redirect_to_hostname_resolving_to_internal_address_is_not_fetched(self, mock_get):
        mock_get.side_effect = [_metadata_response(302, 'https://imds.example.com/latest/meta-data/')]
        addresses = {'idp.example.com': '93.184.215.14', 'imds.example.com': '169.254.169.254'}

        def fake_getaddrinfo(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (addresses[host], port))]

        with mock.patch('openedx.core.lib.url_utils.getaddrinfo', side_effect=fake_getaddrinfo):
            with pytest.raises(SAMLMetadataURLError, match='forbidden'):
                fetch_saml_metadata_response('https://idp.example.com/metadata')
        assert mock_get.call_count == 1

    def test_too_many_redirects(self, mock_get):
        mock_get.side_effect = [
            _metadata_response(302, f'https://idp.example.com/{hop}') for hop in range(SAML_METADATA_MAX_REDIRECTS + 1)
        ]
        with pytest.raises(SAMLMetadataURLError, match='redirected more than'):
            fetch_saml_metadata_response('https://idp.example.com/metadata')
        assert mock_get.call_count == SAML_METADATA_MAX_REDIRECTS + 1
