# Feather URL Autocomplete Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this single task.

**Goal:** Recall visited URLs from the address bar with minimal overhead.
**Architecture:** Gtk.EntryCompletion with a bounded Gtk.ListStore populated from Store.history(query, limit=8). Reuse guarded address navigation.
**Tech Stack:** Existing Python, GTK4, SQLite.
**Spec:** ../specs/2026-11-13-autocomplete-design.md

## Global Constraints
No new dependencies, network requests, background service or persistent store. Eight results maximum. Preserve private store isolation and navigation guards.

## Review Focus
Literal wildcard input; clearing history; programmatic address updates; private-store isolation; selection preserves edited-tab guard.

## Task 1: Native autocomplete
Files: feather/window.py, tests/gui_smoke.py, tests/test_store.py, README.md.
- [x] Add GUI tests for bounded substring recall, native selection through navigation, no programmatic popup, and clear-history invalidation; add persistent history reopen test.
- [x] Run focused tests and observe missing autocomplete failure.
- [x] Wire native completion, focused address changes, eight-row results and guarded selection. Clear results when history is cleared and detach on shutdown.
- [x] Run unit and real GTK/WebKit suites in Xvfb; measure 2,000-row query latency.
- [x] Review changes, document usage, preserve rollback copy. This is a managed installed directory, not a git repository; no unrelated Kairo commit.
