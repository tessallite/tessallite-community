"""Command-line entry point for deterministic LookML generation."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .emitter import EmissionError, emit_project
from .snapshot import SnapshotInputError, load_snapshot


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tessallite-lookml-export",
        description="Generate LookML from the deployed version of a Tessallite model.",
    )
    parser.add_argument(
        "--snapshot-file",
        required=True,
        type=Path,
        help="Deployed model version read, or project export, saved as JSON",
    )
    parser.add_argument(
        "--project",
        required=True,
        help="Project UUID (or slug, for a project export)",
    )
    parser.add_argument("--model", required=True, help="Exported model UUID or slug")
    parser.add_argument("--out", required=True, type=Path, help="LookML project output directory")
    parser.add_argument("--connection", required=True, help="Customer Looker connection name")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Do not write; fail when output is absent or differs from a fresh emission.",
    )
    return parser


def _generated_paths(out: Path) -> set[Path]:
    paths = {out / "manifest.lkml"}
    for directory in (out / "models", out / "views"):
        if directory.exists():
            paths.update(directory.glob("*.lkml"))
    return paths


def _check_output(out: Path, files: dict[str, str]) -> list[str]:
    problems: list[str] = []
    expected_paths = {out / relative for relative in files}
    for relative, content in files.items():
        path = out / relative
        if not path.exists():
            problems.append(f"missing {relative}")
        elif path.read_text(encoding="utf-8") != content:
            problems.append(f"changed {relative}")
    for path in sorted(_generated_paths(out) - expected_paths):
        if path.exists():
            problems.append(f"unexpected {path.relative_to(out)}")
    return problems


def _write_output(out: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        model = load_snapshot(args.snapshot_file, project=args.project, model=args.model)
        generated = emit_project(model, connection=args.connection)
    except (SnapshotInputError, EmissionError) as exc:
        print(f"tessallite-lookml-export: {exc}", file=sys.stderr)
        return 2
    if args.check:
        problems = _check_output(args.out, generated.files)
        if problems:
            for problem in problems:
                print(f"tessallite-lookml-export: {problem}", file=sys.stderr)
            return 1
        print(f"LookML output is current (sha256={generated.model_hash}).")
    else:
        _write_output(args.out, generated.files)
        leftover = _check_output(args.out, generated.files)
        if leftover:
            # Such a file may be the customer's own, so it is named, not deleted.
            for problem in leftover:
                print(
                    f"tessallite-lookml-export: {problem}. This model does not produce the file. "
                    "Delete it, or move it out of the generated folders.",
                    file=sys.stderr,
                )
            return 1
        print(
            f"Generated {len(generated.files)} LookML files in {args.out} "
            f"(sha256={generated.model_hash})."
        )
    for warning in generated.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
