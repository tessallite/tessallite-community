"""What the SAML service provider asks the IdP for and reads back.

The AuthnRequest and SP metadata ask for a standard email NameID, and a tenant's
own SAML settings (service-provider entity ID, attribute names) replace the
deployment's. Built with the real python3-saml library, so the assertions read
what an IdP actually receives.
"""
from __future__ import annotations

import base64
import zlib
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

import pytest

pytestmark = pytest.mark.unit

_IDP_XML = (
    '<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" '
    'xmlns:ds="http://www.w3.org/2000/09/xmldsig#" '
    'entityID="https://idp.example.com/saml/metadata">'
    '<md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
    '<md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data>'
    "<ds:X509Certificate>MIIFAKECERT</ds:X509Certificate>"
    "</ds:X509Data></ds:KeyInfo></md:KeyDescriptor>"
    '<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" '
    'Location="https://idp.example.com/sso"/>'
    "</md:IDPSSODescriptor></md:EntityDescriptor>"
)

_SAMLP = "{urn:oasis:names:tc:SAML:2.0:protocol}"
_MD = "{urn:oasis:names:tc:SAML:2.0:metadata}"


@pytest.fixture
def _inline_idp(monkeypatch):
    from shared.config.settings import get_settings

    monkeypatch.setenv("SAML_IDP_METADATA_URL", "")
    monkeypatch.setenv("SAML_IDP_METADATA_XML", _IDP_XML)
    monkeypatch.setenv("SAML_SP_ENTITY_ID", "https://sp.example.com")
    monkeypatch.setenv("SAML_ALLOWED_ENTITY_IDS", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_authn_request_and_sp_metadata_ask_for_standard_email_nameid(_inline_idp):
    from onelogin.saml2.constants import OneLogin_Saml2_Constants

    from src.auth.saml_backend import build_authn_request, get_sp_metadata

    built = build_authn_request("https://app.example.com")
    assert built is not None
    redirect_url, _request_id = built
    encoded = parse_qs(urlparse(redirect_url).query)["SAMLRequest"][0]
    request = ElementTree.fromstring(zlib.decompress(base64.b64decode(encoded), -15))
    policy = request.find(f"{_SAMLP}NameIDPolicy")
    assert policy is not None
    assert policy.get("Format") == OneLogin_Saml2_Constants.NAMEID_EMAIL_ADDRESS

    metadata = get_sp_metadata("https://app.example.com")
    assert metadata is not None
    formats = [
        e.text for e in ElementTree.fromstring(metadata).iter(f"{_MD}NameIDFormat")
    ]
    assert formats == [OneLogin_Saml2_Constants.NAMEID_EMAIL_ADDRESS]


@contextmanager
def _tenant_overlay(overlay: dict):
    from src.auth import sso_overlay

    token = sso_overlay._overlay.set(overlay)
    try:
        yield
    finally:
        sso_overlay._overlay.reset(token)


def _issuer(redirect_url: str) -> str:
    encoded = parse_qs(urlparse(redirect_url).query)["SAMLRequest"][0]
    request = ElementTree.fromstring(zlib.decompress(base64.b64decode(encoded), -15))
    return request.find("{urn:oasis:names:tc:SAML:2.0:assertion}Issuer").text


def test_a_tenant_names_its_own_service_provider_entity_id(_inline_idp):
    """Each tenant registers Tessallite at its IdP under its own entity ID (Bug-14022)."""
    from src.auth.saml_backend import build_authn_request

    with _tenant_overlay({"saml": {"sp_entity_id": "urn:tessallite:acme"}}):
        assert _issuer(build_authn_request("https://app.example.com")[0]) == "urn:tessallite:acme"
    with _tenant_overlay({"saml": {"sp_entity_id": " "}}):
        assert _issuer(build_authn_request("https://app.example.com")[0]) == "https://sp.example.com"


def test_an_assertion_is_read_with_the_tenant_attribute_names(_inline_idp, monkeypatch):
    """A tenant's IdP names e-mail, display name and groups its own way
    (Bug-14022). An empty or blank e-mail attribute is refused with a message
    naming it, never a generic failure; without the attribute the NameID is
    used, and a blank NameID is refused too (Bug-14262, Bug-18843). An attribute
    name the IdP repeats, as Keycloak does for roles, has its values joined; two
    different e-mail addresses are refused (Bug-19526)."""
    from onelogin.saml2 import auth as saml_auth
    from onelogin.saml2.response import OneLogin_Saml2_Response
    from onelogin.saml2.settings import OneLogin_Saml2_Settings

    from shared.auth.backend import IdentityRefused
    from src.auth.saml_backend import process_saml_response

    attrs = {"mail": ["ana@example.com"], "cn": ["Ana"], "roles": ["finance", "sales"], "email": ["other@example.com"]}
    nameid = {"value": "nameid@example.com"}

    class _Assertion:
        def __init__(self, _request, settings):
            self._settings = settings

        def process_response(self, request_id=None):
            pass

        def get_errors(self):
            return []

        def is_authenticated(self):
            return True

        def get_attributes(self):
            # One Attribute element per value, read by the library itself.
            elements = "".join(
                f'<saml:Attribute Name="{name}">'
                + (f"<saml:AttributeValue>{value}</saml:AttributeValue>" if value is not None else "")
                + "</saml:Attribute>"
                for name, values in attrs.items() for value in (values or [None])
            )
            xml = (
                '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
                'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"><saml:Assertion>'
                f"<saml:AttributeStatement>{elements}</saml:AttributeStatement></saml:Assertion></samlp:Response>"
            )
            settings = OneLogin_Saml2_Settings(self._settings, sp_validation_only=True)
            return OneLogin_Saml2_Response(settings, base64.b64encode(xml.encode())).get_attributes()

        def get_nameid(self):
            return nameid["value"]

        def get_last_assertion_id(self):
            return "_assertion"

        def get_last_assertion_not_on_or_after(self):
            return None

    monkeypatch.setattr(saml_auth, "OneLogin_Saml2_Auth", _Assertion)
    overlay = {"saml": {"email_attribute": "mail", "display_name_attribute": "cn", "groups_attribute": "roles"}}
    with _tenant_overlay(overlay):
        identity = process_saml_response("https://app.example.com", "response").identity
        assert (identity.email, identity.display_name, identity.groups) == ("ana@example.com", "Ana", ["finance", "sales"])
        assert identity.groups_claim_present

        attrs["mail"] = ["ana@example.com", "Ana@Example.com"]
        assert process_saml_response("https://app.example.com", "response").identity.email == "ana@example.com"
        attrs["mail"] = ["ana@example.com", "eve@example.com"]
        with pytest.raises(IdentityRefused, match="more than one address in the 'mail' attribute"):
            process_saml_response("https://app.example.com", "response")

        for empty in ([], [""], ["  \t"]):
            attrs["mail"] = empty
            with pytest.raises(IdentityRefused, match="empty 'mail' attribute"):
                process_saml_response("https://app.example.com", "response")

        del attrs["mail"]
        assert process_saml_response("https://app.example.com", "response").identity.email == "nameid@example.com"
        nameid["value"] = " "
        with pytest.raises(IdentityRefused, match="no 'mail' attribute and no NameID"):
            process_saml_response("https://app.example.com", "response")


def _request_issuer_and_acs(redirect_url: str) -> tuple[str, str]:
    encoded = parse_qs(urlparse(redirect_url).query)["SAMLRequest"][0]
    request = ElementTree.fromstring(zlib.decompress(base64.b64decode(encoded), -15))
    issuer = request.find("{urn:oasis:names:tc:SAML:2.0:assertion}Issuer").text
    return issuer, request.get("AssertionConsumerServiceURL")


def _metadata_entity_and_acs(xml: str) -> tuple[str, str]:
    root = ElementTree.fromstring(xml)
    return root.get("entityID"), root.find(f".//{_MD}AssertionConsumerService").get("Location")


@pytest.mark.asyncio
async def test_a_tenant_admin_downloads_the_metadata_its_workspace_signs_in_with(_inline_idp, monkeypatch):
    """The metadata a tenant administrator downloads names the same service
    provider and assertion consumer as that workspace's AuthnRequest: its own
    entity ID, the deployment's when it sets none, and its own identity
    provider when the deployment has none. Only a tenant administrator gets
    it, for their own workspace (Bug-14022, Bug-18844)."""
    from unittest.mock import AsyncMock

    import httpx

    from shared.config.settings import get_settings
    from src.api import sso
    from src.auth.middleware import CurrentUser, get_current_user
    from src.main import app

    digest = sso._hash_signin_key("link-key")
    overlays = {
        "acme": {"saml": {"sp_entity_id": "urn:tessallite:acme"}},
        "beta": {"saml": {"sp_entity_id": "urn:tessallite:beta"}},
        "inherits": {},
        "own-idp": {"saml": {"idp_metadata_xml": _IDP_XML, "sp_entity_id": "urn:tessallite:own"}},
    }

    async def load(tenant_id: str) -> dict:
        return {**overlays[tenant_id], "signin_link_hash": digest}

    async def granted(state, _flow, _nonce):
        # The workspace's private sign-in link was opened in this browser.
        return state, None, digest, None

    # _inline_idp reloads the settings, so the deployment's public origin is set
    # where a reload reads it.
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://sso.test.example")
    monkeypatch.setenv("LICENSE_ENFORCEMENT_ENABLED", "false")
    get_settings.cache_clear()

    monkeypatch.setattr("src.auth.sso_overlay.load_tenant_overlay", load)
    monkeypatch.setattr("src.api.sso.load_tenant_overlay", load)
    monkeypatch.setattr("src.api.sso.consume_state", granted)
    monkeypatch.setattr("src.api.sso.create_state", AsyncMock(return_value=("st", "n", "on", "cv")))
    monkeypatch.setattr("src.api.sso.set_state_request_id", AsyncMock())

    async def exchange(tenant: str, role: str = "tenant_admin"):
        user = CurrentUser(user_id="a@example.com", tenant_id=tenant, email="a@example.com", role=role)
        app.dependency_overrides[get_current_user] = lambda: user
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            ) as client:
                metadata = await client.get("/api/v1/auth/sso-config/saml-metadata")
                client.cookies.set(sso._SIGNIN_COOKIE, f"{tenant}.nonce")
                login = await client.get(f"/api/v1/auth/saml/login?tenant_id={tenant}", follow_redirects=False)
        finally:
            app.dependency_overrides.pop(get_current_user, None)
        return metadata, login

    expected = {
        "acme": "urn:tessallite:acme", "beta": "urn:tessallite:beta",
        "inherits": "https://sp.example.com", "own-idp": "urn:tessallite:own",
    }
    acs = get_settings().PUBLIC_BASE_URL.rstrip("/") + "/api/v1/auth/saml/acs"
    for tenant, entity_id in expected.items():
        if tenant == "own-idp":
            monkeypatch.setenv("SAML_IDP_METADATA_XML", "")
            get_settings.cache_clear()
        metadata, login = await exchange(tenant)
        assert metadata.status_code == 200, (tenant, metadata.text)
        assert login.status_code == 302, (tenant, login.text)
        request = _request_issuer_and_acs(login.headers["location"])
        assert _metadata_entity_and_acs(metadata.text) == request == (entity_id, acs), tenant

    refused, _login = await exchange("acme", role="member")
    assert refused.status_code == 403
