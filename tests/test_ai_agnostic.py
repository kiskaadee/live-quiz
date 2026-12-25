"""AI-agnostic boundary tests for src/live_quiz (AC-SVC-09)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "live_quiz"

FORBIDDEN_LLM_IMPORTS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "google.genai",
    "google.generativeai",
    "litellm",
    "langchain",
    "llama_index",
    "cohere",
    "mistralai",
    "ollama",
    "boto3",
)


def _is_forbidden_module(module_name: str) -> bool:
    return any(
        module_name == forbidden or module_name.startswith(f"{forbidden}.")
        for forbidden in FORBIDDEN_LLM_IMPORTS
    )


def test_src_has_zero_llm_provider_sdk_imports() -> None:
    """Verify AC-SVC-09: src/live_quiz imports no LLM provider SDKs."""
    py_files = sorted(SRC_ROOT.rglob("*.py"))
    assert py_files, f"No Python files found under {SRC_ROOT}"

    violations: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(SRC_ROOT.parent.parent)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _is_forbidden_module(alias.name):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and _is_forbidden_module(node.module)
            ):
                violations.append(f"{rel}:{node.lineno}: from {node.module} import ...")

    assert violations == [], "Forbidden LLM SDK imports detected:\n" + "\n".join(violations)


def test_src_has_zero_standalone_questionnaire_output_cli_path() -> None:
    """Verify AC-SVC-09: no module pairs --questionnaire with --output."""
    py_files = sorted(SRC_ROOT.rglob("*.py"))
    assert py_files, f"No Python files found under {SRC_ROOT}"

    violations: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(SRC_ROOT.parent.parent)
        string_literals = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        if "--questionnaire" in string_literals and "--output" in string_literals:
            violations.append(str(rel))

    assert violations == [], (
        "Standalone --questionnaire / --output CLI path detected in: " + ", ".join(violations)
    )
