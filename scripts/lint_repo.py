#!/usr/bin/env python3
"""Deterministic repository linter replacing unenforceable prose rules."""

from __future__ import annotations

import ast
import json
import py_compile
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PATTERNS = [
    ("hardcoded Windows user path", re.compile(r"C:\\Users\\Admin" + r"istrator", re.IGNORECASE)),
    ("hardcoded Python path", re.compile(r"C:\\Python" + r"314", re.IGNORECASE)),
    ("hardcoded macOS user path", re.compile(r"/Users/[A-Za-z0-9_.-]+/")),
    ("hardcoded Linux user path", re.compile(r"/home/[A-Za-z0-9_.-]+/")),
    ("hardcoded local proxy", re.compile(r"127\.0\.0\.1:123" + r"44")),
    ("personal gmail address", re.compile(r"[A-Za-z0-9._%+-]+@gm" + r"ail\.com", re.IGNORECASE)),
]


def check_syntax_and_stdlib() -> list[str]:
    errors: list[str] = []
    py_files = sorted(REPO_ROOT.rglob("*.py"))
    for py_file in py_files:
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"py_compile failed for {py_file}: {exc}")

    core_file = REPO_ROOT / "agy_auto_compact.py"
    tree = ast.parse(core_file.read_text(encoding="utf-8"), filename=str(core_file))
    stdlib_names = getattr(sys, "stdlib_module_names", set())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if stdlib_names and top not in stdlib_names:
                    errors.append(f"Non-stdlib import '{top}' in agy_auto_compact.py")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if stdlib_names and top not in stdlib_names:
                errors.append(f"Non-stdlib from-import '{top}' in agy_auto_compact.py")

    has_compact_config = False
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "CompactConfig":
            has_compact_config = True
            ann_count = sum(1 for item in node.body if isinstance(item, ast.AnnAssign))
            if ann_count < 5:
                errors.append("CompactConfig must define typed configuration fields")
    if not has_compact_config:
        errors.append("agy_auto_compact.py must define CompactConfig dataclass")
    return errors


def check_portability_and_privacy() -> list[str]:
    errors: list[str] = []
    skip_dirs = {".git", "__pycache__", ".pytest_cache"}
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file() or any(part in skip_dirs for part in path.parts):
            continue
        if path.suffix in {".png", ".jpg", ".pyc"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for label, pattern in FORBIDDEN_PATTERNS:
            if pattern.search(text):
                rel = path.relative_to(REPO_ROOT)
                errors.append(f"{rel}: contains {label}")
        if path.suffix == ".json":
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                errors.append(f"{path.relative_to(REPO_ROOT)}: invalid JSON ({exc})")
    return errors


def check_license_and_pruned_docs() -> list[str]:
    errors: list[str] = []
    lic = REPO_ROOT / "LICENSE"
    if not lic.is_file():
        errors.append("Missing LICENSE file")
    else:
        lic_text = lic.read_text(encoding="utf-8")
        if "MIT License" not in lic_text or "Vittorio Compagno" not in lic_text:
            errors.append("LICENSE must preserve MIT License and Vittorio Compagno attribution")

    readme = REPO_ROOT / "README.md"
    if readme.is_file():
        readme_text = readme.read_text(encoding="utf-8")
        if "vittoriocompagno/antigravity-kit" not in readme_text:
            errors.append("README.md must credit vittoriocompagno/antigravity-kit")

    # Enforce empirical ablation pruning decision: keep agent instructions <= 500 bytes, no PROMPT.md
    prompt_md = REPO_ROOT / "PROMPT.md"
    if prompt_md.exists():
        errors.append("PROMPT.md must remain removed per ablation pruning rule")
    agents_md = REPO_ROOT / "AGENTS.md"
    if agents_md.is_file() and agents_md.stat().st_size > 500:
        errors.append(f"AGENTS.md exceeds 500-byte pruned budget ({agents_md.stat().st_size} B)")
    return errors


def main() -> int:
    all_errors = [
        *check_syntax_and_stdlib(),
        *check_portability_and_privacy(),
        *check_license_and_pruned_docs(),
    ]
    if all_errors:
        for err in all_errors:
            print(f"[lint FAIL] {err}", file=sys.stderr)
        return 1
    print("[lint OK] syntax, stdlib-only, CompactConfig typing, portability, privacy, pruned-docs, and license checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
