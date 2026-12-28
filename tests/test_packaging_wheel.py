"""Wheel packaging tests verifying bundled SPA assets, entry points, and clean layout."""

from __future__ import annotations

import configparser
import posixpath
import shutil
import subprocess
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SPA_INDEX = REPO_ROOT / "src" / "live_quiz" / "web" / "dist" / "index.html"
WHEEL_SPA_PREFIX = "live_quiz/web/dist/"
EXTERNAL_SCHEMES = {"http", "https", "data", "mailto"}
FORBIDDEN_PREFIXES = ("tests/", "web/", ".internal/", ".git/")


class _AssetRefParser(HTMLParser):
    """Collect src and href attribute values from HTML elements."""

    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for attr, value in attrs:
            if attr in {"src", "href"} and value is not None:
                self.refs.append(value)


def _normalize_local_asset(ref: str) -> str | None:
    stripped = ref.strip()
    if not stripped or stripped.startswith("#"):
        return None
    parsed = urlsplit(stripped)
    if parsed.scheme.lower() in EXTERNAL_SCHEMES or parsed.netloc:
        return None
    path = parsed.path
    if not path:
        return None
    # Why: Vite emits root-relative /assets/... paths that resolve relative to web/dist/ in wheel.
    normalized = posixpath.normpath(path.lstrip("/"))
    if normalized in {"", "."}:
        return None
    return normalized


@pytest.fixture(scope="module")
def built_wheel_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    assert SPA_INDEX.is_file(), (
        f"Missing built SPA entrypoint at {SPA_INDEX}; run `npm --prefix web run build` first."
    )
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, "Could not locate `uv` on PATH to build the wheel."

    # Why: build into tmp_path_factory to keep the repo tree free of dist/, and omit --offline so
    # clean CI runners without a pre-cached hatchling build backend can still resolve it.
    out_dir = tmp_path_factory.mktemp("wheel")
    result = subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(out_dir)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"`uv build --wheel` failed with exit code {result.returncode}.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )

    wheels = sorted(out_dir.glob("live_quiz-*.whl"))
    assert len(wheels) == 1, f"Expected exactly one live_quiz-*.whl in {out_dir}, got {wheels}"
    return wheels[0]


def test_wheel_contains_spa_index_and_referenced_assets(built_wheel_path: Path) -> None:
    index_member = f"{WHEEL_SPA_PREFIX}index.html"
    with zipfile.ZipFile(built_wheel_path) as wheel:
        names = set(wheel.namelist())
        assert index_member in names, f"Wheel is missing {index_member}"
        html = wheel.read(index_member).decode("utf-8")

    parser = _AssetRefParser()
    parser.feed(html)
    local_assets = [
        asset for ref in parser.refs if (asset := _normalize_local_asset(ref)) is not None
    ]

    assert any(asset.endswith(".js") for asset in local_assets), (
        f"Expected at least one local .js asset referenced in {index_member}, got {local_assets}"
    )
    assert any(asset.endswith(".css") for asset in local_assets), (
        f"Expected at least one local .css asset referenced in {index_member}, got {local_assets}"
    )

    missing = [
        f"{WHEEL_SPA_PREFIX}{asset}"
        for asset in local_assets
        if f"{WHEEL_SPA_PREFIX}{asset}" not in names
    ]
    assert not missing, f"Wheel is missing SPA assets referenced by index.html: {missing}"


def test_wheel_exposes_all_three_console_scripts(built_wheel_path: Path) -> None:
    with zipfile.ZipFile(built_wheel_path) as wheel:
        entry_points_members = [
            name
            for name in wheel.namelist()
            if name.startswith("live_quiz-")
            and name.endswith(".dist-info/entry_points.txt")
            and name.count("/") == 1
        ]
        assert len(entry_points_members) == 1, (
            f"Expected exactly one dist-info/entry_points.txt, got {entry_points_members}"
        )
        raw_entry_points = wheel.read(entry_points_members[0]).decode("utf-8")

    parser = configparser.RawConfigParser(strict=True)
    parser.optionxform = lambda optionstr: optionstr
    parser.read_string(raw_entry_points)
    assert parser.has_section("console_scripts"), "Missing [console_scripts] in entry_points.txt"

    assert dict(parser.items("console_scripts")) == {
        "lmsd": "live_quiz.daemon:main",
        "lmsd-admin": "live_quiz.admin_cli:main",
        "learningctl": "live_quiz.cli:main",
    }


def test_wheel_includes_core_modules_and_excludes_dev_artifacts(built_wheel_path: Path) -> None:
    required_modules = (
        "live_quiz/__init__.py",
        "live_quiz/daemon.py",
        "live_quiz/admin_cli.py",
        "live_quiz/cli.py",
        "live_quiz/http/app.py",
    )
    with zipfile.ZipFile(built_wheel_path) as wheel:
        names = set(wheel.namelist())

    missing = [mod for mod in required_modules if mod not in names]
    assert not missing, f"Wheel is missing core modules: {missing}"

    forbidden = sorted(
        name
        for name in names
        if name.startswith(FORBIDDEN_PREFIXES) or "node_modules/" in name
    )
    assert not forbidden, f"Wheel contains forbidden dev artifacts: {forbidden}"
