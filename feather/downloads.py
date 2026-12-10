"""User-approved file destinations, visible progress; never execute downloads."""
from dataclasses import dataclass, field
from pathlib import Path
from gi.repository import Gtk, Gio, GLib
from .core import safe_filename
from .ui import button, margin


@dataclass
class DownloadItem:
    download: object
    label: object
    progress: object
    cancel: object
    name: str = 'Preparing download…'
    path: str = ''
    done: bool = False
    failed: bool = False
    chooser: object = None
    handlers: list = field(default_factory=list)


class Downloads:
    def __init__(self, parent, session):
        self.parent = parent
        self.session = session
        self.items = []
        self.dialog = None
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        margin(self.content)
        self.signal = session.connect('download-started', self.started)

    @property
    def active(self):
        return sum(not item.done for item in self.items)

    def show(self):
        if self.dialog is None:
            self.dialog = Gtk.Window(title='Downloads — Feather', transient_for=self.parent,
                                     default_width=520, default_height=360, hide_on_close=True)
            scroll = Gtk.ScrolledWindow(vexpand=True)
            scroll.set_child(self.content)
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            header = Gtk.HeaderBar()
            header.pack_start(button('folder-download-symbolic', 'Open Downloads folder', self.open_folder))
            root.append(header)
            root.append(scroll)
            self.dialog.set_child(root)
        self.dialog.present()

    def open_folder(self):
        folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or str(Path.home()/'Downloads')
        Path(folder).mkdir(parents=True, exist_ok=True)
        try:
            Gio.AppInfo.launch_default_for_uri(Path(folder).as_uri(), None)
        except GLib.Error as exc:
            self.parent.notify_user(str(exc))

    def started(self, _session, download):
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        label = Gtk.Label(label='Preparing download…', xalign=0, ellipsize=3)
        progress = Gtk.ProgressBar()
        top = Gtk.Box(spacing=8)
        label.set_hexpand(True)
        cancel = Gtk.Button(icon_name='process-stop-symbolic', tooltip_text='Cancel download')
        top.append(label)
        top.append(cancel)
        row.append(top)
        row.append(progress)
        self.content.append(row)
        item = DownloadItem(download, label, progress, cancel)
        cancel.connect('clicked', lambda *_: item.download.cancel() if item.download is not None else None)
        self.items.append(item)
        download.set_allow_overwrite(False)
        item.handlers = [download.connect(name, callback, item) for name, callback in (
            ('decide-destination', self.choose), ('notify::estimated-progress', self.progress_changed),
            ('failed', self.failed), ('finished', self.finished))]
        self.parent.update_chrome()
        self.parent.notify_user('Choose where to save the download.')
        self.show()

    def choose(self, download, suggested, item):
        if self.parent.closing:
            download.cancel()
            return True
        item.name = safe_filename(suggested)
        item.label.set_text(item.name)
        chooser = Gtk.FileChooserNative.new('Save download', self.parent, Gtk.FileChooserAction.SAVE,
                                            'Save', 'Cancel')
        item.chooser = chooser
        chooser.set_current_name(item.name)
        folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if folder and Path(folder).is_dir():
            chooser.set_current_folder(Gio.File.new_for_path(folder))

        def response(dialog, response_id):
            file = dialog.get_file() if response_id == Gtk.ResponseType.ACCEPT else None
            dialog.destroy()
            item.chooser = None
            if item.done:
                return
            if file is None or file.get_path() is None:
                download.cancel()
                return
            path = Path(file.get_path())
            if path.exists():
                self.parent.notify_user('File exists. Download cancelled to avoid overwriting it; choose a new name.')
                download.cancel()
                return
            item.path = str(path)
            download.set_destination(str(path))
        chooser.connect('response', response)
        chooser.show()
        return True

    def progress_changed(self, download, _param, item):
        if not item.done:
            fraction = download.get_estimated_progress()
            item.progress.set_fraction(fraction)
            item.label.set_text(f'{item.name} — {fraction:.0%}')

    def failed(self, _download, error, item):
        item.failed = True
        item.label.set_text(f'{item.name} — cancelled or failed')
        item.label.set_tooltip_text(str(error))

    def finished(self, _download, item):
        item.done = True
        item.cancel.set_sensitive(False)
        if item.chooser is not None:
            item.chooser.destroy()
            item.chooser = None
        if not item.failed:
            item.progress.set_fraction(1)
            item.label.set_text(f'{item.name} — saved')
            item.label.set_tooltip_text(item.path)
            self.parent.notify_user('Download saved. Files are never opened automatically.')
        self.parent.update_chrome()
        # Release callbacks and the source WebView reference after signal emission.
        def release():
            if item.download is not None:
                for handler in item.handlers:
                    item.download.disconnect(handler)
                item.handlers.clear()
                item.download = None
            return False
        GLib.idle_add(release)
        # Bounded in-process history. Download files themselves are never deleted.
        if len(self.items) > 100:
            old = next((x for x in self.items[:-1] if x.done), None)
            if old:
                row = old.progress.get_parent()
                self.content.remove(row)
                self.items.remove(old)

    def shutdown(self):
        self.session.disconnect(self.signal)
        for item in self.items:
            if not item.done:
                item.download.cancel()
            if item.chooser:
                item.chooser.destroy()
        if self.dialog:
            self.dialog.destroy()
