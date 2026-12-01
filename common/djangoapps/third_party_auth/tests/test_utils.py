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
from common.djangoapps.third_party_auth.tests.testutil import TestCase
from common.djangoapps.third_party_auth.utils import (
    SAML_METADATA_MAX_REDIRECTS,
    SAMLMetadataURLError,
    convert_saml_slug_provider_id,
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
    convert_saml_slug_provider_id,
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

    def test_convert_saml_slug_provider_id(self):
        """
        Verify saml provider id/slug map to each other correctly.
        """
        provider_names = {'saml-samltest': 'samltest', 'saml-example': 'example'}
        for provider_id in provider_names:
            # provider_id -> slug
            assert convert_saml_slug_provider_id(provider_id) == provider_names[provider_id]
            # slug -> provider_id
            assert convert_saml_slug_provider_id(provider_names[provider_id]) == provider_id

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

            self.assertEqual(is_oauth_provider('backend_name'), oauth_provider)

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
