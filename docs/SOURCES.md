# Primary implementation references

Checked September 28, 2026. These establish package availability and API contracts, not proof that this application passed a desktop test.

- Fedora WebKitGTK 6.0 package (GTK 4 engine): `https://packages.fedoraproject.org/pkgs/webkitgtk/webkitgtk6.0/`
- PyGObject system installation on Fedora: `https://pygobject.gnome.org/getting_started.html`
- GNOME WebView API, loading/security/process termination, popup lifetime, script and file dialogs: `https://api.pygobject.gnome.org/WebKit-6.0/class-WebView.html`
- NetworkSession persistence, ephemeral profiles and TLS policy: `https://api.pygobject.gnome.org/WebKit-6.0/class-NetworkSession.html`
- CookieManager explicit persistent cookie storage: `https://api.pygobject.gnome.org/WebKit-6.0/class-CookieManager.html`
- Download destination is a native local path in API 6.0; asynchronous destination selection: `https://api.pygobject.gnome.org/WebKit-6.0/class-Download.html`
- Isolated-world scripts: `https://api.pygobject.gnome.org/WebKit-6.0/structure-UserScript.html`
- Native message handlers: `https://api.pygobject.gnome.org/WebKit-6.0/class-UserContentManager.html`
- Website autoplay policies: `https://api.pygobject.gnome.org/WebKit-6.0/class-WebsitePolicies.html`
- Application open/activation contract: `https://api.pygobject.gnome.org/Gio-2.0/class-Application.html`
- Desktop Entry command quoting/field codes: `https://specifications.freedesktop.org/desktop-entry/latest/exec-variables.html`
