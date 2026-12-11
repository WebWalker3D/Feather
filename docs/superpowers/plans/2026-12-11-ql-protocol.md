# Native ql:// integration plan

**Goal:** open configured QCS sites through actual Quantum Leap transport.

**Spec:** `docs/superpowers/specs/2026-12-11-ql-protocol-design.md`

**Global constraints:** preserve CPAL-1.0, system-Python isolation and WebKit's
sandbox; use the existing QCS/QL implementations; no automatic credential
enrollment, HTTP fallback, in-flight request replay or browser-default changes.

## Tasks and interfaces

1. Address policy: allow validated `ql://` in core navigation and saved state;
   add `--ql-config FILE`, desktop scheme metadata and required native API checks.
   Verify the existing address, navigation, store, CLI and installer tests.
2. Transport: add `QLTransport(config_path).request(uri, method, headers, body)`
   returning `QLResponse(status, headers, body)`, with `close()` for shutdown;
   `parse_ql_uri(uri)` returns authority and origin-form target. Build bounded
   isolated worker IPC around QCS Client and test real suite-2 loopback.
3. WebKit: register a QL handler before any view; read bodies asynchronously,
   run transport away from GTK, preserve verified responses and finish on GTK.
   Wire application lifetime and an accurate QL connection indicator.
4. Verify and deliver: run the whole unit suite, protocol integration and available
   native checks, review the diff independently, document installation and exact
   limits, and commit the reviewable change to a feature branch.

## Review focus

- Unconfigured or mismatched origins must never select another site's identity.
- POST timeout or connection loss must not cause automatic replay.
- Encoded paths, fragments and duplicate query keys must preserve their meaning.
- Cancellation, shutdown and malformed IPC must release processes and requests.
- Custom-scheme response status, redirects, cookies and same-origin behavior must
  be described according to measured engine support, not HTTP assumptions.

## Progress

- Baseline: 92 existing unit tests passed on the unmodified checkout.
- Current implementations are split by file ownership between address policy,
  QCS transport and WebKit integration. The root reviews and verifies the combined
  result before committing.
