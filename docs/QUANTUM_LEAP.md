# Quantum Leap in Feather

Feather registers `ql` as a native WebKit URI scheme. Pages retain their QL
addresses and their assets are fetched through `qcs.client.Client` over an
authenticated Quantum Leap QLS6 session. There is no HTTP listener, URL rewriting
gateway, JavaScript transport bridge, or fallback to HTTP when QL fails.

## Install the optional runtime

Install Feather's normal Fedora dependencies first, as described in the README.
From this checkout, create a separate Python environment for the QCS client:

```bash
python3 -m venv "$HOME/.local/share/feather-ql"
"$HOME/.local/share/feather-ql/bin/python" -m pip install -r requirements-ql.txt
```

`requirements-ql.txt` pins QCS 0.2.0 and cryptography 51.0.1. QCS pins Quantum Leap
6.2.3. Feather itself still starts with system Python in isolated mode; its
installed launcher does not import arbitrary packages from `PYTHONPATH` or the
user's Python site directory. The separate runtime is used only for QL workers.

The normal Feather installer copies the worker and requirements file, registers
`x-scheme-handler/ql` in its desktop entry, and leaves default-browser preferences
unchanged. Install these source changes with `./install.sh`, or run the updated
checkout directly using `./run`.

## A complete local example

Create a fresh QCS site. This command refuses an existing destination and creates
distinct client/server keys with the server identity pinned in `client.toml`:

```bash
"$HOME/.local/share/feather-ql/bin/qcs" init \
  --directory "$HOME/.local/share/feather-ql-demo" \
  --authority demo.ql:443 --port 49444
```

Create Feather's site registry. The script below also refuses to overwrite an
existing registry; edit your existing `sites` object when adding another site.

```bash
python3 - <<'PY'
import json
import os
from pathlib import Path

home = Path.home()
config_home = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
if not config_home.is_absolute():
    config_home = home / '.config'
registry = config_home / 'feather' / 'ql.json'
registry.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
document = {
    'python': str(home / '.local/share/feather-ql/bin/python'),
    'sites': {
        'demo.ql:443': {
            'config': str(home / '.local/share/feather-ql-demo/client.toml'),
            'host': '127.0.0.1',
        },
    },
}
with registry.open('x', encoding='utf-8') as target:
    json.dump(document, target, indent=2)
    target.write('\n')
registry.chmod(0o600)
print(registry)
PY
```

Start QCS in one terminal:

```bash
"$HOME/.local/share/feather-ql/bin/qcs" serve \
  --config "$HOME/.local/share/feather-ql-demo/server.toml"
```

Open Feather in another terminal, after closing any already-running Feather
instance for that profile so it loads the new browser code:

```bash
~/.local/bin/feather 'ql://demo.ql/'
# Or, from the updated checkout:
./run 'ql://demo.ql/'
```

The server's site directory can contain normal HTML and relative assets. QCS
continues to own static files and its configured PHP, CGI or Node handlers.

## Registry and trust

Default registry: next to the profile's `settings.json`, named `ql.json`.
For normal XDG paths this is `~/.config/feather/ql.json`; for `--profile DIR`
it is `DIR/ql.json`. Override it with `--ql-config /absolute/path/ql.json`.
Like other startup options, a different override requires closing the running
instance for that profile first.

```json
{
  "python": "/home/you/.local/share/feather-ql/bin/python",
  "sites": {
    "demo.ql:443": {
      "config": "/home/you/qcs-site/client.toml",
      "host": "192.0.2.10"
    }
  }
}
```

The example address `192.0.2.10` is documentation-only; replace it with the real
server's numeric IPv4 or IPv6 address. The endpoint's UDP port comes from
`client.toml`. Logical authority and carrier port can differ: `demo.ql:443` can
map to a server on UDP 49444. Registry `config` paths may be absolute or relative
to the registry; `python` must be an absolute executable path. If omitted,
the runtime defaults to the current Python executable, which must have QCS.

Site keys are lowercase canonical `host:port` names. An omitted port in a QL URL
selects logical port 443. The profile's authority must match the site key exactly,
and its service, scope, body limit and other QLH1 parameters must match the server.
The worker reads the private client identity and pinned server public key from
the QCS configuration. Neither key material nor runtime selection comes from
web content. Wrong pins and authority mismatches fail closed.

Only numeric network endpoints are accepted, so opening a configured QL site does
not issue a conventional DNS lookup. QLDNS/discovery is not implemented in this
change. A numeric IPv6 endpoint works with a matching IPv6 local bind in the QCS
profile; use a logical DNS-style authority because QCS 0.2.0 does not support
bracketed IPv6 authorities in QLH1.

WebKit has no default-port registration for custom schemes: `ql://demo.ql/` and
`ql://demo.ql:443/` are distinct **browser origins**, although both select the
same logical QLH1 profile. Use one spelling consistently within a site. Feather
preserves this distinction in Origin checks and redirects. Typed international
host names are converted to ASCII IDNA before WebKit receives them; sites should
use that ASCII spelling in absolute QL links. Unicode paths use UTF-8 escapes.

Registry and client configuration files must be trusted regular files, owned by
the current user or root and not writable by another group or user. QCS checks
private-key permissions separately. Keep identity files outside the served root.
Changing a registry route or client identity/pin invalidates the old session on
the next request. Configuration changes do not automatically reload an already
displayed document.

### Existing Quantum Leap Core dashboard

Core's generated `client.toml` uses the same QCS schema. Add it explicitly as a
route; no Core protocol change is required. A default Core deployment normally
uses authority `localhost:49444`, endpoint `127.0.0.1`, and a client configuration
under `~/.local/state/quantum-leap-core/`. Respect the actual deployment's
`state_dir`, `QLCORE_STATE` or XDG state override and the values in its TOML.
Then navigate to `ql://localhost:49444/`.

## Browser behavior and current limits

| Area | Behavior |
|---|---|
| Documents and assets | HTML, CSS, JavaScript, images and binary response bytes pass through QCS with their verified status, MIME and fields. |
| Requests | GET, HEAD, POST, PUT, PATCH, DELETE and OPTIONS follow QCS's request/body grammar. No CONNECT or WebSocket upgrade. |
| Same-origin scripts | The scheme is CORS-enabled; Feather additionally rejects mismatched or opaque Origin values before spending a configured client identity. |
| Origin isolation | A second CSP policy restricts assets, frames, fetch and forms to the QL document's browser origin. Inline scripts/styles and data/blob images are allowed; cross-origin CDNs and embeds are not enabled in this first pinned-site integration. Existing server CSP remains in force. |
| Redirects | Main-document same-origin 301/302/303/307/308 can navigate to a fresh GET destination, including QCS directory redirects. 307/308 requiring a request-body replay, cross-origin redirects and loops beyond ten hops fail visibly. Subresource/fetch redirects are not emulated. |
| Cookies | QLH1 header order, including repeated `set-cookie`, is preserved. WebKit's custom-scheme callback does not provide HTTP cookie-jar integration; cookie-based site login/persistence is not supported or advertised. The QL peer itself is authenticated by its configured pin. |
| Size and time | QCS's configured body limit applies (8 MiB by default, at most 16 MiB). Responses verify completely before rendering. Requests have a 30-second transport budget including queue/handshake time. No indefinite streaming, SSE or incremental media/model streaming. |
| Connections | Each origin uses a serialized worker and reusable session. At most eight workers exist; idle workers are evicted when visiting another configured site. Session drain/idle limits reconnect for a later request. |
| Failures | A timed-out or failed submitted request is never automatically replayed. A response-loss error may mean the server performed the action; users must decide whether to submit it again. |
| Private browsing | Normal and private Engines have separate workers. Workers keep no cookie jar or browsing-history file. Explicit downloads/prints and the existing profile/privacy boundaries still apply. |
| Ordinary browsing | HTTP(S), local-file policy, search defaults and TLS handling retain their existing paths. QL dependencies are optional and loaded lazily. |

The handler is marked secure and display-isolated, **never local**, so it does
not confer access to local files. The connection indicator says “Quantum Leap
peer and response verified” only after a QL document commits, and resets on
navigation, failure or view disposal.

## Tests

Toolkit-independent regression suite:

```bash
./run --self-test
```

Real QLS6 suite-2/QCS transport and worker tests, using the optional runtime:

```bash
"$HOME/.local/share/feather-ql/bin/python" tests/ql_loopback.py -v
```

Real native API/adapter boundaries (no display or renderer needed):

```bash
./run --check
/usr/bin/python3 -m unittest discover -s tests -p ql_native.py -v
```

The full renderer scenario requires a normal desktop user, native dependencies
and a display. It creates a disposable QCS site with fresh pinned identities:

```bash
FEATHER_QL_PYTHON="$HOME/.local/share/feather-ql/bin/python" \
  /usr/bin/python3 -m unittest discover -s tests -p ql_browser_smoke.py -v
```

It checks actual HTML rendering, relative CSS/JS/SVG, same-origin fetch, a
directory redirect and a form POST recorded exactly once by QCS. The test refuses
root execution and the WebKit sandbox-disable environment switch. CI runs this
scenario under Xvfb with the normal sandbox enabled. A skipped or blocked run is
not evidence that pages rendered successfully; see the PR's actual check result.

## Upstream implementations

- [Feather](https://github.com/WebWalker3D/Feather)
- [QCS client and server](https://github.com/WebWalker3D/QLHttp-Server/tree/9cba6eddf1c28e8fd832d63dde119f9911462aeb)
- [Quantum Leap transport](https://github.com/WebWalker3D/Quantum-Leap/tree/151ffb7e9549465cb1704d0283c59fc696da2432)
- [Quantum Leap Core](https://github.com/WebWalker3D/Quantum-Leap-Core)
