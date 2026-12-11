"""Single-instance desktop application; profile I/O begins only in the primary process."""
import sys
from pathlib import Path
from .engine import Engine  # Establish GI versions before importing any widgets.
from gi.repository import Adw, Gio
from .cli import ProfileLock, application_id, apply_modes
from .core import Settings, normalize_input
from .store import Store
from .window import BrowserWindow


class BrowserApplication(Adw.Application):
    def __init__(self, options, paths):
        super().__init__(application_id=application_id(paths, options.private),
                         flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.options, self.paths = options, paths
        self.window = self.engine = self.store = self.lock = None
        self.exit_code = 0

    def _get_window(self, restore=True):
        if self.window is not None:
            return self.window
        try:
            settings = apply_modes(Settings.load(self.paths.settings), self.options)
            if not self.options.private:
                self.lock = ProfileLock(self.paths.data)
                self.lock.acquire()
            self.store = Store(None if self.options.private else self.paths.data/'browser.sqlite3')
            self.engine = Engine(self.paths.data, self.paths.cache, settings,
                                 private=self.options.private, software=self.options.software_rendering,
                                 ql_config=(Path(self.options.ql_config).expanduser()
                                            if self.options.ql_config else self.paths.settings.with_name('ql.json')))
            self.window = BrowserWindow(self, self.engine, self.store, settings,
                                         self.paths.settings, private=self.options.private)
            if restore and settings.restore_session and not self.options.fresh and not self.options.private:
                self.window.restore()
            return self.window
        except Exception as exc:
            print(f'Feather could not start: {exc}\nYour existing profile was not reset. '
                  'Run feather --check for dependency diagnostics.', file=sys.stderr)
            self.exit_code = 1
            self.quit()
            return None

    def do_activate(self):
        window = self._get_window()
        if window is not None:
            if not window.tabs:
                window.new_tab()
            window.present()

    def do_open(self, files, *_details):
        # The primary process receives normalized Gio.File URI arguments, not
        # arbitrary commands. Revalidate on this side of the IPC boundary.
        window = self._get_window(restore=True)
        if window is None:
            return
        for file in files:
            try:
                uri = normalize_input(file.get_uri())
            except ValueError as exc:
                window.notify_user(str(exc))
                continue
            window.new_tab(uri)
        if not window.tabs:
            window.new_tab()
        window.present()

    def do_shutdown(self):
        try:
            if self.window is not None:
                self.window.shutdown()
        finally:
            if self.engine is not None:
                self.engine.close()
            if self.store is not None:
                self.store.close()
            if self.lock is not None:
                self.lock.close()
            Adw.Application.do_shutdown(self)
