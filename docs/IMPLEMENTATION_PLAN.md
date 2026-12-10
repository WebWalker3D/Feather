# Feather implementation plan

Goal: native Fedora web browsing with cold tabs and explicit memory-control tradeoffs.
Spec: DESIGN.md. Implementation runs inline in this isolated new-project directory.

## Constraints
GTK 4, libadwaita >=1.2, WebKit namespace 6.0, Python >=3.11. No sandbox bypass. No Firefox changes. Default 3 live views / 300 s idle sleep; protected tabs make the target soft. Private metadata is memory-only.

## Review focus
Malformed URLs; session corruption; edited-page eviction; main-frame TLS indication; renderer destruction and popup relationships.

## Tasks
1. Core and storage: write failing unit tests for URL policy, settings validation, SQLite session/history/bookmarks and pure sleep selection; implement and pass the complete unit suite.
2. Native UI and lifecycle: write GUI integration tests first for native blank tab, navigation/JS, lazy tabs, eviction/recreation, dirty protection, crash UI and download capture; implement app/window/tab and engine setup. Run real WebKit test suite.
3. Packaging: test install into temporary HOME, launcher --check, desktop validation and uninstall/data retention. Create installer/launcher/docs. Verify shell syntax, compile Python and full suites.
4. Review and delivery: inspect security/lifetime paths, fix failures with regression tests, render a screenshot for UI inspection, preserve exact validation results, assemble checksummed source archive.
