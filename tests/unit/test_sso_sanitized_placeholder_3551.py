"""
Unit tests for Issue #3551: Sanitized placeholder handling.
and Issue #3573: Top-level sensitive field sanitization.

This module tests:
1. sanitize_config_for_audit correctly masks SAML certificate fields
2. sanitize_config_for_audit correctly masks top-level sensitive fields
3. _filter_sanitized_values correctly filters placeholder values
4. SAML module correctly reads idp_certificate field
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

    # Issue #3573: Top-level sensitive field tests

    def test_sanitize_masks_top_level_idp_x509_cert_defensively(self):
        """Top-level idp_x509_cert should be masked as a defensive measure.

        Issue #3573: Certificates should be in extra_params, but if placed at
        top level due to bug or misconfiguration, we still mask it defensively.
        """
        config = {
            "idp_x509_cert": "MIID...",  # Should be masked defensively
            "extra_params": {
                "idp_x509_cert": "MIID-real",  # Should also be masked
            },
        }
        result = sanitize_config_for_audit(config)
        # Top level should be masked (defensive measure)
        assert result["idp_x509_cert"] == SANITIZED_PLACEHOLDER
        # extra_params should be masked
        assert result["extra_params"]["idp_x509_cert"] == SANITIZED_PLACEHOLDER

    def test_sanitize_masks_top_level_api_key(self):
        """Issue #3573: Top-level api_key should be masked."""
        config = {"api_key": "secret_key_123", "client_id": "test"}
        result = sanitize_config_for_audit(config)
        assert result["api_key"] == SANITIZED_PLACEHOLDER
        assert result["client_id"] == "test"

    def test_sanitize_masks_top_level_password(self):
        """Issue #3573: Top-level password should be masked."""
        config = {"password": "secret_pass", "name": "test-provider"}
        result = sanitize_config_for_audit(config)
        assert result["password"] == SANITIZED_PLACEHOLDER
        assert result["name"] == "test-provider"

    def test_sanitize_masks_top_level_token(self):
        """Issue #3573: Top-level token should be masked."""
        config = {"token": "secret_token", "provider_type": "oauth"}
        result = sanitize_config_for_audit(config)
        assert result["token"] == SANITIZED_PLACEHOLDER
        assert result["provider_type"] == "oauth"

    def test_sanitize_masks_top_level_secret(self):
        """Issue #3573: Top-level secret should be masked."""
        config = {"secret": "my_secret", "display_name": "Test Provider"}
        result = sanitize_config_for_audit(config)
        assert result["secret"] == SANITIZED_PLACEHOLDER
        assert result["display_name"] == "Test Provider"

    def test_sanitize_masks_top_level_private_key(self):
        """Issue #3573: Top-level private_key should be masked."""
        config = {"private_key": "pk_12345", "is_enabled": True}
        result = sanitize_config_for_audit(config)
        assert result["private_key"] == SANITIZED_PLACEHOLDER
        assert result["is_enabled"] is True

    def test_sanitize_masks_top_level_cert_fields(self):
        """Issue #3573: Top-level certificate fields should be masked."""
        config = {
            "idp_certificate": "MIID-cert1",
            "x509cert": "MIID-cert2",
        }
        result = sanitize_config_for_audit(config)
        assert result["idp_certificate"] == SANITIZED_PLACEHOLDER
        assert result["x509cert"] == SANITIZED_PLACEHOLDER

    def test_sanitize_preserves_top_level_non_sensitive(self):
        """Issue #3573: Non-sensitive top-level fields should be preserved."""
        config = {
            "name": "my-provider",
            "provider_type": "oauth",
            "client_id": "client123",
            "redirect_uri": "https://example.com/callback",
            "scope": ["openid", "email"],
            "authorization_url": "https://auth.example.com",
            "token_url": "https://token.example.com",
            "userinfo_url": "https://user.example.com",
            "issuer_url": "https://issuer.example.com",
            "display_name": "My Provider",
            "is_enabled": True,
            "tenant_id": 1,
        }
        result = sanitize_config_for_audit(config)
        # All fields should be preserved
        assert result["name"] == "my-provider"
        assert result["provider_type"] == "oauth"
        assert result["client_id"] == "client123"
        assert result["redirect_uri"] == "https://example.com/callback"
        assert result["scope"] == ["openid", "email"]
        assert result["authorization_url"] == "https://auth.example.com"
        assert result["token_url"] == "https://token.example.com"
        assert result["userinfo_url"] == "https://user.example.com"
        assert result["issuer_url"] == "https://issuer.example.com"
        assert result["display_name"] == "My Provider"
        assert result["is_enabled"] is True
        assert result["tenant_id"] == 1

    # False-positive prevention tests

    def test_sanitize_preserves_token_url(self):
        """Issue #3573: token_url should NOT be masked (in whitelist)."""
        config = {"token_url": "https://token.example.com", "api_token": "secret"}
        result = sanitize_config_for_audit(config)
        # token_url is in whitelist, should be preserved
        assert result["token_url"] == "https://token.example.com"
        # api_token contains 'token', should be masked
        assert result["api_token"] == SANITIZED_PLACEHOLDER

    def test_sanitize_preserves_authorization_url(self):
        """Issue #3573: authorization_url should NOT be masked (in whitelist)."""
        config = {
            "authorization_url": "https://auth.example.com",
            "authorization_token": "secret",
        }
        result = sanitize_config_for_audit(config)
        # authorization_url is in whitelist, should be preserved
        assert result["authorization_url"] == "https://auth.example.com"
        # authorization_token contains 'token', should be masked
        assert result["authorization_token"] == SANITIZED_PLACEHOLDER

    def test_sanitize_preserves_known_non_sensitive_fields(self):
        """Issue #3573: All whitelisted fields should be preserved."""
        # Test all fields in NON_SENSITIVE_TOP_LEVEL_FIELDS
        config = {
            "client_id": "client123",
            "redirect_uri": "https://example.com/callback",
            "scope": ["openid"],
            "authorization_url": "https://auth.example.com",
            "token_url": "https://token.example.com",
            "userinfo_url": "https://user.example.com",
            "issuer_url": "https://issuer.example.com",
            "name": "provider-name",
            "provider_type": "oauth",
            "display_name": "Display Name",
            "is_enabled": True,
            "tenant_id": 1,
            "extra_params": {"key": "value"},
        }
        result = sanitize_config_for_audit(config)
        # All should be preserved
        for key, value in config.items():
            assert result[key] == value, f"{key} should be preserved"

    # Boundary tests

    def test_sanitize_handles_none_value(self):
        """Issue #3573: None values should NOT be masked (no sensitive data)."""
        config = {"api_key": None, "password": None}
        result = sanitize_config_for_audit(config)
        # None values have no sensitive data, should be preserved as-is
        assert result["api_key"] is None
        assert result["password"] is None

    def test_sanitize_handles_empty_string(self):
        """Issue #3573: Empty strings should NOT be masked (no sensitive data)."""
        config = {"api_key": "", "token": ""}
        result = sanitize_config_for_audit(config)
        # Empty strings have no sensitive data, should be preserved as-is
        assert result["api_key"] == ""
        assert result["token"] == ""

    def test_sanitize_case_insensitive(self):
        """Issue #3573: Field name matching should be case-insensitive."""
        config = {
            "API_KEY": "secret1",
            "Api_Key": "secret2",
            "TOKEN": "secret3",
            "Password": "secret4",
            "SECRET": "secret5",
        }
        result = sanitize_config_for_audit(config)
        assert result["API_KEY"] == SANITIZED_PLACEHOLDER
        assert result["Api_Key"] == SANITIZED_PLACEHOLDER
        assert result["TOKEN"] == SANITIZED_PLACEHOLDER
        assert result["Password"] == SANITIZED_PLACEHOLDER
        assert result["SECRET"] == SANITIZED_PLACEHOLDER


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

    # Issue #3573: Top-level field filtering tests

    def test_filter_removes_top_level_placeholder(self):
        """Issue #3573: Top-level sensitive field placeholder should be filtered."""
        existing = {"api_key": "real_key", "client_id": "client123"}
        submitted = {"api_key": SANITIZED_PLACEHOLDER, "client_id": "new_client"}
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        # api_key should be removed since it's a placeholder
        assert "api_key" not in filtered
        # It should be in skipped since it existed in existing config
        assert "api_key" in skipped
        # client_id is not sensitive, should be kept
        assert filtered["client_id"] == "new_client"

    def test_filter_preserves_non_sensitive_top_level_placeholder(self):
        """Issue #3573: Non-sensitive top-level placeholder should NOT be filtered."""
        existing = {"token_url": "https://old.example.com"}
        submitted = {"token_url": SANITIZED_PLACEHOLDER}
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        # token_url is in whitelist, should be kept even with placeholder
        assert filtered["token_url"] == SANITIZED_PLACEHOLDER
        assert skipped == []

    def test_filter_skipped_fields_includes_top_level(self):
        """Issue #3573: skipped_fields should include top-level fields."""
        existing = {"password": "old_password", "token": "old_token"}
        submitted = {"password": SANITIZED_PLACEHOLDER, "token": SANITIZED_PLACEHOLDER}
        filtered, skipped = _filter_sanitized_values(existing, submitted)
        # Both should be filtered
        assert "password" not in filtered
        assert "token" not in filtered
        # Both should be in skipped
        assert "password" in skipped
        assert "token" in skipped

    def test_filter_handles_top_level_cert_fields(self):
        """Issue #3573: Top-level certificate field placeholders should be filtered."""
        for field_name in ["idp_certificate", "idp_x509_cert", "x509cert"]:
            existing = {field_name: "MIID-real"}
            submitted = {field_name: SANITIZED_PLACEHOLDER}
            filtered, skipped = _filter_sanitized_values(existing, submitted)
            assert field_name not in filtered, f"{field_name} should be filtered"
            assert field_name in skipped

    def test_filter_handles_top_level_sensitive_keywords(self):
        """Issue #3573: Various top-level sensitive keywords should be filtered."""
        sensitive_fields = ["api_key", "private_key", "token", "secret", "password", "credential"]
        for field in sensitive_fields:
            existing = {field: "real_value"}
            submitted = {field: SANITIZED_PLACEHOLDER}
            filtered, skipped = _filter_sanitized_values(existing, submitted)
            assert field not in filtered, f"{field} should be filtered"
            assert field in skipped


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
