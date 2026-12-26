"""AI-agnostic boundary tests for src/live_quiz (AC-SVC-09)."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from live_quiz import cli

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


def _scan_forbidden_imports(tree: ast.AST, rel: str | Path) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module(alias.name):
                    violations.append(f"{rel}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            if _is_forbidden_module(node.module):
                violations.append(f"{rel}:{node.lineno}: from {node.module} import ...")
            else:
                for alias in node.names:
                    qualified = f"{node.module}.{alias.name}"
                    if _is_forbidden_module(qualified):
                        violations.append(
                            f"{rel}:{node.lineno}: from {node.module} import {alias.name}"
                        )
    return violations


def _iter_parsers(
    parser: argparse.ArgumentParser,
    prefix: str = "",
) -> Iterator[tuple[str, argparse.ArgumentParser]]:
    label = prefix or parser.prog
    yield label, parser
    for action in parser._actions:  # pyright: ignore[reportPrivateUsage]
        if isinstance(action, argparse._SubParsersAction):  # pyright: ignore[reportPrivateUsage]
            choices = cast(dict[str, argparse.ArgumentParser], action.choices)  # pyright: ignore[reportUnknownMemberType]
            for name, subparser in choices.items():
                sub_label = f"{prefix} {name}".strip()
                yield from _iter_parsers(subparser, sub_label)


def test_src_has_zero_llm_provider_sdk_imports() -> None:
    """Verify AC-SVC-09: src/live_quiz imports no LLM provider SDKs."""
    py_files = sorted(SRC_ROOT.rglob("*.py"))
    assert py_files, f"No Python files found under {SRC_ROOT}"

    violations: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(SRC_ROOT.parent.parent)
        violations.extend(_scan_forbidden_imports(tree, rel))

    assert violations == [], "Forbidden LLM SDK imports detected:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "source",
    [
        "from google import genai",
        "from google import generativeai",
        "from google import genai as client",
        "from openai import OpenAI",
        "import google.genai",
        "from google.genai import types",
    ],
)
def test_import_scanner_catches_forbidden_import_forms(source: str) -> None:
    """Verify AST scanner catches from-package submodule imports (CR-02)."""
    tree = ast.parse(source, filename="<sample>")
    violations = _scan_forbidden_imports(tree, "<sample>")
    assert len(violations) == 1


@pytest.mark.parametrize(
    "source",
    [
        "import json",
        "from google import auth",
        "from .google import genai",
    ],
)
def test_import_scanner_allows_non_forbidden_imports(source: str) -> None:
    """Verify AST scanner avoids false positives on allowed or relative imports (CR-02)."""
    tree = ast.parse(source, filename="<sample>")
    assert _scan_forbidden_imports(tree, "<sample>") == []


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


def test_cli_parser_has_no_questionnaire_output_command() -> None:
    """Verify CR-20 / AC-SVC-09: no learningctl subparser accepts --questionnaire and --output."""
    parser = cli.build_parser()
    visited: list[str] = []
    violations: list[str] = []

    for cmd_path, subparser in _iter_parsers(parser):
        visited.append(cmd_path)
        option_strings = {
            opt
            for action in subparser._actions  # pyright: ignore[reportPrivateUsage]
            for opt in action.option_strings
        }
        if "--questionnaire" in option_strings and "--output" in option_strings:
            violations.append(cmd_path)

    assert "validate" in visited
    assert "assessment register" in visited
    assert violations == [], (
        "Subcommands pairing --questionnaire and --output detected: " + ", ".join(violations)
    )
