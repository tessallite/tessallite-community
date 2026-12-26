"""Unit tests for shared.git.model_repo (Lane 9: ephemeral git against a project remote).

Tests run real git commands against a bare repository in ``tmp_path`` used as the
remote (``file://``). They require ``git`` on PATH; if missing the module is skipped.
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import yaml

from shared.model_snapshot.yaml_serialiser import legacy_git_artifacts, snapshot_to_yaml

try:
    subprocess.run(["git", "--version"], capture_output=True, timeout=10, check=True)
except (FileNotFoundError, subprocess.SubprocessError):
    pytest.skip("git CLI not available", allow_module_level=True)

from tessallite.shared.git import model_repo
from tessallite.shared.git.model_repo import (
    GitConflictError,
    GitError,
    GitVersionMismatchError,
    GitRemote,
    check_remote,
    commit_layout,
    commit_model,
    commit_restore,
    get_diff,
    get_file_at,
    get_log,
    ensure_model_version,
    tag_deploy,
)

PROJECT = "acme-demo"
MODEL = "sales_model"


def _run(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    ).stdout


@pytest.fixture
def bare(tmp_path) -> Path:
    path = tmp_path / "remote.git"
    _run("init", "-q", "--bare", "-b", "main", str(path), cwd=tmp_path)
    _run("config", "uploadpack.allowFilter", "true", cwd=path)
    return path


@pytest.fixture
def remote(bare) -> GitRemote:
    return GitRemote(url=bare.as_uri(), branch="main")


@pytest.fixture(autouse=True)
def _private_tmp(tmp_path, monkeypatch):
    """Ephemeral clones go under a private folder so the tests can see them vanish."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    return work


def _version_id(version: int) -> UUID:
    return UUID(int=version)


def _save(remote, version, *, model=MODEL, project=PROJECT, yaml="model: {}\n", summary=None, version_id=None):
    return commit_model(
        remote=remote, project_slug=project, model_slug=model, model_yaml=yaml,
        layout_json={"nodes": [version]}, summary=summary or f"save {version}",
        author_email="dev@acme.example", version_number=version,
        version_id=version_id or _version_id(version),
    )


# ---- validation ----

class TestValidation:
    @pytest.mark.parametrize("bad", ["", "UPPER", "a/b", "../x", "a\n", "x" * 65])
    def test_invalid_project_slug(self, remote, bad):
        with pytest.raises(ValueError):
            _save(remote, 1, project=bad)

    @pytest.mark.parametrize("bad", ["", "1abc", "a-b", "a/b", "a\n"])
    def test_invalid_model_slug(self, remote, bad):
        with pytest.raises(ValueError):
            _save(remote, 1, model=bad)

    def test_project_charset_matches_project_create(self):
        from tessallite.shared.schemas.domains.tenants_projects import ProjectCreate

        pattern = next(
            m.pattern for m in ProjectCreate.model_fields["slug"].metadata if hasattr(m, "pattern")
        )
        assert pattern == r"^[a-z0-9_-]+$", "ProjectCreate.slug moved; update _PROJECT_SLUG_RE"
        for slug in ("acme-demo", "a-b-c", "project_1", "x", "0"):
            assert model_repo._PROJECT_SLUG_RE.fullmatch(slug)

    def test_model_charset_is_not_narrower_than_the_bi_safe_contract(self):
        from tessallite.shared.model_snapshot.slug_utils import validate_bi_safe_slug

        for slug in ("modelx", "SalesModel", "Sales_2024", "_private", "M"):
            validate_bi_safe_slug(slug)
            assert model_repo._MODEL_SLUG_RE.fullmatch(slug)

    def test_rejects_bad_sha_and_filename(self, remote):
        _save(remote, 1)
        with pytest.raises(ValueError):
            get_diff(remote, PROJECT, MODEL, "ABC", "abcd")
        with pytest.raises(ValueError):
            get_file_at(remote, PROJECT, MODEL, "abcd", "secrets.txt")

    @pytest.mark.parametrize("url", [
        "https://user:pat@git.example.com/r.git",
        "https://git.example.com/r.git?token=secret",
        "--upload-pack=touch marker;",
        "ext::sh -c touch% marker",
        "/local/repo.git",
        " https://git.example.com/r.git",
        "https://git.example.com/r.git\n",
        "https://git.example.com/\x00r.git",
    ])
    def test_remote_options_commands_and_embedded_credentials_are_refused(self, url):
        with pytest.raises(ValueError):
            GitRemote(url=url)

    def test_unsafe_branch_is_refused(self):
        with pytest.raises(ValueError):
            GitRemote(url="https://git.example.com/r.git", branch="a..b")


# ---- save, restore, deploy, history ----

class TestRoundTrip:
    def test_first_save_creates_the_branch_and_tags_the_version(self, remote, bare):
        sha = _save(remote, 1, summary="first")
        assert sha
        assert _run("rev-parse", "--short", "main", cwd=bare).strip() == sha
        assert f"{PROJECT}/{MODEL}/{_version_id(1)}/v1" in _run("tag", cwd=bare).split()
        files = _run("ls-tree", "-r", "--name-only", "main", cwd=bare).split()
        assert f"projects/{PROJECT}/models/{MODEL}/model.yaml" in files

    def test_retry_accepts_matching_remote_tag_without_duplicate_and_rejects_mismatch(self, remote, bare):
        _save(remote, 1, yaml="model: {a: 1}\n")
        kwargs = dict(remote=remote, project_slug=PROJECT, model_slug=MODEL,
                      model_yaml="model: {a: 1}\n", layout_json={"nodes": [1]},
                      summary="save 1", author_email="dev@acme.example", version_number=1,
                      version_id=_version_id(1))
        assert ensure_model_version(**kwargs) is None
        assert len(_run("log", "--format=%s", "main", cwd=bare).splitlines()) == 1
        with pytest.raises(GitVersionMismatchError):
            ensure_model_version(**{**kwargs, "model_yaml": "model: {a: 2}\n"})
        assert len(_run("log", "--format=%s", "main", cwd=bare).splitlines()) == 1

    def test_retrying_an_old_version_tags_it_without_regressing_the_branch(self, remote, bare):
        """Bug-10476: v1's save failed, v2 saved; retrying v1 must tag v1 with
        v1's files but leave the branch serving v2's files."""
        _save(remote, 3, model="other")
        _save(remote, 2, yaml="formula: version_two\n")
        head = _run("rev-parse", "main", cwd=bare).strip()
        v2 = _run("rev-parse", f"{PROJECT}/{MODEL}/{_version_id(2)}/v2", cwd=bare).strip()
        rel = f"projects/{PROJECT}/models/{MODEL}"
        kwargs = dict(remote=remote, project_slug=PROJECT, model_slug=MODEL,
                      model_yaml="formula: version_one\n", layout_json={},
                      summary="save 1", author_email="dev@acme.example", version_number=1,
                      version_id=_version_id(1))

        assert ensure_model_version(**kwargs, update_branch=False)

        assert _run("rev-parse", "main", cwd=bare).strip() == head
        assert _run("show", f"main:{rel}/model.yaml", cwd=bare) == "formula: version_two\n"
        assert _run("show", f"{PROJECT}/{MODEL}/{_version_id(1)}/v1:{rel}/model.yaml", cwd=bare) == "formula: version_one\n"
        assert _run("rev-parse", f"{PROJECT}/{MODEL}/{_version_id(2)}/v2", cwd=bare).strip() == v2
        # A repeated retry finds the matching tag and changes nothing.
        assert ensure_model_version(**kwargs, update_branch=False) is None
        assert _run("rev-parse", "main", cwd=bare).strip() == head

        current = f"{PROJECT}/{MODEL}/{_version_id(1)}/v1"
        old = _run("rev-parse", current, cwd=bare).strip()
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=_version_id(1))
        entries = get_log(remote, PROJECT, MODEL)
        assert [row["sha"] for row in entries] == [old, v2]
        assert sorted(entries[0]["tags"]) == ["deploy/v1", "v1"]
        assert get_log(remote, PROJECT, MODEL, limit=1, offset=1) == entries[1:]
        assert get_file_at(remote, PROJECT, MODEL, old, "model.yaml") == "formula: version_one\n"
        assert "+formula: version_two" in get_diff(remote, PROJECT, MODEL, old, v2)
        assert get_log(remote, PROJECT, "other")[0]["version"] == 3

        # Only a legacy tag now reaches the old save. A branch and a tag of
        # another model pointing at that same commit must not keep it visible.
        legacy = f"{PROJECT}/{MODEL}/v1"
        _run("tag", legacy, old, cwd=bare)
        _run("tag", "-d", current, f"{PROJECT}/{MODEL}/{_version_id(1)}/deploy/v1", cwd=bare)
        assert get_log(remote, PROJECT, MODEL)[0]["tags"] == ["v1"]
        _run("branch", "unrelated", old, cwd=bare)
        _run("tag", f"{PROJECT}/other/v9", old, cwd=bare)
        _run("tag", "-d", legacy, cwd=bare)
        assert [entry["sha"] for entry in get_log(remote, PROJECT, MODEL)] == [v2]
        assert _run("rev-parse", "main", cwd=bare).strip() == v2

    def test_recreated_model_can_save_retry_and_deploy_reused_number(self, remote, bare):
        first = _save(remote, 1, yaml="model: {a: 1}\n")
        old_ref = f"{PROJECT}/{MODEL}/{_version_id(1)}/v1"
        new_id = uuid4()
        kwargs = dict(
            remote=remote, project_slug=PROJECT, model_slug=MODEL,
            model_yaml="model: {a: 1}\n", layout_json={"nodes": [1]},
            summary="new model", author_email="dev@acme.example", version_number=1,
            version_id=new_id,
        )

        second = ensure_model_version(**kwargs)
        assert second and second != first
        assert ensure_model_version(**kwargs) is None
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=new_id)
        assert _run("rev-parse", "--short", old_ref, cwd=bare).strip() == first
        deploy_ref = f"{PROJECT}/{MODEL}/{new_id}/deploy/v1"
        assert _run("rev-parse", "--short", deploy_ref, cwd=bare).strip() == second
        assert {entry["sha"][:7]: set(entry["tags"]) for entry in get_log(remote, PROJECT, MODEL)} == {
            second[:7]: {"v1", "deploy/v1"}, first[:7]: {"v1"},
        }

    @pytest.mark.parametrize("expanded", [False, True])
    def test_legacy_version_can_be_tagged_only_with_matching_saved_files(self, remote, bare, tmp_path, expanded):
        snapshot = {
            "model": {"slug": MODEL, "display_name": "Sales", "aggregations_enabled": False, "max_aggregates": 0},
            "tables": [{"id": "t", "alias": "orders", "display_name": "Orders", "physical_name": "sales.orders"}],
            "columns": [{"id": "c", "model_table_id": "t", "column_name": "amount", "data_type": "numeric"}],
            "measures": [{"name": "Revenue", "source_column_id": "c", "default_agg": "sum"}],
        }
        original = yaml.safe_dump({
            "model": {"name": MODEL, "display_name": "Sales"},
            "tables": [{"name": "orders", "source_table": "sales.orders"}],
            "measures": [{"name": "Revenue", "table": "orders", "column": "amount", "aggregation": "sum"}],
        }, sort_keys=False)
        current = snapshot_to_yaml(snapshot)
        assert yaml.safe_load(current)["tables"][0]["columns"][0]["data_type"] == "numeric"
        work = tmp_path / "legacy"
        _run("clone", "-q", remote.url, str(work), cwd=tmp_path)
        folder = work / f"projects/{PROJECT}/models/{MODEL}"
        folder.mkdir(parents=True)
        (folder / "model.yaml").write_text(current if expanded else original)
        (folder / "canvas_layout.json").write_text("{}\n")
        (folder / ".version").write_text('{"version": 1}\n')
        _run("add", ".", cwd=work)
        _run("-c", "user.name=A", "-c", "user.email=a@example.invalid",
             "commit", "-qm", "[model] v1: original", cwd=work)
        legacy_tag = f"{PROJECT}/{MODEL}/v1"
        _run("tag", legacy_tag, cwd=work)
        _run("push", "-q", "origin", "HEAD:main", legacy_tag, cwd=work)

        saved = _run("rev-parse", legacy_tag, cwd=bare)
        _run("tag", f"{PROJECT}/{MODEL}/v3", legacy_tag, cwd=bare)
        with pytest.raises(GitVersionMismatchError):
            tag_deploy(
                remote, PROJECT, MODEL, 3, version_id=_version_id(3),
                legacy_files=lambda: (legacy_git_artifacts(snapshot), {}),
            )
        _save(remote, 2)
        tip = _run("rev-parse", "main", cwd=bare)
        assert tip != saved

        def deploy(selected, layout):
            tag_deploy(
                remote, PROJECT, MODEL, 1, version_id=_version_id(1),
                legacy_files=lambda: (legacy_git_artifacts(selected), layout),
            )

        with pytest.raises(GitVersionMismatchError):
            deploy({**snapshot, "measures": [{**snapshot["measures"][0], "default_agg": "max"}]}, {})
        if expanded:
            with pytest.raises(GitVersionMismatchError):
                deploy({**snapshot, "columns": [{**snapshot["columns"][0], "data_type": "integer"}]}, {})
        with pytest.raises(GitVersionMismatchError):
            deploy(snapshot, {"nodes": [1]})
        deploy_ref = f"{PROJECT}/{MODEL}/{_version_id(1)}/deploy/v1"
        assert not _run("tag", "--list", deploy_ref, cwd=bare)
        deploy(snapshot, {})
        assert _run("rev-parse", deploy_ref, cwd=bare) == saved
        assert _run("rev-parse", legacy_tag, cwd=bare) == saved
        assert _run("rev-parse", "main", cwd=bare) == tip
        entry = next(row for row in get_log(remote, PROJECT, MODEL) if row["version"] == 1)
        assert set(entry["tags"]) == {"deploy/v1", "v1", "v3"}

    def test_log_shows_saves_restores_layouts_and_deploys(self, remote):
        _save(remote, 1)
        _save(remote, 2, yaml="model: {b: 1}\n")
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=_version_id(1))
        commit_restore(
            remote=remote, project_slug=PROJECT, model_slug=MODEL, model_yaml="model: {}\n",
            layout_json={}, author_email="dev@acme.example", restored_from=1, new_version=3, version_id=_version_id(3),
        )
        commit_layout(remote, PROJECT, MODEL, {"x": 1}, None, "dev@acme.example")
        log = get_log(remote, PROJECT, MODEL)
        assert [e["type"] for e in log] == ["layout", "restore", "model", "model"]
        assert [e["version"] for e in log] == [None, 1, 2, 1]
        assert log[1]["tags"] == ["v3"]
        assert sorted(log[3]["tags"]) == ["deploy/v1", "v1"]
        assert log[0]["message"] == "[layout] layout update"
        assert get_log(remote, PROJECT, MODEL, limit=1, offset=1)[0]["type"] == "restore"
        assert get_log(remote, PROJECT, MODEL, offset=10) == []

    def test_redeploying_same_version_keeps_one_deploy_tag(self, remote, bare):
        _save(remote, 1)
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=_version_id(1))
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=_version_id(1))
        assert _run("tag", cwd=bare).split().count(f"{PROJECT}/{MODEL}/{_version_id(1)}/deploy/v1") == 1

    @pytest.mark.parametrize("model", [MODEL, "SalesModel"])
    def test_two_models_and_projects_share_a_remote_without_colliding(self, remote, model):
        _save(remote, 1, model=model, yaml="model: {source: first}\n")
        _save(remote, 1, model="budget_model")
        _save(remote, 1, model=model, project="other-project", yaml="model: {source: second}\n")
        tag_deploy(remote, PROJECT, model, 1, version_id=_version_id(1))
        tag_deploy(remote, "other-project", model, 1, version_id=_version_id(1))
        first = get_log(remote, PROJECT, model)
        second = get_log(remote, "other-project", model)
        assert len(first) == len(second) == 1
        assert sorted(first[0]["tags"]) == sorted(second[0]["tags"]) == ["deploy/v1", "v1"]
        assert get_file_at(remote, PROJECT, model, first[0]["sha"], "model.yaml") == "model: {source: first}\n"
        assert get_file_at(remote, "other-project", model, second[0]["sha"], "model.yaml") == "model: {source: second}\n"

    def test_diff_and_file_at(self, remote):
        _save(remote, 1, yaml="model: {a: 1}\n")
        _save(remote, 2, yaml="model: {a: 2}\n")
        new, old = (e["sha"] for e in get_log(remote, PROJECT, MODEL))
        assert "+model: {a: 2}" in get_diff(remote, PROJECT, MODEL, old, new)
        assert get_file_at(remote, PROJECT, MODEL, old, "model.yaml") == "model: {a: 1}\n"
        layout = json.loads(get_file_at(remote, PROJECT, MODEL, new, "canvas_layout.json"))
        assert layout == {"nodes": [2]}

    def test_layout_round_trips_unknown_presentation_fields(self, remote):
        layout = {"tables": {"f": {"x": 1, "pinned": True}}, "futureField": {"nested": [1, 2]}}
        sha = commit_layout(remote, PROJECT, MODEL, layout, "pin", "dev@acme.example")
        full = get_log(remote, PROJECT, MODEL)[0]["sha"]
        assert full.startswith(sha)
        assert json.loads(get_file_at(remote, PROJECT, MODEL, full, "canvas_layout.json")) == layout

    def test_history_of_a_new_remote_is_empty(self, remote):
        assert get_log(remote, PROJECT, MODEL) == []
        with pytest.raises(GitError):
            get_diff(remote, PROJECT, MODEL, "abcd", "abce")

    def test_history_read_failure_is_propagated_after_clone(self, remote, monkeypatch):
        _save(remote, 1)
        real_git = model_repo._git

        def fail_log(repo, *args, **kwargs):
            if args[0] == "log":
                raise GitError(["git", "log"], 128, "missing tree")
            return real_git(repo, *args, **kwargs)

        monkeypatch.setattr(model_repo, "_git", fail_log)
        with pytest.raises(GitError, match="git log failed"):
            get_log(remote, PROJECT, MODEL)

    def test_commit_message_is_sanitised(self, remote):
        commit_layout(remote, PROJECT, MODEL, {"a": 1}, "hello\x00world\x07" + "x" * 600, "d@a.e")
        message = get_log(remote, PROJECT, MODEL)[0]["message"]
        assert message.startswith("[layout] helloworld") and len(message) <= 500

    def test_nothing_is_left_on_disk(self, remote, _private_tmp):
        _save(remote, 1)
        get_log(remote, PROJECT, MODEL)
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=_version_id(1))
        assert list(_private_tmp.iterdir()) == []

    def test_unreachable_remote_raises(self, tmp_path):
        missing = GitRemote(url=(tmp_path / "nope.git").as_uri())
        with pytest.raises(GitError):
            _save(missing, 1)
        with pytest.raises(GitError):
            check_remote(missing)


# ---- concurrent saves ----

def _competing_save(bare: Path, tmp_path: Path, n: int) -> None:
    other = tmp_path / f"other{n}"
    _run("clone", "-q", bare.as_uri(), str(other), cwd=tmp_path)
    (other / f"note{n}.txt").write_text(str(n))
    _run("add", ".", cwd=other)
    _run("-c", "user.name=o", "-c", "user.email=o@x", "commit", "-q", "-m", f"other {n}", cwd=other)
    _run("push", "-q", "origin", "HEAD:main", cwd=other)


class TestConcurrentSaves:
    def test_retry_recognises_version_pushed_while_it_was_in_progress(self, remote, bare, monkeypatch):
        _save(remote, 1)
        real_git, raced = model_repo._git, []

        def racing_git(repo, *args, **kwargs):
            if args[:1] == ("push",) and not raced:
                raced.append(True)
                _save(remote, 2, yaml="model: {a: 2}\n")
            return real_git(repo, *args, **kwargs)

        monkeypatch.setattr(model_repo, "_git", racing_git)
        assert ensure_model_version(
            remote, PROJECT, MODEL, "model: {a: 2}\n", {"nodes": [2]},
            "retry save", "dev@acme.example", 2, version_id=_version_id(2),
        ) is None
        assert _run("log", "--format=%s", "main", cwd=bare).splitlines() == [
            "[model] v2: save 2", "[model] v1: save 1",
        ]

    def test_a_push_race_is_retried_once_on_the_new_branch_head(self, remote, bare, tmp_path, monkeypatch):
        _save(remote, 1)
        real_git, raced = model_repo._git, []

        def racing_git(repo, *args, **kwargs):
            if args[:1] == ("push",) and not raced:
                raced.append(True)
                _competing_save(bare, tmp_path, 1)
            return real_git(repo, *args, **kwargs)

        monkeypatch.setattr(model_repo, "_git", racing_git)
        _save(remote, 2)
        messages = _run("log", "--format=%s", "main", cwd=bare).splitlines()
        assert messages[:2] == ["[model] v2: save 2", "other 1"]

    def test_a_second_race_is_reported_as_a_conflict(self, remote, bare, tmp_path, monkeypatch):
        _save(remote, 1)
        real_git, races = model_repo._git, []

        def racing_git(repo, *args, **kwargs):
            if args[:1] == ("push",):
                races.append(True)
                _competing_save(bare, tmp_path, len(races))
            return real_git(repo, *args, **kwargs)

        monkeypatch.setattr(model_repo, "_git", racing_git)
        with pytest.raises(GitConflictError):
            _save(remote, 2)
        assert f"{PROJECT}/{MODEL}/{_version_id(2)}/v2" not in _run("tag", cwd=bare).split()


# ---- the token ----

class TestToken:
    def test_token_travels_only_in_the_command_environment(self, bare, monkeypatch):
        token = "pat-SECRET-123"
        remote = GitRemote(url=bare.as_uri(), token=token)
        seen = []
        real_run = subprocess.run

        def spy(cmd, *args, **kwargs):
            seen.append((cmd, kwargs.get("env") or {}))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(model_repo.subprocess, "run", spy)
        _save(remote, 1)
        tag_deploy(remote, PROJECT, MODEL, 1, version_id=_version_id(1))
        get_log(remote, PROJECT, MODEL)

        assert seen
        assert not any(token in part for cmd, _env in seen for part in cmd)
        header = f"Authorization: Basic {base64.b64encode(f'x-access-token:{token}'.encode()).decode()}"
        networked = [env for cmd, env in seen if cmd[1] in ("clone", "push", "fetch")]
        assert networked and all(env.get("GIT_CONFIG_VALUE_0") == header for env in networked)
        local = [env for cmd, env in seen if cmd[1] in ("add", "commit", "tag", "init")]
        assert all("GIT_CONFIG_VALUE_0" not in env for env in local)
        config = (bare / "config").read_text()
        assert token not in config and not re.search(r"extraheader", config, re.I)
