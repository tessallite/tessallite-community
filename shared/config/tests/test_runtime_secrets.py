"""Bug-10212: fail-closed required-secret reader used by the demo seed scripts."""
from __future__ import annotations

import pytest

from shared.config.runtime_secrets import RuntimeConfigError, read_required_secret


def test_reads_value_from_environment():
    assert read_required_secret("DEMO_PW", environ={"DEMO_PW": "s3cret"}) == "s3cret"


def test_reads_mounted_file_and_strips_one_trailing_newline(tmp_path):
    f = tmp_path / "pw"
    f.write_text(" s3cret \n", encoding="utf-8")
    assert read_required_secret("DEMO_PW", environ={"DEMO_PW_FILE": str(f)}) == " s3cret "


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"DEMO_PW": ""},
        {"DEMO_PW": "a", "DEMO_PW_FILE": "/x"},
        {"DEMO_PW_FILE": "/nonexistent/secret"},
    ],
)
def test_missing_empty_ambiguous_or_unreadable_fails_closed(environ):
    with pytest.raises(RuntimeConfigError) as exc_info:
        read_required_secret("DEMO_PW", environ=environ)
    assert "a" != str(exc_info.value)  # the secret value never becomes the message


def test_error_message_never_contains_the_secret():
    with pytest.raises(RuntimeConfigError) as exc_info:
        read_required_secret("DEMO_PW", environ={"DEMO_PW": "leak\x00me"})
    assert "leak" not in str(exc_info.value)


def test_aliases_accept_one_source_and_reject_two():
    assert read_required_secret(("A", "B"), environ={"B": "v"}) == "v"
    with pytest.raises(RuntimeConfigError):
        read_required_secret(("A", "B"), environ={"A": "v", "B": "v"})
