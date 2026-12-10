# Implementation review — September 28, 2026

This is a same-session source review, not an independent security audit or native runtime certification.

## Corrections made during review

1. **Local-file authority:** a WebView's provisional URI changes before navigation commits. It must not grant local-file access. A separate one-shot native navigation grant and committed-document state now mediate file navigation. Eleven regression tests cover grant consumption, redirects, gestures, provisional-address spoofing and preservation of authoritative session URLs. URI notifications cannot turn rejected file navigation into a local-file grant on the next session restore.
2. **Download API:** WebKit API 6.0 uses a local destination path rather than a file URI. Download code now passes the chosen native path, denies overwrites, and never executes the result. The opt-in native download test checks resulting bytes, but could not run here.
3. **Download lifetime:** completed download objects and signal handlers are released after completion rather than retained by the download-history UI. This avoids retaining a source WebView merely to display a completed download row. Runtime reclamation remains WebKit-owned and unmeasured.
4. **Idle semantics:** leaving a selected tab resets its last-active timestamp so a long foreground reading session does not count as five minutes of background inactivity.
5. **Cookies:** normal cookie persistence is explicitly configured; private sessions never configure persistent cookie storage. No persistent HTTP authentication credential store is enabled.
6. **Application open callback:** the handler accepts the native file array and the remaining introspection arguments without assuming a fixed exposed length argument across binding versions.
7. **Installation safety:** named application destinations require ownership markers; symlinks and foreign files are refused. Installation tests exercise actual staged launcher execution, reinstall and uninstall while preserving profile/download files.

## Boundaries checked in source

- No TLS-ignore call, sandbox-disabling launch argument, remote code fetch, extension loader, Firefox profile access or automatic default-browser change.
- On-disk session URLs reject inline credentials and unsafe/transient schemes. URLs themselves can still contain sensitive tokens; metadata is not encrypted.
- Script bridge sends only a boolean dirty event from an isolated world. It does not extract form values or allow content to clear the native dirty flag.
- Sleep selection protects active, dirty, loading, audible, capture, inspector and Keep awake tabs. Downloads and popup relationships add conservative protections.
- New blank/restored/background tabs do not all create renderers immediately. Releasing a view clears application references and signal connections, not a shared process by force.
- CPU/RAM figures are not fabricated. The resources view measures current descendant processes on demand; it is not a hard memory governor.

## Still requiring native validation

All native widget constructor/property/signal interactions, permission-dialog behavior, content-edit event bridging, beforeunload interactions, persistent-cookie restart behavior, platform HTTP authentication, print/upload dialogs, code-specific renderer recovery, website compatibility, multimedia/GPU behavior, actual view reclamation and Fedora desktop launcher behavior.

The public API review reduces integration risk, but cannot substitute for loading the real engine. A unit-tested policy is not a validated whole browser. Keep this limitation attached to any redistribution or handoff of v0.1.0.
