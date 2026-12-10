"""Small native UI helpers shared by the main window and downloads."""
from gi.repository import Gtk, Adw


def button(icon, tooltip, callback):
    obj = Gtk.Button(icon_name=icon, tooltip_text=tooltip)
    obj.connect('clicked', lambda *_: callback())
    return obj


def margin(widget, value=12):
    for side in ('top', 'bottom', 'start', 'end'):
        getattr(widget, 'set_margin_' + side)(value)
    return widget


def confirm(parent, heading, body, action, callback, destructive=False):
    dialog = Adw.MessageDialog(transient_for=parent, heading=heading, body=body)
    dialog.add_response('cancel', 'Cancel')
    dialog.add_response('accept', action)
    dialog.set_default_response('cancel')
    dialog.set_close_response('cancel')
    if destructive:
        dialog.set_response_appearance('accept', Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.connect('response', lambda _d, response: callback(response == 'accept'))
    dialog.present()
    return dialog
