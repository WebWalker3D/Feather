"""One tab's web-view lifetime, navigation boundary and protected state."""
from __future__ import annotations

import time
import uuid
from urllib.parse import urlsplit
from gi.repository import Gtk, Adw, Gio, GLib, Gdk, WebKit
from .core import TabSnapshot, navigation_kind, NavigationGuard, observed_uri
from .engine import WORLD


class BrowserTab:
    def __init__(self, window, uri='about:blank', title='', keep_awake=False):
        self.window = window
        self.key = uuid.uuid4().hex
        self.uri = uri
        self.navigation = NavigationGuard()
        self.title = title or ('New tab' if uri == 'about:blank' else uri)
        self.keep_awake = keep_awake
        self.dirty = False
        self.post_guard = False
        self.failed = False
        self.tls_verified = False
        self.ql_verified = False
        self.ql_redirect_count = 0
        self.ql_pending_redirect = None
        self.navigation_generation = 0
        self.mixed_content = False
        self.last_used = time.monotonic()
        self.view = None
        self.manager = None
        self.manager_signal = None
        self.signals = []
        self.session_state = None  # In memory only. Never serialized to disk.
        self.zoom = 1.0
        self.inspecting = False
        self.inspector = None
        self.inspector_signal = None
        self.popup_parent = None
        self.popup_children = 0
        self.pending_popup = False
        self.permission_notified = set()
        self.page = None
        self.container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        self.placeholder('Feather', 'Search or enter an address above. Unused tabs can rest.',
                         'web-browser-symbolic')

    def placeholder(self, title, description, icon='content-loading-symbolic', retry=False):
        while child := self.container.get_first_child():
            self.container.remove(child)
        status = Adw.StatusPage(title=title, description=description, icon_name=icon,
                                vexpand=True, hexpand=True)
        if retry:
            retry_button = Gtk.Button(label='Try again', halign=Gtk.Align.CENTER)
            retry_button.add_css_class('suggested-action')
            retry_button.connect('clicked', lambda *_: self.navigate(self.uri))
            status.set_child(retry_button)
        self.container.append(status)

    def ensure_view(self, related=None):
        if self.view is not None:
            return
        view, manager, handler = self.window.engine.new_view(self._dirty, related)
        self.view, self.manager, self.manager_signal = view, manager, handler
        view.set_vexpand(True)
        view.set_hexpand(True)
        view.set_zoom_level(self.zoom)
        callbacks = {
            'load-changed': self._load_changed,
            'load-failed': self._load_failed,
            'load-failed-with-tls-errors': self._tls_failed,
            'web-process-terminated': self._terminated,
            'notify::title': self._title_changed,
            'notify::uri': self._uri_changed,
            'notify::estimated-load-progress': self._changed,
            'notify::is-loading': self._changed,
            'notify::is-playing-audio': self._changed,
            'notify::is-web-process-responsive': self._responsive,
            'insecure-content-detected': self._insecure,
            'decide-policy': self._policy,
            'permission-request': self._permission,
            'authenticate': self._authenticate,
            'create': self._create,
            'ready-to-show': self._ready,
            'close': self._web_close,
            'mouse-target-changed': self._mouse_target,
        }
        self.signals = [view.connect(name, callback) for name, callback in callbacks.items()]
        while child := self.container.get_first_child():
            self.container.remove(child)
        self.container.append(view)
        self.failed = False

    def wake(self):
        self.last_used = time.monotonic()
        if self.view is not None or self.uri == 'about:blank' or self.failed:
            return
        self.ensure_view()
        self.navigation.authorize_native(self.uri)
        if self.session_state is not None:
            self.view.restore_session_state(self.session_state)
            item = self.view.get_back_forward_list().get_current_item()
            self.session_state = None
            if item is not None:
                self.view.go_to_back_forward_list_item(item)
                return
        self.view.load_uri(self.uri)

    def navigate(self, uri):
        self.ql_redirect_count = 0
        if self.window.closing:
            return
        self.ql_pending_redirect = None
        self.navigation_generation += 1
        self.uri = uri
        self.navigation.authorize_native(uri)
        self.session_state = None
        self.failed = False
        self.tls_verified = False
        self.ql_verified = False
        if uri == 'about:blank':
            self.dispose_view()
            self.title = 'New tab'
            self.dirty = False
            self.placeholder('Feather', 'Search or enter an address above. Unused tabs can rest.',
                             'web-browser-symbolic')
        else:
            self.ensure_view()
            self.view.set_visible(True)
            # A previous error may have replaced the visual child without changing
            # the object yet. Reattach before using it again.
            if self.view.get_parent() is None:
                while child := self.container.get_first_child():
                    self.container.remove(child)
                self.container.append(self.view)
            self.view.load_uri(uri)
        self.update()
        self.window.schedule_save()

    def snapshot(self):
        view = self.view
        audio = bool(view and view.is_playing_audio())
        capturing = False
        if view:
            capturing = any(state != WebKit.MediaCaptureState.NONE for state in (
                view.get_camera_capture_state(), view.get_microphone_capture_state(),
                view.get_display_capture_state()))
        return TabSnapshot(self.key, view is not None, self.last_used,
                           active=self.window.current_tab() is self,
                           keep_awake=self.keep_awake or self.popup_children > 0 or self.popup_parent is not None,
                           dirty=self.dirty, audio=audio, capturing=capturing,
                           loading=bool(view and view.is_loading()) or self.pending_popup,
                           inspecting=self.inspecting)

    def sleep(self):
        if self.view is None or self.snapshot().protected or self.window.downloads.active:
            return False
        self.session_state = self.view.get_session_state()
        self.zoom = self.view.get_zoom_level()
        self.dispose_view()
        self.placeholder('Tab is sleeping', 'Select this tab to reload it. Background scripts are no longer running.',
                         'weather-clear-night-symbolic')
        self.update()
        return True

    def dispose_view(self):
        view = self.view
        self.ql_pending_redirect = None
        self.tls_verified = False
        self.ql_verified = False
        if view is None:
            return
        self.navigation_generation += 1
        self.window.engine.ql_handler.forget_view(view)
        self.view = None  # Late callbacks may not act on the detached view.
        if self.inspector:
            if self.inspector_signal:
                self.inspector.disconnect(self.inspector_signal)
            self.inspector.close()
            self.inspector = None
            self.inspector_signal = None
        self.inspecting = False
        for handler in self.signals:
            view.disconnect(handler)
        self.signals.clear()
        view.stop_loading()
        if view.get_parent() is self.container:
            self.container.remove(view)
        if self.manager is not None:
            self.manager.unregister_script_message_handler('featherDirty', WORLD)
            self.manager.disconnect(self.manager_signal)
            self.manager.remove_all_scripts()
            self.manager = None
            self.manager_signal = None
        # No view reference is retained by a tab, signal callback, screenshot or
        # render cache. WebKit decides when its now-unused process can exit.

    def update(self):
        if self.page:
            prefix = '◌ ' if self.view is None and self.uri != 'about:blank' else ''
            self.page.set_title(prefix + self.title[:100])
            self.page.set_tooltip(GLib.markup_escape_text(self.uri))
            self.page.set_loading(bool(self.view and self.view.is_loading()))
        if not self.window.closing:
            self.window.queue_chrome_update()

    def _dirty(self, _manager, value):
        if self.view is not None and value.to_boolean():
            self.dirty = True
            self.update()

    def _changed(self, *_):
        self.update()

    def _title_changed(self, view, _param):
        if view is self.view and not self.failed:
            self.title = view.get_title() or self.uri
            self.update()
            self.window.schedule_save()

    def _uri_changed(self, view, _param):
        if view is self.view and not self.failed:
            pending = self.ql_pending_redirect
            if pending is not None and pending[0] == self.navigation_generation:
                # Ignoring a QL redirect response can restore the previously
                # committed URI before our idle callback runs. That rollback
                # must not replace the navigation we are about to continue.
                return
            self.uri = observed_uri(self.uri, view.get_uri(), view.is_loading())
            self.update()
            self.window.schedule_save()

    def _load_changed(self, view, event):
        if view is not self.view:
            return
        if event == WebKit.LoadEvent.STARTED:
            self.ql_pending_redirect = None
            self.navigation_generation += 1
            self.window.engine.ql_handler.begin_navigation(view)
            self.tls_verified = False
            self.ql_verified = False
            self.mixed_content = False
        elif event == WebKit.LoadEvent.COMMITTED:
            self.uri = view.get_uri() or self.uri
            self.navigation.committed(self.uri)
            self.dirty = self.post_guard
            self.post_guard = False
            self.failed = False
            self.permission_notified.clear()
            self.ql_redirect_count = 0
            # A ql document can commit only after QLSchemeHandler receives a
            # fully verified response from the pinned QCS client.
            self.ql_verified = urlsplit(self.uri).scheme.lower() == 'ql'
            if self.uri.startswith('https:'):
                valid, _certificate, errors = view.get_tls_info()
                self.tls_verified = bool(valid and int(errors) == 0)
        elif event == WebKit.LoadEvent.FINISHED and not self.failed:
            if self.window.settings.save_history:
                self.window.store.visit(self.uri, self.title)
            self.window.schedule_save()
            self.window.defer_budget()
        self.update()

    def show_error(self, title, description, uri=None):
        self.ql_pending_redirect = None
        if uri and (uri == self.uri or navigation_kind(uri, from_web=True) == 'web'):
            self.uri = uri
        self.failed = True
        self.tls_verified = False
        self.ql_verified = False
        view = self.view
        self.placeholder(title, description, 'dialog-warning-symbolic', retry=True)
        self.update()
        # Never destroy a signal emitter in its own callback.
        def release():
            if self.view is view and self.failed:
                self.dispose_view()
                self.update()
            return False
        GLib.idle_add(release)

    def _load_failed(self, view, _event, uri, error):
        if view is not self.view:
            return True
        if error.matches(WebKit.network_error_quark(), WebKit.NetworkError.CANCELLED):
            return True
        if error.matches(WebKit.policy_error_quark(), WebKit.PolicyError.FRAME_LOAD_INTERRUPTED_BY_POLICY_CHANGE):
            return True
        if not self.failed:
            self.show_error('Page could not be loaded', str(error.message)[:400], uri)
        return True

    def _tls_failed(self, _view, uri, _certificate, _errors):
        self.show_error('Certificate could not be verified',
                        'The connection was blocked. Check the address, system clock and certificate. '
                        'Feather does not bypass certificate errors.', uri)
        return True

    def _terminated(self, view, reason):
        if view is self.view:
            name = getattr(reason, 'value_nick', str(reason))
            self.show_error('This page stopped',
                            f'The web process ended ({name}). Other independent tabs can remain open. '
                            'Retry is manual to avoid a crash loop.')

    def _responsive(self, view, _param):
        if view is self.view and not view.get_is_web_process_responsive():
            self.window.notify_user('This page is not responding. You can try closing its tab.')

    def _insecure(self, *_):
        self.mixed_content = True
        self.update()

    def _policy(self, view, decision, decision_type):
        if decision_type == WebKit.PolicyDecisionType.RESPONSE:
            response = decision.get_response()
            if (decision.is_main_frame_main_resource()
                    and urlsplit(response.get_uri() or '').scheme.lower() == 'ql'):
                from .ql_scheme import REDIRECT_STATUSES, ql_redirect_target
                status = response.get_status_code()
                try:
                    method, headers = self.window.engine.ql_handler.take_response_metadata(
                        view, response.get_uri(), status)
                except ValueError as exc:
                    decision.ignore()
                    self.show_error('QL navigation could not be verified', str(exc), response.get_uri())
                    return True
                # URIRequest.get_http_method() returns None for ql. Use the
                # actual URISchemeRequest method even for nonredirect responses.
                self.post_guard = method.upper() not in ('GET', 'HEAD')
                if self.post_guard:
                    self.dirty = True
                if status in REDIRECT_STATUSES:
                    try:
                        if self.ql_redirect_count >= 10:
                            raise ValueError('The QL site redirected too many times.')
                        locations = [value for name, value in headers if name == 'location']
                        location = locations[0] if len(locations) == 1 else None
                        target = ql_redirect_target(response.get_uri(), location, status, method)
                    except ValueError as exc:
                        decision.ignore()
                        self.show_error('QL redirect could not be followed', str(exc), response.get_uri())
                        return True
                    self.ql_redirect_count += 1
                    original = self.uri
                    generation = self.navigation_generation
                    pending = (generation, target)
                    self.ql_pending_redirect = pending
                    # Set the pending state before cancellation, which may
                    # synchronously notify a rollback to the committed URI.
                    decision.ignore()
                    def follow():
                        if self.ql_pending_redirect is not pending:
                            return False
                        self.ql_pending_redirect = None
                        if (self.view is view and self.uri == original and not self.failed
                                and self.navigation_generation == generation):
                            self.uri = target
                            self.navigation.authorize_native(target)
                            view.load_uri(target)
                            self.update()
                        return False
                    GLib.idle_add(follow)
                    return True
            if decision.is_main_frame_main_resource() and not decision.is_mime_type_supported():
                decision.download()
                return True
            return False
        if decision_type not in (WebKit.PolicyDecisionType.NAVIGATION_ACTION,
                                 WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        action = decision.get_navigation_action()
        request = action.get_request()
        uri = request.get_uri()
        kind = self.navigation.decide(uri, user_gesture=action.is_user_gesture())
        if kind == 'external':
            decision.ignore()
            if action.is_user_gesture():
                self.window.confirm_external(uri)
            return True
        if kind == 'deny':
            decision.ignore()
            self.window.notify_user('Navigation blocked: unsupported or unsafe address type.')
            return True
        if decision_type == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION:
            if not action.is_user_gesture():
                decision.ignore()
                self.window.notify_user('Automatic pop-up blocked.')
                return True
            return False
        method = request.get_http_method()
        ql = urlsplit(uri).scheme.lower() == 'ql'
        navigation_type = action.get_navigation_type() if ql and method is None else None
        if method is None and not ql:
            method = 'GET'
        maybe_form = navigation_type in (WebKit.NavigationType.FORM_SUBMITTED,
                                          WebKit.NavigationType.FORM_RESUBMITTED)
        if (method is not None and method.upper() not in ('GET', 'HEAD')) or maybe_form:
            self.post_guard = True
            self.dirty = True
        modifiers = action.get_modifiers()
        new_tab = action.get_mouse_button() == 2 or bool(modifiers & Gdk.ModifierType.CONTROL_MASK)
        get_navigation = ((method is not None and method.upper() == 'GET')
                          or navigation_type == WebKit.NavigationType.LINK_CLICKED)
        if action.is_user_gesture() and new_tab and get_navigation:
            decision.ignore()
            self.window.new_tab(uri, select=bool(modifiers & Gdk.ModifierType.SHIFT_MASK))
            return True
        return False

    def _permission(self, _view, request):
        # The v6 API does not consistently expose the requesting frame's origin.
        # A top-level-URL-only permission dialog would misattribute embedded pages.
        request.deny()
        name = type(request).__name__
        if name not in self.permission_notified:
            self.permission_notified.add(name)
            self.window.notify_user('Site permission denied. Camera, microphone, location and notifications '
                                    'are not enabled in this first build.')
        return True

    def _authenticate(self, view, request):
        dialog = Adw.MessageDialog(transient_for=self.window, heading='Website sign-in',
                                  body=f'HTTP authentication requested by {request.get_host()}. '
                                       'Credentials are not saved to disk.')
        fields = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        user = Gtk.Entry(placeholder_text='Username')
        password = Gtk.PasswordEntry(show_peek_icon=True)
        fields.append(user)
        fields.append(password)
        dialog.set_extra_child(fields)
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('login', 'Sign in')
        dialog.set_close_response('cancel')
        dialog.set_default_response('cancel')

        def response(_dialog, choice):
            if choice == 'login' and self.view is view and not self.window.closing:
                credential = WebKit.Credential.new(user.get_text(), password.get_text(),
                                                  WebKit.CredentialPersistence.FOR_SESSION)
                request.authenticate(credential)
            else:
                request.cancel()
            password.set_text('')
        dialog.connect('response', response)
        dialog.present()
        return True

    def _create(self, view, action):
        if not action.is_user_gesture() or len(self.window.tabs) >= 200:
            self.window.notify_user('Pop-up blocked.')
            return None
        uri = action.get_request().get_uri() or 'about:blank'
        if navigation_kind(uri, from_web=True) != 'web':
            return None
        tab = self.window.new_tab(uri, select=False)
        if tab is None:
            return None
        tab.pending_popup = True
        tab.popup_parent = self.key
        self.popup_children += 1
        tab.ensure_view(related=view)
        tab.view.set_visible(False)  # WebKit requires ready-to-show before display.
        return tab.view

    def _ready(self, view):
        self.pending_popup = False
        view.set_visible(True)
        if self.page:
            self.window.tab_view.set_selected_page(self.page)
        self.window.defer_budget()

    def _web_close(self, _view):
        if self.page and self.popup_parent is not None:
            self.window.tab_view.close_page(self.page)

    def _mouse_target(self, _view, result, _modifiers):
        if self.window.current_tab() is self:
            self.window.link_status.set_text((result.get_link_uri() or '')[:200] if result.context_is_link() else '')

    def state_label(self):
        if self.failed:
            return 'Page stopped'
        if self.view is None:
            return 'Native new tab' if self.uri == 'about:blank' else 'Sleeping'
        snap = self.snapshot()
        states = []
        if snap.keep_awake:
            states.append('Keep awake')
        if snap.dirty:
            states.append('Edits protected')
        if snap.audio:
            states.append('Audio playing')
        if snap.loading:
            states.append('Loading')
        if snap.inspecting:
            states.append('Inspector open')
        return ' · '.join(states) or 'Live'
