"""Process isolation for deployment and migration tests."""

import os

import pytest

# Git Bash puts its own folders, with a real curl, in front of PATH. Move the
# folders of the running tests back to the front, so that their stand-ins win.
_STAND_INS_FIRST = """\
_front= _rest=
IFS=: read -ra _dirs <<< "$PATH"
for _dir in "${_dirs[@]}"; do
  case "$_dir" in
    /tmp|/tmp/*|*/"$PYTEST_TEMP_NAME"/*) _front+="$_dir:" ;;
    *) _rest+=":$_dir" ;;
  esac
done
PATH="$_front${_rest#:}"
unset _front _rest _dirs _dir
"""

# Windows looks in System32, which has a real curl.exe, before PATH. Python
# loads this file at every start and calls the stand-in of the test instead.
_CURL_STAND_IN = """\
import os, subprocess, sys

_start = subprocess.Popen.__init__

def _init(self, args, *rest, **options):
    if isinstance(args, list) and args and args[0] == "curl":
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            double = os.path.join(folder, "_curl_double.py")
            if os.path.isfile(double):
                args = [sys.executable, "-S", double, *args[1:]]
                break
    _start(self, args, *rest, **options)

subprocess.Popen.__init__ = _init
"""


@pytest.fixture(scope="module", autouse=True)
def cloud_stand_ins_only(tmp_path_factory):
    """A test that misses its stand-in fails here instead of reaching the cloud."""
    with pytest.MonkeyPatch.context() as patch:
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            for key in (name, name.lower()):
                patch.setenv(key, "http://127.0.0.1:9")
        for key in ("NO_PROXY", "no_proxy"):
            patch.setenv(key, "127.0.0.1,localhost,::1")
        if os.name == "nt":
            tools = tmp_path_factory.mktemp("git-bash")
            startup = tools / "stand-ins-first.sh"
            startup.write_text(_STAND_INS_FIRST, encoding="utf-8", newline="\n")
            patch.setenv("PYTEST_TEMP_NAME", tmp_path_factory.getbasetemp().name)
            patch.setenv("BASH_ENV", startup.as_posix())
            (tools / "sitecustomize.py").write_text(_CURL_STAND_IN, encoding="utf-8")
            patch.setenv("PYTHONPATH", str(tools), prepend=os.pathsep)
            # Bash started over SSH skips BASH_ENV.
            for key in ("SSH_CLIENT", "SSH2_CLIENT"):
                patch.delenv(key, raising=False)
        yield


@pytest.fixture(scope="module")
def deploy_bytecode_cache(tmp_path_factory):
    """Reuse compiled Python dependencies only within this worker and module.

    CI disables bytecode writes to keep the checkout clean. Each Alembic or
    cloud helper subprocess would otherwise recompile its imports on startup.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PYTHONPYCACHEPREFIX", str(tmp_path_factory.mktemp("bytecode")))
        patch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
        yield
