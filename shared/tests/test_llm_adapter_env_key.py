"""Only an explicit operator selection shares the provider budget."""
import pytest

from shared.llm.adapter import LLMConfig, build_adapter, classify_provider_error


def _google_vertex_cfg(api_key=None):
    return LLMConfig(
        provider="google",
        display_name="Gemini_test",
        base_url=None,
        api_key=api_key,
        model_name="gemini-x",
        max_tokens=64,
        temperature=0.2,
        timeout_seconds=60,
        config={"google_mode": "vertex_ai", "google_project": "p", "google_location": "l"},
    )


def test_vertex_refuses_disabled_auth_even_with_env_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-test-key")
    monkeypatch.setattr("shared.llm.sa_auth.service_account_auth_allowed", lambda: False)
    adapter = build_adapter(_google_vertex_cfg())
    from shared.llm.providers.google import _client
    with pytest.raises(ValueError, match="disabled"):
        _client(adapter.config)


def test_vertex_preserved_when_sa_allowed(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-test-key")
    monkeypatch.setattr("shared.llm.sa_auth.service_account_auth_allowed", lambda: True)
    adapter = build_adapter(_google_vertex_cfg())
    # SA auth is on: keep ADC/Vertex, do not consume the BYO key.
    assert adapter.config.config["google_mode"] == "vertex_ai"


def test_vertex_preserved_when_no_env_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("shared.llm.sa_auth.service_account_auth_allowed", lambda: False)
    adapter = build_adapter(_google_vertex_cfg())
    # No key to fall back to: stay vertex; the Google adapter raises its clear
    # SA-disabled error only at call time.
    assert adapter.config.config["google_mode"] == "vertex_ai"


def test_operator_selection_is_required_and_gemini_uses_google(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-env")
    cfg = LLMConfig(
        provider="gemini",
        display_name="g",
        base_url=None,
        api_key=None,
        model_name="gemini-x",
        max_tokens=64,
        temperature=0.2,
        timeout_seconds=60,
        config={"google_mode": "api_key"},
    )
    with pytest.raises(ValueError, match="No API key configured"):
        build_adapter(cfg)
    cfg.config["use_operator"] = True
    adapter = build_adapter(cfg)
    assert adapter.config.api_key == "AIza-env"
    cfg.base_url = "https://api.openai.com/v1"
    with pytest.raises(ValueError, match="Google"):
        build_adapter(cfg)


def test_stored_key_is_not_overridden_by_env(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-env")
    cfg = LLMConfig(
        provider="google",
        display_name="g",
        base_url=None,
        api_key="stored-key",
        model_name="gemini-x",
        max_tokens=64,
        temperature=0.2,
        timeout_seconds=60,
        config={"google_mode": "api_key"},
    )
    adapter = build_adapter(cfg)
    assert adapter.config.api_key == "stored-key"


@pytest.mark.parametrize("options", [{}, {"use_operator": True}])
def test_missing_key_is_a_permanent_authentication_failure(monkeypatch, options):
    """Bug-15041: a missing project or operator key gets the authentication
    guidance and is never retried, without reading the error text."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = LLMConfig(
        provider="openai",
        display_name="o",
        base_url=None,
        api_key=None,
        model_name="gpt",
        max_tokens=64,
        temperature=0.2,
        timeout_seconds=60,
        config=options,
    )
    with pytest.raises(ValueError, match="No API key configured") as caught:
        build_adapter(cfg)
    assert classify_provider_error(caught.value) == ("authentication", False)


def test_unreadable_project_key_never_uses_operator_credentials(monkeypatch):
    from cryptography.fernet import InvalidToken
    from shared.llm.adapter import decrypt_api_key

    def unreadable(_value):
        raise InvalidToken()

    monkeypatch.setenv("GOOGLE_API_KEY", "operator")
    monkeypatch.setattr("shared.security.credential_crypto.decrypt_str", unreadable)
    with pytest.raises(ValueError, match="Cannot read"):
        decrypt_api_key(b"invalid")
