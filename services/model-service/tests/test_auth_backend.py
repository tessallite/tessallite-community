"""Tests for the auth backend protocol and chain."""
import pytest

from shared.auth.backend import AuthBackend, AuthChain, UserIdentity


class FakeSuccessBackend:
    name = "fake_success"

    async def authenticate(self, *, tenant_id, email, password, **kwargs):
        return UserIdentity(
            email=email,
            display_name="Fake User",
            source_backend=self.name,
        )


class FakeFailBackend:
    name = "fake_fail"

    async def authenticate(self, *, tenant_id, email, password, **kwargs):
        return None


class FakeErrorBackend:
    name = "fake_error"

    async def authenticate(self, *, tenant_id, email, password, **kwargs):
        raise RuntimeError("LDAP unreachable")


@pytest.mark.asyncio
async def test_chain_first_success_wins():
    chain = AuthChain([FakeFailBackend(), FakeSuccessBackend()])
    outcome = await chain.authenticate_outcome(
        tenant_id="t1", email="a@b.com", password="pw"
    )
    assert outcome.authenticated
    assert outcome.identity.source_backend == "fake_success"


@pytest.mark.asyncio
async def test_chain_all_fail_is_rejected():
    chain = AuthChain([FakeFailBackend(), FakeFailBackend()])
    outcome = await chain.authenticate_outcome(
        tenant_id="t1", email="a@b.com", password="pw"
    )
    assert outcome.status == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["unreachable first", "unreachable last"])
async def test_chain_reports_an_unreachable_backend_as_an_outage(order):
    """A backend that cannot check the password is an outage, never a wrong
    password, so sign-in answers 503 and lockout does not count it, whatever
    the backend order (Bug-13794, Bug-18842)."""
    backends = [FakeErrorBackend(), FakeFailBackend()]
    chain = AuthChain(backends if order == "unreachable first" else backends[::-1])
    outcome = await chain.authenticate_outcome(
        tenant_id="t1", email="a@b.com", password="pw"
    )
    assert outcome.backend_error
    assert outcome.backend_name == "fake_error"


@pytest.mark.asyncio
async def test_an_independent_backend_still_signs_in_while_an_earlier_one_is_unreachable():
    """A local account keeps signing in while the directory listed before it is
    down (Bug-18842)."""
    chain = AuthChain([FakeErrorBackend(), FakeSuccessBackend()])
    outcome = await chain.authenticate_outcome(
        tenant_id="t1", email="a@b.com", password="pw"
    )
    assert outcome.authenticated
    assert outcome.backend_name == "fake_success"


@pytest.mark.asyncio
async def test_a_deployment_wide_backend_sees_one_password_once_across_tenants():
    """A directory is the same for every tenant, so one cross-tenant sign-in
    binds to it once, and its answer (or outage) applies to each tenant
    (Bug-13795)."""
    class Directory:
        name = "ldap"
        deployment_wide = True
        calls = 0

        async def authenticate(self, *, tenant_id, email, password, **kwargs):
            Directory.calls += 1
            if password == "down":
                raise OSError("directory unreachable")
            return None

    chain = AuthChain([FakeFailBackend(), Directory()])
    for password, status in (("wrong", "rejected"), ("down", "backend_error")):
        Directory.calls = 0
        results: dict = {}
        outcomes = [
            await chain.authenticate_outcome(
                tenant_id=tenant, email="a@b.com", password=password, deployment_results=results,
            )
            for tenant in ("acme", "beta", "gamma")
        ]
        assert [o.status for o in outcomes] == [status] * 3
        assert Directory.calls == 1
    # Without a shared dict (one tenant per request) the directory is asked each time.
    Directory.calls = 0
    for tenant in ("acme", "beta"):
        await chain.authenticate_outcome(tenant_id=tenant, email="a@b.com", password="wrong")
    assert Directory.calls == 2


def test_backend_names():
    chain = AuthChain([FakeFailBackend(), FakeSuccessBackend()])
    assert chain.backend_names == ["fake_fail", "fake_success"]


def test_user_identity_fields():
    ui = UserIdentity(
        email="test@example.com",
        display_name="Test User",
        groups=["admin"],
        source_backend="local",
        raw_claims={"role": "admin"},
    )
    assert ui.email == "test@example.com"
    assert ui.display_name == "Test User"
    assert ui.groups == ["admin"]
    assert ui.source_backend == "local"
    assert ui.raw_claims["role"] == "admin"


def test_fake_backend_satisfies_protocol():
    assert isinstance(FakeSuccessBackend(), AuthBackend)
