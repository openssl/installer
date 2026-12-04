# OpenSSL Library Windows Installer

The installer provides a binary distribution of the OpenSSL library for the Microsoft Windows operating system.

It can install the OpenSSL library DLLs, the `openssl` command-line application, and the development kit.

The installer, the application, and all installed DLL files are digitally signed with the OpenSSL Corporation key.

## Installer variants

The installer comes in two variants: EXE and MSI.

### Naming

`<arch>` is `x64`, `x86` or `arm64`.

* `OpenSSL-<arch>-VS-<version>` (x64, x86) — includes the Microsoft Visual Studio redistributable required for `openssl.exe` to function.
  The redistributable package is installed only if it is not already present on the machine.

* `OpenSSL-<arch>-hybridCRT-<version>` (x64, x86, arm64) — contains OpenSSL built using the Hybrid CRT method, so it does not depend on the Visual Studio redistributable.
  For more information, see [Hybrid CRT documentation](https://github.com/microsoft/WindowsAppSDK/blob/77761e244289fda6b3d5f14c7bded189fed4fb89/docs/Coding-Guidelines/HybridCRT.md).

## Supported Windows versions and platforms

* **x64 and x86** — Windows 7 / Windows Server 2008 R2 or more recent versions.
  The x86 installer installs into `Program Files (x86)`.
  The VS flavour installs the Visual Studio redistributable matching the installer's architecture.
* **arm64** — Windows 10, Windows 11 and Windows Server. Available in the Hybrid CRT flavour only.

For HybridCRT flavour to work on older versions than Windows 10, the Universal CRT has to be updated, [see](https://support.microsoft.com/en-us/servicing/os/windows/2020/06/update-for-universal-c-runtime-in-windows).

## Installation options

* **Installation folder**
  * Sets the path where the OpenSSL library is installed.
* **Development kit**
  * Files needed for development: `.dll`, `.pdb`, `.lib`, header files, and documentation.
* **Application**
  * Installs the `openssl.exe` application (and the required DLLs if not installed otherwise).
* **Adjust PATH**
  * Prepends the `bin`, `include` and `lib` folders to the system `PATH`, `INCLUDE` and `LIB` environment variables.
* **FIPS provider**
  * Optionally installs the FIPS provider.
    You can choose either the FIPS-validated OpenSSL FIPS provider version or the provider that comes with the current library version.
    The FIPS-validated version is 3.5.9 ([FIPS 140-3 certificate #5586](https://csrc.nist.gov/projects/cryptographic-module-validation-program/certificate/5586)).
    The FIPS provider cannot be installed without the application (`openssl.exe`), as the application is required to generate the `fipsmodule.cnf` file.

    For the Hybrid CRT variant, only the FIPS provider of the current OpenSSL library version is available (there is no FIPS-validated version).

## Command-line installation

The installer can be run from the Windows Command Prompt. The command-line arguments for the options above are:

* `INSTALL_APP` (1)
* `INSTALL_SDK` (1)
* `INSTALL_FIPS` (0)
* `INSTALL_FIPS_TYPE` — `validated` or `current`
* `ADJUSTSYSTEMPATHENV` (1)

Where 1 means enabled and 0 means disabled. The values in parentheses are the defaults.

Example of a command-line installation:

```
msiexec /i OpenSSL-<version>.msi /qn INSTALL_FIPS=1 INSTALL_FIPS_TYPE=current
```

## Upgrades, release branches and uninstall

### Upgrading within a release branch

Installing a newer version of the same release branch (for example, 4.1.1 over 4.1.0) is an upgrade: the previous version is removed and the new binaries are installed in its place.
An upgrade only replaces the binaries. It keeps:

* the installation folder;
* the options chosen when the previous version was installed: application, development kit, PATH and the FIPS provider with its type.
  They are read from the installed version, so the wizard shows only the license and then installs.
  These options and `APPDIR` are ignored on the command line during an upgrade;
* `config\openssl.cnf` exactly as it is, including your edits.

If the FIPS provider is installed, the upgrade runs `openssl fipsinstall` again and writes a new `config\fipsmodule.cnf` for the new module.

An older version of a release branch cannot be installed over a newer version of the same branch.

### Changing an installation

The installer has no Modify option.
For an installed version, the wizard (also opened by Modify in Apps & features) offers only Reinstall, which repairs the installed files with the options they were installed with, and Uninstall.
Running the installer again with different options on the command line does not change an installed version either.

To change the installation folder or the options, including adding or removing the FIPS provider, uninstall and install again.
Uninstalling keeps `config\openssl.cnf`, and the new installation moves it to a backup (see [Fresh install over a leftover configuration](#fresh-install-over-a-leftover-configuration)), so copy any edits you want to keep from the backup into the new `openssl.cnf`.

### Release branches side by side

Different release branches (for example, 4.0 and 4.1) are separate products.
They install side by side, each into its own `openssl-<major>.<minor>` folder with its own registry key, and upgrading, repairing or uninstalling one does not affect the others.
Each branch's `openssl.exe` uses that branch's DLLs, configuration and modules.
Keep each branch in its own folder: if you choose another branch's folder, both branches stay installed in it, and uninstalling one breaks the other.

When several branches adjust the environment, each adds its own folders to `PATH`, `INCLUDE` and `LIB`, and the most recently installed or upgraded branch comes first.
All branches of a major version ship DLLs with the same names (for example, `libcrypto-4.dll` in 4.0 and 4.1), so programs that find OpenSSL through `PATH` load the branch that comes first, and builds that use `INCLUDE` and `LIB` get its headers and libraries.
A program built against a newer branch may fail with the DLLs of an older one.
To control which branch is used, install the one you want last, or turn off **Adjust PATH** for the others.

### Uninstall

Uninstalling removes the installed files and `config\fipsmodule.cnf`.
It keeps `config\openssl.cnf`, `config\ct_log_list.cnf` and any `openssl.cnf.*.bak` backups, so your configuration is not lost.

### Fresh install over a leftover configuration

If `config\openssl.cnf` is left in the installation folder by an earlier, uninstalled version, a fresh install moves it to `config\openssl.cnf.<yyyyMMdd-HHmmss>.bak` and installs a new `openssl.cnf`.
The left-over file may refer to files that are gone, such as `fipsmodule.cnf`.
The final page of the wizard names the backup; copy any settings you still need into the new `openssl.cnf`.

If another program has the left-over file open, the wizard asks you to close that program and click Retry; a silent install fails without changing anything.
If the installation fails or is cancelled after the file was moved, the file is moved back.

## Registry entries

The installer creates entries in the HKEY_LOCAL_MACHINE (HKLM) and HKEY_CURRENT_USER (HKCU) registry hives.
These entries have paths to:

- `OPENSSLDIR` — directory with the configuration files
- `MODULESDIR` — provider DLL directory
- `EnvPath` — directory containing `openssl.exe`
