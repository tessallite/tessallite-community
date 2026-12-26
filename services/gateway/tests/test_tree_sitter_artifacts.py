from pathlib import Path

from src.dax.tree_sitter_artifacts import resolve_grammar_artifact


def test_windows_uses_cache_dll_even_when_legacy_so_exists(tmp_path: Path):
    grammars = tmp_path / "grammars"
    grammars.mkdir()
    (grammars / "mdx.so").write_bytes(b"linux artifact")

    artifact = resolve_grammar_artifact(
        grammar_name="mdx",
        base_dir=grammars,
        system="Windows",
        machine="AMD64",
    )

    assert artifact.library_path == grammars / ".cache" / "mdx-windows-amd64.dll"
    assert artifact.grammar_dir == grammars / "tree-sitter-mdx"


def test_linux_uses_native_cache_even_when_legacy_so_exists(tmp_path: Path):
    grammars = tmp_path / "grammars"
    grammars.mkdir()
    legacy = grammars / "mdx.so"
    legacy.write_bytes(b"linux artifact")

    artifact = resolve_grammar_artifact(
        grammar_name="mdx",
        base_dir=grammars,
        system="Linux",
        machine="x86_64",
    )

    assert artifact.library_path == grammars / ".cache" / "mdx-linux-x86-64.so"


def test_linux_resolves_cache_path_for_arm64(tmp_path: Path):
    grammars = tmp_path / "grammars"
    grammars.mkdir()

    artifact = resolve_grammar_artifact(
        grammar_name="dax",
        base_dir=grammars,
        system="Linux",
        machine="aarch64",
    )

    assert artifact.library_path == grammars / ".cache" / "dax-linux-aarch64.so"
