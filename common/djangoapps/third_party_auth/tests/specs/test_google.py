"""Integration tests for Google providers."""


import base64
import hashlib
import hmac
import json
from unittest.mock import patch

from django.conf import settings
from django.urls import reverse
from social_core.exceptions import AuthException
from social_django.models import UserSocialAuth

from common.djangoapps.student.tests.factories import UserFactory
from common.djangoapps.third_party_auth import pipeline
from common.djangoapps.third_party_auth.tests import testutil
from common.djangoapps.third_party_auth.tests.specs import base
from openedx.core.djangolib.testing.utils import skip_unless_lms


class GoogleOauth2IntegrationTest(base.Oauth2IntegrationTest):  # lint-amnesty, pylint: disable=test-inherits-tests
    """Integration tests for provider.GoogleOauth2."""

    PROVIDER_NAME = "google"
    PROVIDER_BACKEND = "google-oauth2"
    PROVIDER_ID = "oa2-google-oauth2"

    def setUp(self):
        super().setUp()
        self.provider = self.configure_google_provider(
            enabled=True,
            visible=True,
            key='google_oauth2_key',
            secret='google_oauth2_secret',
        )

    TOKEN_RESPONSE_DATA = {
        'access_token': 'access_token_value',
        'expires_in': 'expires_in_value',
        'id_token': 'id_token_value',
        'token_type': 'token_type_value',
    }
    USER_RESPONSE_DATA = {
        'email': 'user@email.com',
        'family_name': 'family_name_value',
        'given_name': 'given_name_value',
        'id': 'id_value',
        'link': 'link_value',
        'locale': 'locale_value',
        'name': 'name_value',
        'picture': 'picture_value',
        'verified_email': 'verified_email_value',
    }

    def get_username(self):
        return self.get_response_data().get('email').split('@')[0]

    def assert_redirect_to_provider_looks_correct(self, response):
        super().assert_redirect_to_provider_looks_correct(response)
        assert 'google.com' in response['Location']

    def test_custom_form(self):
        """
        Use the Google provider to test the custom login/register form feature.
        """
        # The pipeline starts by a user GETting /auth/login/google-oauth2/?auth_entry=custom1
        # Synthesize that request and check that it redirects to the correct
        # provider page.
        auth_entry = 'custom1'  # See definition in lms/envs/test.py
        login_url = pipeline.get_login_url(self.provider.provider_id, auth_entry)
        login_url += "&next=/misc/final-destination"
        self.assert_redirect_to_provider_looks_correct(self.client.get(login_url))

        def fake_auth_complete(inst, *args, **kwargs):
            """ Mock the backend's auth_complete() method """
            kwargs.update({'response': self.get_response_data(), 'backend': inst})
            return inst.strategy.authenticate(*args, **kwargs)

        # Next, the provider makes a request against /auth/complete/<provider>.
        complete_url = pipeline.get_complete_url(self.provider.backend_name)
        with patch.object(self.provider.backend_class, 'auth_complete', fake_auth_complete):
            response = self.client.get(complete_url)
        # This should redirect to the custom login/register form:
        assert response.status_code == 302
        assert response['Location'] == '/auth/custom_auth_entry'

        response = self.client.get(response['Location'])
        assert response.status_code == 200
        assert 'action="/misc/my-custom-registration-form" method="post"' in response.content.decode('utf-8')
        data_decoded = base64.b64decode(response.context['data']).decode('utf-8')
        data_parsed = json.loads(data_decoded)
        # The user's details get passed to the custom page as a base64 encoded query parameter:
        assert data_parsed == {'auth_entry': 'custom1', 'backend_name': 'google-oauth2',
                               'provider_id': 'oa2-google-oauth2',
                               'user_details': {'username': 'user', 'email': 'user@email.com',
                                                'fullname': 'name_value', 'first_name': 'given_name_value',
                                                'last_name': 'family_name_value'}}
        # Check the hash that is used to confirm the user's data in the GET parameter is correct
        secret_key = settings.THIRD_PARTY_AUTH_CUSTOM_AUTH_FORMS['custom1']['secret_key']
        hmac_expected = hmac.new(
            secret_key.encode('utf-8'),
            msg=data_decoded.encode('utf-8'),
            digestmod=hashlib.sha256
        ).digest()
        assert base64.b64decode(response.context['hmac']) == hmac_expected

        # Now our custom registration form creates or logs in the user:
        email, password = data_parsed['user_details']['email'], 'random_password'
        created_user = UserFactory(email=email, password=password)
        login_response = self.client.post(reverse('login_api'), {'email': email, 'password': password})
        assert login_response.status_code == 200

        # Now our custom login/registration page must resume the pipeline:
        response = self.client.get(complete_url)
        assert response.status_code == 302
        assert response['Location'] == '/misc/final-destination'

        _, strategy = self.get_request_and_strategy()
        self.assert_social_auth_exists_for_user(created_user, strategy)

    def test_custom_form_error(self):
        """
        Use the Google provider to test the custom login/register failure redirects.
        """
        # The pipeline starts by a user GETting /auth/login/google-oauth2/?auth_entry=custom1
        # Synthesize that request and check that it redirects to the correct
        # provider page.
        auth_entry = 'custom1'  # See definition in lms/envs/test.py
        login_url = pipeline.get_login_url(self.provider.provider_id, auth_entry)
        login_url += "&next=/misc/final-destination"
        self.assert_redirect_to_provider_looks_correct(self.client.get(login_url))

        def fake_auth_complete_error(_inst, *_args, **_kwargs):
            """ Mock the backend's auth_complete() method """
            raise AuthException("Mock login failed")

        # Next, the provider makes a request against /auth/complete/<provider>.
        complete_url = pipeline.get_complete_url(self.provider.backend_name)
        with patch.object(self.provider.backend_class, 'auth_complete', fake_auth_complete_error):
            response = self.client.get(complete_url)
        # This should redirect to the custom error URL
        assert response.status_code == 302
        assert response['Location'] == '/misc/my-custom-sso-error-page'


@skip_unless_lms
class GoogleOauth2EmailLinkingTest(testutil.TestCase):
    """
    Linking a Google login to an existing account by e-mail: only for a verified
    address, and never for staff or superuser accounts.
    """

    EXISTING_EMAIL = "learner@example.com"

    def setUp(self):
        super().setUp()
        self.provider = self.configure_google_provider(
            enabled=True, visible=True, key='google_oauth2_key', secret='google_oauth2_secret',
        )
        self.existing_user = UserFactory(username='existing', email=self.EXISTING_EMAIL)

    def _sso(self, email, auth_entry=pipeline.AUTH_ENTRY_LOGIN, **claims):
        """
        Run a Google login whose response asserts ``email`` for a Google identity
        that is not linked to any account yet, and follow the pipeline's own
        redirects back to /auth/complete/ as a browser would.
        """
        response_data = {
            'access_token': 'access_token_value',
            'email': email,
            'sub': 'google-identity-123',
            'id': 'google-identity-123',
            'name': 'Some One',
            'given_name': 'Some',
            'family_name': 'One',
            **claims,
        }

        def fake_auth_complete(inst, *args, **kwargs):
            """ Mock the backend's auth_complete() method """
            kwargs.update({'response': response_data, 'backend': inst})
            return inst.strategy.authenticate(*args, **kwargs)

        self.client.get(pipeline.get_login_url(self.provider.provider_id, auth_entry))
        complete_url = pipeline.get_complete_url(self.provider.backend_name)
        with patch.object(self.provider.backend_class, 'auth_complete', fake_auth_complete):
            response = self.client.get(complete_url)
            for _ in range(3):
                if response.status_code != 302 or not response['Location'].startswith(complete_url):
                    break
                response = self.client.get(response['Location'])
        return response

    def _resume_pipeline(self):
        """ Re-enter /auth/complete/ as the browser does after the login page. """
        complete_url = pipeline.get_complete_url(self.provider.backend_name)
        response = self.client.get(complete_url)
        for _ in range(3):
            if response.status_code != 302 or not response['Location'].startswith(complete_url):
                break
            response = self.client.get(response['Location'])
        return response

    def _logged_in_as(self, user):
        return str(self.client.session.get('_auth_user_id')) == str(user.id)

    def test_verified_email_links(self):
        self._sso(self.EXISTING_EMAIL.upper(), email_verified=True)
        assert self._logged_in_as(self.existing_user)
        assert UserSocialAuth.objects.filter(user=self.existing_user).exists()

    def test_unverified_email_does_not_link(self):
        response = self._sso(self.EXISTING_EMAIL, email_verified=False)
        assert response.status_code == 302
        assert response['Location'] == pipeline.AUTH_DISPATCH_URLS[pipeline.AUTH_ENTRY_LOGIN]
        assert not self._logged_in_as(self.existing_user)
        assert not UserSocialAuth.objects.filter(user=self.existing_user).exists()

    def test_missing_verified_claim_does_not_link(self):
        self._sso(self.EXISTING_EMAIL)
        assert not self._logged_in_as(self.existing_user)
        assert not UserSocialAuth.objects.filter(user=self.existing_user).exists()

    def test_unverified_email_links_after_password_login(self):
        """
        The web fallback: a login that is not auto-linked goes to the login page,
        and signing in there with the account's password links the identity.
        """
        response = self._sso(self.EXISTING_EMAIL, email_verified=False)
        assert response['Location'] == pipeline.AUTH_DISPATCH_URLS[pipeline.AUTH_ENTRY_LOGIN]
        assert not UserSocialAuth.objects.filter(user=self.existing_user).exists()

        login_response = self.client.post(
            reverse('user_api_login_session', kwargs={'api_version': 'v1'}),
            {'email': self.EXISTING_EMAIL, 'password': UserFactory._DEFAULT_PASSWORD},  # pylint: disable=protected-access
        )
        assert login_response.status_code == 200
        self._resume_pipeline()

        assert self._logged_in_as(self.existing_user)
        assert UserSocialAuth.objects.filter(user=self.existing_user, provider=self.provider.backend_name).exists()

    def test_browser_cannot_choose_login_api_entry(self):
        response = self._sso(self.EXISTING_EMAIL, auth_entry=pipeline.AUTH_ENTRY_LOGIN_API, email_verified=True)
        # Refused by parse_query_params (AuthEntryError lands on the login error URL),
        # not by the e-mail rules, which would redirect to the login page instead.
        assert response['Location'] == settings.SOCIAL_AUTH_LOGIN_ERROR_URL
        assert not self._logged_in_as(self.existing_user)
        assert not UserSocialAuth.objects.filter(user=self.existing_user).exists()

    def _disable_linked_account(self):
        """ Link the Google identity (its uid is the e-mail) and disable the account, as support does. """
        UserSocialAuth.objects.create(
            user=self.existing_user, provider=self.provider.backend_name, uid=self.EXISTING_EMAIL,
        )
        self.existing_user.set_unusable_password()
        self.existing_user.save()

    def test_disabled_account_refused_on_browser_login(self):
        self._disable_linked_account()
        response = self._sso(self.EXISTING_EMAIL, email_verified=True)
        assert response.status_code == 403
        assert not self._logged_in_as(self.existing_user)

    def test_disabled_account_cannot_use_login_api_entry_from_browser(self):
        self._disable_linked_account()
        response = self._sso(self.EXISTING_EMAIL, auth_entry=pipeline.AUTH_ENTRY_LOGIN_API, email_verified=True)
        assert response['Location'] == settings.SOCIAL_AUTH_LOGIN_ERROR_URL
        assert not self._logged_in_as(self.existing_user)

    def _failed_token_exchange(self):
        """
        A token exchange in this browser session that fails before the pipeline
        runs (unknown client_id), as an attacker can send from their own session
        or plant from another site in someone else's.
        """
        response = self.client.post(
            reverse('exchange_access_token', kwargs={'backend': self.provider.backend_name}),
            {'access_token': 'anything', 'client_id': 'does-not-exist'},
        )
        assert response.status_code == 400
        assert response.json()['error'] == 'invalid_client'

    def test_failed_token_exchange_leaves_nothing_in_session(self):
        self.client.get('/')
        before = dict(self.client.session)
        self._failed_token_exchange()
        assert dict(self.client.session) == before

    def test_disabled_account_cannot_use_login_api_entry_after_failed_exchange(self):
        self._disable_linked_account()
        self._failed_token_exchange()
        response = self._sso(self.EXISTING_EMAIL, auth_entry=pipeline.AUTH_ENTRY_LOGIN_API, email_verified=True)
        assert response['Location'] == settings.SOCIAL_AUTH_LOGIN_ERROR_URL
        assert not self._logged_in_as(self.existing_user)

    def test_browser_login_after_failed_exchange_is_a_normal_login(self):
        self._disable_linked_account()
        self._failed_token_exchange()
        response = self._sso(self.EXISTING_EMAIL, email_verified=True)
        # The disabled-account check of a browser login still runs.
        assert response.status_code == 403
        assert not self._logged_in_as(self.existing_user)

    def test_superuser_not_linked_by_verified_email(self):
        self.existing_user.is_staff = True
        self.existing_user.is_superuser = True
        self.existing_user.save()
        self._sso(self.EXISTING_EMAIL, email_verified=True)
        assert not self._logged_in_as(self.existing_user)
        assert not UserSocialAuth.objects.filter(user=self.existing_user).exists()

    def test_trusted_provider_links_without_claim(self):
        self.provider = self.configure_google_provider(
            enabled=True, visible=True, key='google_oauth2_key', secret='google_oauth2_secret',
            other_settings=json.dumps({'TRUST_EMAIL_FOR_LINKING': True}),
        )
        self._sso(self.EXISTING_EMAIL)
        assert self._logged_in_as(self.existing_user)
