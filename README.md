# Feather

Feather is a lightweight native browser for Fedora. Its GTK 4 and libadwaita interface uses Fedora’s WebKitGTK engine for browsing. Feather includes tab sleeping, local address suggestions, bookmarks, private windows, and an optional Kairo panel.

Feather also recognizes **`ql://` addresses** for configured Quantum Content
Server sites. Its native WebKit scheme handler uses the existing authenticated
Quantum Leap transport and verified QLHttp client. See [Quantum Leap setup](docs/QUANTUM_LEAP.md)
for the optional runtime, pinned-site configuration and current compatibility limits.

Feather is early-stage software. Website compatibility and resource use depend on the installed WebKitGTK version and your workload. See [TEST_REPORT.md](TEST_REPORT.md) for the original build’s test results.

## Install on Fedora

Clone the repository and run the installer as your normal desktop user.

```bash
git clone https://github.com/WebWalker3D/Feather.git
cd Feather
./install.sh
~/.local/bin/feather
```

The installer asks `sudo` only for Fedora dependencies:

```bash
sudo dnf install python3-gobject gtk4 libadwaita webkitgtk6.0
```

It then checks native runtime imports/APIs and installs the application for your user. It does not import, reset or modify Firefox, change your default browser, modify GPU drivers, disable SELinux, add package repositories or disable the WebKit sandbox. It does not install Python packages from pip. DNF can install or upgrade dependencies; it will show its normal transaction for approval.

Feather appears in the application menu. The full executable path works even when `~/.local/bin` is not in your shell's PATH.

To run from the checkout after installing the dependencies, use the following commands.

```bash
./run --check
./run
```

To install without invoking DNF when the required packages are already present:

```bash
./install.sh --no-deps
```

This installer targets ordinary DNF-based Fedora, including the intended Fedora 43/44 environment. It is not an RPM or Flatpak and has not been tested on those desktops. Immutable Fedora installations require separately provisioning the native dependencies; this installer does not layer packages or request a reboot automatically.

## Address autocomplete

Type part of a previously visited address or page title into the address bar to
see up to eight recent matching URLs. Use Down/Up and Enter, or click a result.
The popup uses the existing local history (at most 2,000 addresses); there are
no remote suggestions, new dependencies, or background services. Private windows
only suggest their own temporary history. Clear browsing history also clears
these suggestions. History must be enabled to remember new visits.

## Quantum Leap browsing

After installing the optional QL runtime and registering a site's existing QCS
client profile, open it normally:

```bash
./run 'ql://demo.ql/'
# A separate registry can be selected at startup:
./run --ql-config /absolute/path/ql.json 'ql://demo.ql/'
```

QL pages keep their `ql://` addresses in the address bar, history, bookmarks and
saved tabs. HTML, relative CSS/JavaScript/images, same-origin fetch requests and
bounded form submissions use the QCS client. The security indicator identifies
a verified Quantum Leap peer separately from a TLS certificate. Requests run
outside the GTK thread and complete only after QLHttp verifies the response.

The current QCS protocol uses explicitly pinned client/server identities.
Feather can resolve QL names through the native **QLdns-client**, using its local
Unix socket or bounded standard-input/output RPC mode. QLdns supplies the
authenticated endpoint, server pin and QLH1 profile; the browser's client
identity stays in local configuration. Explicit `client.toml` site routes also
remain available and take precedence. QCS still needs to admit that client
identity. This integration restricts QL resources and form/fetch
requests to their own browser origin. HTTP cookie login compatibility,
subresource redirects, streaming APIs and arbitrary public QL browsing are not
claimed. Full setup, supported redirects, testing and limits are documented in
[docs/QUANTUM_LEAP.md](docs/QUANTUM_LEAP.md).

## Resource behavior

| Control | Default behavior |
|---|---|
| Browser UI | Repeated page notifications share one pending toolbar refresh; typing stays intact during updates. |
| Live-tab target | Three live WebViews. This is not a process count or hard RAM limit. |
| Idle sleep | Eligible background tabs sleep after five minutes, checked approximately every 15 seconds. |
| More than three live tabs | Eligible least-recently-used background views are released. |
| Restoring tabs | Only the selected saved tab loads; the others stay cold until selected. |
| New blank tab | Native widgets only; no WebView is created. |
| Ctrl/middle-click link | Opens a cold background tab; Ctrl+Shift selects it. |
| Edited tabs | Protected from automatic sleep, with confirmation before closing or native navigation. |
| Playing audio/loading | Protected from automatic sleep. |
| Keep awake | Protects a tab explicitly. Use it for chats, silent videos, live dashboards and background work. |
| Downloads | Any active download temporarily prevents automatic tab sleeping. |
| Resources & tabs | On-demand process-tree memory snapshot and per-tab state; not a continuous system poller. |

**The target is deliberately soft.** Active, edited, loading, audible, capturing, inspector-open and Keep awake tabs can exceed it. Source/popup relationships are also protected. Keeping many tabs protected defeats the memory-saving policy, intentionally rather than losing work.

Sleep releases the WebView, not just its visibility. Waking reloads the page and its JavaScript state. Back/forward metadata is retained in memory where WebKit supports it, but a JavaScript heap, unsaved forms and live connections are not serialized. A conservative isolated-world script reports only a boolean edit event; field values are not sent to Python or stored as edit metadata. Detection is not a universal proof that a site has no unsaved state. Use Keep awake for anything important that runs without typing, audio or a visible load.

A selected heavy website still needs resources. Shared processes and engine caches can retain memory after a view is released. No fixed MiB ceiling or measured advantage over Firefox is claimed. Process-tree PSS is shown when readable; otherwise summed RSS is shown, which can double-count shared memory and does not account for all GPU allocations.

## More aggressive mode

Close existing Feather windows for the same profile before changing startup modes:

```bash
~/.local/bin/feather --minimal
```

This changes the in-memory target to one live tab and the idle interval to 60 seconds. The same protections remain. It does not silently overwrite your stored preferences, though explicitly saving Preferences saves the current values.

A WebKit compositing fallback is available:

```bash
~/.local/bin/feather --software-rendering
```

This disables WebKit hardware compositing; it does not guarantee that the GTK window itself uses no GPU. It can increase CPU usage and reduce video performance. It is a troubleshooting option, not a universal speed improvement or a diagnosis of Firefox's crashes.

## Browsing features

The source implements normal address/search navigation, JavaScript pages, multiple tabs, back/forward, reload/stop, local files, find in page, zoom, fullscreen window, bookmarks, searchable local history, persistent non-session cookies, session URLs, download destination selection/progress, WebKit's native upload chooser, native print dialog and the WebKit developer inspector. WebKit's normal context menu and JavaScript dialogs are retained.

Public hostnames entered without a scheme use HTTPS. Loopback/private IPs and `.local`/`.lan` names default to HTTP for local services; an explicit scheme takes precedence. Words and phrases search DuckDuckGo only after you press Enter. Prefix with `?` to force a search.

Downloads require a destination choice, never run automatically and refuse to overwrite an existing file. Files not rendered by the installed WebKit build, potentially including PDFs, are offered as downloads. This build does not bundle a separate PDF viewer.

A renderer-termination event displays a native retry screen rather than endlessly reloading. WebKit may share processes between pages, and application/driver/system crashes remain possible. This is recovery handling, not a crash-proof guarantee.

## Keyboard controls

| Key | Action |
|---|---|
| Ctrl+L | Address/search bar |
| Ctrl+V | Paste text, or a copied image/screenshot into a site's image paste handler or rich editor. |
| Ctrl+T / Ctrl+W | New / close tab |
| Ctrl+Shift+T | Reopen last closed tab's address |
| Ctrl+Tab / Ctrl+Shift+Tab | Switch tabs through the native tab control |
| Alt+Left / Alt+Right | Back / forward |
| Ctrl+R / Ctrl+Shift+R | Reload / reload bypassing cache |
| Escape | Stop loading; the find field also handles Escape |
| Ctrl+F | Find in page |
| Ctrl+D | Add/remove current bookmark |
| Ctrl+B / Ctrl+H / Ctrl+J | Bookmarks / history / downloads |
| Ctrl+O / Ctrl+P | Open local file / print |
| Ctrl++ / Ctrl+- / Ctrl+0 | Zoom in / out / reset |
| F11 / F12 | Window fullscreen / developer tools |

Image paste includes a compatibility fallback for WebKitGTK builds that deliver
an empty native paste event for screenshots. It reads the image only during a
real paste gesture and sends it as a clipboard file to the focused page or frame.
Sites that require `event.isTrusted` may reject the fallback event; native text
paste and image paste on corrected WebKit builds retain their native events.
Restart Feather after installing this update so its running process loads it.

## Kairo integration

Press **Ctrl+Shift+K** in a regular window to open the optional Kairo panel.
The panel requires separate enrollment. Private windows cannot share browsing
context with Kairo. Screenshots are opt-in per request.

## Privacy and security boundaries

TLS certificate errors are blocked without an override. Root browsing and the known WebKit sandbox-disable environment switch are refused. No security-origin, TLS, sandbox, JIT or SELinux bypass is installed.

Website permission requests are denied in this first build: camera, microphone, location, notifications and other permission-gated capabilities are not supported. In particular, this is not yet a video-call browser. Granting a sensitive permission based only on a top-level URL would not correctly identify every embedded requesting frame.

There is no browser extension support, password vault/autofill, profile import, account synchronization, built-in ad blocker or DRM playback commitment. WebKit tracking prevention is enabled by default, but it is not an ad blocker. Autoplay is denied by default; Preferences can change it for newly created views. Media codecs and website support depend on the installed engine and Fedora multimedia stack. Sites insisting on specific browsers, protected streaming, passkeys and complex web apps have not been validated.

Private mode uses an ephemeral WebKit session and an in-memory metadata database:

```bash
~/.local/bin/feather --private
```

Normal and private modes have separate application identities. Private mode does not write Feather's history, bookmarks or session list, but files you deliberately download or print still persist. OS swap/crash dumps, network observers, websites and system-level logs are outside that guarantee. It is not anonymity software.

Normal metadata is not encrypted. URLs can contain sensitive query parameters or fragments. Clearing History does **not** clear session URLs, bookmarks, cookies, cache or downloads. This first build has no per-site cookie-management UI. Non-session cookies persist in the normal profile so ordinary website login cookies can survive restarts; site policies still control expiry.

## Profiles, storage and startup

Default paths (standard XDG overrides are respected):

| Data | Location |
|---|---|
| Application code | `~/.local/share/feather-app/` |
| Previous installed code, after reinstall | `~/.local/share/feather-app.previous/` |
| Shell launcher | `~/.local/bin/feather` |
| Desktop entry | `~/.local/share/applications/org.feather.Browser.desktop` |
| Bookmarks/history/session SQLite | `~/.local/share/feather/browser.sqlite3` |
| Website data and normal cookies | `~/.local/share/feather/web/` |
| Preferences | `~/.config/feather/settings.json` |
| Website cache | `~/.cache/feather/` |

History is bounded to 2,000 distinct addresses, saved/open tabs to 200, recently closed addresses to 20, and completed download history is trimmed toward 100 rows. Active downloads are never discarded merely to meet that history target. Disk sessions store URL/title/Keep awake and selected position, not form contents or full page state. Bookmarks are user-managed rather than automatically trimmed.

A custom profile can be isolated without touching normal browsing data:

```bash
~/.local/bin/feather --profile "$HOME/.local/share/feather-test" --fresh
```

`--fresh` skips restoring the old tab list. New tabs subsequently replace that saved session list; it does not delete cookies, bookmarks or history. `--profile` places its settings and cache inside the chosen directory. One primary application normally owns each profile, with an additional kernel profile lock for normal browsing. Opening more URLs reuses the existing window. Startup switches apply when the primary instance starts, so close existing windows before switching `--minimal`, `--fresh` or `--software-rendering` for that profile.

Corrupt settings or a locked/corrupt database produce an error; they are not silently deleted or reset.

## Testing and diagnostics

```bash
./run --check        # Native library imports and required API checks, no window
./run --self-test    # Toolkit-independent tests; no browsing or network access
./run --gui-test     # Native integration tests; normal desktop user, ephemeral profile
```

The GUI tests use a temporary in-memory metadata profile and a loopback-only HTTP server. They exercise actual JavaScript rendering, cold tabs, releasing/recreating a view, download completion, idle protection and a deliberately terminated renderer. They do not inspect or change your normal profile. They were included but **could not run in the build environment**.

A meaningful Fedora first-run check is: open two normal pages and a local service; submit a form; exercise back/forward; download and upload a harmless file; sleep an eligible tab; restart and check session/cookie behavior; then inspect Resources with the same websites you use in Firefox. Keep an alternative browser installed until this build is validated for your workload.

## Updates and uninstall

The web engine comes from Fedora, not this archive. Keep Fedora's normal security updates current. Feather's own source has no automatic updater. To update its application code, close Feather and run the installer from an updated checkout; it retains one previous code directory and leaves the profile in place.

Uninstall as your normal user:

```bash
./uninstall.sh
```

Or run `~/.local/share/feather-app/uninstall.sh` after deleting the original extracted bundle. Uninstall removes only recognized Feather application/launcher/desktop files and the previous-code backup. It deliberately leaves profile data, cookies, bookmarks, history, cache, custom profiles, downloaded files and system dependencies intact. It refuses to overwrite/delete unrecognized destination paths.

See `docs/SOURCES.md` for API references, `docs/REVIEW.md` for the implementation review, and `TEST_REPORT.md` for the exact evidence boundary.


## License

Feather is published under the [Common Public Attribution License 1.0](LICENSE).
Fedora and the separately installed dependencies carry their own licenses.
