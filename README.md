# Leica Image Files Translated into Open File Formats (LIFTOFF) 3.2.5

LIFTOFF opens Leica LIF photon data for inspection and exports calibrated
ICS histograms and PTU event files. The maintained source builds on the
original 2.0 source and the validated 2.4 reference behavior.

Version 3.2.5 speeds up LIF indexing, adds support for legacy Leica SP8
`RisingEdge` photon recordings, and recognises more Leica acquisition layouts.
Navigator mosaics display each tile as it decodes. Tiles already displayed
remain available for inspection if decoding is cancelled or a later tile fails.
See the [release notes](RELEASE_NOTES.md) for details.

Normal startup uses ordinary Python modules and two maintained native libraries.
It does not require historical executables, PyInstaller archives, startup patch
installers, project chats, or example data. The supplied Windows x86-64 libraries
were rebuilt from the included C++17 source. Standalone Windows builds from
this tree use the name `LIFTOFF_App_<version>` and bundle their runtime
dependencies in `_internal`.

## Standalone downloads

Published standalone ZIPs are available from the [latest GitHub release][latest-release].

[![Latest published release name and tag][latest-release-badge]][latest-release]

- [Download for Windows (x86-64)](https://github.com/KCL-Advanced-Bioimaging-Group/LIFTOFF/releases/latest/download/LIFTOFF-standalone-Windows_x86_64.zip)
- [Download for macOS (Apple Silicon)](https://github.com/KCL-Advanced-Bioimaging-Group/LIFTOFF/releases/latest/download/LIFTOFF-standalone-macOS_arm64.zip)
- [Download for macOS (Intel)](https://github.com/KCL-Advanced-Bioimaging-Group/LIFTOFF/releases/latest/download/LIFTOFF-standalone-macOS_x86_64.zip)
- [Download for Linux (x86-64)](https://github.com/KCL-Advanced-Bioimaging-Group/LIFTOFF/releases/latest/download/LIFTOFF-standalone-Linux_x86_64.zip)

Each download is one `LIFTOFF-standalone-<platform>.zip` file. Extract it once,
then open the application from the extracted folder. Keep its files together.

[latest-release]: https://github.com/KCL-Advanced-Bioimaging-Group/LIFTOFF/releases/latest
[latest-release-badge]: https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fapi.github.com%2Frepos%2FKCL-Advanced-Bioimaging-Group%2FLIFTOFF%2Freleases%2Flatest&query=%24%5B%27name%27%2C%27tag_name%27%5D&label=Latest%20release

## Start on Windows

1. Install standard x64 CPython 3.14.10 or later in the 3.14 series. With the
   [Python Install Manager](https://www.python.org/downloads/windows/), run
   `pymanager install --update 3.14` in a terminal.
2. Extract the GitHub download into a writable local folder and double-click
   `install_packages.bat`. It installs the pinned runtime packages into
   `.venv`, checks the native libraries, and keeps the window open with the
   result.
3. When installation completes, double-click the **LIFTOFF** shortcut in
   the source folder. You can also double-click `launch_LIFTOFF.bat`.

You can also launch from PowerShell with the environment installed.

```powershell
.\.venv\Scripts\python.exe -m leica_flim_converter
```

For the development tools, run `.\install_packages.bat --dev` from PowerShell.

The included DLLs require the Microsoft Visual C++ x64 runtime. A C++ compiler
is only required for rebuilding them. The accepted dataset workflows and controls
are described in [the user guide](USER_GUIDE.md).

## Runtime dependencies

The installer uses the pinned versions in [pyproject.toml](pyproject.toml).

```text
numpy==2.5.3
Pillow==13.0.0
PySide6==6.11.1
defusedxml==0.7.1
```

## Maintain and validate

```powershell
.venv\Scripts\python.exe tools/quality.py
.venv\Scripts\python.exe -m pytest -m "not real_data"
.venv\Scripts\python.exe -m pytest
.venv\Scripts\python.exe -m tools.build --native-only --generator "Visual Studio 16 2019"
```

The single quality command checks every maintained Python file with pinned Ruff,
Pylint, and Pyrefly. The full test suite also uses optional external LIF/LAS X
data. Set `LEICA_EXAMPLE_DATA_DIR` to a directory containing those files and their
companion PTUs. The supplied local release folders are the test discovery fallback;
they are not application dependencies. Missing real-data inputs are explicitly
reported as skipped tests. A release acceptance run must have those inputs present.

Packaged provenance identifies the Git source revision, reference executable,
and rebuilt native libraries. Commit future code changes, rebuild from this
tree, run the regressions, and refresh provenance using `python -m tools.provenance`
before packaging. An uncommitted source tree is explicitly recorded as modified.

## Documentation

- [User guide](USER_GUIDE.md)
- [Release notes](RELEASE_NOTES.md)
- [Developer guides](developer/DEVELOPER_README.md) for builds, Python code quality,
  and scientific and export contracts
- [Project history](developer/history/HISTORY_README.md) for reconstruction, provenance,
  and prior investigations

## Contributing

Open pull requests against `main`. Include the reason for the change and the
checks you ran. For changes to decoding or export, follow the
[scientific and export contracts](developer/SCIENTIFIC_SEMANTICS.md) and report
the relevant regression results.

## Licence and citation

Copyright (C) 2026 King's College London

This program is free software: you can redistribute it
and/or modify it under the terms of the GNU General
Public License as published by the Free Software
Foundation, version 3 of the License.

This program is distributed WITHOUT ANY WARRANTY.
See the [GNU General Public License](LICENSE) for details.

Use [CITATION.cff](CITATION.cff) to cite LIFTOFF. See [AUTHORS.md](AUTHORS.md)
for the author list.

GitHub Actions checks compilation and standalone startup on all four targets.
Windows source execution and native rebuilding are validated. Independent
Linux and macOS runtime validation, Developer ID signing, and notarization are
pending. The unresolved Series006 acquisition remains a visible failure rather
than producing an unverified result.
