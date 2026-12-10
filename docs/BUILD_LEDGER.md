# Build ledger

Ruling: deliver in the current response without an approval round-trip. The spec records assumptions and exclusions; this is a new isolated directory, not a modification to an existing user repository.

Pre-flight: UI consumes the same tested address/settings/storage/eviction implementations. The primary application alone creates a shared Store and NetworkSession for its window; private mode uses separate ephemeral state.

Task 1: complete — initial failing unit tests, implementation, 49 passing tests. Navigation authorization and CLI/profile tests brought the core suite to 63.
Task 2: implementation complete, native validation BLOCKED — engine/window/tab/download code and 10 opt-in native tests exist. PyGObject is unavailable; dependency installation failed on network DNS. No native test or rendering success is claimed.
Task 3: complete for local packaging — installer tests first failed with the missing module; implementation then produced 76 total passing tests. Staged launchers, reinstall, path safety and uninstall data preservation were executed. The privileged DNF transaction was not executed on Fedora.
Task 4: source review and archive verification performed — see REVIEW.md and TEST_REPORT.md. Ruling: no screenshot or comparative memory claims, because a real browser instance could not be rendered or measured here. The downloadable source build is supplied with that explicit limitation.

Review rulings: use separate committed/native authority for local navigation; use native filesystem download destination; clear completed-download engine references; persist normal cookies explicitly; count idle time from leaving the foreground; accept binding-compatible application-open callback arguments. No automatic permissions grant or sandbox bypass was added to get tests running.
