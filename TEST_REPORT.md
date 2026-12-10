# Feather 0.1.0 — validation report

Build date: September 28, 2026.

## Verified here

Environment: Debian GNU/Linux 13 container, system Python 3.13.5. This was not the user's Fedora desktop.

| Check | Result |
|---|---|
| Toolkit-independent unit/installer suite, `./run --self-test` | **76 tests passed; 0 failures/errors** |
| Address validation, settings, tab-eviction policy and SQLite persistence | Covered by the suite |
| Separate native local-file navigation authorization | Eleven regression cases passed |
| CLI modes, XDG/custom profile paths and profile locking | Eight cases passed |
| Install/reinstall/uninstall under temporary home directories | Eight cases passed |
| Installed launcher `--version`, including a path containing spaces | Passed inside installer tests |
| Source `--help` / `--version` and shell syntax | Passed |
| Python compilation / Python 3.11 grammar compatibility | Passed |
| Distro dependency diagnostic | Correctly reports missing `gi`, exits 1 here |

The installer tests invoke the real local packaging code and execute the generated launcher; they do not invoke DNF or claim that a GUI opened. They preserve sample profile and downloaded-file contents across uninstall and refuse unrelated destination files.

## Not verified here

The real GTK/WebKit suite could not start because PyGObject/GTK4/libadwaita/WebKitGTK were unavailable. An attempt to install native dependencies failed because the container could not resolve the Debian package servers. This is an environment failure, **not a passing or skipped native test result**.

Ten opt-in native tests are provided in `tests/gui_smoke.py`; none is included in the 76 passing tests. There is no verified screenshot, no successful Fedora GUI launch recorded here, no real-site acceptance matrix, no GPU/Wayland validation, no codec/DRM validation and no Firefox-versus-Feather RAM/CPU benchmark.

The application is an implemented first build with an installer, not a certified stable browser release. All native feature descriptions refer to implemented code paths, not evidence of successful end-to-end desktop execution.

## Reproduce

From the extracted bundle:

```bash
./run --self-test
./run --check
```

On a Fedora desktop with the required packages, as the normal user:

```bash
./run --gui-test
./run --profile "$HOME/.local/share/feather-validation" --fresh
```

The native tests use a temporary ephemeral profile and a loopback server, not your personal browsing data. The second command creates a separate persistent profile for manual browsing validation. Neither command disables sandboxing.

Test output captured during the build is included under `docs/evidence/`.
