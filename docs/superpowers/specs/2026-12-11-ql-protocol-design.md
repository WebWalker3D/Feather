# Feather native Quantum Leap browsing

## Intent

Make an explicit `ql://` address load through Quantum Content Server's existing
authenticated QLH1 client inside Feather's WebKit view. HTML, relative assets,
same-origin scripts and bounded request bodies use the same handler. The address
remains a QL address throughout navigation, history, bookmarks and session restore.

## Existing contracts

- Feather uses GTK 4, libadwaita and WebKitGTK 6.0 with system Python in isolated mode.
- QCS 0.2.0 supplies `qcs.client.Client`; Quantum Leap 6.2.3 supplies QLS6.
- QCS authenticates both peers with explicit keys and pins. Logical authority,
  service, scope and limits must match its configured profile. There is currently
  no QLDNS resolver or public trust enrollment service.
- QCS returns complete verified response bytes, with a maximum of 16 MiB.
- A QCS connection is sequential and belongs to its creating thread. Requests with
  uncertain remote effects must never be replayed automatically.

## Approach

Use WebKit's custom URI scheme API and the existing QCS client. A profile-local
JSON registry maps QL authorities to a client TOML and endpoint. A configured
Python runtime runs a persistent, bounded local worker for each origin, allowing
the optional QCS dependencies to live in their own environment. HTTP browsing
continues to use WebKit's networking. No local HTTP gateway is needed.

Alternatives considered: rewriting QLH1 inside Feather would duplicate protocol
and cryptographic logic; translating QL pages through an HTTP proxy would change
the page's origin and require URL rewriting. Both conflict with native QL URLs.

## Boundaries

Register the scheme as secure and display-isolated, never as local or with a
security bypass. Permit same-origin fetch through WebKit's CORS machinery and
reject an explicitly mismatched request Origin before contacting a configured
identity. Additional response policy isolates this first pinned-site integration.
Keep private-window workers separate and store no QL cookie jar or browsing data
in the worker. An absent configuration or dependency must produce an actionable
page error, without preventing ordinary browsing.

Preserve response bytes, MIME types, status and safe headers. Characterize native
custom-scheme redirects and cookies before claiming those features. Do not
reimplement them with an origin-spoofing HTML load or replay a submitted form.

## Acceptance evidence

Regression tests cover URL safety, saved addresses, command-line configuration,
desktop handling, origin policy, IPC/resource bounds and failure behavior. Real
QLS6 suite-2/QCS tests cover HTML, binary assets, uploads, response verification
and mismatched trust. Native WebKit rendering is exercised if the environment
permits its display and IPC; otherwise its exact blocker must be reported.
