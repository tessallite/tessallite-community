"""Tests for Bug-5942 (OIDC time-claim validation) and Bug-6033
(rehydrator claim-rule validation on import).

Bug-5942: verifies that the exchange_code path rejects expired, not-yet-valid,
and stale ID tokens.

Bug-6033: verifies that _validate_row_security_rule_on_import enforces the
same shape invariants the CRUD API enforces (Bug-5904 / Bug-5905) so
claim-sourced rules imported via snapshot are never silently inert.
"""
from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Bug-5942: OIDC time-claim validation
# ---------------------------------------------------------------------------

class TestOidcTimeClaims:
    """Test the time-claim validation in oidc_backend.exchange_code."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        """Provide a frozen 'now' for deterministic tests."""
        self.now = 1_700_000_000.0
        monkeypatch.setattr(time, "time", lambda: self.now)

    def _make_base_claims(self):
        return {
            "iss": "https://idp.example.com",
            "aud": "my-client-id",
            "email": "user@example.com",
            "name": "Test User",
            "exp": self.now + 3600,
            "iat": self.now - 10,
        }

    @pytest.mark.asyncio
    async def test_expired_token_rejected(self, monkeypatch):
        """A token whose exp is in the past (beyond skew) is rejected."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims["exp"] = self.now - 300  # expired 5 minutes ago

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is None

    @pytest.mark.asyncio
    async def test_expired_within_skew_accepted(self, monkeypatch):
        """A token whose exp is within the clock-skew window is accepted."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims["exp"] = self.now - 60  # 60s ago, within 120s skew

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is not None
        assert identity.email == "user@example.com"

    @pytest.mark.asyncio
    async def test_nbf_future_rejected(self, monkeypatch):
        """A token whose nbf is in the future (beyond skew) is rejected."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims["nbf"] = self.now + 300  # not valid for 5 more minutes

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is None

    @pytest.mark.asyncio
    async def test_nbf_within_skew_accepted(self, monkeypatch):
        """A token whose nbf is within the clock-skew window is accepted."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims["nbf"] = self.now + 60  # 60s from now, within 120s skew

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is not None

    @pytest.mark.asyncio
    async def test_stale_iat_rejected(self, monkeypatch):
        """A token issued more than 24h ago is rejected."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims["iat"] = self.now - 90_000  # ~25 hours ago

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is None

    @pytest.mark.asyncio
    async def test_valid_time_claims_accepted(self, monkeypatch):
        """A token with all time claims valid is accepted."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims["nbf"] = self.now - 10  # valid since 10s ago
        claims["iat"] = self.now - 10  # issued 10s ago
        claims["exp"] = self.now + 3600  # expires in 1h

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is not None
        assert identity.email == "user@example.com"

    @pytest.mark.asyncio
    async def test_missing_exp_rejected(self, monkeypatch):
        """OIDC Core S2 mandates exp; a token without it must be rejected."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        del claims["exp"]

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is None

    @pytest.mark.asyncio
    async def test_exp_exactly_at_skew_boundary_accepted(self, monkeypatch):
        """A token whose exp equals now - skew is still within tolerance."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        # exp + skew == now  =>  now > exp + skew is False  =>  accepted
        claims["exp"] = self.now - 120  # exactly at 120s skew boundary

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is not None

    @pytest.mark.asyncio
    async def test_nbf_exactly_at_skew_boundary_accepted(self, monkeypatch):
        """A token whose nbf equals now + skew is still within tolerance."""
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        # nbf - skew == now  =>  now < nbf - skew is False  =>  accepted
        claims["nbf"] = self.now + 120  # exactly at 120s skew boundary

        identity = await self._exchange_with_claims(
            monkeypatch, oidc_backend, claims
        )
        assert identity is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verified,accepted", [
        (False, False), ("false", False), (True, True), (None, True),
    ])
    async def test_an_unverified_email_is_refused(self, monkeypatch, verified, accepted):
        """A provider that marks the address unverified has not proved whose it
        is; an absent mark (common for enterprise providers) is accepted
        (Bug-14262)."""
        from shared.auth.backend import IdentityRefused
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        if verified is not None:
            claims["email_verified"] = verified
        if accepted:
            identity = await self._exchange_with_claims(monkeypatch, oidc_backend, claims)
            assert identity.email == "user@example.com"
        else:
            with pytest.raises(IdentityRefused, match="not verified"):
                await self._exchange_with_claims(monkeypatch, oidc_backend, claims)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("email", [None, "", "   "])
    async def test_a_missing_or_blank_email_is_refused(self, monkeypatch, email):
        """Admission and adoption strip the address, so a blank one is refused
        here with the provider's reason, as a missing one is (Bug-18843)."""
        from shared.auth.backend import IdentityRefused
        from src.auth import oidc_backend

        claims = self._make_base_claims()
        claims.pop("email")
        if email is not None:
            claims["email"] = email
        with pytest.raises(IdentityRefused, match="did not send an e-mail address"):
            await self._exchange_with_claims(monkeypatch, oidc_backend, claims)

    async def _exchange_with_claims(self, monkeypatch, oidc_backend, claims):
        """Run exchange_code with a mocked HTTP layer that returns
        the given claims as a decoded JWT."""
        import types

        # Mock get_oidc_config
        monkeypatch.setattr(
            oidc_backend, "get_oidc_config",
            lambda: {
                "issuer": "https://idp.example.com",
                "client_id": "my-client-id",
                "client_secret": "secret",
                "scopes": "openid email profile",
                "groups_claim": "groups",
            },
        )

        # Mock _discover
        async def mock_discover(issuer):
            return {
                "authorization_endpoint": "https://idp.example.com/authorize",
                "token_endpoint": "https://idp.example.com/token",
                "jwks_uri": "https://idp.example.com/.well-known/jwks.json",
            }
        monkeypatch.setattr(oidc_backend, "_discover", mock_discover)

        # Mock _fetch_jwks
        async def mock_fetch_jwks(uri):
            return {"keys": [{"kty": "RSA", "kid": "mock"}]}
        monkeypatch.setattr(oidc_backend, "_fetch_jwks", mock_fetch_jwks)

        # Mock httpx.AsyncClient for the token exchange
        class MockResponse:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "id_token": "mock_jwt_token",
                    "scope": "openid email profile",
                }

            @property
            def is_success(self):
                return True

        class MockClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def post(self, url, **kwargs):
                return MockResponse()

        monkeypatch.setattr(oidc_backend.httpx, "AsyncClient", MockClient)

        # Mock KeySet.import_key_set to return a dummy key set
        mock_key_set = types.SimpleNamespace()
        monkeypatch.setattr(
            oidc_backend.KeySet, "import_key_set",
            staticmethod(lambda jwks: mock_key_set),
        )

        # Mock joserfc_jwt.decode to return the claims directly
        mock_token = types.SimpleNamespace(claims=claims)
        monkeypatch.setattr(
            oidc_backend.joserfc_jwt, "decode",
            lambda raw, key_set: mock_token,
        )

        return await oidc_backend.exchange_code(
            "http://localhost:8001", "test-code"
        )


# ---------------------------------------------------------------------------
# Bug-6033: rehydrator claim-rule validation on import
# ---------------------------------------------------------------------------

class TestRehydratorClaimRuleValidation:
    """The import boundary never silently disables or repairs security."""

    def _validate(self, row):
        from shared.model_snapshot.import_contracts import _validate_row_security_rule_on_import
        _validate_row_security_rule_on_import(row, rule_label="test")

    @staticmethod
    def _rule():
        return {"name": "Region", "dimension_path": "region",
                "rule_type": "role_predicate",
                "predicate_expression": "dimension_equals('region', 'EMEA')",
                "applies_to_roles": ["viewer"], "attribute_source": "jwt_role",
                "attribute_claim_name": None, "is_enabled": True}

    def test_valid_rule_keeps_its_original_definition(self):
        from copy import deepcopy
        row = self._rule()
        original = deepcopy(row)
        self._validate(row)
        assert row == original

    @pytest.mark.parametrize("patch_values", [
        {"attribute_source": "oidc_scope", "attribute_claim_name": ""},
        {"attribute_source": "unsupported"},
        {"attribute_source": "oidc_scope", "attribute_claim_name": " department "},
        {"attribute_claim_name": 42},
    ])
    def test_invalid_imported_policy_refuses_without_disabling_it(self, patch_values):
        """Bug-12136: rejecting forbidden policy values preserves security."""
        from copy import deepcopy
        from shared.model_snapshot.rehydrator import SnapshotSchemaError
        row = {**self._rule(), **patch_values}
        original = deepcopy(row)
        with pytest.raises(SnapshotSchemaError):
            self._validate(row)
        assert row == original
        assert row["is_enabled"] is True
