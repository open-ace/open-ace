"""
Unit tests for Issue #3551: Sanitized placeholder handling.

This module tests:
1. sanitize_config_for_audit correctly masks SAML certificate fields
2. _filter_sanitized_values correctly filters placeholder values
3. SAML module correctly reads idp_certificate field
"""

from __future__ import annotations

import re

import pytest

from app.modules.sso.provider import SSOProviderConfig
from app.modules.sso.saml import SAMLProvider
from app.routes.sso import (
    SANITIZED_PLACEHOLDER,
    _filter_sanitized_values,
    sanitize_config_for_audit,
)


class TestSanitizeConfigForAudit:
    """Tests for sanitize_config_for_audit function."""

    def test_sanitize_masks_client_secret(self):
        """client_secret should be masked."""
        config = {"client_id": "test", "client_secret": "secret123"}
        result = sanitize_config_for_audit(config)
        assert result["client_secret"] == SANITIZED_PLACEHOLDER
        assert result["client_id"] == "test"

    def test_sanitize_masks_idp_certificate_in_extra_params(self):
        """idp_certificate in extra_params should be masked."""
        config = {
            "client_id": "test",
            "extra_params": {
                "idp_certificate": "MIID...",
                "other_field": "value",
            },
        }
        result = sanitize_config_for_audit(config)
        assert result["extra_params"]["idp_certificate"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["other_field"] == "value"

    def test_sanitize_masks_idp_x509_cert_in_extra_params(self):
        """idp_x509_cert in extra_params should be masked."""
        config = {
            "extra_params": {
                "idp_x509_cert": "MIID...",
            },
        }
        result = sanitize_config_for_audit(config)
        assert result["extra_params"]["idp_x509_cert"] == SANITIZED_PLACEHOLDER

    def test_sanitize_masks_x509cert_in_extra_params(self):
        """x509cert in extra_params should be masked."""
        config = {
            "extra_params": {
                "x509cert": "MIID...",
            },
        }
        result = sanitize_config_for_audit(config)
        assert result["extra_params"]["x509cert"] == SANITIZED_PLACEHOLDER

    def test_sanitize_masks_sensitive_keyword_fields(self):
        """Fields matching sensitive keywords should be masked."""
        config = {
            "extra_params": {
                "api_key": "key123",
                "private_key": "pk123",
                "token": "tok123",
                "secret": "sec123",
                "password": "pass123",
                "credential": "cred123",
                "normal_field": "normal",
            },
        }
        result = sanitize_config_for_audit(config)
        assert result["extra_params"]["api_key"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["private_key"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["token"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["secret"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["password"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["credential"] == SANITIZED_PLACEHOLDER
        assert result["extra_params"]["normal_field"] == "normal"

    def test_sanitize_no_longer_checks_top_level_idp_x509_cert(self):
        """Top-level idp_x509_cert should not be checked (it's always in extra_params)."""
        # This test verifies the fix: the old code checked top-level idp_x509_cert
        # which was incorrect because certificates are stored in extra_params
        config = {
            "idp_x509_cert": "MIID...",  # This should NOT be masked (wrong location)
            "extra_params": {
                "idp_x509_cert": "MIID-real",  # This should be masked
            },
        }
        result = sanitize_config_for_audit(config)
        # Top level should remain unchanged (not our field to mask)
        assert result["idp_x509_cert"] == "MIID..."
        # extra_params should be masked
        assert result["extra_params"]["idp_x509_cert"] == SANITIZED_PLACEHOLDER


class TestFilterSanitizedValues:
    """Tests for _filter_sanitized_values function."""

    def test_filter_removes_sanitize_placeholder_from_sensitive_field(self):
        """Placeholder value in sensitive field should be filtered."""
        existing = {
            "extra_params": {
                "api_key": "real_value",
            },
        }
        submitted = {
            "extra_params": {
                "api_key": SANITIZED_PLACEHOLDER,
            },
        }
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        assert "api_key" not in filtered["extra_params"]
        assert "extra_params.api_key" in skipped

    def test_filter_removes_sanitize_placeholder_from_cert_field(self):
        """Placeholder value in certificate field should be filtered."""
        existing = {
            "extra_params": {
                "idp_certificate": "MIID-real",
            },
        }
        submitted = {
            "extra_params": {
                "idp_certificate": SANITIZED_PLACEHOLDER,
            },
        }
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        assert "idp_certificate" not in filtered["extra_params"]
        assert "extra_params.idp_certificate" in skipped

    def test_filter_does_not_remove_non_sensitive_placeholder(self):
        """Placeholder value in non-sensitive field should NOT be filtered."""
        existing = {
            "extra_params": {
                "server_url": "ldap://example.com",
            },
        }
        submitted = {
            "extra_params": {
                "server_url": SANITIZED_PLACEHOLDER,
            },
        }
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        # Non-sensitive field should remain even with placeholder
        assert filtered["extra_params"]["server_url"] == SANITIZED_PLACEHOLDER
        assert skipped == []

    def test_filter_preserves_new_values(self):
        """Non-placeholder values should be preserved."""
        existing = {
            "extra_params": {
                "api_key": "old_value",
                "server_url": "ldap://old.com",
            },
        }
        submitted = {
            "extra_params": {
                "api_key": "new_value",
                "server_url": "ldap://new.com",
            },
        }
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        assert filtered["extra_params"]["api_key"] == "new_value"
        assert filtered["extra_params"]["server_url"] == "ldap://new.com"
        assert skipped == []

    def test_filter_handles_missing_existing_field(self):
        """Should handle case where existing config doesn't have the field."""
        existing = {
            "extra_params": {},
        }
        submitted = {
            "extra_params": {
                "api_key": SANITIZED_PLACEHOLDER,
            },
        }
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        # Field should be removed since it's a placeholder
        assert "api_key" not in filtered["extra_params"]
        # But it shouldn't be in skipped since there was no existing value
        assert skipped == []

    def test_filter_handles_all_cert_field_names(self):
        """All three certificate field names should be filtered."""
        for field_name in ["idp_certificate", "idp_x509_cert", "x509cert"]:
            existing = {
                "extra_params": {
                    field_name: "MIID-real",
                },
            }
            submitted = {
                "extra_params": {
                    field_name: SANITIZED_PLACEHOLDER,
                },
            }
            filtered, skipped = _filter_sanitized_values(existing, submitted)
            assert field_name not in filtered["extra_params"], f"{field_name} should be filtered"
            assert f"extra_params.{field_name}" in skipped


class TestSAMLModuleCertificateFields:
    """Tests for SAML module reading certificate fields."""

    def test_saml_reads_idp_certificate(self):
        """SAML module should read idp_certificate field."""
        # Create a SAML provider with idp_certificate field
        # We need a valid certificate for this test
        from tests.unit.test_saml_provider import _idp_key_and_cert

        _, _, cert_body = _idp_key_and_cert()
        provider = SAMLProvider(
            SSOProviderConfig(
                name="test-saml",
                provider_type="saml",
                client_id="https://sp.example.com",
                client_secret="",
                authorization_url="https://idp.example.com/sso",
                token_url="",
                redirect_uri="https://sp.example.com/acs",
                issuer_url="https://idp.example.com",
                extra_params={
                    "idp_entity_id": "https://idp.example.com",
                    "idp_certificate": cert_body,  # Using idp_certificate field name
                },
            )
        )
        # The provider should be able to read the certificate
        certs = provider._configured_certificates()
        assert len(certs) == 1
        # Extract base64 content from PEM format and compare
        cert_base64 = re.sub(
            r"-----BEGIN CERTIFICATE-----|-----END CERTIFICATE-----|\s+", "", certs[0]
        )
        assert cert_base64 == cert_body

    def test_saml_reads_idp_x509_cert(self):
        """SAML module should read idp_x509_cert field (backward compatible)."""
        from tests.unit.test_saml_provider import _idp_key_and_cert

        _, _, cert_body = _idp_key_and_cert()
        provider = SAMLProvider(
            SSOProviderConfig(
                name="test-saml",
                provider_type="saml",
                client_id="https://sp.example.com",
                client_secret="",
                authorization_url="https://idp.example.com/sso",
                token_url="",
                redirect_uri="https://sp.example.com/acs",
                issuer_url="https://idp.example.com",
                extra_params={
                    "idp_entity_id": "https://idp.example.com",
                    "idp_x509_cert": cert_body,
                },
            )
        )
        certs = provider._configured_certificates()
        assert len(certs) == 1

    def test_saml_reads_x509cert(self):
        """SAML module should read x509cert field (backward compatible)."""
        from tests.unit.test_saml_provider import _idp_key_and_cert

        _, _, cert_body = _idp_key_and_cert()
        provider = SAMLProvider(
            SSOProviderConfig(
                name="test-saml",
                provider_type="saml",
                client_id="https://sp.example.com",
                client_secret="",
                authorization_url="https://idp.example.com/sso",
                token_url="",
                redirect_uri="https://sp.example.com/acs",
                issuer_url="https://idp.example.com",
                extra_params={
                    "idp_entity_id": "https://idp.example.com",
                    "x509cert": cert_body,
                },
            )
        )
        certs = provider._configured_certificates()
        assert len(certs) == 1

    def test_saml_prefers_idp_certificate_over_others(self):
        """SAML module should prefer idp_certificate over other field names."""
        from tests.unit.test_saml_provider import _idp_key_and_cert

        _, _, cert_body1 = _idp_key_and_cert()
        _, _, cert_body2 = _idp_key_and_cert()
        provider = SAMLProvider(
            SSOProviderConfig(
                name="test-saml",
                provider_type="saml",
                client_id="https://sp.example.com",
                client_secret="",
                authorization_url="https://idp.example.com/sso",
                token_url="",
                redirect_uri="https://sp.example.com/acs",
                issuer_url="https://idp.example.com",
                extra_params={
                    "idp_entity_id": "https://idp.example.com",
                    "idp_certificate": cert_body1,
                    "idp_x509_cert": cert_body2,  # Different cert
                },
            )
        )
        certs = provider._configured_certificates()
        # Should use idp_certificate (cert_body1), not idp_x509_cert (cert_body2)
        assert len(certs) == 1
        # Extract base64 content from PEM format and compare
        cert_base64 = re.sub(
            r"-----BEGIN CERTIFICATE-----|-----END CERTIFICATE-----|\s+", "", certs[0]
        )
        assert cert_base64 == cert_body1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
