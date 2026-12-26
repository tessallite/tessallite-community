"""Git-based model version control against a project's remote repository.

Revival plan Lane 9 (plan §3 item 12): git runs ephemerally inside model-service,
only when a model is saved, restored or deployed, or its history is read. Each
operation uses a temporary repository for the branch and relevant model tags,
then deletes it; nothing is kept on the model-service volume.

Model files live at projects/<project-slug>/models/<model-slug>/{model.yaml,
canvas_layout.json, .version}; tags use <project>/<model>/<version-id>/v<n>
and <project>/<model>/<version-id>/deploy/v<n>.

The access token reaches git only through the environment of each command (an
``http.extraHeader``), never argv, a file, or the remote URL. All git operations
use subprocess with list-form args (never shell=True).

Internal module -- never exposed directly via REST.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import urlsplit
from uuid import UUID

logger = logging.getLogger(__name__)

# Bug-8687: these charsets must mirror the product's own slug contracts, not a
# narrower guess.  The previous single `^[a-z0-9_]+$` rejected every hyphenated
# tenant slug -- the demo tenant is literally ``acme-demo`` -- and every model
# slug carrying a capital.  Because all six call sites in model-service treat a
# git failure as non-fatal (`except Exception: logger.warning(...)`), the effect
# was that git version tracking was silently OFF for those tenants and models:
# an empty Version History panel, an empty diff, and no deploy tag, with only a
# warning in the log.  Sources of truth:
#   project slug -> shared/schemas/domains/tenants_projects.py :: ProjectCreate.slug
#   (Lane 9: paths are per project; the tenant slug no longer appears)
#   model slug   -> shared/model_snapshot/slug_utils.py        :: _BI_SAFE_SLUG_RE
# ``tests/test_model_repo.py::TestSlugContractParity`` imports both of those and
# fails if this module ever diverges from them again.
_SLUG_MAX_LEN = 64
_PROJECT_SLUG_RE = re.compile(r"[a-z0-9_-]+")
_MODEL_SLUG_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHA_RE = re.compile(r"^[0-9a-f]{4,40}$")
_ALLOWED_FILENAMES = frozenset({"model.yaml", "canvas_layout.json"})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_MESSAGE_LEN = 500

# Token patterns to strip from error output before logging
_TOKEN_IN_URL_RE = re.compile(r"(https?://)([^@]+)@")


def _validate_slug(
    value: str, label: str, pattern: re.Pattern[str], charset: str,
) -> None:
    """Reject a slug that is not a single safe path component.

    ``fullmatch`` rather than ``match``: ``$`` also matches immediately before
    a trailing newline, so ``re.match`` accepted ``"acme_demo\\n"`` as a slug
    and carried it into a filesystem path.
    """
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(
            f"Invalid {label}: {value!r}. Must match {charset}."
        )
    if len(value) > _SLUG_MAX_LEN:
        raise ValueError(
            f"Invalid {label}: {value!r}. "
            f"Must be at most {_SLUG_MAX_LEN} characters."
        )


def _validate_project_slug(value: str) -> None:
    _validate_slug(value, "project_slug", _PROJECT_SLUG_RE, "[a-z0-9_-]+")


def _validate_model_slug(value: str) -> None:
    _validate_slug(value, "model_slug", _MODEL_SLUG_RE, "[A-Za-z_][A-Za-z0-9_]*")


def _validate_sha(sha: str) -> None:
    if not _SHA_RE.fullmatch(sha):
        raise InvalidGitRevision(
            f"Invalid commit SHA: {sha!r}. Must be 4-40 lowercase hex characters."
        )


def _validate_filename(filename: str) -> None:
    if filename not in _ALLOWED_FILENAMES:
        raise ValueError(
            f"Filename {filename!r} not allowed. "
            f"Must be one of: {', '.join(sorted(_ALLOWED_FILENAMES))}"
        )


def _sanitise_message(msg: str) -> str:
    """Strip control characters and truncate commit messages."""
    cleaned = _CONTROL_CHAR_RE.sub("", msg)
    if len(cleaned) > _MAX_MESSAGE_LEN:
        cleaned = cleaned[:_MAX_MESSAGE_LEN]
    return cleaned


def _strip_token(text: str) -> str:
    """Remove auth tokens from URLs in error output."""
    return _TOKEN_IN_URL_RE.sub(r"\1***@", text)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal environment for git subprocesses.

    Only PATH and HOME propagate from the host; prompts are disabled so a bad
    credential fails instead of waiting for input.
    """
    env: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
    for key in ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------

class GitError(Exception):
    """Raised when a git subprocess exits with a non-zero return code."""

    def __init__(self, cmd: list[str], returncode: int, stderr: str):
        self.cmd = cmd
        self.returncode = returncode
        self.stderr = stderr
        # stderr may contain a remote's credential-bearing diagnostic. Keep it
        # for internal retry classification, but never put it in exception text
        # (including traceback logs).
        subcmd = cmd[1] if len(cmd) > 1 else "?"
        super().__init__(f"git {subcmd} failed (rc={returncode})")


class GitConflictError(GitError):
    """Another save reached the branch first and the one retry did not settle it."""


class InvalidGitRevision(ValueError):
    """The requested commit identifier is malformed."""


class GitVersionMismatchError(GitError):
    """A version tag exists but points at different model content."""


@dataclass(frozen=True)
class GitRemote:
    """A project's repository URL, without Git options or helper commands."""

    url: str
    branch: str = "main"
    token: str | None = None

    def __post_init__(self) -> None:
        # Accept any URL scheme/host, as the deployment controls network access.
        # Git's option and remote-helper command syntaxes are not URLs.
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\x00-\x1f\x7f]+", self.url):
            raise ValueError("remote_url must be a URL with a scheme (scheme://address)")
        parsed = urlsplit(self.url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("remote_url must not carry credentials; set the token instead")
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", self.branch) or ".." in self.branch:
            raise ValueError(f"Invalid branch name: {self.branch!r}")


def _auth_env(remote: GitRemote) -> dict[str, str]:
    """The token as a per-command HTTP header (never argv, disk or URL)."""
    if not remote.token:
        return {}
    basic = base64.b64encode(f"x-access-token:{remote.token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


# ---------------------------------------------------------------------------
# Low-level git helper
# ---------------------------------------------------------------------------

def _git(
    repo_path: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    timeout: int = 120,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command in *repo_path* with a locked-down environment.

    Raises GitError on non-zero exit.
    """
    cmd = ["git"] + list(args)
    safe_cmd = ["<remote>" if c.startswith(("https://", "http://", "file://")) else _strip_token(c) for c in cmd]
    logger.debug("git %s (cwd=%s)", args[0] if args else "?", repo_path)
    result = subprocess.run(
        cmd,
        capture_output=True,
        input=stdin,
        timeout=timeout,
        cwd=str(repo_path),
        text=True,
        env=_clean_env(env_extra),
    )
    if result.returncode != 0:
        raise GitError(safe_cmd, result.returncode, _strip_token(result.stderr.strip()))
    return result


def _missing_branch(exc: GitError) -> bool:
    return "not found in upstream" in exc.stderr or "couldn't find remote ref" in exc.stderr


_VERSION_TAG = re.compile(r"(?:[0-9a-f-]{36}/)?((?:deploy/)?v[0-9]+)")


def _fetch_history(repo: Path, remote: GitRemote, prefix: str, auth: dict[str, str]) -> bool:
    """Select exactly the configured branch and this model's saved/deployed tips."""
    branch = f"refs/heads/{remote.branch}"
    tags = f"refs/tags/{prefix}"
    refs = _git(repo, "ls-remote", "--refs", "--", remote.url, branch, tags + "*",
                env_extra=auth).stdout
    specs = []
    for line in refs.splitlines():
        _, _, ref = line.partition("\t")
        if ref == branch:
            specs.append(f"{branch}:refs/remotes/origin/{remote.branch}")
        elif ref.startswith(tags) and _VERSION_TAG.fullmatch(ref[len(tags):]):
            specs.append(f"{ref}:{ref}")
    if not specs:
        return False
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "--", "origin", remote.url)
    # Send the whole selection in one fetch without an argv limit. Do not
    # auto-follow unrelated tags. File reads fetch missing blobs on demand.
    _git(repo, "fetch", "-q", "--no-tags", "--filter=blob:none", "--stdin", "origin",
         stdin="\n".join(sorted(specs)) + "\n", env_extra=auth)
    return True


@contextmanager
def _checkout(remote: GitRemote, *, history_prefix: str | None = None) -> Iterator[Path | None]:
    """A shallow writer checkout or a temporary model history, deleted on exit."""
    tmp = Path(tempfile.mkdtemp(prefix="tessallite-git-"))
    repo = tmp / "repo"
    auth = _auth_env(remote)
    try:
        if history_prefix is not None:
            repo.mkdir()
            yield repo if _fetch_history(repo, remote, history_prefix, auth) else None
            return
        try:
            _git(tmp, "clone", "--single-branch", "--branch", remote.branch, "--depth", "1", "--no-tags",
                 "--", remote.url, str(repo), env_extra=auth)
        except GitError as exc:
            if not _missing_branch(exc):
                raise
            repo.mkdir()
            _git(repo, "init", "-q", "-b", remote.branch)
            _git(repo, "remote", "add", "--", "origin", remote.url)
        yield repo
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _model_rel(project_slug: str, model_slug: str) -> str:
    _validate_project_slug(project_slug)
    _validate_model_slug(model_slug)
    return f"projects/{project_slug}/models/{model_slug}"


def _tag(project_slug: str, model_slug: str, name: str, version_id: UUID | None = None) -> str:
    prefix = f"{project_slug}/{model_slug}"
    if version_id is not None:
        prefix += f"/{version_id}"
    return f"{prefix}/{name}"


def _author_env(author_email: str) -> dict[str, str]:
    """Build env vars to set the commit author."""
    return {
        "GIT_AUTHOR_NAME": author_email,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": "Tessallite",
        "GIT_COMMITTER_EMAIL": "system@tessallite.local",
    }


def _commit_and_push(
    remote: GitRemote,
    rel: str,
    write: Callable[[Path], list[str]],
    message: str,
    author_email: str,
    tag: str | None,
    update_branch: bool = True,
) -> str:
    """Write, commit, tag and push on a fresh clone; on a push race, redo once.

    ``write`` receives the model folder and returns the written file names. The
    retry rebuilds the commit on the branch as it is now (each save replaces the
    model's own files), so no merge is needed. Returns the short commit SHA.

    ``update_branch=False`` pushes only ``tag``: the commit sits on top of the
    branch head but the branch itself is not moved (Bug-10476).
    """
    if not update_branch and not tag:
        raise ValueError("a commit that does not update the branch needs a tag")
    auth = _auth_env(remote)
    for attempt in (1, 2):
        with _checkout(remote) as repo:
            folder = repo / rel
            folder.mkdir(parents=True, exist_ok=True)
            names = write(folder)
            _git(repo, "add", *[f"{rel}/{name}" for name in names])
            _git(
                repo, "commit", "-q", "-m", _sanitise_message(message),
                f"--author={author_email} <{author_email}>",
                env_extra=_author_env(author_email),
            )
            refs = [f"HEAD:refs/heads/{remote.branch}"] if update_branch else []
            if tag:
                _git(repo, "tag", tag)
                refs.append(f"refs/tags/{tag}")
            sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
            try:
                _git(repo, "push", "--atomic", "origin", *refs, env_extra=auth)
                return sha
            except GitError as exc:
                rejected = "rejected" in exc.stderr or "failed to push" in exc.stderr
                if not rejected:
                    raise
                if attempt == 2:
                    raise GitConflictError(exc.cmd, exc.returncode, exc.stderr) from exc
                logger.info("git push raced another save; retrying once on the new branch head")
    raise AssertionError("unreachable")


def _write_files(model_yaml: str | None, layout_json: dict, version_meta: dict | None):
    def write(folder: Path) -> list[str]:
        names = []
        if model_yaml is not None:
            (folder / "model.yaml").write_text(model_yaml, encoding="utf-8")
            names.append("model.yaml")
        (folder / "canvas_layout.json").write_text(
            json.dumps(layout_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
        )
        names.append("canvas_layout.json")
        if version_meta is not None:
            # A version marker so git always sees a change, even for identical content.
            (folder / ".version").write_text(json.dumps(version_meta) + "\n", encoding="utf-8")
            names.append(".version")
        return names
    return write


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def commit_layout(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    layout_json: dict,
    summary: str | None,
    author_email: str,
) -> str:
    """Commit a canvas layout update.  Returns the short commit SHA."""
    rel = _model_rel(project_slug, model_slug)
    return _commit_and_push(
        remote, rel, _write_files(None, layout_json, None),
        f"[layout] {summary or 'layout update'}", author_email, None,
    )


def commit_model(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    model_yaml: str,
    layout_json: dict,
    summary: str | None,
    author_email: str,
    version_number: int,
    update_branch: bool = True,
    *,
    version_id: UUID,
) -> str:
    """Commit a model version (YAML + layout), tagging its saved identity.

    ``update_branch=False`` tags the version without moving the branch, for a
    version older than the model's newest (Bug-10476).
    """
    rel = _model_rel(project_slug, model_slug)
    return _commit_and_push(
        remote, rel, _write_files(model_yaml, layout_json, {
            "version": version_number, "version_id": str(version_id),
        }),
        f"[model] v{version_number}: {summary or 'model update'}", author_email,
        _tag(project_slug, model_slug, f"v{version_number}", version_id),
        update_branch=update_branch,
    )


def ensure_model_version(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    model_yaml: str,
    layout_json: dict,
    summary: str | None,
    author_email: str,
    version_number: int,
    update_branch: bool = True,
    *,
    version_id: UUID,
) -> str | None:
    """Retry a version safely, accepting an already-pushed matching tag.

    An interrupted response can leave a remote push successful while the local
    outcome is unknown. Never create a second commit for that version or claim
    success for a tag whose contents differ from its saved snapshot.

    The caller passes ``update_branch=False`` when a newer version exists, so
    the retry tags the old version without regressing the branch (Bug-10476).
    """
    rel = _model_rel(project_slug, model_slug)
    tag = _tag(project_slug, model_slug, f"v{version_number}", version_id)
    auth = _auth_env(remote)
    tmp = Path(tempfile.mkdtemp(prefix="tessallite-git-"))
    try:
        _git(tmp, "init", "-q")
        try:
            _fetch_tag(tmp, remote, tag, auth)
        except GitError as exc:
            if not _missing_branch(exc):
                raise
        else:
            _verify_version_files(tmp, tag, rel, (model_yaml,), layout_json, version_number, version_id)
            return None
        try:
            return commit_model(
                remote, project_slug, model_slug, model_yaml, layout_json,
                summary, author_email, version_number, update_branch=update_branch, version_id=version_id,
            )
        except GitError as write_error:
            # Another attempt may have completed after the first lookup.
            try:
                _fetch_tag(tmp, remote, tag, auth)
            except GitError as exc:
                if not _missing_branch(exc):
                    raise
                raise write_error from exc
            _verify_version_files(tmp, tag, rel, (model_yaml,), layout_json, version_number, version_id)
            return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _fetch_tag(repo: Path, remote: GitRemote, tag: str, auth: dict[str, str]) -> None:
    ref = f"refs/tags/{tag}"
    _git(repo, "fetch", "-q", "--no-tags", "--depth", "1", "--", remote.url, f"{ref}:{ref}", env_extra=auth)


def _verify_version_files(
    repo: Path, tag: str, rel: str, candidates: Iterable[str], layout_json: dict,
    version_number: int, version_id: UUID | None,
) -> None:
    try:
        actual_yaml = _git(repo, "show", f"refs/tags/{tag}:{rel}/model.yaml").stdout
        layout = json.loads(_git(repo, "show", f"refs/tags/{tag}:{rel}/canvas_layout.json").stdout)
        marker = json.loads(_git(repo, "show", f"refs/tags/{tag}:{rel}/.version").stdout)
    except (GitError, ValueError) as exc:
        raise GitVersionMismatchError(["git", "show"], 1, "version content differs") from exc
    if (
        json.dumps(layout, sort_keys=True) != json.dumps(layout_json, sort_keys=True)
        or not isinstance(marker, dict)
        or type(marker.get("version")) is not int
        or marker.get("version") != version_number
        or marker.get("version_id") != (str(version_id) if version_id is not None else None)
        or not any(actual_yaml == candidate for candidate in candidates)
    ):
        raise GitVersionMismatchError(["git", "show"], 1, "version content differs")


def commit_restore(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    model_yaml: str,
    layout_json: dict,
    author_email: str,
    restored_from: int,
    new_version: int,
    *,
    version_id: UUID,
) -> str:
    """Commit a model restore from a prior version.  Returns short SHA."""
    rel = _model_rel(project_slug, model_slug)
    return _commit_and_push(
        remote, rel,
        _write_files(model_yaml, layout_json, {
            "version": new_version, "version_id": str(version_id), "restored_from": restored_from,
        }),
        f"[restore] from v{restored_from}", author_email,
        _tag(project_slug, model_slug, f"v{new_version}", version_id),
    )


def tag_deploy(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    version_number: int,
    *,
    version_id: UUID,
    legacy_files: Callable[[], tuple[Iterable[str], dict]] | None = None,
) -> None:
    """Point the deployment tag at the saved commit for this version."""
    rel = _model_rel(project_slug, model_slug)
    version_tag = _tag(project_slug, model_slug, f"v{version_number}", version_id)
    deploy_tag = _tag(project_slug, model_slug, f"deploy/v{version_number}", version_id)
    auth = _auth_env(remote)
    tmp = Path(tempfile.mkdtemp(prefix="tessallite-git-"))
    try:
        _git(tmp, "init", "-q")
        try:
            _fetch_tag(tmp, remote, version_tag, auth)
        except GitError as exc:
            if legacy_files is None or not _missing_branch(exc):
                raise
            version_tag = _tag(project_slug, model_slug, f"v{version_number}")
            _fetch_tag(tmp, remote, version_tag, auth)
            candidates, layout = legacy_files()
            _verify_version_files(tmp, version_tag, rel, candidates, layout, version_number, None)
        _git(tmp, "tag", deploy_tag, f"refs/tags/{version_tag}^{{commit}}")
        _git(tmp, "push", "--", remote.url, f"refs/tags/{deploy_tag}", env_extra=auth)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def get_log(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return structured commit log entries for a model.

    Each entry: {sha, type, message, version, tags, author, timestamp}; tags are
    shown without the <project>/<model>/ prefix (``v3``, ``deploy/v3``).
    """
    rel = _model_rel(project_slug, model_slug)
    prefix = _tag(project_slug, model_slug, "")
    sep = "\x1f"
    fmt = sep.join(["%H", "%s", "%an", "%aI", "%D"])
    with _checkout(remote, history_prefix=prefix) as repo:
        if repo is None:
            return []
        result = _git(
            repo, "log", "--all", "--date-order", f"--format={fmt}", f"--skip={offset}", f"-n{limit}",
            "--", f"{rel}/",
        )

    entries: list[dict[str, Any]] = []
    for line in result.stdout.strip().splitlines():
        if not line.strip():
            continue
        parts = line.split(sep, 4)
        if len(parts) < 5:
            continue
        sha, subject, author, timestamp, refs = parts

        commit_type = "model"
        if subject.startswith("[layout]"):
            commit_type = "layout"
        elif subject.startswith("[restore]"):
            commit_type = "restore"

        version: int | None = None
        ver_match = re.search(r"\bv(\d+)", subject)
        if ver_match and commit_type != "layout":
            version = int(ver_match.group(1))

        tags: list[str] = []
        for ref_part in refs.split(","):
            ref_part = ref_part.strip()
            if ref_part.startswith(f"tag: {prefix}"):
                tag = ref_part[5 + len(prefix):].strip()
                match = _VERSION_TAG.fullmatch(tag)
                if match:
                    tags.append(match.group(1))

        entries.append({
            "sha": sha,
            "type": commit_type,
            "message": subject,
            "version": version,
            "tags": list(dict.fromkeys(tags)),
            "author": author,
            "timestamp": timestamp,
        })
    return entries


def get_diff(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    sha1: str,
    sha2: str,
) -> str:
    """Diff the committed files for one model."""
    rel = _model_rel(project_slug, model_slug)
    _validate_sha(sha1)
    _validate_sha(sha2)
    with _checkout(remote, history_prefix=_tag(project_slug, model_slug, "")) as repo:
        if repo is None:
            raise GitError(["git", "diff"], 128, "branch has no commits")
        auth = _auth_env(remote)
        return _git(repo, "diff", sha1, sha2, "--", f"{rel}/", env_extra=auth).stdout


def get_file_at(
    remote: GitRemote,
    project_slug: str,
    model_slug: str,
    sha: str,
    filename: str,
) -> str:
    """Return the content of a model file at a specific commit."""
    rel = _model_rel(project_slug, model_slug)
    _validate_sha(sha)
    _validate_filename(filename)
    with _checkout(remote, history_prefix=_tag(project_slug, model_slug, "")) as repo:
        if repo is None:
            raise GitError(["git", "show"], 128, "branch has no commits")
        return _git(repo, "show", f"{sha}:{rel}/{filename}",
                    env_extra=_auth_env(remote)).stdout


def check_remote(remote: GitRemote) -> None:
    """Raise GitError unless the remote answers with these credentials."""
    tmp = Path(tempfile.mkdtemp(prefix="tessallite-git-"))
    try:
        _git(tmp, "ls-remote", "--heads", "--", remote.url, env_extra=_auth_env(remote), timeout=30)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
