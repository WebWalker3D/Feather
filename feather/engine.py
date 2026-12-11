"""Engine setup; WebKit handles web protocols, QCS handles native ql://."""
from pathlib import Path
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('WebKit', '6.0')
from gi.repository import WebKit
from .core import Settings

# No DOM data crosses this bridge, just a one-way dirty flag. An isolated script
# world keeps websites from invoking our channel directly or resetting the flag.
DIRTY_SCRIPT = r'''
(() => {
    let sent = false;
    const protect = event => {
        if (sent || !event.isTrusted) return;
        sent = true;
        window.webkit.messageHandlers.featherDirty.postMessage(true);
    };
    document.addEventListener('input', protect, true);
    document.addEventListener('change', protect, true);
    document.addEventListener('submit', protect, true);
    document.addEventListener('keydown', event => {
        if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey)
            protect(event);
    }, true);
})();
'''
WORLD = 'org.feather.dirty-state'

# WebKitGTK can expose an empty native paste event for in-memory images (325114).
# Its Async Clipboard API still reads PNGs during the explicit paste gesture.
# Keep this in an isolated world: websites cannot manufacture a trusted event or
# call our handler. Native file/text pastes pass through untouched.
IMAGE_PASTE_SCRIPT = r'''
(() => {
    document.addEventListener('paste', event => {
        if (!event.isTrusted || !event.clipboardData ||
            event.clipboardData.files.length || event.clipboardData.types.length ||
            !navigator.clipboard?.read) return;
        const target = event.target;
        const focused = document.activeElement;
        let cancelled = false;
        const cancel = () => { cancelled = true; };
        focused.addEventListener('blur', cancel, {once: true});
        window.addEventListener('blur', cancel, {once: true});
        event.preventDefault();
        event.stopImmediatePropagation();
        navigator.clipboard.read().then(async items => {
            const transfer = new DataTransfer();
            for (const item of items) {
                for (const type of item.types) {
                    if (!type.startsWith('image/')) continue;
                    const blob = await item.getType(type);
                    const extension = type === 'image/png' ? 'png' : 'img';
                    transfer.items.add(new File([blob], 'clipboard.' + extension, {type}));
                    break;
                }
            }
            if (cancelled || !transfer.files.length || !target.isConnected ||
                document.activeElement !== focused || !document.hasFocus()) return;
            window.webkit.messageHandlers.featherDirty.postMessage(true);
            const paste = new ClipboardEvent('paste', {
                clipboardData: transfer, bubbles: true, cancelable: true, composed: true
            });
            if (!target.dispatchEvent(paste)) return;
            // Synthetic events have no native editing action. Supply the usual
            // rich-editor insertion only when the website did not handle paste.
            if (target.isContentEditable &&
                target.closest('[contenteditable]')?.getAttribute('contenteditable') !== 'plaintext-only') {
                const file = transfer.files[0];
                await new Promise(resolve => {
                    const reader = new FileReader();
                    reader.onload = () => {
                        if (!cancelled && target.isConnected && document.activeElement === focused && document.hasFocus())
                            document.execCommand('insertHTML', false, '<img src="' + reader.result + '">');
                        resolve();
                    };
                    reader.onerror = reader.onabort = resolve;
                    reader.readAsDataURL(file);
                });
            }
        }).catch(() => {}).finally(() => {
            focused.removeEventListener('blur', cancel);
            window.removeEventListener('blur', cancel);
        }); // Empty clipboard or unsupported data: nothing to paste.
    }, true);
})();
'''


class Engine:
    def __init__(self, data_dir: Path, cache_dir: Path, settings: Settings,
                 private: bool = False, software: bool = False, ql_config: Path | None = None):
        self.context = WebKit.WebContext.new()
        from .ql_transport import QLTransport
        from .ql_scheme import QLSchemeHandler
        # One transport per Engine also isolates normal/private windows. Config
        # and optional QCS dependencies are loaded only when a QL site is opened.
        self.ql_handler = QLSchemeHandler(self.context,
            QLTransport(ql_config if ql_config is not None else data_dir/'ql.json'))
        # DOCUMENT_BROWSER retains a modest document cache rather than the larger
        # general-web-browser cache. Do not disable JIT, JavaScript, or the sandbox.
        self.context.set_cache_model(WebKit.CacheModel.DOCUMENT_BROWSER)
        self.context.set_spell_checking_enabled(True)
        if private:
            self.session = WebKit.NetworkSession.new_ephemeral()
        else:
            for path in (data_dir/'web', cache_dir):
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.session = WebKit.NetworkSession.new(str(data_dir/'web'), str(cache_dir))
            self.session.get_cookie_manager().set_persistent_storage(
                str(data_dir/'web/cookies.sqlite3'), WebKit.CookiePersistentStorage.SQLITE)
        self.session.set_tls_errors_policy(WebKit.TLSErrorsPolicy.FAIL)
        self.session.set_persistent_credential_storage_enabled(False)
        self.session.set_itp_enabled(settings.tracking_prevention)
        self.settings = WebKit.Settings.new()
        self.settings.set_enable_developer_extras(True)
        self.settings.set_javascript_can_open_windows_automatically(False)
        self.settings.set_enable_page_cache(False)
        if software:
            self.settings.set_hardware_acceleration_policy(WebKit.HardwareAccelerationPolicy.NEVER)
        policy = WebKit.AutoplayPolicy.DENY if settings.block_autoplay else WebKit.AutoplayPolicy.ALLOW
        self.policies = WebKit.WebsitePolicies(autoplay=policy)

    def close(self):
        self.ql_handler.close()

    def new_view(self, dirty_callback, related=None):
        manager = WebKit.UserContentManager.new()
        handler = manager.connect('script-message-received::featherDirty', dirty_callback)
        if not manager.register_script_message_handler('featherDirty', WORLD):
            raise RuntimeError('Cannot initialize edited-tab protection.')
        script = WebKit.UserScript.new_for_world(
            DIRTY_SCRIPT, WebKit.UserContentInjectedFrames.ALL_FRAMES,
            WebKit.UserScriptInjectionTime.START, WORLD, None, None)
        manager.add_script(script)
        manager.add_script(WebKit.UserScript.new_for_world(
            IMAGE_PASTE_SCRIPT, WebKit.UserContentInjectedFrames.ALL_FRAMES,
            WebKit.UserScriptInjectionTime.START, WORLD, None, None))
        properties = dict(settings=self.settings, website_policies=self.policies,
                          user_content_manager=manager)
        if related is not None:
            properties['related_view'] = related
        else:
            properties.update(web_context=self.context, network_session=self.session)
        # All views use the same unchanged browser settings. No site overrides
        # mutate them, so copying every GObject property per view is unnecessary.
        view = WebKit.WebView(**properties)
        # Chrome impersonation mismatches this engine and causes Cloudflare
        # clearance failures on subsequent ChatGPT loads. Use WebKit's default.
        return view, manager, handler
