"""Issue #3582: per-issuer content-filter mode for external delegation tokens.

Covers the lean plan's verification matrix:
- external token missing / invalid filter_mode claim -> rejected (fail-closed)
- webui/agent tokens without the claim are unaffected (scope isolation)
- filter_mode normalization (strict strings, no coercion)
- handler posture helper decides enforce vs non-enforce correctly
"""

from datetime import datetime
from unittest.mock import MagicMock, patch

from app.modules.workspace.filter_mode import normalize_filter_mode

_TOKEN_HASH = "1a7674eb4ee78df7e1ac439a93c3fa8e3c945784d4dec9fd8e3011738b2f1d62"  # sha256("tok")


class TestNormalizeFilterMode:
    def test_valid_modes(self):
        assert normalize_filter_mode("off") == "off"
        assert normalize_filter_mode("enforce") == "enforce"

    def test_invalid_values(self):
        assert normalize_filter_mode(None) is None
        assert normalize_filter_mode("") is None
        assert normalize_filter_mode("OFF") is None
        assert normalize_filter_mode("monitor") is None
        assert normalize_filter_mode(True) is None
        assert normalize_filter_mode(1) is None
        assert normalize_filter_mode(" off ") is None


class TestValidateProxyTokenFilterMode:
    """validate_proxy_token must fail closed on missing/invalid claim,
    external tokens only — webui/agent tokens have no such claim.

    The helper patches every *other* validation gate to pass with a correct
    token hash, so a None result can only come from the filter_mode gate
    under test. A paired positive assertion proves the same setup passes
    once a valid claim is present.
    """

    @staticmethod
    def _base_payload(session_type, **extra):
        payload = {
            "jti": "j1",
            "session_type": session_type,
            "exp": "2099-01-01T00:00:00",
            "session_id": f"{session_type}-1",
            "user_id": 1,
            "tenant_id": 1,
        }
        payload.update(extra)
        return payload

    @staticmethod
    def _record():
        return {
            "token_hash": _TOKEN_HASH,
            "revoked_at": None,
            "expires_at": "2099-01-01T00:00:00",
            "reuse_mode": "multi_use",
            "consumed_at": None,
        }

    def _validate(self, payload):
        from app.modules.workspace.api_key_proxy import APIKeyProxyService

        svc = APIKeyProxyService.__new__(APIKeyProxyService)
        conn = MagicMock()
        with (
            patch.object(svc, "_decode_proxy_token", return_value=payload),
            patch.object(svc, "_get_connection", return_value=conn),
            patch.object(svc, "_get_proxy_token_record_with_conn", return_value=self._record()),
            patch.object(svc, "_session_allows_proxy_token_with_conn", return_value=True),
            patch.object(svc, "_external_principal_alive_with_conn", return_value=True),
            patch.object(svc, "_webui_instance_alive", return_value=False),
            patch.object(svc, "_touch_proxy_token_record_with_conn", return_value=True),
            patch.object(svc, "_get_clock_skew_seconds", return_value=0),
        ):
            return svc.validate_proxy_token("tok")

    def test_external_missing_filter_mode_rejected(self):
        payload = self._base_payload("external")
        assert self._validate(payload) is None
        # Control: identical setup, only difference is a valid claim.
        assert self._validate({**payload, "filter_mode": "off"}) == {
            **payload,
            "filter_mode": "off",
        }

    def test_external_invalid_filter_mode_rejected(self):
        payload = self._base_payload("external", filter_mode="monitor")
        assert self._validate(payload) is None
        assert self._validate({**payload, "filter_mode": "enforce"}) == {
            **payload,
            "filter_mode": "enforce",
        }

    def test_external_valid_filter_mode_accepted(self):
        for mode in ("off", "enforce"):
            payload = self._base_payload("external", filter_mode=mode)
            assert self._validate(payload) == payload

    def test_webui_token_without_claim_unaffected(self):
        """Scope isolation: a webui token carries no filter_mode claim and
        must not be rejected by the external-only gate."""
        payload = self._base_payload("webui")
        assert self._validate(payload) == payload

    def test_agent_token_without_claim_unaffected(self):
        payload = self._base_payload("agent")
        assert self._validate(payload) == payload


class TestExternalFilterModeHandler:
    """Handler-level posture logic: off -> verdict normalized (no 403/400),
    enforce -> legacy hard denials preserved."""

    def test_off_mode_not_enforce(self):
        from app.modules.workspace.llm_proxy_handler import _filter_mode_is_enforce

        assert (
            _filter_mode_is_enforce(
                {"session_type": "external", "filter_mode": "off", "redact_policy": "deny"}
            )
            is False
        )

    def test_enforce_mode_is_enforce(self):
        from app.modules.workspace.llm_proxy_handler import _filter_mode_is_enforce

        assert (
            _filter_mode_is_enforce({"session_type": "external", "filter_mode": "enforce"}) is True
        )

    def test_missing_or_garbage_claim_not_enforce(self):
        from app.modules.workspace.llm_proxy_handler import _filter_mode_is_enforce

        assert _filter_mode_is_enforce(None) is False
        assert _filter_mode_is_enforce({}) is False
        # Garbage never reaches the handler for external tokens (validate
        # rejects earlier), but the helper must degrade safely anyway.
        assert _filter_mode_is_enforce({"filter_mode": "monitor"}) is False
        assert _filter_mode_is_enforce({"filter_mode": True}) is False
