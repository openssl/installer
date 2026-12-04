# Lifecycle tests: PATH env, repair, reinstall, upgrade.
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import winreg
from pathlib import Path

import pytest
from conftest import check_fips_provider
from conftest import check_openssl_version
from conftest import file_version
from conftest import fips_enabled_cnf
from conftest import install
from conftest import install_root
from conftest import installed_openssl_products
from conftest import InstallerInfo
from conftest import openssl_product_installed
from conftest import repair
from conftest import supported_fips_type
from conftest import uninstall
from conftest import uninstall_product
from conftest import UpgradePair


ENV_KEY_PATH = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"


def _read_system_path() -> str:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ENV_KEY_PATH) as key:
        value, _ = winreg.QueryValueEx(key, "Path")
    return value


def _bin_dir_entry(install_dir: Path) -> str:
    # The installer writes the bin path with a trailing backslash.
    return f"{install_dir}\\bin\\"


def _path_contains(path_value: str, entry: str) -> bool:
    """Tokenize PATH on ';' and look for `entry` as a whole token,
    case-insensitive and ignoring a trailing slash. Plain substring
    matching would false-pass on e.g. `…\\bin` vs `…\\bin\\extra`."""
    target = entry.strip().rstrip("\\/").lower()
    return any(token.strip().rstrip("\\/").lower() == target for token in path_value.split(";"))


def test_path_env_added_and_removed(installer: InstallerInfo, install_dir: Path) -> None:
    """The bin directory should be added to system PATH on install and
    removed on uninstall."""
    uninstall(installer)
    baseline = _read_system_path()
    bin_entry = _bin_dir_entry(install_dir)
    assert not _path_contains(
        baseline, bin_entry
    ), f"bin dir {bin_entry!r} already in PATH before install — clean machine assumption violated"

    install(installer)
    try:
        after_install = _read_system_path()
        assert _path_contains(after_install, bin_entry), f"expected {bin_entry!r} in PATH after install:\n{after_install}"
    finally:
        uninstall(installer)

    after_uninstall = _read_system_path()
    assert not _path_contains(
        after_uninstall, bin_entry
    ), f"{bin_entry!r} should be removed from PATH after uninstall:\n{after_uninstall}"


@pytest.mark.usefixtures("clean_install")
def test_repair_restores_deleted_files(installer: InstallerInfo, install_dir: Path) -> None:
    """msiexec /fa should restore a file that was manually deleted."""
    install(installer)
    exe = install_dir / "bin" / "openssl.exe"
    assert exe.exists(), f"expected file not installed: {exe}"
    exe.unlink()
    assert not exe.exists()

    repair(installer)
    assert exe.exists(), f"repair did not restore: {exe}"


@pytest.mark.usefixtures("clean_install")
def test_reinstall_over_existing(installer: InstallerInfo, install_dir: Path) -> None:
    """Running the installer twice in a row should succeed."""
    install(installer)
    exe = install_dir / "bin" / "openssl.exe"
    assert exe.exists()
    # Reinstall — msiexec returns 0 even when the product is already installed.
    install(installer)
    assert exe.exists()


_FIPS_LINE = re.compile(r"^\s*(\.include .*fipsmodule\.cnf|fips = fips_sect)\s*$", re.MULTILINE)
_BACKUP_NAME = re.compile(r"^openssl\.cnf\.\d{8}-\d{6}\.bak$")


def _config_backups(install_dir: Path) -> set[Path]:
    """The openssl.cnf.<yyyyMMdd-HHmmss>.bak files in the config folder."""
    return set((install_dir / "config").glob("openssl.cnf.*.bak"))


def _shipped_config(installer: InstallerInfo, install_dir: Path) -> str:
    """The openssl.cnf this installer ships, read from a throwaway install."""
    install(installer)
    shipped = (install_dir / "config" / "openssl.cnf.dist").read_text(encoding="utf-8")
    uninstall(installer)
    return shipped


def _leave_config(install_dir: Path, content: str) -> None:
    """Put the state uninstalling a FIPS install leaves behind: config\\openssl.cnf
    with `content` and no fipsmodule.cnf. Created directly, so it does not
    depend on what a particular uninstall does with the file."""
    config_dir = install_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    cnf = config_dir / "openssl.cnf"
    cnf.write_text(content, encoding="utf-8")
    (config_dir / "fipsmodule.cnf").unlink(missing_ok=True)
    # Last write later than creation: Windows Installer treats the file as
    # edited and would not replace it.
    later = time.time() + 120
    os.utime(cnf, (later, later))


@pytest.mark.fips
@pytest.mark.usefixtures("clean_install")
@pytest.mark.parametrize("with_fips", [False, True], ids=["without-fips", "with-fips"])
def test_fresh_install_backs_up_leftover_config(
    installer: InstallerInfo, install_dir: Path, config: dict, with_fips: bool
) -> None:
    """Uninstall keeps config\\openssl.cnf but deletes fipsmodule.cnf, so after
    uninstalling a FIPS install the leftover openssl.cnf includes a file that is
    gone (issue #41). Windows Installer keeps an unversioned file that looks
    edited, and with that leftover openssl.exe fails at startup, so a FIPS
    install fails in its fipsinstall step. A fresh install must move the
    leftover to openssl.cnf.<yyyyMMdd-HHmmss>.bak and install its own
    openssl.cnf."""
    leftover = fips_enabled_cnf(_shipped_config(installer, install_dir), install_dir)
    _leave_config(install_dir, leftover)
    before = _config_backups(install_dir)

    fips_type = supported_fips_type(installer)
    install(installer, ["INSTALL_FIPS=1", f"INSTALL_FIPS_TYPE={fips_type}"] if with_fips else [])

    config_dir = install_dir / "config"
    cnf = config_dir / "openssl.cnf"
    new = sorted(_config_backups(install_dir) - before)
    assert len(new) == 1, f"expected the leftover {cnf} moved to one new backup, found {[p.name for p in new]}"
    assert _BACKUP_NAME.match(new[0].name), f"unexpected backup name {new[0].name}"
    assert new[0].read_text(encoding="utf-8") == leftover, f"{new[0]} is not the leftover openssl.cnf"
    check_openssl_version(install_dir, installer.version)
    if with_fips:
        assert (config_dir / "fipsmodule.cnf").exists(), "fipsinstall did not write fipsmodule.cnf"
        expected = config["fips"]["validated_versions"] if fips_type == "validated" else installer.version
        check_fips_provider(install_dir, expected)
    else:
        fips_lines = _FIPS_LINE.findall(cnf.read_text(encoding="utf-8"))
        assert not fips_lines, f"{cnf} enables FIPS after an install without it: {fips_lines}"


@pytest.mark.usefixtures("clean_install")
def test_fresh_install_keeps_earlier_config_backups(installer: InstallerInfo, install_dir: Path) -> None:
    """Each backup gets its own timestamped name: a second fresh install over a
    leftover must not overwrite the backup the first one made."""
    shipped = _shipped_config(installer, install_dir)
    before = _config_backups(install_dir)
    contents = []
    for round_ in ("first", "second"):
        content = f"# leftover from the {round_} install\n{shipped}"
        _leave_config(install_dir, content)
        install(installer)
        uninstall(installer)
        contents.append(content)
        # The backup name has one-second resolution.
        time.sleep(1)

    new = sorted(_config_backups(install_dir) - before)
    assert len(new) == 2, f"expected two new backups, found {[p.name for p in new]}"
    assert [p.read_text(encoding="utf-8") for p in new] == contents, "the backups do not hold the two leftovers in order"


@pytest.mark.usefixtures("clean_install")
def test_fresh_install_stops_on_locked_leftover_config(installer: InstallerInfo, install_dir: Path) -> None:
    """A leftover openssl.cnf that another program holds open cannot be moved.
    The installer must stop before changing anything (in a UI install it
    offers Retry), not install around the leftover."""
    leftover = "# leftover held open by another program\n"
    _leave_config(install_dir, leftover)
    cnf = install_dir / "config" / "openssl.cnf"
    before = _config_backups(install_dir)

    # Python opens files without FILE_SHARE_DELETE, so the file cannot be
    # renamed while this handle is open.
    with cnf.open("rb"):
        res = install(installer, check=False)

    assert res.returncode != 0, "the install succeeded although the leftover openssl.cnf could not be moved"
    assert not openssl_product_installed(), "the failed install left the product installed"
    assert cnf.read_text(encoding="utf-8") == leftover, f"{cnf} changed although the install stopped"
    assert _config_backups(install_dir) == before, "the install stopped but left a backup"


@pytest.mark.usefixtures("clean_install")
def test_failed_fresh_install_restores_leftover_config(installer: InstallerInfo, install_dir: Path) -> None:
    """When a fresh install fails after the leftover openssl.cnf was moved to
    its backup, rollback must move it back, leaving no backup behind."""
    leftover = "# leftover from an earlier install\n"
    _leave_config(install_dir, leftover)
    cnf = install_dir / "config" / "openssl.cnf"
    before = _config_backups(install_dir)

    # A directory where openssl.exe goes makes InstallFiles fail (error 1301),
    # which runs after the leftover has been moved.
    blocker = install_dir / "bin" / "openssl.exe"
    blocker.mkdir(parents=True)
    try:
        res = install(installer, check=False)
    finally:
        blocker.rmdir()

    assert res.returncode != 0, f"the install succeeded although {blocker} was a directory"
    assert not openssl_product_installed(), "the failed install left the product installed"
    assert cnf.read_text(encoding="utf-8") == leftover, f"rollback did not restore the leftover {cnf}"
    assert _config_backups(install_dir) == before, "rollback left the backup of the leftover openssl.cnf behind"


def _openssl_binaries(install_dir: Path) -> list[Path]:
    """openssl.exe, libcrypto/libssl and the provider modules, except the
    validated FIPS module, which carries its own version."""
    return sorted(
        p
        for p in install_dir.rglob("*")
        if p.suffix.lower() in (".exe", ".dll")
        and "validated" not in p.parts
        and (p.name.lower().startswith(("openssl", "libcrypto", "libssl")) or p.parent.name == "ossl-modules")
    )


@pytest.mark.upgrade
@pytest.mark.usefixtures("clean_install")
def test_upgrade_replaces_product(installer: InstallerInfo, upgrade_pair: UpgradePair, install_dir: Path) -> None:
    """Install an older version of the release branch, then a newer one over
    it. The Upgrade table must remove the old product: one product is left, at
    the new version, with every OpenSSL binary replaced."""
    old, new = upgrade_pair
    install(old)
    before = installed_openssl_products()
    assert [p.version for p in before] == [old.version], f"after installing {old.path.name}: {before}"
    backups = _config_backups(install_dir)

    install(new)
    moved = _config_backups(install_dir) - backups
    assert not moved, f"the upgrade moved the existing openssl.cnf aside ({[p.name for p in moved]}); it should keep it"
    after = installed_openssl_products()
    assert len(after) == 1, f"expected one product after the upgrade, found {after}"
    assert after[0].version == new.version, f"installed product is at {after[0].version}"
    assert after[0].code != before[0].code, f"the upgrade kept the old ProductCode {before[0].code}"

    # The new package's binaries are those of the installer under test.
    check_openssl_version(install_dir, installer.version)
    binaries = _openssl_binaries(install_dir)
    assert binaries, f"no OpenSSL binaries under {install_dir}"
    stale = {str(p): file_version(p) for p in binaries if file_version(p) != f"{installer.version}.0"}
    assert not stale, f"binaries not at {installer.version} after the upgrade: {stale}"

    uninstall(new)
    assert not installed_openssl_products(), "a product is still registered after uninstall"


@pytest.mark.upgrade
@pytest.mark.usefixtures("clean_install")
def test_refuses_older_version_of_branch(installer: InstallerInfo, newer_patch_installer: InstallerInfo) -> None:
    """With a newer version of the release branch installed, the installer must
    refuse to install instead of registering a second product for the same
    folder."""
    install(newer_patch_installer)

    res = install(installer, check=False)

    assert res.returncode != 0, f"{installer.path.name} installed over the newer {newer_patch_installer.version}"
    versions = [p.version for p in installed_openssl_products()]
    assert versions == [
        newer_patch_installer.version
    ], f"expected only {newer_patch_installer.version} installed, found {versions}"


def _check_runs(install_dir: Path) -> None:
    exe = install_dir / "bin" / "openssl.exe"
    res = subprocess.run([str(exe), "version"], check=False, capture_output=True, text=True)
    assert res.returncode == 0, f"{exe} version failed ({res.returncode}): {res.stdout}{res.stderr}"


@pytest.mark.upgrade
@pytest.mark.usefixtures("clean_install")
@pytest.mark.parametrize("newer_first", [False, True], ids=["older-branch-first", "newer-branch-first"])
def test_release_branches_install_side_by_side(
    installer: InstallerInfo, newer_branch_installer: InstallerInfo, install_dir: Path, config: dict, newer_first: bool
) -> None:
    """Release branches install side by side, each into its own folder, so
    users can keep an LTS branch and try a newer one. In either order the
    second install must leave the first branch's product, folder and binaries
    alone: it must neither take the other branch over as its previous version
    nor refuse to install because of it. Uninstalling one must not break the
    other."""
    newer = newer_branch_installer
    newer_dir = install_root(config, newer) / f"openssl-{newer.short}"
    for info in (newer, installer) if newer_first else (installer, newer):
        install(info)

    versions = sorted(p.version for p in installed_openssl_products())
    assert versions == sorted([installer.version, newer.version]), f"expected both branches installed, found {versions}"
    _check_runs(install_dir)
    _check_runs(newer_dir)

    uninstall_product(newer.version)
    assert [p.version for p in installed_openssl_products()] == [installer.version], "uninstalling one branch removed the other"
    check_openssl_version(install_dir, installer.version)


def _providers(install_dir: Path) -> list[str]:
    """The providers openssl.exe loads with the installed openssl.cnf."""
    exe = install_dir / "bin" / "openssl.exe"
    env = {**os.environ, "OPENSSL_CONF": str(install_dir / "config" / "openssl.cnf")}
    res = subprocess.run([str(exe), "list", "-providers"], check=True, capture_output=True, text=True, env=env)
    return re.findall(r"^  (\w+)$", res.stdout, re.MULTILINE)


@pytest.mark.upgrade
@pytest.mark.fips
@pytest.mark.usefixtures("clean_install")
def test_upgrade_keeps_previous_settings(
    installer: InstallerInfo, upgrade_pair: UpgradePair, config: dict, install_dir: Path
) -> None:
    """An upgrade within a release branch only replaces the binaries. Installed
    without the default folder, SDK and PATH change, with FIPS, and with an
    edited openssl.cnf, the older version must leave all of that as it was
    after a plain silent upgrade (no properties on the command line), and the
    FIPS module must be reconfigured for the new binaries."""
    old, new = upgrade_pair
    # No spaces: subprocess quotes such an argument as "APPDIR=...", which
    # msiexec does not accept (it wants APPDIR="...") and then waits on its
    # usage dialog.
    custom = Path(os.environ["SystemDrive"] + "\\") / f"openssl-{installer.short}-custom"
    fips_type = supported_fips_type(installer)
    try:
        install(
            old,
            [
                f"APPDIR={custom}\\",
                "INSTALL_SDK=0",
                "ADJUSTSYSTEMPATHENV=0",
                "INSTALL_FIPS=1",
                f"INSTALL_FIPS_TYPE={fips_type}",
            ],
        )
        config_dir = custom / "config"
        cnf = config_dir / "openssl.cnf"
        fipsmodule = config_dir / "fipsmodule.cnf"
        assert "fips" in _providers(custom), f"{old.path.name} did not set up FIPS in {cnf}"
        edited = cnf.read_text(encoding="utf-8") + "# user edit before the upgrade\n"
        cnf.write_text(edited, encoding="utf-8")
        configured = fipsmodule.stat().st_mtime
        backups = _config_backups(custom)
        # fipsmodule.cnf mtime resolution.
        time.sleep(2)

        install(new)

        after = installed_openssl_products()
        assert [p.version for p in after] == [new.version], f"expected only {new.version} installed, found {after}"
        default_exe = install_dir / "bin" / "openssl.exe"
        assert not default_exe.exists(), f"the upgrade installed into the default {install_dir} instead of {custom}"
        # The new package's binaries are those of the installer under test.
        check_openssl_version(custom, installer.version)
        assert not (custom / "include" / "openssl").exists(), "the upgrade installed the SDK, which was not installed before"
        assert not _path_contains(_read_system_path(), _bin_dir_entry(custom)), "the upgrade added bin to PATH"
        assert cnf.read_text(encoding="utf-8") == edited, f"the upgrade did not keep the edited {cnf}"
        assert _config_backups(custom) == backups, "the upgrade moved openssl.cnf to a backup"
        assert fipsmodule.stat().st_mtime > configured, f"the upgrade did not regenerate {fipsmodule}"
        assert "fips" in _providers(custom), f"FIPS is not active with {cnf} after the upgrade"
        expected = config["fips"]["validated_versions"] if fips_type == "validated" else installer.version
        check_fips_provider(custom, expected)
    finally:
        uninstall(new)
        shutil.rmtree(custom, ignore_errors=True)


# Minimum VC++ runtime version the .aip's PreReqSearch enforces. If the
# installer's prereq mechanism works, this version (or newer) is on the
# machine after install — either because it was already there or because
# the MSI installed its bundled VC_redist.<arch>.exe silently.
_VCRUNTIME_MIN = (14, 40, 33816)

# Where the VC++ 2015-2022 runtime records its version, per architecture, as
# (registry view, key). Microsoft's documented detection key is
# SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\<arch> (Version = "v14.x.y.z"),
# written for x86/x64/arm64 and read through the 32-bit view (Wow6432Node); the
# native view is tried too. The DevDiv servicing key is what the x64 .aip
# prerequisite search uses, and is only known to exist for x86/x64 runtimes
# (the arm64 runtime does not write it), so it stays as a fallback.
_VCRUNTIME_RUNTIMES_KEY = r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes"
_VCRUNTIME_DEVDIV_KEY = r"SOFTWARE\Microsoft\DevDiv\VC\Servicing\14.0\RuntimeMinimum"


def _vc_runtime_keys(arch: str) -> list[tuple[int, str]]:
    runtimes = rf"{_VCRUNTIME_RUNTIMES_KEY}\{arch}"
    devdiv_view = winreg.KEY_WOW64_32KEY if arch == "x86" else winreg.KEY_WOW64_64KEY
    return [
        (winreg.KEY_WOW64_32KEY, runtimes),
        (winreg.KEY_WOW64_64KEY, runtimes),
        (devdiv_view, _VCRUNTIME_DEVDIV_KEY),
    ]


def _version_tuple(s: str, length: int) -> tuple[int, ...]:
    parts = [int(p) for p in s.lstrip("vV").split(".")]
    while len(parts) < length:
        parts.append(0)
    return tuple(parts[:length])


# Hybrid builds link vcruntime statically and use the OS Universal CRT, so the
# .aip gives them no VC++ redistributable prerequisite to verify.
_HYBRID_NO_VC_RUNTIME = "hybridCRT installers do not depend on or bundle the VC++ runtime"


@pytest.mark.usefixtures("clean_install")
def test_vc_runtime_present_after_install(installer: InstallerInfo) -> None:
    """After install, the VC++ 2015-2022 runtime for the installer's
    architecture must satisfy the .aip's declared minimum (>= 14.40.33816).
    The MSI either uses an already-installed runtime or installs its bundled
    VC_redist.<arch>.exe during install."""
    if installer.flavor == "hybrid":
        pytest.skip(_HYBRID_NO_VC_RUNTIME)
    install(installer)
    _assert_vc_runtime_meets_minimum(installer.arch)


def _read_vc_runtime_version(arch: str) -> str | None:
    """Return the VC++ runtime version string for `arch`, or None if not installed."""
    for view, key_path in _vc_runtime_keys(arch):
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0, winreg.KEY_READ | view)
        except FileNotFoundError:
            continue
        with key:
            try:
                return winreg.QueryValueEx(key, "Version")[0]
            except FileNotFoundError:
                continue
    return None


def _assert_vc_runtime_meets_minimum(arch: str) -> None:
    version = _read_vc_runtime_version(arch)
    if version is None:
        keys = ", ".join(f"HKLM\\{k}" for _, k in _vc_runtime_keys(arch))
        raise AssertionError(
            f"VC++ {arch} runtime registry key missing (looked at {keys}).\n"
            "The MSI's prereq should have installed VC++ Redistributable."
        )
    actual = _version_tuple(version, len(_VCRUNTIME_MIN))
    required_str = ".".join(map(str, _VCRUNTIME_MIN))
    assert actual >= _VCRUNTIME_MIN, f"VC++ runtime version {version!r} < required {required_str!r}"


# Matches "Microsoft Visual C++ 2015/2017/2019/2022 (- ... -)? Redistributable (<arch>) ..."
# in DisplayName. Older Visual C++ families (2008/2010/2012/2013) live on
# different servicing branches and aren't what our installer requires, so
# we leave them alone.
def _vc_redist_pattern(arch: str) -> re.Pattern[str]:
    return re.compile(r"visual c\+\+ 20(15|17|19|22).*" + re.escape(arch), re.IGNORECASE)


def _find_vc_redist_products(arch: str) -> list[tuple[str, str, str | None]]:
    """Return [(key, display_name, quiet_uninstall)] for installed VC++
    2015-2022 redistributables of the given architecture — the family our
    MSI's prereq targets. quiet_uninstall is set for the VC_redist.<arch>.exe
    bundle (its QuietUninstallString) and None for the MSIs it installed."""
    pattern = _vc_redist_pattern(arch)
    results: list[tuple[str, str, str | None]] = []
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
                    continue
                with winreg.OpenKey(hive, subkey_name) as subkey:
                    try:
                        display_name = winreg.QueryValueEx(subkey, "DisplayName")[0]
                    except FileNotFoundError:
                        continue
                    if pattern.search(display_name):
                        try:
                            quiet_uninstall = winreg.QueryValueEx(subkey, "QuietUninstallString")[0]
                        except FileNotFoundError:
                            quiet_uninstall = None
                        results.append((subkey_name, display_name, quiet_uninstall))
    return results


@pytest.mark.destructive
@pytest.mark.usefixtures("clean_install")
def test_msi_installs_vc_runtime_when_missing(installer: InstallerInfo) -> None:
    """Aggressive variant of test_vc_runtime_present_after_install: forcibly
    remove every Visual C++ 2015-2022 redistributable of the installer's
    architecture from the machine, then install the MSI and verify the
    runtime is back at the required version.

    This proves the .aip's PreReqComponent actually installs its bundled
    VC_redist.<arch>.exe — not just relies on a machine that happened to
    already have it.

    Gated by the `destructive` marker (run with `pytest -m destructive`)
    because it temporarily breaks any other software on the machine that
    depends on VC++ runtime. The MSI's prereq mechanism restores it.
    """
    if installer.flavor == "hybrid":
        pytest.skip(_HYBRID_NO_VC_RUNTIME)
    found = _find_vc_redist_products(installer.arch)
    if not found:
        pytest.skip(f"no VC++ 2015-2022 {installer.arch} redistributable present to remove; cannot verify install")

    # The runtime MSIs belong to the VC_redist.<arch>.exe bundle and refuse
    # msiexec /x while it depends on them, so remove the bundle with its own
    # uninstaller first, then whatever MSIs are left.
    for key, display_name, quiet_uninstall in found:
        if quiet_uninstall:
            print(f"removing {display_name} ({quiet_uninstall})", flush=True)
            result = subprocess.run(f"{quiet_uninstall} /norestart", check=False, capture_output=True, text=True)
            if result.returncode not in (0, 3010):  # 3010 = success, reboot required
                raise AssertionError(f"failed to uninstall {display_name}: exit {result.returncode}")
    for key, display_name, quiet_uninstall in _find_vc_redist_products(installer.arch):
        if quiet_uninstall:
            raise AssertionError(f"{display_name} is still registered after its uninstaller ran")
        print(f"removing {display_name} ({key})", flush=True)
        result = subprocess.run(
            ["msiexec", "/x", key, "/qn", "/norestart"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode not in (0, 1605, 3010):  # 1605 = product not installed (already gone)
            raise AssertionError(f"failed to uninstall {display_name}: exit {result.returncode}\n" f"stderr: {result.stderr}")

    # Confirm the runtime is genuinely absent (or below the minimum) before
    # we install our MSI — otherwise the test wouldn't prove anything.
    version = _read_vc_runtime_version(installer.arch)
    if version is not None:
        actual = _version_tuple(version, len(_VCRUNTIME_MIN))
        if actual >= _VCRUNTIME_MIN:
            pytest.skip(
                f"VC++ runtime is still {version!r} after uninstall — likely a non-removable "
                "system component or a newer redistributable kept it. Cannot verify the prereq download."
            )

    # Install our MSI. The PreReqComponent should install the bundled VC++ redist.
    install(installer)

    # The .exe bootstrapper installs it before the MSI; a silent .msi hands it
    # to Advanced Installer's chainer, which runs after msiexec returns.
    deadline = time.monotonic() + 180
    while _read_vc_runtime_version(installer.arch) is None and time.monotonic() < deadline:
        time.sleep(5)
    _assert_vc_runtime_meets_minimum(installer.arch)
