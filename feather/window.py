"""Native browser chrome and resource-aware tab scheduling."""
from __future__ import annotations

import gc
import os
import time
from dataclasses import replace
from pathlib import Path
from gi.repository import Gtk, Adw, Gio, GLib, WebKit
from .core import Settings, eviction_candidates, normalize_input, process_tree_usage
from .downloads import Downloads
from .tab import BrowserTab
from .ui import button, confirm, margin


class BrowserWindow(Adw.ApplicationWindow):
    def __init__(self, app, engine, store, settings, settings_path, private=False):
        super().__init__(application=app, title='Feather', default_width=1120, default_height=780)
        self.engine, self.store, self.settings = engine, store, settings
        self.settings_path, self.private = settings_path, private
        self.tabs = {}
        self.closed_tabs = []
        self.last_active_key = None
        self.closing = False
        self.restoring = False
        self.updating = False
        self.save_timer = self.budget_idle = self.chrome_idle = 0
        self.shutdown_done = False
        self.kairo_panel = None
        self.aux_windows = []
        self.native_dialogs = set()
        self._build_ui()
        self.downloads = Downloads(self, engine.session)
        self._actions()
        self.timer = GLib.timeout_add_seconds(15, self.enforce_budget)
        self.connect('close-request', self._close_request)

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.header = Adw.HeaderBar()
        nav = Gtk.Box(spacing=2)
        self.back = button('go-previous-symbolic', 'Back (Alt+Left)', lambda: self.with_view('go_back'))
        self.forward = button('go-next-symbolic', 'Forward (Alt+Right)', lambda: self.with_view('go_forward'))
        self.reload_button = button('view-refresh-symbolic', 'Reload / stop (Ctrl+R / Escape)', self.reload_or_stop)
        for widget in (self.back, self.forward, self.reload_button):
            nav.append(widget)
        self.header.pack_start(nav)
        address_box = Gtk.Box(spacing=6, hexpand=True)
        self.security = Gtk.Image(icon_name='web-browser-symbolic')
        self.address = Gtk.Entry(placeholder_text='Search DuckDuckGo or enter an address', hexpand=True)
        self.address.set_width_chars(34)
        self.address.connect('activate', self._address_activated)
        # A tiny native popup; history stays in the existing bounded SQLite store.
        self.address_matches = Gtk.ListStore(str)
        completion = Gtk.EntryCompletion(model=self.address_matches)
        completion.set_text_column(0)
        completion.set_popup_single_match(True)
        completion.set_inline_completion(False)
        # Store.history already performs literal, case-insensitive substring matching.
        completion.set_match_func(lambda *_: True)
        completion.connect('match-selected', self._address_match_selected)
        self.address.set_completion(completion)
        self.address_focus = Gtk.EventControllerFocus()
        self.address.add_controller(self.address_focus)
        self.address.connect('changed', self._address_changed)
        address_box.append(self.security)
        address_box.append(self.address)
        self.header.set_title_widget(address_box)
        self.awake = Gtk.ToggleButton(label='Keep awake', tooltip_text='Prevent this tab from sleeping. Useful for chats and live apps.')
        self.awake.connect('toggled', self._awake_changed)
        self.header.pack_end(self.awake)
        self.kairo_button = button("system-users-symbolic", "Kairo (Ctrl+Shift+K)", self.toggle_kairo)
        self.header.pack_end(self.kairo_button)
        self.menu_button = Gtk.MenuButton(icon_name='open-menu-symbolic')
        self.header.pack_end(self.menu_button)
        root.append(self.header)
        self.tab_view = Adw.TabView()
        self.tab_view.set_vexpand(True)
        self.tab_view.connect('notify::selected-page', self._selected)
        self.tab_view.connect('close-page', self._close_page)
        self.tab_view.connect('page-reordered', lambda *_: self.schedule_save())
        tabs_bar = Gtk.Box()
        tab_bar = Adw.TabBar(view=self.tab_view, hexpand=True)
        tab_bar.set_autohide(False)
        tabs_bar.append(tab_bar)
        tabs_bar.append(button('list-add-symbolic', 'New tab (Ctrl+T)', lambda: self.new_tab()))
        root.append(tabs_bar)
        self.progress = Gtk.ProgressBar()
        self.progress.add_css_class('osd')
        root.append(self.progress)
        self.find_box = Gtk.Box(spacing=6, visible=False)
        margin(self.find_box, 6)
        self.find_entry = Gtk.SearchEntry(placeholder_text='Find in page', hexpand=True)
        self.find_entry.connect('search-changed', lambda *_: self.find_text())
        self.find_entry.connect('activate', lambda *_: self.find_next())
        self.find_entry.connect('stop-search', lambda *_: self.hide_find())
        self.find_box.append(self.find_entry)
        self.find_box.append(button('go-up-symbolic', 'Previous match', lambda: self.find_next(previous=True)))
        self.find_box.append(button('go-down-symbolic', 'Next match', self.find_next))
        self.find_box.append(button('window-close-symbolic', 'Close find bar', self.hide_find))
        root.append(self.find_box)
        self.browser_pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True)
        self.browser_pane.set_start_child(self.tab_view)
        self.browser_pane.set_resize_start_child(True)
        self.browser_pane.set_shrink_start_child(False)
        self.browser_pane.set_shrink_end_child(False)
        root.append(self.browser_pane)
        footer = Gtk.Box(spacing=12)
        margin(footer, 6)
        self.link_status = Gtk.Label(xalign=0, hexpand=True, ellipsize=3)
        self.state_status = Gtk.Label()
        self.count_status = Gtk.Button(label='0 live', tooltip_text='Resources and tabs')
        self.count_status.add_css_class('flat')
        self.count_status.connect('clicked', lambda *_: self.resources())
        footer.append(self.link_status)
        footer.append(self.state_status)
        footer.append(self.count_status)
        if self.private:
            private_label = Gtk.Label(label='PRIVATE')
            private_label.add_css_class('accent')
            footer.append(private_label)
        root.append(footer)
        self.toast = Adw.ToastOverlay()
        self.toast.set_child(root)
        self.set_content(self.toast)

    def _actions(self):
        actions = {
            'kairo': (self.toggle_kairo, ['<Primary><Shift>k']),
            'new-tab': (lambda: self.new_tab(), ['<Primary>t']),
            'close-tab': (self.close_current, ['<Primary>w']),
            'reopen-tab': (self.reopen_tab, ['<Primary><Shift>t']),
            'location': (self.focus_address, ['<Primary>l', '<Alt>d']),
            'reload': (lambda: self.reload_page(False), ['<Primary>r', 'F5']),
            'reload-bypass': (lambda: self.reload_page(True), ['<Primary><Shift>r']),
            'stop': (lambda: self.with_view('stop_loading'), ['Escape']),
            'back': (lambda: self.with_view('go_back'), ['<Alt>Left']),
            'forward': (lambda: self.with_view('go_forward'), ['<Alt>Right']),
            'find': (self.show_find, ['<Primary>f']),
            'bookmark': (self.bookmark, ['<Primary>d']),
            'bookmarks': (lambda: self.library(True), ['<Primary>b']),
            'history': (lambda: self.library(False), ['<Primary>h']),
            'downloads': (self.downloads.show, ['<Primary>j']),
            'print': (self.print_page, ['<Primary>p']),
            'open-file': (self.open_file, ['<Primary>o']),
            'zoom-in': (lambda: self.zoom(.1), ['<Primary>plus', '<Primary>equal']),
            'zoom-out': (lambda: self.zoom(-.1), ['<Primary>minus']),
            'zoom-reset': (lambda: self.zoom(0), ['<Primary>0']),
            'inspector': (self.inspector, ['F12', '<Primary><Shift>i']),
            'fullscreen': (self.toggle_fullscreen, ['F11']),
            'sleep': (self.sleep_background, []),
            'resources': (self.resources, []),
            'preferences': (self.preferences, []),
            'clear-history': (self.clear_history, []),
            'about': (self.about, []),
        }
        for name, (callback, accels) in actions.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', lambda _a, _p, cb=callback: cb())
            self.add_action(action)
            if accels:
                self.get_application().set_accels_for_action('win.' + name, accels)
        menu = Gio.Menu()
        for label, action in (
            ('New tab', 'new-tab'), ('Reopen closed tab', 'reopen-tab'), ('Open local file…', 'open-file'),
            ('Bookmark this page', 'bookmark'), ('Bookmarks', 'bookmarks'), ('History', 'history'),
            ('Downloads', 'downloads'), ('Find in page', 'find'), ('Print…', 'print'),
            ('Sleep eligible background tabs', 'sleep'), ('Resources & tabs', 'resources'),
            ('Preferences', 'preferences'), ('Developer tools', 'inspector'),
            ('Clear browsing history…', 'clear-history'), ('About Feather', 'about')):
            menu.append(label, 'win.' + action)
        self.menu_button.set_menu_model(menu)

    def toggle_kairo(self):
        if self.private:
            self.notify_user('Kairo page sharing is unavailable in private windows.')
            return
        if self.kairo_panel is None:
            from .kairo_panel import KairoPanel
            self.kairo_panel = KairoPanel(self)
            self.browser_pane.set_end_child(self.kairo_panel)
            self.browser_pane.set_position(max(400, self.get_width() - 370))
        else:
            self.kairo_panel.set_visible(not self.kairo_panel.get_visible())
        if self.kairo_panel.get_visible():
            self.kairo_panel.entry.grab_focus()

    def current_tab(self):
        page = self.tab_view.get_selected_page()
        return self.tabs.get(page.get_child()) if page else None

    def ordered_tabs(self):
        return [self.tabs[self.tab_view.get_nth_page(i).get_child()]
                for i in range(self.tab_view.get_n_pages())
                if self.tab_view.get_nth_page(i).get_child() in self.tabs]

    def new_tab(self, uri='about:blank', select=True, title='', keep_awake=False):
        if len(self.tabs) >= 200:
            self.notify_user('The 200-tab limit has been reached. Close a tab first.')
            return None
        tab = BrowserTab(self, uri, title, keep_awake)
        self.tabs[tab.container] = tab
        tab.page = self.tab_view.append(tab.container)
        tab.update()
        if select and not self.restoring:
            self.tab_view.set_selected_page(tab.page)
            tab.wake()  # The first appended page may already be selected.
        if uri == 'about:blank' and select:
            self.focus_address()
        self.schedule_save()
        self.defer_budget()
        return tab

    def restore(self):
        records, active = self.store.load_session()
        self.restoring = True
        try:
            for record in records:
                self.new_tab(record['uri'], select=False, title=record['title'], keep_awake=record['keep_awake'])
        finally:
            self.restoring = False
        if records:
            page = self.tab_view.get_nth_page(active)
            self.tab_view.set_selected_page(page)
            self.current_tab().wake()
            self.last_active_key = self.current_tab().key
        else:
            self.new_tab()
        self.update_chrome()

    def _selected(self, *_):
        if self.restoring or self.closing:
            return
        tab = self.current_tab()
        if tab:
            if self.last_active_key != tab.key:
                previous = next((t for t in self.tabs.values() if t.key == self.last_active_key), None)
                if previous:
                    previous.last_used = time.monotonic()
            self.last_active_key = tab.key
            tab.wake()
            self.updating = True
            try:
                self.address.set_text('' if tab.uri == 'about:blank' else tab.uri)
            finally:
                self.updating = False
        self.hide_find()
        self.link_status.set_text('')
        self.update_chrome()
        self.schedule_save()
        self.defer_budget()

    def live_count(self):
        return sum(tab.view is not None for tab in self.tabs.values())

    def queue_chrome_update(self):
        if self.closing or self.restoring or self.chrome_idle:
            return
        def refresh():
            self.chrome_idle = 0
            self.update_chrome()
            return False
        self.chrome_idle = GLib.idle_add(refresh, priority=GLib.PRIORITY_HIGH_IDLE)

    def update_chrome(self):
        if self.chrome_idle:
            GLib.source_remove(self.chrome_idle)
            self.chrome_idle = 0
        if self.closing:
            return
        tab = self.current_tab()
        view = tab.view if tab else None
        self.updating = True
        try:
            self.back.set_sensitive(bool(view and view.can_go_back()))
            self.forward.set_sensitive(bool(view and view.can_go_forward()))
            loading = bool(view and view.is_loading())
            self.reload_button.set_icon_name('process-stop-symbolic' if loading else 'view-refresh-symbolic')
            self.progress.set_fraction(view.get_estimated_load_progress() if loading else 0)
            self.progress.set_visible(loading)
            self.awake.set_active(bool(tab and tab.keep_awake))
            if tab:
                # Never replace text while the user is typing in the location bar.
                if not self.address_focus.contains_focus():
                    self.address.set_text('' if tab.uri == 'about:blank' else tab.uri)
                self.state_status.set_text(tab.state_label())
                secure = (tab.tls_verified or tab.ql_verified) and not tab.mixed_content and not tab.failed
                self.security.set_from_icon_name('channel-secure-symbolic' if secure else 'dialog-information-symbolic')
                self.security.set_tooltip_text(('Quantum Leap peer and response verified' if tab.ql_verified
                                               else 'TLS certificate verified') if secure
                                              else 'Not a verified secure connection')
                self.set_title(tab.title[:100] + (' — Feather (Private)' if self.private else ' — Feather'))
            self.count_status.set_label(f'{self.live_count()} live / {len(self.tabs)} tabs')
        finally:
            self.updating = False

    def focus_address(self):
        self.address.grab_focus()
        self.address.select_region(0, -1)

    def _address_changed(self, _entry):
        self.address_matches.clear()
        if self.closing or self.updating or not self.address_focus.contains_focus():
            return
        query = self.address.get_text().strip()
        if query:
            for record in self.store.history(query, limit=8):
                self.address_matches.append([record['uri']])

    def _address_match_selected(self, _completion, model, iterator):
        uri = model[iterator][0]
        self.updating = True
        try:
            self.address.set_text(uri)
        finally:
            self.updating = False
        self._address_activated(self.address)
        return True

    def _address_activated(self, _entry):
        try:
            uri = normalize_input(self.address.get_text())
        except ValueError as exc:
            self.notify_user(str(exc))
            return
        tab = self.current_tab() or self.new_tab()
        if tab:
            def navigate():
                tab.navigate(uri)
                if tab.view:
                    tab.view.grab_focus()
            self.guard_edits(tab, navigate)

    def guard_edits(self, tab, callback):
        if tab.dirty:
            confirm(self, 'Leave this page?', 'This tab has edits or submitted data. Unsaved page state may be lost.',
                    'Leave page', lambda yes: callback() if yes else None, destructive=True)
        else:
            callback()

    def _awake_changed(self, widget):
        if self.updating:
            return
        tab = self.current_tab()
        if tab:
            tab.keep_awake = widget.get_active()
            tab.update()
            self.schedule_save()

    def with_view(self, method):
        tab = self.current_tab()
        if tab and tab.view:
            def act():
                if tab.view is None:
                    return
                if method in ('go_back', 'go_forward'):
                    history = tab.view.get_back_forward_list()
                    item = history.get_back_item() if method == 'go_back' else history.get_forward_item()
                    if item:
                        tab.navigation.authorize_native(item.get_original_uri())
                getattr(tab.view, method)()
            if method in ('go_back', 'go_forward'):
                self.guard_edits(tab, act)
            else:
                act()

    def reload_or_stop(self):
        tab = self.current_tab()
        if tab and tab.view and tab.view.is_loading():
            tab.view.stop_loading()
        else:
            self.reload_page(False)

    def reload_page(self, bypass=False):
        tab = self.current_tab()
        if not tab:
            return
        def reload():
            tab.navigation.authorize_native(tab.uri)
            if tab.failed or tab.view is None:
                tab.navigate(tab.uri)
            elif bypass:
                tab.view.reload_bypass_cache()
            else:
                tab.view.reload()
        self.guard_edits(tab, reload)

    def close_current(self):
        tab = self.current_tab()
        if tab:
            self.tab_view.close_page(tab.page)

    def _close_page(self, _view, page):
        tab = self.tabs.get(page.get_child())
        if tab is None:
            return False
        def finish(yes):
            if self.closing:
                return
            if not yes:
                self.tab_view.close_page_finish(page, False)
                return
            self.closed_tabs.append({'uri': tab.uri, 'title': tab.title, 'keep_awake': tab.keep_awake})
            self.closed_tabs = self.closed_tabs[-20:]
            if tab.popup_parent:
                parent = next((t for t in self.tabs.values() if t.key == tab.popup_parent), None)
                if parent:
                    parent.popup_children = max(0, parent.popup_children - 1)
            for child in self.tabs.values():
                if child.popup_parent == tab.key:
                    child.popup_parent = None
            tab.dispose_view()
            self.tabs.pop(tab.container, None)
            self.tab_view.close_page_finish(page, True)
            if not self.tabs:
                self.new_tab()
            self.schedule_save()
            self.update_chrome()
        if tab.dirty:
            confirm(self, 'Close edited tab?', 'Unsaved page state will be lost. Reopening restores the address, not your edits.',
                    'Close tab', finish, destructive=True)
        else:
            finish(True)
        return True

    def reopen_tab(self):
        if self.closed_tabs:
            self.new_tab(**self.closed_tabs.pop())

    def defer_budget(self):
        if not self.budget_idle and not self.closing and not self.restoring:
            def run():
                self.budget_idle = 0
                self.enforce_budget()
                return False
            self.budget_idle = GLib.idle_add(run)

    def enforce_budget(self):
        if self.closing:
            return False
        if self.restoring:
            return True
        snapshots = [tab.snapshot() for tab in self.tabs.values()]
        keys = eviction_candidates(snapshots, self.settings.max_live_tabs, self.settings.idle_seconds,
                                   time.monotonic(), bool(self.downloads.active))
        slept = 0
        for tab in list(self.tabs.values()):
            if tab.key in keys:
                slept += tab.sleep()
        if slept:
            gc.collect()
        self.update_chrome()
        return True

    def sleep_background(self):
        count = sum(tab.sleep() for tab in list(self.tabs.values()))
        if count:
            gc.collect()
        self.notify_user(f'{count} tab(s) put to sleep. Active and protected tabs were kept.')
        self.update_chrome()

    def schedule_save(self):
        if self.private or self.closing or self.restoring or self.save_timer:
            return
        def save():
            self.save_timer = 0
            self.save_session()
            return False
        self.save_timer = GLib.timeout_add(500, save)

    def save_session(self):
        if self.private:
            return
        ordered = self.ordered_tabs()
        selected = self.current_tab()
        active = ordered.index(selected) if selected in ordered else 0
        records = [{'uri': t.uri, 'title': t.title, 'keep_awake': t.keep_awake} for t in ordered]
        try:
            self.store.save_session(records, active)
        except Exception as exc:
            self.notify_user(f'Session could not be saved: {exc}')

    def notify_user(self, message):
        if not self.closing:
            self.toast.add_toast(Adw.Toast(title=str(message)[:350], timeout=5))

    def show_find(self):
        self.find_box.set_visible(True)
        self.find_entry.grab_focus()

    def hide_find(self):
        self.find_box.set_visible(False)
        tab = self.current_tab()
        if tab and tab.view:
            tab.view.get_find_controller().search_finish()

    def find_text(self):
        tab = self.current_tab()
        if tab and tab.view:
            controller = tab.view.get_find_controller()
            text = self.find_entry.get_text()
            if text:
                controller.search(text, WebKit.FindOptions.CASE_INSENSITIVE | WebKit.FindOptions.WRAP_AROUND, 10000)
            else:
                controller.search_finish()

    def find_next(self, previous=False):
        tab = self.current_tab()
        if tab and tab.view:
            controller = tab.view.get_find_controller()
            (controller.search_previous if previous else controller.search_next)()

    def zoom(self, amount):
        tab = self.current_tab()
        if tab and tab.view:
            tab.zoom = 1.0 if amount == 0 else min(3.0, max(.5, tab.view.get_zoom_level() + amount))
            tab.view.set_zoom_level(tab.zoom)
            self.notify_user(f'Zoom: {tab.zoom:.0%}')

    def inspector(self):
        tab = self.current_tab()
        if tab and tab.view:
            if tab.inspector is None:
                tab.inspector = tab.view.get_inspector()
                def closed(*_):
                    tab.inspecting = False
                    tab.update()
                tab.inspector_signal = tab.inspector.connect('closed', closed)
            tab.inspecting = True
            tab.inspector.show()
            tab.update()

    def toggle_fullscreen(self):
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def print_page(self):
        tab = self.current_tab()
        if tab and tab.view:
            operation = WebKit.PrintOperation.new(tab.view)
            operation.connect('failed', lambda _op, error: self.notify_user('Printing failed: ' + str(error)))
            operation.run_dialog(self)

    def open_file(self):
        dialog = Gtk.FileChooserNative.new('Open local file', self, Gtk.FileChooserAction.OPEN, 'Open', 'Cancel')
        self.native_dialogs.add(dialog)
        def response(chooser, result):
            file = chooser.get_file() if result == Gtk.ResponseType.ACCEPT else None
            self.native_dialogs.discard(chooser)
            chooser.destroy()
            if file and not self.closing:
                self.new_tab(file.get_uri())
        dialog.connect('response', response)
        dialog.show()

    def bookmark(self):
        tab = self.current_tab()
        if tab and tab.uri != 'about:blank':
            added = self.store.toggle_bookmark(tab.uri, tab.title)
            self.notify_user('Bookmark added.' if added else 'Bookmark removed or address cannot be bookmarked.')

    def _aux(self, title, width=600, height=480):
        window = Gtk.Window(title=title, transient_for=self, default_width=width, default_height=height,
                            destroy_with_parent=True)
        self.aux_windows.append(window)
        window.connect('close-request', lambda w: self._aux_closed(w))
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(Gtk.HeaderBar())
        window.set_child(root)
        return window, root

    def _aux_closed(self, window):
        if window in self.aux_windows:
            self.aux_windows.remove(window)
        return False

    def library(self, bookmarks):
        window, root = self._aux('Bookmarks — Feather' if bookmarks else 'History — Feather')
        search = Gtk.SearchEntry(placeholder_text='Search titles and addresses')
        margin(search)
        root.append(search)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        scroll.set_child(rows)
        root.append(scroll)
        fetch = self.store.bookmarks if bookmarks else self.store.history
        def fill(*_):
            while child := rows.get_first_child():
                rows.remove(child)
            for record in fetch(search.get_text()):
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                box.append(Gtk.Label(label=record['title'] or record['uri'], xalign=0, ellipsize=3))
                address = Gtk.Label(label=record['uri'], xalign=0, ellipsize=3)
                address.add_css_class('dim-label')
                box.append(address)
                item = Gtk.Button(child=margin(box, 8))
                item.add_css_class('flat')
                item.connect('clicked', lambda _b, uri=record['uri']: self.new_tab(uri))
                rows.append(item)
        search.connect('search-changed', fill)
        fill()
        window.present()

    def resources(self):
        window, root = self._aux('Resources & tabs — Feather', 640, 500)
        usage = process_tree_usage(os.getpid())
        pss = usage['pss_bytes']
        memory = f'{pss / 1048576:.0f} MiB PSS' if pss is not None else f'{usage["rss_bytes"] / 1048576:.0f} MiB summed RSS'
        summary = Gtk.Label(label=f'{self.live_count()} live views · target {self.settings.max_live_tabs} · '
                                  f'{usage["processes"]} descendant processes\n{memory} (snapshot)',
                            xalign=0)
        root.append(margin(summary))
        note = Gtk.Label(label='This is a soft live-tab target, not a RAM ceiling. Protected tabs can exceed it.\n'
                               'PSS accounts for shared memory; summed RSS can double-count it.\n'
                               'Sleeping reloads a page and loses its JavaScript state. Keep live apps awake.',
                         wrap=True, xalign=0)
        root.append(margin(note))
        control = Gtk.Button(label='Sleep eligible background tabs')
        control.connect('clicked', lambda *_: self.sleep_background())
        root.append(margin(control))
        scroll = Gtk.ScrolledWindow(vexpand=True)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        margin(rows)
        for tab in self.ordered_tabs():
            row = Gtk.Box(spacing=8)
            label = Gtk.Label(label=f'{tab.title[:60]}\n{tab.state_label()}', xalign=0, hexpand=True, ellipsize=3)
            wake = Gtk.CheckButton(label='Keep awake', active=tab.keep_awake)
            def toggled(widget, t=tab):
                t.keep_awake = widget.get_active()
                t.update()
                self.schedule_save()
            wake.connect('toggled', toggled)
            row.append(label)
            row.append(wake)
            rows.append(row)
        scroll.set_child(rows)
        root.append(scroll)
        window.present()

    def preferences(self):
        window, root = self._aux('Preferences — Feather', 530, 390)
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        margin(form, 20)
        root.append(form)
        live = Gtk.SpinButton.new_with_range(1, 32, 1)
        live.set_value(self.settings.max_live_tabs)
        idle = Gtk.SpinButton.new_with_range(0, 1440, 1)
        idle.set_value(self.settings.idle_seconds // 60)
        for label, widget in (('Live-tab target (protected tabs are exempt)', live),
                              ('Sleep idle background tabs after minutes (0 = off)', idle)):
            row = Gtk.Box(spacing=10)
            row.append(Gtk.Label(label=label, xalign=0, hexpand=True, wrap=True))
            row.append(widget)
            form.append(row)
        restore = Gtk.CheckButton(label='Restore previous session with background tabs unloaded', active=self.settings.restore_session)
        history = Gtk.CheckButton(label='Keep local browsing history (maximum 2,000 addresses)', active=self.settings.save_history)
        itp = Gtk.CheckButton(label='WebKit tracking prevention', active=self.settings.tracking_prevention)
        autoplay = Gtk.CheckButton(label='Block automatic media playback', active=self.settings.block_autoplay)
        for widget in (restore, history, itp, autoplay):
            form.append(widget)
        save = Gtk.Button(label='Apply preferences')
        save.add_css_class('suggested-action')
        def apply(*_):
            settings = Settings(max_live_tabs=live.get_value_as_int(), idle_seconds=idle.get_value_as_int()*60,
                                restore_session=restore.get_active(), save_history=history.get_active(),
                                tracking_prevention=itp.get_active(), block_autoplay=autoplay.get_active())
            try:
                if not self.private:
                    settings.save(self.settings_path)
            except OSError as exc:
                self.notify_user('Preferences were not saved: ' + str(exc))
                return
            self.settings = settings
            self.engine.session.set_itp_enabled(settings.tracking_prevention)
            self.engine.policies = WebKit.WebsitePolicies(autoplay=WebKit.AutoplayPolicy.DENY
                                                         if settings.block_autoplay else WebKit.AutoplayPolicy.ALLOW)
            self.enforce_budget()
            self.notify_user('Preferences applied. Autoplay changes apply to newly created views. '
                             + ('Private settings are not saved.' if self.private else ''))
            window.close()
        save.connect('clicked', apply)
        form.append(save)
        window.present()

    def clear_history(self):
        def clear(yes):
            if yes:
                self.store.clear_history()
                self.address_matches.clear()
                self.notify_user('History cleared. Cookies, bookmarks and session tabs were not changed.')
        confirm(self, 'Clear browsing history?', 'Remove saved address/title history only. This does not clear cookies, '
                'bookmarks, session tabs, caches or downloaded files.', 'Clear history', clear, destructive=True)

    def confirm_external(self, uri):
        def launch(yes):
            if yes:
                try:
                    Gio.AppInfo.launch_default_for_uri(uri, None)
                except GLib.Error as exc:
                    self.notify_user(str(exc))
        confirm(self, 'Open another application?', uri[:500] + '\n\nThis will leave Feather.', 'Open application', launch)

    def about(self):
        dialog = Adw.MessageDialog(transient_for=self, heading='Feather 0.1.0',
                                  body='Native GTK + system WebKit. No Electron, sync service or extension store.\n\n'
                                       'This first build is not a Firefox feature-equivalent replacement. '
                                       'Camera/mic/location permissions, password saving and DRM playback are not provided. '
                                       'Keep Fedora’s WebKit packages updated.\n\n'
                                       'Source code, tests and limitations are included in the installation folder.')
        dialog.add_response('close', 'Close')
        dialog.present()

    def _close_request(self, _window):
        if self.closing:
            return False
        edited = sum(tab.dirty for tab in self.tabs.values())
        active = self.downloads.active
        if edited or active:
            body = f'{edited} edited tab(s) and {active} active download(s). Closing may lose unsaved data and cancel downloads.'
            def finish(yes):
                if yes:
                    self.shutdown()
                    self.close()
            confirm(self, 'Close Feather?', body, 'Close browser', finish, destructive=True)
            return True
        self.shutdown()
        return False

    def shutdown(self):
        if self.shutdown_done:
            return
        self.save_session()
        self.closing = True
        self.shutdown_done = True
        if self.kairo_panel:
            self.kairo_panel.shutdown()
        for name in ('timer', 'save_timer', 'budget_idle', 'chrome_idle'):
            source = getattr(self, name, 0)
            if source:
                GLib.source_remove(source)
                setattr(self, name, 0)
        self.address.set_completion(None)
        self.downloads.shutdown()
        for dialog in list(self.native_dialogs):
            dialog.destroy()
        self.native_dialogs.clear()
        for window in list(self.aux_windows):
            window.destroy()
        self.aux_windows.clear()
        for tab in self.tabs.values():
            tab.dispose_view()
