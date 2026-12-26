"""Capture outcomes, fixture writes and isolation of the settings preview."""
import io
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError

import pytest


@pytest.fixture
def captures(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import screencap_lib

    monkeypatch.setattr(screencap_lib, "_results", [])
    return screencap_lib


def test_capture_outcome_includes_every_image_and_failure(captures):
    """A capture counts as successful only when every image it writes succeeds (Bug-14974)."""
    page = Mock(url="https://example.org/admin")

    def pair(page):
        captures.shoot(page, "overview")
        captures.shoot_clip(page, "detail", 0, 0, 20, 20)

    def partial(page):
        captures.shoot(page, "first")
        raise OSError("second image failed")

    assert captures.run_captures(page, [("pair", pair)]) == 0
    for callback in (lambda page: None, lambda page: captures.fail("panel", "missing")):
        assert captures.run_captures(page, [("pair", pair), ("panel", callback)]) == 1
    assert captures.run_captures(page, [("partial", partial)]) == 1


def test_failed_login_and_expired_session_never_write_images(captures, monkeypatch, capsys):
    """A failed sign-in or an expired session fails the captures and writes no image (Bug-14974)."""
    monkeypatch.setattr(captures, "EMAIL", "user@example.org")
    monkeypatch.setattr(captures, "PASSWORD", object())
    page = Mock(url="https://example.org/login/?next=/admin")
    callback = Mock()
    assert captures.run_captures(page, [("admin", callback)], authenticate=True) == 1
    callback.assert_not_called()
    assert "FAIL admin" in capsys.readouterr().out
    with pytest.raises(RuntimeError):
        captures.shoot(page, "admin")
    with pytest.raises(RuntimeError):
        captures.shoot_clip(page, "detail", 0, 0, 10, 10)
    page.screenshot.assert_not_called()
    captures.shoot(page, "login", login_screen=True)
    page.screenshot.assert_called_once()


@pytest.mark.parametrize("outcome,expected", [("ok", 0), ("failed capture", 1), ("failed sign-in", 1)])
def test_main_capture_exit_status_counts_only_its_own_captures(captures, monkeypatch, tmp_path, outcome, expected):
    """The main capture command exits by its own captures' outcomes only (Bug-14974, Bug-18460)."""
    for stem in ("overview", "detail", "mockup", "tenant-home", "canvas-overview"):
        (tmp_path / f"{stem}.txt").write_text("brief")
    browser = MagicMock()
    page = browser.return_value.__enter__.return_value.chromium.launch.return_value \
        .new_context.return_value.new_page.return_value
    page.url = "https://example.org/admin"
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(sync_playwright=browser))
    import screencap_capture as capture

    def sign_in(page):
        if outcome == "failed sign-in":
            raise RuntimeError("rejected")

    def pair(page):
        captures.shoot(page, "overview")
        captures.shoot_clip(page, "detail", 0, 0, 20, 20)

    def mockup(page):
        if outcome == "failed capture":
            raise OSError("render failed")
        captures.shoot(page, "mockup")

    tenant = Mock(side_effect=lambda page: captures.shoot(page, "tenant-home"))
    monkeypatch.setattr(captures, "login", sign_in)
    monkeypatch.setattr(captures, "ROOT", tmp_path)
    monkeypatch.setattr(capture, "ROOT", tmp_path)
    monkeypatch.setattr(capture, "_results", captures._results)
    monkeypatch.setattr(capture, "MOCK_REGISTRY", [("mockup", mockup)])
    monkeypatch.setattr(capture, "LIVE_REGISTRY", [("overview", pair)])
    monkeypatch.setattr(capture, "TENANT_REGISTRY", [("tenant-home", tenant)])

    assert capture.main() == expected
    assert tenant.called is (outcome != "failed sign-in")


@pytest.mark.parametrize("failed_write", ["Revenue", "gross_margin_pct", "EMEA manager scope", None])
def test_fixture_setup_stops_on_rejected_write(captures, monkeypatch, failed_write, capsys):
    """Fixture setup stops with a failure when a required write is rejected (Bug-14970)."""
    import extend_acme_for_help_captures as setup

    monkeypatch.setattr(setup, "api_login", lambda: "session")
    project = "/api/v1/projects/project/models"
    model = f"{project}/model"
    reads = {
        "/api/v1/projects": [{"slug": captures.PROJECT_SLUG, "id": "project"}],
        project: [{"slug": captures.MODEL_SLUG, "id": "model"}],
        f"{model}/sources": [{"id": "source"}],
        f"{model}/sources/source/tables": [{"id": "table", "table_type": "fact"}],
        f"{model}/measures": [],
        f"{model}/row-security": [],
    }
    writes = []

    def send(request, timeout):
        if request.get_method() == "POST":
            name = json.loads(request.data)["name"]
            writes.append(name)
            if name == failed_write:
                raise HTTPError(request.full_url, 422, "rejected", {}, None)
            body = {"id": name}
        else:
            body = reads[request.selector]
        response = io.BytesIO(json.dumps(body).encode())
        response.status = 200
        return response

    monkeypatch.setattr(setup.urllib.request, "urlopen", send)
    result = setup.main()
    if failed_write:
        assert result == 1
        assert writes[-1] == failed_write
        assert "Done." not in capsys.readouterr().out
    else:
        assert result == 0
        assert "gross_margin_pct" in writes and "Self-service analyst scope" in writes


@pytest.fixture
def browser_settings(captures):
    from shared.config.registry import surfaced_for_level

    page = Mock()
    preview = page.context.new_page.return_value
    live = [
        dict(key=d.key, label=d.label, type=d.type, ui_control=d.ui_control,
             restart_required=d.restart_required, env_var=d.env_var, value=d.default)
        for d in surfaced_for_level("system")
        if d.key in ("scheduler.retirement_hour", "auth.jwt_expire_minutes")
    ]

    def request(method, suffix="", value=None, *, authorized=True):
        route = Mock(request=SimpleNamespace(
            method=method, url=f"https://example.org/api/v1/system/settings{suffix}",
            post_data_json={"value": value},
        ))
        response = route.fetch.return_value
        response.ok = authorized
        response.json.return_value = {"items": [dict(item) for item in live]}
        preview.route.call_args.args[1](route)
        route.continue_.assert_not_called()
        if method == "GET" and not suffix:
            route.fetch.assert_called_once()
        else:
            route.fetch.assert_not_called()
        if not authorized:
            route.fulfill.assert_called_once_with(response=response)
            return None
        if route.abort.called:
            route.fulfill.assert_not_called()
            return None
        return route.fulfill.call_args.kwargs["json"]

    preview.goto.side_effect = lambda *args, **kwargs: request("GET")
    return page, live, request


@pytest.mark.parametrize("key,original,changed,restart", [
    ("scheduler.retirement_hour", 23, 0, True),
    ("auth.jwt_expire_minutes", 87, 88, False),
])
def test_preview_is_local_and_discarded_on_capture_error(browser_settings, key, original, changed, restart):
    """A settings preview never writes live settings and is discarded on error (Bug-14969, Bug-14978)."""
    import screencap_settings as settings

    page, live, request = browser_settings
    selected = next(item for item in live if item["key"] == key)
    selected.update(value=original, label="Deployment label")
    other = next(item for item in live if item["key"] != key)
    with pytest.raises(OSError):
        with settings._preview_page(page, key):
            assert request("GET")["items"] == live
            assert request("PUT", "/" + other["key"], changed) is None
            assert request("PUT", f"/{key}", original) is None
            assert request("PUT", f"/{key}", changed)["restart_required"] is restart
            assert request("GET")["items"] == [
                dict(item, value=changed) if item["key"] == key else item for item in live
            ]
            assert request("POST", "/restart-pending/clear") is None
            pending = request("GET", "/restart-pending")
            assert [entry["setting_key"] for entry in pending] == ([key] if restart else [])
            raise OSError("capture failed")
    page.context.new_page.return_value.close.assert_called_once()
    assert selected["value"] == original
    with settings._preview_page(page, key):
        assert request("GET")["items"] == live
        assert not request("GET", "/restart-pending")


@pytest.mark.parametrize("override", [
    "hidden", "missing", {"env_var": "ENV_OVERRIDE"}, {"restart_required": False},
    {"value": None}, {"ui_control": "number"},
])
def test_preview_refuses_missing_or_unsuitable_setting(browser_settings, override):
    """A preview runs only for a real, editable setting with the expected restart behaviour
    (Bug-18329, Bug-14969, Bug-14978)."""
    import screencap_settings as settings

    page, live, request = browser_settings
    key = settings.RETIREMENT_HOUR
    selected = next(item for item in live if item["key"] == key)
    if override == "hidden":
        key = "scheduler.refresh_check_minute"
    elif override == "missing":
        live.remove(selected)
    else:
        selected.update(override)

    def navigate(*args, **kwargs):
        assert request("GET")["items"] == live
        assert request("PUT", f"/{key}", 6) is None

    preview = page.context.new_page.return_value
    preview.goto.side_effect = navigate
    with pytest.raises(RuntimeError, match=key):
        with settings.settings_preview(page, key):
            pytest.fail("An unavailable setting became editable")
    preview.close.assert_called_once()


def test_preview_preserves_server_session_refusal(browser_settings):
    """A preview passes on the server's refusal of a signed-out read and saves nothing
    (Bug-18329, Bug-14969, Bug-14978)."""
    import screencap_settings as settings

    page, _, request = browser_settings
    preview = page.context.new_page.return_value

    def navigate(*args, **kwargs):
        request("GET")
        request("GET", authorized=False)
        assert request("PUT", f"/{settings.SESSION}", 61) is None

    preview.goto.side_effect = navigate
    with pytest.raises(RuntimeError, match=settings.SESSION):
        with settings.settings_preview(page, settings.SESSION):
            pytest.fail("Preview continued after session refusal")
    preview.close.assert_called_once()
