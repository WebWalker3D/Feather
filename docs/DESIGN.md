# Feather browser design

## Intent
Build a usable native Fedora desktop browser with predictable tab resource behavior, separate from Firefox. This is a new standalone project: no Firefox profile, default browser, GPU driver, system security setting, is changed.

## Architecture decision
GTK 4 + libadwaita native widgets, Python/PyGObject orchestration and Fedora-maintained WebKitGTK 6.0. A Chromium/Qt build would favor compatibility but not the requested departure from a heavy shell. A new rendering engine would not be a viable secure general web client. Use the distro engine and retain its security defaults.

## Implemented target
Address/search, real JavaScript/CSS/HTML rendering, multiple tabs, back/forward/reload/stop, downloads and upload dialogs, page search, bookmarks/history, local pages, print, developer inspector, normal cookies, private session, crash recovery UI and a dependency diagnostic. A native new-tab page creates no web renderer.

## Resource policy
Default target: 3 live web views. Unselected new tabs and restored tabs are cold. Background tabs eligible for sleep after 300 seconds; pressure above the target sleeps eligible least-recently-used tabs. Never auto-sleep selected, keep-awake, edited, POST-submitted, media-capturing, audible or loading tabs; no eviction while a download is active. Edited state tracks boolean events, never field contents. This is a soft live-view target, NOT a RAM cap. Sleeping discards JS state; a tab marked Keep awake is the explicit escape hatch for websockets, silent media and long-running web apps. Back/forward state can be held in memory but not stored on disk; disk session stores URL/title/keep-awake only. Heavy selected pages remain heavy. Engine process reclamation is asynchronous.

## Security and persistence
HTTPS assumed for public hosts; local hosts/loopback use HTTP unless a scheme is explicit. Only http/https/about:blank/file are accepted from the location bar; known external schemes require a user action and native confirmation. Deny permissions by default; v0.1 does not grant camera/mic/location until requesting-frame origin can be verified. TLS errors block, not bypass. WebKit sandbox is never disabled. Save downloads using a chooser and no automatic execution. No automatic extension/code downloads. SQLite local metadata is bounded and directory-private. Private mode is ephemeral; deliberate downloads still write files. Normal session links can contain sensitive query tokens; local metadata is not encrypted. No password vault, DRM promise, extension store, or competitive RAM claim in this first build.

## Distribution and evidence
A source-and-launcher tar.gz with Fedora DNF dependency installer, desktop integration, uninstall preserving user data, code, tests and a test report. No pip/Node/Electron, remote installer or bundled stale engine. GUI test with real WebKit under Xvfb where possible; document that a Debian-hosted test is not a Fedora desktop or NVIDIA validation.
