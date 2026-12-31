import unittest
from unittest.mock import patch

from gi.repository import GLib

from nitrofan.tray import ITEM_PATH, MENU_PATH, Tray


class _FakeConnection:
    def __init__(self):
        self.registered = {}

    def register_object(self, path, _iface, method_cb, get_prop_cb, set_prop_cb):
        self.registered[path] = (method_cb, get_prop_cb, set_prop_cb)


class _FakeInvocation:
    def __init__(self):
        self.value = None
        self.dbus_error = None

    def return_value(self, value):
        self.value = value

    def return_dbus_error(self, name, message):
        self.dbus_error = (name, message)


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.conn = _FakeConnection()
        self.called = []
        with patch("nitrofan.tray.Gio.bus_watch_name_on_connection"):
            self.tray = Tray(
                self.conn,
                "io.github.sumit4983.NitroFan",
                "Nitro Fan",
                (("Open Nitro Fan", lambda: self.called.append("open")),),
            )

    def test_unknown_property_does_not_raise_keyerror(self):
        for path in (ITEM_PATH, MENU_PATH):
            get_prop = self.conn.registered[path][1]
            self.assertIsNone(get_prop(None, None, path, None, "DoesNotExist"))

    def test_run_ignores_unknown_entry_and_returns_false(self):
        callbacks = []
        with patch("nitrofan.tray.GLib.idle_add", side_effect=callbacks.append):
            self.tray.run(99)
            self.assertEqual(callbacks, [])
            self.tray.run(1)
        self.assertEqual(len(callbacks), 1)
        result = callbacks[0]()
        self.assertIs(result, False)
        self.assertEqual(self.called, ["open"])

    def test_get_property_returns_label_for_known_entry(self):
        invocation = _FakeInvocation()
        params = GLib.Variant("(is)", (1, "label"))
        self.tray.on_menu(None, None, MENU_PATH, None, "GetProperty", params, invocation)
        self.assertIsNone(invocation.dbus_error)
        self.assertEqual(invocation.value.unpack(), ("Open Nitro Fan",))

    def test_get_property_unknown_returns_dbus_error(self):
        invocation = _FakeInvocation()
        params = GLib.Variant("(is)", (1, "nonexistent"))
        self.tray.on_menu(None, None, MENU_PATH, None, "GetProperty", params, invocation)
        self.assertIsNone(invocation.value)
        self.assertIsNotNone(invocation.dbus_error)
        self.assertEqual(invocation.dbus_error[0], "org.freedesktop.DBus.Error.InvalidArgs")


if __name__ == "__main__":
    unittest.main()
