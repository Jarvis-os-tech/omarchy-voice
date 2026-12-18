"""Small local UI for requests and exact-plan approval."""
from datetime import datetime
import json

from linux import ActionError


def summary(data, spec):
    expires = datetime.fromtimestamp(data['deadlineMs'] / 1000).strftime('%H:%M:%S')
    details = [f"Target: {json.dumps(data['target']['id'])}"]
    if data['parameters']:
        details.append('Parameters: ' + json.dumps(data['parameters'], sort_keys=True))
    for condition in data['preconditions']:
        details.append(f"{condition['field']}: {json.dumps(condition['equals'])}")
    details.append(f"Risk R{spec.risk}   ·   Expires at {expires}   ·   One use")
    return '\n'.join(details)


def _gtk():
    try:
        import gi
        gi.require_version('Gtk', '3.0')
        from gi.repository import GLib, Gtk
        ready, _ = Gtk.init_check()
        if not ready:
            raise RuntimeError
        return Gtk, GLib
    except (ImportError, ValueError, RuntimeError):
        raise ActionError('palette_unavailable') from None


def prompt():
    Gtk, _ = _gtk()
    dialog = Gtk.Dialog(title='Ask OMA')
    dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    dialog.add_button('Review', Gtk.ResponseType.ACCEPT)
    dialog.set_default_response(Gtk.ResponseType.ACCEPT)
    dialog.set_modal(True)
    box = dialog.get_content_area()
    box.set_border_width(18)
    box.set_spacing(12)
    box.pack_start(Gtk.Label(label='Describe one desktop action.'), False, False, 0)
    entry = Gtk.Entry()
    entry.set_width_chars(42)
    entry.set_placeholder_text('Open an app or set volume to 35%')
    entry.set_max_length(512)
    entry.set_activates_default(True)
    box.pack_start(entry, False, False, 0)
    dialog.show_all()
    entry.grab_focus()
    response = dialog.run()
    text = entry.get_text().strip() if response == Gtk.ResponseType.ACCEPT else None
    display = dialog.get_display()
    dialog.destroy()
    display.sync()
    return text or None


def confirm(data, spec, disconnected=None):
    Gtk, GLib = _gtk()
    dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION, text=spec.description)
    dialog.set_title('Review OMA request')
    dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    dialog.add_button('Approve action', Gtk.ResponseType.ACCEPT)
    dialog.set_default_response(Gtk.ResponseType.CANCEL)
    dialog.set_modal(True)
    dialog.format_secondary_text(summary(data, spec))
    dialog.show_all()

    def expired():
        return (GLib.get_real_time() // 1000 >= data['deadlineMs'] or
                (disconnected is not None and disconnected()))

    def poll():
        if expired():
            dialog.response(Gtk.ResponseType.CANCEL)
        return True

    timer = GLib.timeout_add(100, poll)
    try:
        return dialog.run() == Gtk.ResponseType.ACCEPT and not expired()
    finally:
        GLib.source_remove(timer)
        display = dialog.get_display()
        dialog.destroy()
        display.sync()


def report(message):
    Gtk, _ = _gtk()
    dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.OK, text='OMA result')
    dialog.set_modal(True)
    dialog.format_secondary_text(message)
    dialog.run()
    dialog.destroy()
