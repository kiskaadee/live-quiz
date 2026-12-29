"""Wheel packaging tests verifying bundled SPA assets, entry points, and clean layout."""

from __future__ import annotations

import configparser
import json
import posixpath
import re
import shutil
import subprocess
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SPA_DIST_DIR = REPO_ROOT / "src" / "live_quiz" / "web" / "dist"
SPA_INDEX = SPA_DIST_DIR / "index.html"
WHEEL_SPA_PREFIX = "live_quiz/web/dist/"
BUILD_TIMEOUT_SECONDS = 120
ASSET_LINK_RELS = frozenset({"stylesheet", "preload", "modulepreload", "icon", "manifest"})
CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE)
FORBIDDEN_PREFIXES = (
    "tests/",
    "web/",
    ".internal/",
    ".git/",
    ".github/",
    ".venv/",
    "packaging/",
    "docs/",
    "skills/",
    "src/",
)
FORBIDDEN_SUBSTRINGS = ("node_modules/", "__pycache__/")
FORBIDDEN_SUFFIXES = (".pyc", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm")


class _AssetRefParser(HTMLParser):
    """Collect local asset references from asset-bearing HTML tags only."""

    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map: dict[str, str] = {}
        for name, value in attrs:
            if value is not None:
                attr_map.setdefault(name.lower(), value)

        if tag in {"script", "img"}:
            if (src := attr_map.get("src")) is not None:
                self.refs.append(src)
        elif tag == "link":
            rel_tokens = set(attr_map.get("rel", "").lower().split())
            if rel_tokens & ASSET_LINK_RELS and (href := attr_map.get("href")) is not None:
                self.refs.append(href)


def _normalize_local_asset(ref: str, *, base_dir: str = "") -> str | None:
    stripped = ref.strip()
    if not stripped or stripped.startswith("#"):
        return None
    parsed = urlsplit(stripped)
    # Why: skip all URI schemes and protocol-relative URLs so only local bundle paths are checked.
    if parsed.scheme or parsed.netloc:
        return None
    path = parsed.path
    if not path:
        return None
    # Why: Vite emits root-relative /assets/... paths that resolve relative to web/dist/ in wheel.
    if path.startswith("/"):
        candidate = path.lstrip("/")
    elif base_dir:
        candidate = posixpath.join(base_dir, path)
    else:
        candidate = path
    normalized = posixpath.normpath(candidate)
    if normalized == ".." or normalized.startswith("../"):
        raise AssertionError(f"Asset reference escapes web/dist/: {ref!r} -> {normalized!r}")
    if normalized in {"", "."}:
        return None
    return normalized


def _extract_css_assets(css: str, css_asset_path: str) -> list[str]:
    css_dir = posixpath.dirname(css_asset_path)
    assets: list[str] = []
    for match in CSS_URL_RE.finditer(css):
        if (asset := _normalize_local_asset(match.group(2), base_dir=css_dir)) is not None:
            assets.append(asset)
    return assets


def _read_console_scripts(wheel_path: Path) -> dict[str, str]:
    with zipfile.ZipFile(wheel_path) as wheel:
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
    return dict(parser.items("console_scripts"))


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
    try:
        result = subprocess.run(
            [uv_bin, "build", "--wheel", "--out-dir", str(out_dir)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=BUILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"`uv build --wheel` timed out after {BUILD_TIMEOUT_SECONDS}s while building wheel."
        )
    assert result.returncode == 0, (
        f"`uv build --wheel` failed with exit code {result.returncode}.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )

    wheels = sorted(out_dir.glob("live_quiz-*.whl"))
    assert len(wheels) == 1, f"Expected exactly one live_quiz-*.whl in {out_dir}, got {wheels}"
    return wheels[0]


def test_wheel_contains_spa_index(built_wheel_path: Path) -> None:
    index_member = f"{WHEEL_SPA_PREFIX}index.html"
    with zipfile.ZipFile(built_wheel_path) as wheel:
        names = set(wheel.namelist())
    assert index_member in names, f"Wheel is missing {index_member}"


def test_wheel_contains_referenced_spa_assets(built_wheel_path: Path) -> None:
    index_member = f"{WHEEL_SPA_PREFIX}index.html"
    with zipfile.ZipFile(built_wheel_path) as wheel:
        names = set(wheel.namelist())
        assert index_member in names, f"Wheel is missing {index_member}"
        html = wheel.read(index_member).decode("utf-8")

        parser = _AssetRefParser()
        parser.feed(html)
        html_assets = list(
            dict.fromkeys(
                asset for ref in parser.refs if (asset := _normalize_local_asset(ref)) is not None
            )
        )

        assert any(asset.endswith(".js") for asset in html_assets), (
            f"Expected at least one local .js asset referenced in {index_member}, got {html_assets}"
        )
        assert any(asset.endswith(".css") for asset in html_assets), (
            "Expected at least one local .css asset referenced in "
            f"{index_member}, got {html_assets}"
        )

        missing_html = [
            f"{WHEEL_SPA_PREFIX}{asset}"
            for asset in html_assets
            if f"{WHEEL_SPA_PREFIX}{asset}" not in names
        ]
        assert not missing_html, (
            f"Wheel is missing SPA assets referenced by index.html: {missing_html}"
        )

        css_assets: list[str] = []
        for asset in html_assets:
            if asset.endswith(".css"):
                css = wheel.read(f"{WHEEL_SPA_PREFIX}{asset}").decode("utf-8")
                css_assets.extend(_extract_css_assets(css, asset))

    missing_css = [
        f"{WHEEL_SPA_PREFIX}{asset}"
        for asset in dict.fromkeys(css_assets)
        if f"{WHEEL_SPA_PREFIX}{asset}" not in names
    ]
    assert not missing_css, (
        f"Wheel is missing assets referenced by CSS url(...) entries: {missing_css}"
    )


def test_wheel_bundles_complete_spa_dist_tree(built_wheel_path: Path) -> None:
    assert SPA_DIST_DIR.is_dir(), f"Missing built SPA dist directory at {SPA_DIST_DIR}."
    expected = {
        f"{WHEEL_SPA_PREFIX}{path.relative_to(SPA_DIST_DIR).as_posix()}"
        for path in SPA_DIST_DIR.rglob("*")
        if path.is_file()
    }
    assert expected, f"Expected built SPA files under {SPA_DIST_DIR}, found none."

    with zipfile.ZipFile(built_wheel_path) as wheel:
        wheel_names = set(wheel.namelist())

    actual = {
        name
        for name in wheel_names
        if name.startswith(WHEEL_SPA_PREFIX) and not name.endswith("/")
    }
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    assert not missing, f"Wheel is missing files from src/live_quiz/web/dist/: {missing}"
    assert not extra, (
        f"Wheel contains unexpected stale SPA files under {WHEEL_SPA_PREFIX}: {extra}"
    )


def test_wheel_exposes_all_three_console_scripts(built_wheel_path: Path) -> None:
    assert _read_console_scripts(built_wheel_path) == {
        "lmsd": "live_quiz.daemon:main",
        "lmsd-admin": "live_quiz.admin_cli:main",
        "learningctl": "live_quiz.cli:main",
    }


def test_wheel_console_script_targets_are_callable(built_wheel_path: Path) -> None:
    targets = _read_console_scripts(built_wheel_path)
    assert targets, "Expected non-empty [console_scripts] in wheel entry_points.txt"

    # Why: strip repo src/ and cwd from sys.path before prepending the wheel so Python proves
    # zipimport loads live_quiz directly from the built archive rather than an editable checkout.
    script = """
import importlib
import json
import sys
from pathlib import Path

wheel_path = Path(sys.argv[1]).resolve()
targets = json.loads(sys.argv[2])
repo_root = Path(sys.argv[3]).resolve()
repo_src = (repo_root / "src").resolve()
cwd = Path.cwd().resolve()

filtered_path = []
for entry in sys.path:
    if entry == "":
        if cwd == repo_root or cwd.is_relative_to(repo_root):
            continue
        filtered_path.append(entry)
        continue
    resolved = Path(entry).resolve()
    if resolved == repo_src or resolved == repo_root:
        continue
    filtered_path.append(entry)

sys.path[:] = [str(wheel_path), *filtered_path]

for script_name, target in targets.items():
    module_name, attr_name = target.split(":", 1)
    mod = importlib.import_module(module_name)
    mod_file = getattr(mod, "__file__", None)
    if mod_file is None:
        raise RuntimeError(f"{script_name}: {module_name} has no __file__")
    resolved_file = Path(mod_file).resolve()
    if not resolved_file.is_relative_to(wheel_path):
        raise RuntimeError(
            f"{script_name}: imported {module_name} from {resolved_file}, outside {wheel_path}"
        )
    attr = getattr(mod, attr_name)
    if not callable(attr):
        raise RuntimeError(f"{script_name}: {target} is not callable")

print("OK")
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(built_wheel_path),
            json.dumps(targets),
            str(REPO_ROOT),
        ],
        timeout=30,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Console script target check failed with exit code {result.returncode}.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )


def test_wheel_includes_core_modules(built_wheel_path: Path) -> None:
    required_modules = (
        "live_quiz/__init__.py",
        "live_quiz/daemon.py",
        "live_quiz/admin_cli.py",
        "live_quiz/cli.py",
        "live_quiz/http/app.py",
        "live_quiz/store/__init__.py",
        "live_quiz/ipc/__init__.py",
        "live_quiz/schemas/__init__.py",
        "live_quiz/services/__init__.py",
    )
    with zipfile.ZipFile(built_wheel_path) as wheel:
        names = set(wheel.namelist())

    missing = [mod for mod in required_modules if mod not in names]
    assert not missing, f"Wheel is missing core modules: {missing}"


def test_wheel_excludes_dev_artifacts(built_wheel_path: Path) -> None:
    with zipfile.ZipFile(built_wheel_path) as wheel:
        names = set(wheel.namelist())

    forbidden = sorted(
        name
        for name in names
        if name.startswith(FORBIDDEN_PREFIXES)
        or any(part in name for part in FORBIDDEN_SUBSTRINGS)
        or name.endswith(FORBIDDEN_SUFFIXES)
    )
    assert not forbidden, f"Wheel contains forbidden dev artifacts: {forbidden}"
