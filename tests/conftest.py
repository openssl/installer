# Shared fixtures and helpers for the OpenSSL installer test suite.
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import winreg
from collections.abc import Callable
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse
from urllib.parse import urlunparse

import pytest
import requests
import yaml


# COM apartment for pywinauto's UIA backend, selectable via OPENSSL_TESTS_COINIT
# ("mta" default, or "sta"). Must be set before pywinauto.uia is imported; it
# runs at conftest load and test_gui.py (the only pywinauto importer) loads
# later, so the flag is in place by the time pywinauto initializes COM.
#
# It's a genuine trade-off on Windows Server, hence the knob:
#   * MTA (default): avoids RPC_E_CANTCALLOUT_ININPUTSYNCCALL (0x8001010d) on
#     Server 2022/2025 when a modal dialog transitions mid-call, but UIA element
#     handles can fail to marshal across MTA threads — surfacing as COMError
#     0x80040155 (REGDB_E_IIDNOTREG) or 0x80040201 (EVENT_E_ALL_SUBSCRIBERS_
#     FAILED) inside element lookups during a dialog transition.
#   * STA: single-threaded; often steadier for UIA tree-walks, but can
#     reintroduce 0x8001010d on transitions.
# If GUI tests error inside pywinauto element lookups, try OPENSSL_TESTS_COINIT=sta.
_coinit = os.environ.get("OPENSSL_TESTS_COINIT", "mta").strip().lower()
sys.coinit_flags = 2 if _coinit == "sta" else 0  # type: ignore[attr-defined]


CONFIG_PATH = Path(__file__).parent / "config.yaml"


SCREENSHOTS_DIR = Path(__file__).parent / "_screenshots"


def pytest_addoption(parser):
    parser.addoption(
        "--installer",
        action="store",
        default=None,
        help=(
            "Filesystem path OR http(s) URL of the OpenSSL installer "
            "(.exe bootstrapper, or .msi for legacy artifacts). "
            "URLs are downloaded to a cross-session ETag-cached temp dir. "
            "Basic-auth credentials may be embedded as https://user:token@host/..."
        ),
    )
    parser.addoption(
        "--previous-installer",
        action="store",
        default=None,
        help=(
            "Path or URL of an older installer of the same release branch, "
            "architecture, flavor and type for the upgrade tests. Defaults to "
            "the newest published openssl/installer release of that branch "
            "older than --installer."
        ),
    )
    parser.addoption(
        "--older-branch-installer",
        action="store",
        default=None,
        help=(
            "Path or URL of an installer of an older release branch, of the same "
            "architecture, flavor and type, for the side-by-side test. Defaults "
            "to the newest published openssl/installer release of an older branch."
        ),
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """On any failure of a `gui`-marked test, save a full-screen screenshot.

    Covers setup, call, and teardown — the connect() ElementNotFound failure
    happens in setup, so call-phase-only would miss it. When the screenshot
    can't be taken (typical cause: Session 0 isolation, e.g. pytest invoked
    over SSH/WinRM), the failure message points at running from RDP/console.
    """
    outcome = yield
    report = outcome.get_result()
    if report.failed and "gui" in item.keywords:
        _capture_screenshot(f"{item.name}_{report.when}")
        if report.when == "call":
            _dump_wizard_windows(item)


def _dump_wizard_windows(item) -> None:
    """On a GUI failure, dump UIA-independent (Win32) facts about the wizard's
    windows, plus versions and the resolved COM apartment, then attempt a UIA
    control dump. The Win32 props work even when pywinauto's UIA resolution is
    exactly what failed, so this shows what's actually on the dialog. Everything
    is best-effort — diagnostics must never mask the real failure."""
    wiz = getattr(item, "funcargs", {}).get("wizard")
    if not wiz:
        return
    app = wiz[0]
    print("\n[gui-diag] ===== wizard UI diagnostics =====", flush=True)
    try:
        import comtypes
        import pywinauto

        print(
            f"[gui-diag] pywinauto={pywinauto.__version__} comtypes={comtypes.__version__} "
            f"coinit_flags={getattr(sys, 'coinit_flags', '?')}",
            flush=True,
        )
    except Exception as e:
        print(f"[gui-diag] version probe failed: {e}", flush=True)
    try:
        from pywinauto import findwindows
        from pywinauto import handleprops

        pid = app.process
        print(f"[gui-diag] wizard pid={pid}", flush=True)
        for scope, top_only in (("top-level", True), ("all", False)):
            try:
                handles = findwindows.find_windows(process=pid, top_level_only=top_only, visible_only=False, backend="win32")
            except Exception as e:
                print(f"[gui-diag] find_windows({scope}) failed: {e}", flush=True)
                continue
            print(f"[gui-diag] {scope} windows ({len(handles)}):", flush=True)
            for h in handles:
                try:
                    print(
                        f"[gui-diag]   hwnd=0x{h:X} cls={handleprops.classname(h)!r} "
                        f"text={handleprops.text(h)!r} rect={handleprops.rectangle(h)}",
                        flush=True,
                    )
                except Exception as e:
                    print(f"[gui-diag]   hwnd=0x{h:X}: prop error: {e}", flush=True)
    except Exception as e:
        print(f"[gui-diag] window enumeration failed: {e}", flush=True)
    try:
        print("[gui-diag] UIA control identifiers of top window (may itself fail — that's data too):", flush=True)
        app.top_window().print_control_identifiers(depth=4)
    except Exception as e:
        print(f"[gui-diag] print_control_identifiers failed: {type(e).__name__}: {e}", flush=True)
    print("[gui-diag] ===== end diagnostics =====", flush=True)


def _capture_screenshot(label: str) -> None:
    SCREENSHOTS_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = SCREENSHOTS_DIR / f"{label}_{ts}.png"
    try:
        from PIL import ImageGrab

        ImageGrab.grab(all_screens=True).save(path)
        print(f"[diag] screenshot: {path}", flush=True)
    except Exception as e:
        sess_id = _current_session_id()
        print(f"[diag] screenshot failed ({e}); pytest session id={sess_id}", flush=True)
        if sess_id == 0:
            print("[diag] session 0 — no interactive desktop. Run via RDP/console, not SSH.", flush=True)


def _current_session_id() -> int:
    import ctypes

    sess = ctypes.c_uint()
    kernel32 = ctypes.windll.kernel32
    kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sess))
    return sess.value


@dataclass(frozen=True)
class InstallerInfo:
    path: Path
    version: str  # "4.0.0"
    major: str  # "4"
    minor: str  # "0"
    patch: str  # "0"
    short: str  # "4.0" — also the registry_version
    flavor: str  # CRT flavor: "vs" (VC-WIN64A) or "hybrid" (VC-WIN64A-HYBRIDCRT)
    arch: str  # target architecture as spelled in the artifact name: "x64", "arm64" or "x86"
    dll_suffix: str  # OpenSSL's multilib DLL name suffix for that arch: "-x64", "-arm64" or "" (x86)


@pytest.fixture(scope="session")
def config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def _is_url(s: str) -> bool:
    return s.startswith(("http://", "https://"))


def _cache_dir() -> Path:
    """Cross-session cache for downloaded installer artifacts. Override
    with OPENSSL_INSTALLER_CACHE_DIR; defaults to %LOCALAPPDATA%."""
    override = os.environ.get("OPENSSL_INSTALLER_CACHE_DIR")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "openssl-installer-tests"


def _download_installer(url: str) -> Path:
    """Fetch an installer (.exe or .msi) from `url`, using an ETag /
    Last-Modified cache.

    Cache layout: <cache_dir>/<sha256(url)[:16]>/{filename, meta.json}.
    Sends If-None-Match / If-Modified-Since on subsequent fetches; a 304
    response reuses the cached file.
    """
    filename = url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]
    if not filename.lower().endswith((".exe", ".msi")):
        pytest.exit(f"URL does not end in an .exe or .msi filename: {url}", returncode=2)

    bucket = _cache_dir() / hashlib.sha256(url.encode()).hexdigest()[:16]
    bucket.mkdir(parents=True, exist_ok=True)
    cached = bucket / filename
    meta_path = bucket / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}

    headers = {}
    if cached.exists():
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]

    try:
        resp = requests.get(url, headers=headers, stream=True, timeout=60)
    except requests.RequestException as e:
        pytest.exit(f"Failed to fetch {url}: {e}", returncode=2)

    if resp.status_code == 304 and cached.exists():
        print(f"Using cached installer (304 Not Modified): {cached}", flush=True)
        return cached

    if not resp.ok:
        pytest.exit(f"Fetch failed: {url} -> HTTP {resp.status_code}", returncode=2)

    print(f"Downloading {url} -> {cached}", flush=True)
    tmp = cached.with_suffix(cached.suffix + ".part")
    with tmp.open("wb") as f:
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if chunk:
                f.write(chunk)
    tmp.replace(cached)

    meta_path.write_text(
        json.dumps(
            {
                # Strip embedded basic-auth credentials before persisting.
                # The cache key already hashed the full URL (userinfo included),
                # so this stays self-consistent — meta.json is just for humans.
                "url": _strip_url_credentials(url),
                "etag": resp.headers.get("ETag"),
                "last_modified": resp.headers.get("Last-Modified"),
                "filename": filename,
            },
            indent=2,
        )
    )
    return cached


def _strip_url_credentials(url: str) -> str:
    """Return `url` with any user:password@ removed from netloc."""
    parsed = urlparse(url)
    if not parsed.username and not parsed.password:
        return url
    netloc = parsed.hostname or ""
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


def _detect_flavor(filename: str) -> str:
    """Derive the CRT flavor from the installer filename.

    Artifacts are named OpenSSL-x64-VS-<ver>.{exe,msi} (VC-WIN64A, dynamic
    VC++ runtime) or OpenSSL-x64-hybridCRT-<ver>.{exe,msi} (VC-WIN64A-HYBRIDCRT,
    static vcruntime + UCRT via forwarders). The token, not the file contents,
    is authoritative — it's what distinguishes the two artifacts a build
    produces from the same source tree.
    """
    if re.search(r"-hybridCRT-", filename, re.IGNORECASE):
        return "hybrid"
    if re.search(r"-vs-", filename, re.IGNORECASE):
        return "vs"
    pytest.exit(
        f"Cannot determine CRT flavor (expected '-VS-' or '-hybridCRT-') from installer filename: {filename}",
        returncode=2,
    )


def _detect_arch(filename: str) -> str:
    """Derive the target architecture from the installer filename.

    Artifacts are named OpenSSL-<arch>-<flavor>-<ver>.{exe,msi} with <arch>
    being "x64" (VC-WIN64A[-HYBRIDCRT]), "arm64" (VC-WIN64-ARM-HYBRIDCRT) or "x86"
    (VC-WIN32[-HYBRIDCRT]).
    """
    m = re.search(r"-(x64|arm64|x86)-", filename, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    pytest.exit(
        f"Cannot determine architecture (expected '-x64-', '-arm64-' or '-x86-') from installer filename: {filename}",
        returncode=2,
    )


def _dll_suffix(arch: str) -> str:
    """OpenSSL's `multilib` DLL name suffix: libcrypto-<major>-x64.dll and
    libcrypto-<major>-arm64.dll, but plain libcrypto-<major>.dll for 32-bit."""
    return "" if arch == "x86" else f"-{arch}"


def install_root(config: dict, info: InstallerInfo) -> Path:
    """Per-architecture install root: 32-bit packages land in the 32-bit
    Program Files (paths.install_root_x86), everything else in paths.install_root."""
    key = "install_root_x86" if info.arch == "x86" else "install_root"
    return Path(config["paths"][key])


def _installer_path(arg: str) -> Path:
    if _is_url(arg):
        return _download_installer(arg)
    path = Path(arg).resolve()
    if not path.exists():
        pytest.exit(f"Installer not found: {path}", returncode=2)
    return path


def _installer_info(path: Path, tmp_path_factory) -> InstallerInfo:
    if path.suffix.lower() not in (".exe", ".msi"):
        pytest.exit(f"Installer must be .exe or .msi, got: {path.name}", returncode=2)
    m = re.search(r"(\d+\.\d+\.\d+)\.(?:exe|msi)$", path.name, re.IGNORECASE)
    if not m:
        pytest.exit(f"Cannot parse version from installer filename: {path.name}", returncode=2)
    assert m is not None  # pytest.exit above raises; this narrows for mypy
    version = m.group(1)
    major, minor, patch = version.split(".")
    flavor = _detect_flavor(path.name)
    arch = _detect_arch(path.name)

    # Isolation: copy ONLY this installer into an otherwise-empty directory and
    # test that copy. A non-self-contained .exe bootstrapper co-located with a
    # sibling .msi (as in the CI artifact dir, or any download folder) could
    # silently borrow the sibling and pass — masking a broken/stub build. Each
    # installer is a standalone deliverable, so we exercise it in isolation the
    # way a user who downloaded just that one file would. Session-scoped: copied
    # once per run.
    isolated_dir = tmp_path_factory.mktemp("installer-under-test")
    isolated_path = isolated_dir / path.name
    shutil.copy2(path, isolated_path)

    return InstallerInfo(
        path=isolated_path,
        version=version,
        major=major,
        minor=minor,
        patch=patch,
        short=f"{major}.{minor}",
        flavor=flavor,
        arch=arch,
        dll_suffix=_dll_suffix(arch),
    )


@pytest.fixture(scope="session")
def installer(request, tmp_path_factory) -> InstallerInfo:
    arg = request.config.getoption("--installer")
    if not arg:
        pytest.exit("--installer <path-or-url-to-exe-or-msi> is required", returncode=2)
    return _installer_info(_installer_path(arg), tmp_path_factory)


INSTALLER_RELEASES_API = "https://api.github.com/repos/openssl/installer/releases"

# Release tags name what was published: publish/<openssl-version>-<installer revision>.
_PUBLISH_TAG = re.compile(r"^publish/(\d+\.\d+\.\d+)-(\d+)$")


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def artifact_name(info: InstallerInfo, version: str) -> str:
    """The file name of `info`'s architecture, flavor and type at `version`."""
    flavor = "VS" if info.flavor == "vs" else "hybridCRT"
    return f"OpenSSL-{info.arch}-{flavor}-{version}{info.path.suffix.lower()}"


def _branch(version: str) -> tuple[int, ...]:
    """The release branch of a version: 4.1.1 -> (4, 1)."""
    return _version_key(version)[:2]


def _published_asset_url(info: InstallerInfo, wanted: Callable[[str], bool], what: str) -> str:
    """URL of `info`'s counterpart in the newest published release whose
    OpenSSL version satisfies `wanted`: the highest such version, and of that,
    the highest installer revision. Skips the test when there is no such
    release or the release has no matching artifact."""
    headers = {"Accept": "application/vnd.github+json"}
    # Unauthenticated API calls are limited to 60 an hour per IP, which hosted
    # runners share; CI passes its token.
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    try:
        resp = requests.get(INSTALLER_RELEASES_API, params={"per_page": 100}, headers=headers, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as e:
        pytest.fail(
            f"cannot list {INSTALLER_RELEASES_API} ({e}); pass the installer explicitly or deselect with -m 'not upgrade'"
        )

    candidates = []
    for release in resp.json():
        m = _PUBLISH_TAG.match(release["tag_name"])
        if release["draft"] or release["prerelease"] or not m:
            continue
        if wanted(m[1]):
            candidates.append(((_version_key(m[1]), int(m[2])), m[1], release))
    if not candidates:
        pytest.skip(f"no published installer release {what}")
    _, version, release = max(candidates, key=lambda c: c[0])
    name = artifact_name(info, version)
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    if asset is None:
        pytest.skip(f"release {release['tag_name']} has no {name}")
    assert asset is not None  # pytest.skip above raises; this narrows for mypy
    return asset["browser_download_url"]


def _check_same_kind(other: InstallerInfo, installer: InstallerInfo, option: str) -> None:
    if artifact_name(other, installer.version) != installer.path.name:
        pytest.exit(f"{option} {other.path.name} is not the same kind of installer as {installer.path.name}", returncode=2)


@pytest.fixture(scope="session")
def previous_installer(request, installer: InstallerInfo, tmp_path_factory) -> InstallerInfo:
    """An older installer of the same release branch, architecture, flavor and
    type, which this installer upgrades: --previous-installer, or the newest
    published release of the branch older than this installer. The first
    release of a branch has none, so its upgrade tests skip."""
    branch = _branch(installer.version)
    arg = request.config.getoption("--previous-installer") or _published_asset_url(
        installer,
        lambda v: _branch(v) == branch and _version_key(v) < _version_key(installer.version),
        f"of {installer.short} older than {installer.version}",
    )
    previous = _installer_info(_installer_path(arg), tmp_path_factory)
    _check_same_kind(previous, installer, "--previous-installer")
    if _branch(previous.version) != branch or _version_key(previous.version) >= _version_key(installer.version):
        pytest.exit(
            f"--previous-installer {previous.path.name} is not an older {installer.short} release than {installer.path.name}",
            returncode=2,
        )
    return previous


@pytest.fixture(scope="session")
def older_branch_installer(request, installer: InstallerInfo, tmp_path_factory) -> InstallerInfo:
    """An installer of an older release branch, of the same architecture,
    flavor and type, which installs side by side with this one:
    --older-branch-installer, or the newest published release of an older
    branch."""
    branch = _branch(installer.version)
    arg = request.config.getoption("--older-branch-installer") or _published_asset_url(
        installer, lambda v: _branch(v) < branch, f"of a release branch older than {installer.short}"
    )
    older = _installer_info(_installer_path(arg), tmp_path_factory)
    _check_same_kind(older, installer, "--older-branch-installer")
    if _branch(older.version) >= branch:
        pytest.exit(f"--older-branch-installer {older.path.name} is not from a branch older than {installer.short}", returncode=2)
    return older


@pytest.fixture(scope="session")
def install_dir(installer, config) -> Path:
    return install_root(config, installer) / f"openssl-{installer.short}"


@pytest.fixture(scope="session", autouse=True)
def clean_machine() -> Iterator[None]:
    """Uninstall every OpenSSL Library product at session start and end.

    Belt-and-suspenders sweep to handle leftovers from manual
    troubleshooting or interrupted prior runs. Per-test `clean_install`
    relies on the same product-code enumeration.
    """
    _uninstall_all_openssl_products()
    yield
    _uninstall_all_openssl_products()


def _uninstall_all_openssl_products() -> None:
    for product in installed_openssl_products():
        print(f"clean_machine: removing {product.name} ({product.code})", flush=True)
        _msiexec(["/x", product.code, "/qn"], check=False)


class InstalledProduct(NamedTuple):
    code: str  # ProductCode, the Uninstall subkey name
    name: str  # DisplayName
    version: str  # DisplayVersion


def installed_openssl_products() -> list[InstalledProduct]:
    """Every installed "OpenSSL Library*" product across the 64-bit and
    Wow6432Node hives."""
    results: list[InstalledProduct] = []
    for hive_path in (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    ):
        try:
            hive = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, hive_path)
        except FileNotFoundError:
            continue
        with hive:
            i = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(hive, i)
                except OSError:
                    break
                i += 1
                if not subkey_name.startswith("{"):
                    # Not an MSI product code; skip (e.g. EXE-installed apps).
                    continue
                with winreg.OpenKey(hive, subkey_name) as subkey:
                    try:
                        display_name = winreg.QueryValueEx(subkey, "DisplayName")[0]
                    except FileNotFoundError:
                        continue
                    if display_name.startswith("OpenSSL Library"):
                        try:
                            display_version = winreg.QueryValueEx(subkey, "DisplayVersion")[0]
                        except FileNotFoundError:
                            display_version = ""
                        results.append(InstalledProduct(subkey_name, display_name, display_version))
    return results


def openssl_product_installed() -> bool:
    """True if any 'OpenSSL Library' product is currently registered.

    Used as the committed-install signal by the UI-install test: it lets that
    test detect completion by polling registry state rather than the wizard's
    finish dialog, so it doesn't depend on finish-dialog control identifiers."""
    return bool(installed_openssl_products())


@pytest.fixture
def clean_install(installer):
    """Make sure no install is present going in, and clean up going out."""
    uninstall(installer)
    yield
    uninstall(installer)


# --- install / uninstall / repair --------------------------------------
#
# Install: invoke the installer artifact directly. For .exe (the AI
# bootstrapper) we use /exenoui /qn; MSI properties (e.g. INSTALL_FIPS=1)
# are passed through to the inner MSI. For .msi we fall back to
# msiexec /i — only relevant when testing pre-bootstrapper builds.
#
# Uninstall / repair: route through msiexec by product code, NOT by
# installer path. After install the inner MSI is cached in Windows
# Installer's database (C:\Windows\Installer\*.msi) and addressable by
# product code, which works whether the original installer was .exe or
# .msi. Using the path with /x would refuse for the .exe-bootstrapper
# artifact (the inner MSI's LaunchCondition rejects standalone msiexec).


def _msiexec(args: list[str], check: bool) -> subprocess.CompletedProcess:
    """Run msiexec with a verbose log. msiexec itself is silent, so on a
    non-zero exit the log tail is printed (pytest shows it as captured stdout
    of the failing test) — it is the only place Windows Installer explains
    codes like 1620 (package could not be opened) or 1633 (unsupported
    platform). Raises CalledProcessError when `check` is set, like before."""
    log_path = _mkstemp_path("msiexec-", ".log")
    res = subprocess.run(
        ["msiexec", *args, "/l*v", str(log_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        print(f"msiexec {' '.join(args)} exited with {res.returncode}; log tail ({log_path}):", flush=True)
        print(_msiexec_log_tail(log_path), flush=True)
        if check:
            raise subprocess.CalledProcessError(res.returncode, res.args, output=res.stdout, stderr=res.stderr)
    else:
        log_path.unlink(missing_ok=True)
    return res


def _msiexec_log_tail(log_path: Path, lines: int = 40) -> str:
    """Verbose msiexec logs are UTF-16 with BOM on current Windows, ANSI on older ones."""
    try:
        raw = log_path.read_bytes()
    except OSError as e:
        return f"<log not readable: {e}>"
    if not raw:
        return "<log is empty — the installer never wrote it>"
    text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("mbcs", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def install(info: InstallerInfo, properties: list[str] | None = None, check: bool = True):
    props = properties or []
    if info.path.suffix.lower() == ".exe":
        # Two logs: /exelog is the Advanced Installer bootstrapper's own log
        # (prerequisite checks, extraction, how it launched the MSI); /l*v is
        # passed through to the inner MSI like any msiexec option. Both tails are
        # printed on failure, since the bootstrapper otherwise just returns
        # msiexec's exit code (or -1 when a prerequisite is declined).
        exe_log = _mkstemp_path("exe-bootstrapper-", ".log")
        msi_log = _mkstemp_path("exe-msi-", ".log")
        res = subprocess.run(
            [str(info.path), "/exenoui", "/exelog", str(exe_log), "/qn", "/l*v", str(msi_log), *props],
            check=False,
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            print(f"{info.path.name} {' '.join(props)} exited with {res.returncode}", flush=True)
            for label, log in (("bootstrapper log", exe_log), ("inner MSI log", msi_log)):
                print(f"--- {label} tail ({log}):", flush=True)
                print(_msiexec_log_tail(log), flush=True)
            if check:
                raise subprocess.CalledProcessError(res.returncode, res.args, output=res.stdout, stderr=res.stderr)
        else:
            exe_log.unlink(missing_ok=True)
            msi_log.unlink(missing_ok=True)
        return res
    return _msiexec(["/i", str(info.path), "/qn", *props], check=check)


def _mkstemp_path(prefix: str, suffix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return Path(name)


def uninstall(info: InstallerInfo) -> None:
    """Best-effort uninstall via product-code lookup. OK if nothing is installed."""
    _uninstall_all_openssl_products()


def uninstall_product(version: str) -> None:
    """Uninstall the one installed product at `version`, leaving other release
    branches installed."""
    codes = [p.code for p in installed_openssl_products() if p.version == version]
    assert len(codes) == 1, f"expected one installed product at {version}, found {installed_openssl_products()}"
    _msiexec(["/x", codes[0], "/qn"], check=True)


def repair(info: InstallerInfo) -> None:
    """msiexec /fa by product code — Windows Installer reinstalls from its cache."""
    products = installed_openssl_products()
    if not products:
        raise RuntimeError("no OpenSSL Library product installed to repair")
    for product in products:
        _msiexec(["/fa", product.code, "/qn"], check=True)


def supported_fips_type(info: InstallerInfo) -> str:
    """The FIPS module type a flavor offers: VS installers default to the
    validated module; hybrid installers only offer the current-version
    module (commit 63b0a77 disabled the validated option there, because the
    validated module is VC-WIN64A and would drag the VC++ runtime into an
    otherwise-HybridCRT install)."""
    return "validated" if info.flavor == "vs" else "current"


# --- expected-file checks ----------------------------------------------


def _expand(name: str, info: InstallerInfo) -> str:
    return name.format(major=info.major, minor=info.minor, patch=info.patch, arch=info.arch, dll_suffix=info.dll_suffix)


def expected_files(config: dict, info: InstallerInfo, active_flags: tuple[str, ...]) -> tuple[list[Path], list[Path]]:
    """Return (should-exist, should-not-exist) absolute file paths."""
    root = install_root(config, info) / f"openssl-{info.short}"
    flags = set(active_flags) | {"all"}
    yes: list[Path] = []
    no: list[Path] = []
    for rel_dir, entries in config["files"].items():
        target_dir = root / rel_dir if rel_dir else root
        for entry in entries:
            target = target_dir / _expand(entry["name"], info)
            (yes if entry["flags"] in flags else no).append(target)
    return yes, no


def check_files(config: dict, info: InstallerInfo, active_flags: tuple[str, ...]):
    yes, no = expected_files(config, info, active_flags)
    missing = [str(p) for p in yes if not p.exists()]
    stray = [str(p) for p in no if p.exists()]
    if missing or stray:
        lines: list[str] = []
        lines.extend(f"  missing:    {p}" for p in missing)
        lines.extend(f"  unexpected: {p}" for p in stray)
        raise AssertionError("File manifest mismatch:\n" + "\n".join(lines))


# --- post-uninstall residue check --------------------------------------


def check_post_uninstall(config: dict, install_dir: Path):
    for rel_dir, files in config.get("post_uninstall_keep", {}).items():
        d = install_dir / rel_dir if rel_dir else install_dir
        for name in files:
            target = d / name
            assert target.exists(), f"file should remain after uninstall: {target}"


# --- openssl.exe-driven checks -----------------------------------------


def check_openssl_version(install_dir: Path, expected_version: str):
    exe = install_dir / "bin" / "openssl.exe"
    res = subprocess.run([str(exe), "version"], check=True, capture_output=True, text=True)
    # Strip any -dev / -beta suffix from the reported version.
    reported = res.stdout.split()[1].split("-")[0]
    assert reported == expected_version, f"openssl version mismatch: expected {expected_version}, got {reported}"


def check_openssl_crypto(install_dir: Path):
    """Verify the installed openssl.exe actually *computes*, not just that it
    reports a version — it loads libcrypto and runs real operations against the
    built-in default provider (so no openssl.cnf is needed):

      * its SHA-256 of a known input matches Python's hashlib (reference), and
      * an AES-256-CBC encrypt → decrypt round-trips back to the plaintext.
    """
    exe = install_dir / "bin" / "openssl.exe"
    data = b"OpenSSL installer functional test\n" * 8

    # SHA-256 must match the reference implementation (bytes in, bytes out).
    res = subprocess.run([str(exe), "dgst", "-sha256"], input=data, check=True, capture_output=True)
    out = res.stdout.decode("ascii", "replace")
    m = re.search(r"([0-9a-fA-F]{64})", out)
    assert m, f"no SHA-256 digest in `openssl dgst -sha256` output: {out!r}"
    expected = hashlib.sha256(data).hexdigest()
    assert m.group(1).lower() == expected, f"openssl SHA-256 {m.group(1).lower()} != reference {expected}"

    # AES-256-CBC encrypt → decrypt must round-trip.
    pass_args = ["-aes-256-cbc", "-pbkdf2", "-pass", "pass:installer-test"]
    ciphertext = subprocess.run([str(exe), "enc", "-e", *pass_args], input=data, check=True, capture_output=True).stdout
    roundtrip = subprocess.run([str(exe), "enc", "-d", *pass_args], input=ciphertext, check=True, capture_output=True).stdout
    assert roundtrip == data, "AES-256-CBC encrypt/decrypt did not round-trip to the original plaintext"


def check_legacy_provider(install_dir: Path):
    exe = install_dir / "bin" / "openssl.exe"
    res = subprocess.run(
        [str(exe), "list", "-providers", "-provider=legacy"],
        check=False,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise AssertionError(
            f"openssl list -provider=legacy failed (exit {res.returncode})\n" f"stdout:\n{res.stdout}\n" f"stderr:\n{res.stderr}"
        )


def fips_enabled_cnf(content: str, install_dir: Path) -> str:
    """openssl.cnf content with the FIPS lines uncommented, as the installer's
    text updates do for a FIPS install: include config\\fipsmodule.cnf, load
    the fips provider and keep the default provider active."""
    fips_inc = f".include {install_dir}\\config\\fipsmodule.cnf"
    content = content.replace("# .include fipsmodule.cnf", fips_inc)
    content = content.replace("# fips = fips_sect", "fips = fips_sect")
    return content.replace("# activate = 1", "activate = 1")


def check_fips_provider(install_dir: Path, expected_fips_version: str):
    """List the FIPS provider using a temporary openssl.cnf.

    The installed openssl.cnf is never modified — we read it, apply the
    FIPS-enabling tweaks in memory, write the result to a tempfile, and
    point openssl at it via OPENSSL_CONF. A crash mid-test cannot leave
    the installed config in a partially-patched state.
    """
    src_cnf = install_dir / "config" / "openssl.cnf"
    content = fips_enabled_cnf(src_cnf.read_text(encoding="utf-8"), install_dir)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".cnf", delete=False, encoding="utf-8") as tf:
        tf.write(content)
        temp_cnf = tf.name
    try:
        exe = install_dir / "bin" / "openssl.exe"
        env = {**os.environ, "OPENSSL_CONF": temp_cnf}
        res = subprocess.run(
            [str(exe), "list", "-providers", "-provider=fips"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        if res.returncode != 0:
            raise AssertionError(
                f"openssl list -provider=fips failed (exit {res.returncode})\n"
                f"OPENSSL_CONF={temp_cnf}\n"
                f"stdout:\n{res.stdout}\n"
                f"stderr:\n{res.stderr}"
            )
        m = re.search(r"fips[\s\S]*?version:\s*(\S+)", res.stdout)
        assert m, f"could not find FIPS version in output:\n{res.stdout}"
        assert m.group(1) == expected_fips_version, f"FIPS version mismatch: expected {expected_fips_version}, got {m.group(1)}"
    finally:
        os.unlink(temp_cnf)


# --- registry checks ---------------------------------------------------


def _path_eq_winsafe(actual: str, expected: str) -> bool:
    """Compare two Windows paths: drive letter case-insensitive, rest exact."""
    if ":\\" not in actual or ":\\" not in expected:
        return actual.lower() == expected.lower()
    a_drv, a_rest = actual.split(":\\", 1)
    e_drv, e_rest = expected.split(":\\", 1)
    return a_drv.lower() == e_drv.lower() and a_rest == e_rest


def check_registry(config: dict, info: InstallerInfo, install_dir: Path):
    fmt = {
        "registry_version": info.short,
        "install_dir": str(install_dir).rstrip("\\"),
    }
    expected_values = {k: v.format(**fmt) for k, v in config["registry"]["values"].items()}
    # 32-bit packages have their HKLM\SOFTWARE writes redirected into Wow6432Node,
    # so the expected key paths differ (registry.paths_x86).
    path_templates = config["registry"]["paths_x86"] if info.arch == "x86" else config["registry"]["paths"]
    for path_template in path_templates:
        path = path_template.format(**fmt)
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
        except FileNotFoundError as e:
            raise AssertionError(
                f"registry key not found: HKLM\\{path}\n" f"  expected the MSI's RegistryKeys component to write it"
            ) from e
        with key:
            for name, expected in expected_values.items():
                try:
                    actual, _ = winreg.QueryValueEx(key, name)
                except FileNotFoundError as e:
                    raise AssertionError(f"registry value missing: HKLM\\{path}::{name}") from e
                assert _path_eq_winsafe(actual, expected), f"HKLM\\{path}::{name}: expected {expected!r}, got {actual!r}"


# --- PE import-table checks (CRT flavor) -------------------------------
#
# The definitive on-disk signature of the CRT flavor: a VC-WIN64A ("VS")
# binary links the dynamic VC++ runtime and therefore imports
# vcruntime140.dll; a VC-WIN64A-HYBRIDCRT ("hybrid") binary links vcruntime
# statically and reaches the UCRT through the OS api-ms-win-crt-* forwarders,
# so it imports neither vcruntime140.dll nor msvcp140.dll. This is checked
# directly against the installed binaries because it is robust on GitHub
# runners, which ship the VC++ runtime pre-installed — a plain install test
# would pass on both flavors regardless.

VCRUNTIME_DLLS = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")


def imported_dlls(binary: Path) -> set[str]:
    """Return the set of DLL names (lowercased) in `binary`'s PE import table."""
    import pefile  # imported lazily so conftest loads without pefile on dev boxes

    pe = pefile.PE(str(binary), fast_load=True)
    try:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
        names: set[str] = set()
        for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []):
            if entry.dll:
                names.add(entry.dll.decode("ascii", "ignore").lower())
        return names
    finally:
        pe.close()


def file_version(binary: Path) -> str | None:
    """`binary`'s fixed file version ("4.1.1.0"), or None without a version resource."""
    import pefile

    pe = pefile.PE(str(binary), fast_load=True)
    try:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        if not getattr(pe, "VS_FIXEDFILEINFO", None):
            return None
        fixed = pe.VS_FIXEDFILEINFO[0]
        return f"{fixed.FileVersionMS >> 16}.{fixed.FileVersionMS & 0xFFFF}.{fixed.FileVersionLS >> 16}.{fixed.FileVersionLS & 0xFFFF}"
    finally:
        pe.close()


# --- MSI UI-table introspection (FIPS-disable-in-hybrid check) ---------
#
# Commit 63b0a77 disables the *validated* FIPS option in the hybrid installers
# purely at the UI layer, gated on the build name (AI_BUILD_NAME is one of
# "ExeBuild_hybrid" / "MsiBuild_hybrid"):
#   * ControlCondition hides RadioButtonGroup_1 (the validated/current picker);
#   * a ControlEvent forces INSTALL_FIPS_TYPE=current when OptionsDlg opens.
# The validated file components are NOT build-gated, so a headless silent
# install can't observe the change — the faithful check is to read these rows
# straight out of the MSI database. That's done through the msi_query.ps1 helper
# (WindowsInstaller COM via PowerShell, mirroring authenticode.ps1) rather than
# win32com: MSI's parameterized StringData property is unreachable through
# win32com's dynamic dispatch (it invokes the property-get as a method).

HYBRID_BUILD_NAMES = (
    "ExeBuild_hybrid",
    "MsiBuild_hybrid",
    "ExeBuild_arm64_hybrid",
    "MsiBuild_arm64_hybrid",
    "ExeBuild_x86_hybrid",
    "MsiBuild_x86_hybrid",
)
VS_BUILD_NAMES = ("ExeBuild", "MsiBuild", "ExeBuild_x86", "MsiBuild_x86")

_MSI_QUERY_SCRIPT = Path(__file__).parent / "msi_query.ps1"


def msi_fips_ui_facts(info: InstallerInfo) -> dict[str, str | None]:
    """Read the FIPS-related UI facts (build name, default FIPS type, and the
    hide/force-current conditions) from the installer's MSI database.

    A bare .msi is read directly. The .exe bootstrapper's inner MSI isn't a
    loose file, so we read the copy Windows Installer cached at install time
    (by product code) — the product must already be installed. The cached
    package keeps the full authoring tables, which is all we need here.
    """
    if info.path.suffix.lower() == ".msi":
        selector = ["-MsiPath", str(info.path)]
    else:
        products = installed_openssl_products()
        if not products:
            raise RuntimeError("cannot introspect an .exe installer's MSI before the product is installed")
        selector = ["-ProductCode", products[0].code]
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(_MSI_QUERY_SCRIPT), *selector],
        check=True,
        capture_output=True,
        text=True,
    )
    facts = json.loads(res.stdout)
    # Normalize nulls to "" so the substring checks in validated_option_disabled
    # never see None.
    facts["hide_condition"] = facts.get("hide_condition") or ""
    facts["force_current_condition"] = facts.get("force_current_condition") or ""
    return facts


def validated_option_disabled(facts: dict[str, str | None]) -> bool:
    """Decide whether the validated FIPS option is disabled for THIS build.

    Keys on the RadioButtonGroup_1 *Hide* condition — the authoritative "the
    user can't pick validated" signal. That row lives in every build's MSI but
    is conditioned on the hybrid build names, so it applies to this build only
    when the build's own AI_BUILD_NAME is named in the condition. Matching the
    fully-quoted name avoids the "MsiBuild" ⊂ "MsiBuild_hybrid" substring trap.

    (The INSTALL_FIPS_TYPE=current force is the belt-and-suspenders other half of
    the mechanism, read into facts for diagnostics; hiding the radio is what
    actually removes selectability, so that's what we gate on.)
    """
    quoted = f'"{facts["build_name"]}"'
    return quoted in (facts["hide_condition"] or "")


# --- MSI package structure (platform, bitness, upgrades, SDK dialog) --------
#
# Facts a silent install can't observe, read straight from the package's MSI
# database by msi_package.ps1 (see test_package.py). An .exe bootstrapper's
# inner MSI is pulled out with the bootstrapper's own `/extract <folder>`
# switch, so these tests never install anything.

_MSI_PACKAGE_SCRIPT = Path(__file__).parent / "msi_package.ps1"


@pytest.fixture(scope="session")
def package_msi(installer: InstallerInfo, tmp_path_factory) -> Path:
    """The installer's MSI database: the .msi itself, or the MSI extracted from
    the .exe bootstrapper."""
    if installer.path.suffix.lower() == ".msi":
        return installer.path
    folder = tmp_path_factory.mktemp("extracted-msi")
    subprocess.run([str(installer.path), "/extract", str(folder)], check=True, capture_output=True, text=True)
    msis = sorted(folder.glob("*.msi"))
    if len(msis) != 1:
        pytest.fail(f"expected one MSI from '{installer.path.name} /extract', found {[m.name for m in msis]}")
    return msis[0]


@pytest.fixture(scope="session")
def package_facts(package_msi: Path) -> dict:
    """Template, component bitness, Upgrade rows, features with conditions and
    the SDK dialog's feature list, as reported by msi_package.ps1."""
    res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(_MSI_PACKAGE_SCRIPT),
            "-MsiPath",
            str(package_msi),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(res.stdout)
