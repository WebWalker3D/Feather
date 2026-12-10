# Lightweight URL autocomplete

Approved by Blaine: lowest-impact autocomplete. Show at most eight matching visited URLs while typing, using existing bounded local history. No dependencies, background service, network lookup, or separate persistent store. Native GTK dropdown supports keyboard and mouse selection. Selection uses the existing guarded navigation path. Private windows use only their existing memory-only store; clearing history removes suggestions.

Approaches: native Gtk.EntryCompletion with an eight-row model (selected for lowest impact); a custom popover would duplicate keyboard/focus handling; a search index or service adds unnecessary storage/runtime cost. No automatic inline replacement of typed text: substring matches should not alter the user's query.
