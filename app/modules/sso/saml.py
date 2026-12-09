"""SAML 2.0 Service Provider support for Open ACE SSO."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import urllib.parse
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import requests
from lxml import etree
from signxml import SignatureConfiguration, XMLVerifier

from app.modules.sso.provider import (
    SSOAuthResult,
    SSOProvider,
    SSOProviderConfig,
    SSOToken,
    SSOUser,
)
from app.utils.outbound_url_guard import (
    OutboundUrlBlockedError,
    assert_public_http_url,
    safe_request,
)

logger = logging.getLogger(__name__)

SAML_PROTOCOL_NS = "urn:oasis:names:tc:SAML:2.0:protocol"
SAML_ASSERTION_NS = "urn:oasis:names:tc:SAML:2.0:assertion"
XMLDSIG_NS = "http://www.w3.org/2000/09/xmldsig#"
SAML_METADATA_NS = "urn:oasis:names:tc:SAML:2.0:metadata"
SAML_REDIRECT_BINDING = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
SAML_POST_BINDING = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
SAML_PASSWORD_CONTEXT = "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"
SAML_SUCCESS_STATUS = "urn:oasis:names:tc:SAML:2.0:status:Success"
DEFAULT_NAMEID_FORMAT = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
DEFAULT_CLOCK_SKEW_SECONDS = 180
DEFAULT_SESSION_SECONDS = 3600
SAML_PLACEHOLDER_TOKEN_PREFIX = "saml:"

NSMAP = {
    "samlp": SAML_PROTOCOL_NS,
    "saml": SAML_ASSERTION_NS,
    "ds": XMLDSIG_NS,
    "md": SAML_METADATA_NS,
}

DEFAULT_ATTRIBUTE_MAPPING = {
    "email": [
        "email",
        "mail",
        "Email",
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
    ],
    "username": [
        "username",
        "preferred_username",
        "uid",
        "UserName",
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
    ],
    "name": ["name", "displayName", "cn"],
    "first_name": [
        "givenName",
        "first_name",
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname",
    ],
    "last_name": [
        "sn",
        "surname",
        "last_name",
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname",
    ],
}


class SAMLProvider(SSOProvider):
    """SAML 2.0 Service Provider implementation."""

    def __init__(self, config: SSOProviderConfig):
        super().__init__(config)
        self.last_request_id: str | None = None
        self._metadata_root: etree._Element | None = None

    @property
    def sp_entity_id(self) -> str:
        """Return the configured SP entity ID."""
        return str(
            self.config.extra_params.get("sp_entity_id")
            or self.config.client_id
            or self.config.name
        )

    @property
    def acs_url(self) -> str:
        """Return the Assertion Consumer Service URL."""
        return str(self.config.extra_params.get("acs_url") or self.config.redirect_uri or "")

    @property
    def idp_entity_id(self) -> str:
        """Return the expected IdP entity ID."""
        configured = self.config.extra_params.get("idp_entity_id") or self.config.issuer_url
        if configured:
            return str(configured)
        metadata = self._load_idp_metadata()
        return str(metadata.get("entityID") or "") if metadata is not None else ""

    @property
    def idp_sso_url(self) -> str:
        """Return the IdP SSO redirect URL."""
        configured = self.config.extra_params.get("idp_sso_url") or self.config.authorization_url
        if configured:
            return str(configured)
        metadata = self._load_idp_metadata()
        if metadata is None:
            return ""
        services = metadata.findall(
            ".//md:IDPSSODescriptor/md:SingleSignOnService",
            namespaces=NSMAP,
        )
        redirect_service = next(
            (service for service in services if service.get("Binding") == SAML_REDIRECT_BINDING),
            None,
        )
        service = (
            redirect_service
            if redirect_service is not None
            else (services[0] if services else None)
        )
        return str(service.get("Location") or "") if service is not None else ""

    @property
    def nameid_format(self) -> str:
        """Return the requested NameID format."""
        return str(self.config.extra_params.get("nameid_format") or DEFAULT_NAMEID_FORMAT)

    def get_authorization_url(
        self,
        state: str,
        redirect_uri: str | None = None,
        code_challenge: str | None = None,
        nonce: str | None = None,
    ) -> str:
        """Build an HTTP-Redirect binding AuthnRequest URL."""
        del code_challenge, nonce

        sso_url = self.idp_sso_url
        acs_url = redirect_uri or self.acs_url
        if not sso_url:
            raise ValueError("SAML IdP SSO URL is required")
        if not acs_url:
            raise ValueError("SAML ACS URL is required")

        assert_public_http_url(sso_url)
        request_id = self.generate_request_id()
        self.last_request_id = request_id
        request_xml = self._build_authn_request(request_id=request_id, acs_url=acs_url)
        encoded_request = self._deflate_and_base64(request_xml)

        params = {
            "SAMLRequest": encoded_request,
            "RelayState": state,
        }
        separator = "&" if urllib.parse.urlparse(sso_url).query else "?"
        return f"{sso_url}{separator}{urllib.parse.urlencode(params)}"

    def exchange_code(
        self, code: str, redirect_uri: str | None = None, code_verifier: str | None = None
    ) -> SSOAuthResult:
        """SAML does not use OAuth authorization codes."""
        return SSOAuthResult(success=False, error="unsupported_flow")

    def get_user_info(self, access_token: str) -> SSOUser | None:
        """SAML user information is read from the assertion during ACS processing."""
        return None

    def refresh_token(self, refresh_token: str) -> SSOToken | None:
        """SAML sessions do not expose refresh tokens."""
        return None

    def authenticate_saml_response(
        self,
        saml_response: str,
        request_id: str | None,
        acs_url: str | None = None,
    ) -> SSOAuthResult:
        """Validate a Base64-encoded SAMLResponse and return the asserted user."""
        try:
            response_xml = base64.b64decode(saml_response, validate=True)
        except Exception as e:
            return SSOAuthResult(
                success=False,
                error="invalid_saml_response",
                error_description=f"SAMLResponse is not valid Base64: {e}",
            )

        try:
            root = self._parse_xml(response_xml)
            verified_element = self._verify_signature(root)
            assertion = self._select_assertion(root, verified_element)
            effective_acs_url = acs_url or self.acs_url
            self._validate_response(root, assertion, request_id, effective_acs_url)
            user, expires_in = self._build_user(assertion, response_xml)
        except ValueError as e:
            return SSOAuthResult(success=False, error=str(e))
        except Exception as e:
            logger.exception("Unexpected SAML validation error")
            return SSOAuthResult(
                success=False,
                error="saml_validation_error",
                error_description=str(e),
            )

        return SSOAuthResult(
            success=True,
            user=user,
            token=SSOToken(
                access_token=self._build_session_token(response_xml),
                token_type="SAML",
                expires_in=expires_in,
            ),
        )

    def get_service_provider_metadata(
        self, acs_url: str | None = None, slo_url: str | None = None
    ) -> str:
        """Return SP metadata XML for configuring an enterprise IdP.

        Issue #2174 F7: Include SingleLogoutService endpoint in metadata.

        Args:
            acs_url: Assertion Consumer Service URL (required).
            slo_url: Single Logout Service URL (optional, derived from acs_url if not provided).
        """
        location = acs_url or self.acs_url
        # Derive SLO URL from ACS URL if not provided (same host, different path)
        slo_location = slo_url
        if not slo_location and location:
            # Replace /acs/ with /slo/ in the URL path
            slo_location = location.replace("/acs/", "/slo/")

        entity_descriptor = etree.Element(
            "{urn:oasis:names:tc:SAML:2.0:metadata}EntityDescriptor",
            nsmap={
                "md": "urn:oasis:names:tc:SAML:2.0:metadata",
                "saml": SAML_ASSERTION_NS,
            },
            entityID=self.sp_entity_id,
        )
        sp_sso = etree.SubElement(
            entity_descriptor,
            "{urn:oasis:names:tc:SAML:2.0:metadata}SPSSODescriptor",
            AuthnRequestsSigned="false",
            WantAssertionsSigned="true",
            protocolSupportEnumeration=SAML_PROTOCOL_NS,
        )
        etree.SubElement(
            sp_sso,
            "{urn:oasis:names:tc:SAML:2.0:metadata}NameIDFormat",
        ).text = self.nameid_format
        etree.SubElement(
            sp_sso,
            "{urn:oasis:names:tc:SAML:2.0:metadata}AssertionConsumerService",
            Binding=SAML_POST_BINDING,
            Location=location,
            index="0",
            isDefault="true",
        )
        # Issue #2174 F7: Add SingleLogoutService endpoints
        if slo_location:
            # HTTP-POST binding
            etree.SubElement(
                sp_sso,
                "{urn:oasis:names:tc:SAML:2.0:metadata}SingleLogoutService",
                Binding=SAML_POST_BINDING,
                Location=slo_location,
            )
            # HTTP-Redirect binding
            etree.SubElement(
                sp_sso,
                "{urn:oasis:names:tc:SAML:2.0:metadata}SingleLogoutService",
                Binding=SAML_REDIRECT_BINDING,
                Location=slo_location.replace("/slo/", "/slo-redirect/"),
            )
        return cast(
            "str",
            etree.tostring(
                entity_descriptor,
                xml_declaration=True,
                encoding="UTF-8",
                pretty_print=True,
            ).decode("utf-8"),
        )

    def _build_authn_request(self, request_id: str, acs_url: str) -> bytes:
        now = self._now().isoformat(timespec="seconds").replace("+00:00", "Z")
        root = etree.Element(
            f"{{{SAML_PROTOCOL_NS}}}AuthnRequest",
            nsmap=NSMAP,
            ID=request_id,
            Version="2.0",
            IssueInstant=now,
            Destination=self.idp_sso_url,
            ProtocolBinding=SAML_POST_BINDING,
            AssertionConsumerServiceURL=acs_url,
        )
        etree.SubElement(root, f"{{{SAML_ASSERTION_NS}}}Issuer").text = self.sp_entity_id
        etree.SubElement(
            root,
            f"{{{SAML_PROTOCOL_NS}}}NameIDPolicy",
            Format=self.nameid_format,
            AllowCreate="true",
        )
        requested_context = etree.SubElement(
            root,
            f"{{{SAML_PROTOCOL_NS}}}RequestedAuthnContext",
            Comparison="minimum",
        )
        etree.SubElement(
            requested_context,
            f"{{{SAML_ASSERTION_NS}}}AuthnContextClassRef",
        ).text = SAML_PASSWORD_CONTEXT
        return cast("bytes", etree.tostring(root, xml_declaration=False, encoding="UTF-8"))

    def _validate_response(
        self,
        root: etree._Element,
        assertion: etree._Element,
        request_id: str | None,
        acs_url: str,
    ) -> None:
        status = root.find(".//samlp:StatusCode", namespaces=NSMAP)
        if status is None or status.get("Value") != SAML_SUCCESS_STATUS:
            raise ValueError("saml_status_not_success")

        destination = root.get("Destination")
        if destination and acs_url and destination != acs_url:
            raise ValueError("invalid_recipient")

        # InResponseTo is REQUIRED when the SP issued an AuthnRequest (request_id is
        # known from the stored auth state). A response omitting it can be replayed
        # or used unsolicited, so reject it outright rather than silently accepting.
        if request_id:
            response_in_response_to = root.get("InResponseTo")
            if not response_in_response_to:
                raise ValueError("missing_in_response_to")
            if response_in_response_to != request_id:
                raise ValueError("invalid_in_response_to")

        self._validate_issuer(root, assertion)
        self._validate_conditions(assertion, acs_url)
        self._validate_subject_confirmation(assertion, request_id, acs_url)

    def _verify_signature(self, root: etree._Element) -> etree._Element:
        """Verify a SAML signature and return the element whose signature verified.

        Returns the verified element (the Response root or a saml:Assertion) so the
        caller can couple assertion selection to verification, preventing XML signature
        wrapping where an unsigned assertion is consumed alongside a verified sibling.
        """
        certs = self._configured_certificates()
        if not certs:
            raise ValueError("missing_idp_certificate")

        candidates = [root] + root.findall(".//saml:Assertion", namespaces=NSMAP)
        last_error: Exception | None = None
        expect_config = SignatureConfiguration(require_x509=False, expect_references=1)
        for candidate in candidates:
            if candidate.find(".//ds:Signature", namespaces=NSMAP) is None:
                continue
            for cert in certs:
                try:
                    XMLVerifier().verify(
                        candidate,
                        x509_cert=cert,
                        id_attribute="ID",
                        validate_schema=False,
                        expect_config=expect_config,
                    )
                    return candidate
                except Exception as e:
                    last_error = e

        logger.warning("SAML signature validation failed: %s", last_error)
        raise ValueError("invalid_signature")

    def _select_assertion(
        self,
        root: etree._Element,
        verified_element: etree._Element,
    ) -> etree._Element:
        """Return the assertion to consume, coupled to the verified element.

        - If the Assertion itself was signed, the consumed assertion MUST be that exact
          verified element (object identity). Any unsigned sibling placed ahead of it
          (signature wrapping) is rejected.
        - If the Response (message) was signed, the consumed assertion must be the
          single assertion whose ID is referenced by the verified Signature. Ambiguous
          multi-assertion responses are rejected to avoid wrapping.
        """
        assertion_tag = f"{{{SAML_ASSERTION_NS}}}Assertion"
        if verified_element.tag == assertion_tag:
            # Fail closed if any sibling assertion exists that was not the verified
            # element: an attacker can prepend an unsigned (or differently-signed)
            # Assertion ahead of the signed one (signature wrapping). Reject rather
            # than risk consuming an attacker-controlled assertion.
            all_assertions = root.findall(".//saml:Assertion", namespaces=NSMAP)
            if any(assertion is not verified_element for assertion in all_assertions):
                raise ValueError("signature_wrapping")
            if verified_element not in root.iter():
                raise ValueError("signature_wrapping")
            return verified_element

        referenced_ids = self._signature_reference_ids(verified_element)
        all_assertions = root.findall(".//saml:Assertion", namespaces=NSMAP)

        # When the Response (message) is signed, the Signature reference typically
        # points at the Response ID (it covers the whole document), not at an
        # Assertion ID. Accept the single contained assertion; reject any wrapped
        # multi-assertion response where coverage is ambiguous.
        if referenced_ids and verified_element.get("ID") in referenced_ids:
            if len(all_assertions) != 1:
                raise ValueError("signature_wrapping")
            return all_assertions[0]

        matching = []
        for assertion in all_assertions:
            if (
                assertion is verified_element
                or assertion.get("ID")
                and assertion.get("ID") in referenced_ids
            ):
                matching.append(assertion)

        if not matching:
            raise ValueError("signature_wrapping")
        if len(matching) > 1:
            raise ValueError("signature_wrapping")
        # Fail closed if any assertion is present that the verified Signature does not
        # cover: an attacker can inject an unsigned sibling (signature wrapping).
        if any(
            assertion is not matching[0]
            and (not assertion.get("ID") or assertion.get("ID") not in referenced_ids)
            for assertion in all_assertions
        ):
            raise ValueError("signature_wrapping")
        return matching[0]

    def _signature_reference_ids(self, signed_element: etree._Element) -> set[str]:
        """Return the set of ID URIs referenced by the element's Signature."""
        ids: set[str] = set()
        for reference in signed_element.findall(
            ".//ds:Signature/ds:SignedInfo/ds:Reference", namespaces=NSMAP
        ):
            uri = reference.get("URI") or ""
            if uri.startswith("#"):
                uri = uri[1:]
            if uri:
                ids.add(uri)
        return ids

    def _validate_issuer(self, root: etree._Element, assertion: etree._Element) -> None:
        expected_issuer = self.idp_entity_id
        if not expected_issuer:
            return
        issuers = [
            issuer.text.strip()
            for issuer in [
                root.find("./saml:Issuer", namespaces=NSMAP),
                assertion.find("./saml:Issuer", namespaces=NSMAP),
            ]
            if issuer is not None and issuer.text
        ]
        if expected_issuer not in issuers:
            raise ValueError("invalid_issuer")

    def _validate_conditions(self, assertion: etree._Element, acs_url: str) -> None:
        conditions = assertion.find("./saml:Conditions", namespaces=NSMAP)
        if conditions is None:
            raise ValueError("missing_conditions")

        self._validate_time_window(conditions)

        audiences = [
            node.text.strip()
            for node in conditions.findall(
                ".//saml:AudienceRestriction/saml:Audience",
                namespaces=NSMAP,
            )
            if node.text
        ]
        if self.sp_entity_id not in audiences:
            raise ValueError("invalid_audience")

    def _validate_subject_confirmation(
        self,
        assertion: etree._Element,
        request_id: str | None,
        acs_url: str,
    ) -> None:
        confirmations = assertion.findall(
            "./saml:Subject/saml:SubjectConfirmation/saml:SubjectConfirmationData",
            namespaces=NSMAP,
        )
        if not confirmations:
            raise ValueError("missing_subject_confirmation")

        for confirmation in confirmations:
            recipient = confirmation.get("Recipient")
            in_response_to = confirmation.get("InResponseTo")
            not_on_or_after = confirmation.get("NotOnOrAfter")
            # Recipient, NotOnOrAfter, and (when the SP issued a request) InResponseTo
            # are mandatory on every bearer SubjectConfirmationData. Treating them as
            # optional widens the replay window and enables misrouting.
            if not recipient or (acs_url and recipient != acs_url):
                continue
            if request_id and (not in_response_to or in_response_to != request_id):
                continue
            if not not_on_or_after:
                continue
            if self._parse_saml_datetime(not_on_or_after) <= self._skewed_now(past=True):
                continue
            return

        raise ValueError("invalid_recipient")

    def _validate_time_window(self, conditions: etree._Element) -> None:
        now = self._now()
        not_before = conditions.get("NotBefore")
        not_on_or_after = conditions.get("NotOnOrAfter")
        # A NotOnOrAfter bound is mandatory: an assertion without an expiry never
        # becomes invalid, enabling effectively unbounded replay. NotBefore is
        # optional (treated as no lower bound) per common IdP behaviour.
        if not not_on_or_after:
            raise ValueError("missing_conditions_lifetime")
        if not_before and now + self._clock_skew() < self._parse_saml_datetime(not_before):
            raise ValueError("assertion_not_yet_valid")
        if now - self._clock_skew() >= self._parse_saml_datetime(not_on_or_after):
            raise ValueError("assertion_expired")

    def _build_user(self, assertion: etree._Element, raw_xml: bytes) -> tuple[SSOUser, int]:
        name_id = assertion.find("./saml:Subject/saml:NameID", namespaces=NSMAP)
        provider_user_id = name_id.text.strip() if name_id is not None and name_id.text else ""
        if not provider_user_id:
            raise ValueError("missing_nameid")

        attributes = self._extract_attributes(assertion)
        email = self._mapped_attribute(attributes, "email")
        if not email and "@" in provider_user_id:
            email = provider_user_id

        required_attributes = self.config.extra_params.get("required_attributes", ["email"])
        if not isinstance(required_attributes, list):
            required_attributes = ["email"]
        for required in required_attributes:
            if required == "email" and not email:
                raise ValueError("missing_attribute")

        username = self._mapped_attribute(attributes, "username") or email or provider_user_id
        user = SSOUser(
            provider=self.name,
            provider_user_id=provider_user_id,
            email=email,
            username=username,
            name=self._mapped_attribute(attributes, "name"),
            first_name=self._mapped_attribute(attributes, "first_name"),
            last_name=self._mapped_attribute(attributes, "last_name"),
            email_verified=self._email_verified_from_attributes(attributes),
            raw_data={
                "attributes": attributes,
                "name_id": provider_user_id,
                "assertion_id": assertion.get("ID"),
                "response_sha256": hashlib.sha256(raw_xml).hexdigest(),
            },
        )

        return user, self._expires_in(assertion)

    def _extract_attributes(self, assertion: etree._Element) -> dict[str, list[str]]:
        attributes: dict[str, list[str]] = {}
        for attr in assertion.findall(
            ".//saml:AttributeStatement/saml:Attribute", namespaces=NSMAP
        ):
            name = attr.get("Name") or attr.get("FriendlyName")
            if not name:
                continue
            values = [
                value.text.strip()
                for value in attr.findall("./saml:AttributeValue", namespaces=NSMAP)
                if value.text
            ]
            attributes[name] = values
            friendly_name = attr.get("FriendlyName")
            if friendly_name and friendly_name != name:
                attributes[friendly_name] = values
        return attributes

    def _mapped_attribute(self, attributes: dict[str, list[str]], field: str) -> str | None:
        configured = self.config.extra_params.get("attribute_mapping", {})
        names = configured.get(field) if isinstance(configured, dict) else None
        if isinstance(names, str):
            lookup_names = [names]
        elif isinstance(names, list):
            lookup_names = [str(name) for name in names]
        else:
            lookup_names = DEFAULT_ATTRIBUTE_MAPPING.get(field, [])

        for name in lookup_names:
            values = attributes.get(name)
            if values:
                return values[0]
        return None

    def _email_verified_from_attributes(self, attributes: dict[str, list[str]]) -> bool:
        """Return True only when the IdP explicitly attests email verification.

        A bare email attribute does not imply verification; treating it as verified
        amplifies email-based account-linking risk. Recognise common IdP claim names
        (email_verified, http://schemas.../emailaddress where a verified flag is
        present) and only trust an explicit truthy attestation.
        """
        for claim_name in ("email_verified", "EmailVerified"):
            values = attributes.get(claim_name)
            if values and str(values[0]).strip().lower() in {"true", "1", "yes"}:
                return True
        return False

    def _configured_certificates(self) -> list[str]:
        # Issue #3551: Support idp_certificate field name used by frontend
        # Read order: idp_certificate -> idp_x509_cert -> x509cert -> metadata
        values = (
            self.config.extra_params.get("idp_certificate")
            or self.config.extra_params.get("idp_x509_cert")
            or self.config.extra_params.get("x509cert")
        )
        if not values:
            metadata = self._load_idp_metadata()
            values = self._extract_certs_from_metadata_root(metadata)
        if isinstance(values, str):
            return [self._normalize_certificate(values)]
        if isinstance(values, list):
            return [self._normalize_certificate(str(value)) for value in values if value]
        return []

    def _extract_certs_from_metadata(self, metadata_xml: Any) -> list[str]:
        if not isinstance(metadata_xml, str) or not metadata_xml.strip():
            return []
        root = self._parse_xml(metadata_xml.encode("utf-8"))
        return self._extract_certs_from_metadata_root(root)

    def _extract_certs_from_metadata_root(self, root: etree._Element | None) -> list[str]:
        if root is None:
            return []
        return [
            node.text.strip()
            for node in root.findall(".//ds:X509Certificate", namespaces=NSMAP)
            if node.text
        ]

    def _load_idp_metadata(self) -> etree._Element | None:
        if self._metadata_root is not None:
            return self._metadata_root

        metadata_xml = self.config.extra_params.get("idp_metadata_xml")
        if isinstance(metadata_xml, str) and metadata_xml.strip():
            self._metadata_root = self._parse_xml(metadata_xml.encode("utf-8"))
            return self._metadata_root

        metadata_url = self.config.extra_params.get("idp_metadata_url")
        if not isinstance(metadata_url, str) or not metadata_url.strip():
            return None

        try:
            response = safe_request("GET", metadata_url, timeout=10, allow_redirects=False)
            if 300 <= response.status_code < 400:
                raise ValueError("metadata_redirect_blocked")
            response.raise_for_status()
            self._metadata_root = self._parse_xml(response.content)
            return self._metadata_root
        except (OutboundUrlBlockedError, requests.exceptions.RequestException) as e:
            logger.warning(f"Failed to load IdP metadata from {metadata_url}: {e}")
            return None

    def _expires_in(self, assertion: etree._Element) -> int:
        conditions = assertion.find("./saml:Conditions", namespaces=NSMAP)
        if conditions is not None and conditions.get("NotOnOrAfter"):
            expires_at = self._parse_saml_datetime(str(conditions.get("NotOnOrAfter")))
            return max(1, int((expires_at - self._now()).total_seconds()))
        return DEFAULT_SESSION_SECONDS

    def _clock_skew(self) -> timedelta:
        seconds = self.config.extra_params.get("clock_skew_seconds", DEFAULT_CLOCK_SKEW_SECONDS)
        try:
            return timedelta(seconds=max(int(seconds), 0))
        except (TypeError, ValueError):
            return timedelta(seconds=DEFAULT_CLOCK_SKEW_SECONDS)

    def _skewed_now(self, past: bool = False) -> datetime:
        return self._now() - self._clock_skew() if past else self._now() + self._clock_skew()

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _parse_xml(raw_xml: bytes) -> etree._Element:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        return cast("etree._Element", etree.fromstring(raw_xml, parser=parser))

    @staticmethod
    def _parse_saml_datetime(value: str) -> datetime:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _normalize_certificate(value: str) -> str:
        stripped = value.strip()
        if "BEGIN CERTIFICATE" in stripped:
            return stripped
        compact = "".join(stripped.split())
        lines = [compact[i : i + 64] for i in range(0, len(compact), 64)]
        return "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----"

    @staticmethod
    def _deflate_and_base64(raw_xml: bytes) -> str:
        compressor = zlib.compressobj(wbits=-15)
        compressed = compressor.compress(raw_xml) + compressor.flush()
        return base64.b64encode(compressed).decode("ascii")

    @staticmethod
    def _build_session_token(raw_xml: bytes) -> str:
        return (
            SAML_PLACEHOLDER_TOKEN_PREFIX
            + hashlib.sha256(raw_xml + secrets.token_bytes(16)).hexdigest()
        )

    @staticmethod
    def generate_request_id() -> str:
        return "_" + secrets.token_urlsafe(32)

    # ========================================================================
    # Issue #2174 F7: SAML Single Logout (SLO) Support
    # ========================================================================

    @property
    def idp_slo_url(self) -> str | None:
        """Return the IdP Single Logout URL if configured.

        Looks for the SLO endpoint in order:
        1. Extra params (idp_slo_url)
        2. Loaded from IdP metadata
        Returns None if not found.
        """
        configured = self.config.extra_params.get("idp_slo_url")
        if configured:
            return str(configured)
        metadata = self._load_idp_metadata()
        if metadata is None:
            return None
        services = metadata.findall(
            ".//md:IDPSSODescriptor/md:SingleLogoutService",
            namespaces=NSMAP,
        )
        # Prefer HTTP-Redirect binding for logout
        redirect_service = next(
            (service for service in services if service.get("Binding") == SAML_REDIRECT_BINDING),
            None,
        )
        service = (
            redirect_service
            if redirect_service is not None
            else (services[0] if services else None)
        )
        return str(service.get("Location") or "") if service is not None else None

    def build_logout_request(
        self,
        name_id: str,
        session_index: str | None = None,
        relay_state: str | None = None,
    ) -> tuple[str, str]:
        """Build a SAML LogoutRequest for SP-initiated logout.

        Issue #2174 F7: SAML SLO protocol layer.

        Args:
            name_id: The NameID from the original SAML assertion.
            session_index: Optional SessionIndex from the assertion.
            relay_state: Optional state to round-trip through the IdP.

        Returns:
            tuple: (logout_url, logout_request_id) where logout_url is the
            complete URL to redirect the user to, and logout_request_id is
            the ID of the generated LogoutRequest for validation.

        Raises:
            ValueError: If IdP SLO URL is not configured.
        """
        slo_url = self.idp_slo_url
        if not slo_url:
            raise ValueError("SAML IdP Single Logout URL is not configured")

        assert_public_http_url(slo_url)

        request_id = self.generate_request_id()
        now = self._now().isoformat(timespec="seconds").replace("+00:00", "Z")

        # Build LogoutRequest XML
        root = etree.Element(
            f"{{{SAML_PROTOCOL_NS}}}LogoutRequest",
            nsmap=NSMAP,
            ID=request_id,
            Version="2.0",
            IssueInstant=now,
            Destination=slo_url,
        )
        etree.SubElement(root, f"{{{SAML_ASSERTION_NS}}}Issuer").text = self.sp_entity_id

        # Add NameID
        name_id_elem = etree.SubElement(
            root,
            f"{{{SAML_ASSERTION_NS}}}NameID",
            Format=self.nameid_format,
        )
        name_id_elem.text = name_id

        # Add SessionIndex if available
        if session_index:
            etree.SubElement(
                root,
                f"{{{SAML_PROTOCOL_NS}}}SessionIndex",
            ).text = session_index

        request_xml = etree.tostring(root, xml_declaration=False, encoding="UTF-8")
        encoded_request = self._deflate_and_base64(request_xml)

        # Build redirect URL
        params = {"SAMLRequest": encoded_request}
        if relay_state:
            params["RelayState"] = relay_state

        separator = "&" if urllib.parse.urlparse(slo_url).query else "?"
        logout_url = f"{slo_url}{separator}{urllib.parse.urlencode(params)}"

        return logout_url, request_id

    def validate_logout_response(
        self,
        saml_response: str,
        request_id: str | None = None,
    ) -> tuple[bool, str | None]:
        """Validate a SAML LogoutResponse from the IdP.

        Issue #2174 F7: SAML SLO protocol layer.

        Args:
            saml_response: Base64-encoded LogoutResponse XML.
            request_id: The ID of the original LogoutRequest (for InResponseTo check).

        Returns:
            tuple: (success, error_message) where success is True if the logout
            was successful, and error_message contains the error if not.
        """
        try:
            response_xml = base64.b64decode(saml_response, validate=True)
        except Exception as e:
            return False, f"LogoutResponse is not valid Base64: {e}"

        try:
            root = self._parse_xml(response_xml)

            # Verify signature if present
            if root.find(".//ds:Signature", namespaces=NSMAP) is not None:
                self._verify_signature(root)

            # Check status code
            status = root.find(".//samlp:StatusCode", namespaces=NSMAP)
            if status is None or status.get("Value") != SAML_SUCCESS_STATUS:
                status_msg = "logout_failed"
                if status is not None:
                    status_msg = status.get("Value", "logout_failed")
                return False, status_msg

            # Validate InResponseTo if we have a request_id
            if request_id:
                in_response_to = root.get("InResponseTo")
                if in_response_to != request_id:
                    logger.warning(
                        "SAML LogoutResponse InResponseTo mismatch: " "expected %s, got %s",
                        request_id,
                        in_response_to,
                    )
                    return False, "invalid_in_response_to"

            # Validate issuer
            issuer = root.find("./saml:Issuer", namespaces=NSMAP)
            if issuer is not None and issuer.text:
                expected_issuer = self.idp_entity_id
                if expected_issuer and issuer.text.strip() != expected_issuer:
                    return False, "invalid_issuer"

            return True, None

        except ValueError as e:
            return False, str(e)
        except Exception as e:
            logger.exception("Unexpected SAML LogoutResponse validation error")
            return False, f"validation_error: {e}"
