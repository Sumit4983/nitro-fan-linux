"""System tray icon over D-Bus (StatusNotifierItem and dbusmenu), because GTK 4 has none."""
from gi.repository import Gio, GLib

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM_PATH, MENU_PATH = "/StatusNotifierItem", "/MenuBar"

ITEM_XML = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/>
<property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/>
<property name="ItemIsMenu" type="b" access="read"/>
<property name="Menu" type="o" access="read"/>
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
</interface></node>"""

MENU_XML = """<node><interface name="com.canonical.dbusmenu">
<property name="Version" type="u" access="read"/>
<property name="TextDirection" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconThemePath" type="as" access="read"/>
<method name="GetLayout"><arg type="i" direction="in"/><arg type="i" direction="in"/>
<arg type="as" direction="in"/><arg type="u" direction="out"/>
<arg type="(ia{sv}av)" direction="out"/></method>
<method name="GetGroupProperties"><arg type="ai" direction="in"/><arg type="as" direction="in"/>
<arg type="a(ia{sv})" direction="out"/></method>
<method name="GetProperty"><arg type="i" direction="in"/><arg type="s" direction="in"/>
<arg type="v" direction="out"/></method>
<method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/>
<arg type="v" direction="in"/><arg type="u" direction="in"/></method>
<method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
<method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
<method name="AboutToShowGroup"><arg type="ai" direction="in"/><arg type="ai" direction="out"/>
<arg type="ai" direction="out"/></method>
</interface></node>"""


class Tray:
    def __init__(self, connection, app_id, title, entries):
        """entries: (label, callback) pairs. The first is also what activating the icon does."""
        self.entries = dict(enumerate(entries, start=1))
        self.item = {
            "Category": GLib.Variant("s", "Hardware"), "Id": GLib.Variant("s", app_id),
            "Title": GLib.Variant("s", title), "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", app_id), "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH)}
        self.menu = {
            "Version": GLib.Variant("u", 3), "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"), "IconThemePath": GLib.Variant("as", [])}
        for path, xml, call, values in ((ITEM_PATH, ITEM_XML, self.on_item, self.item),
                                        (MENU_PATH, MENU_XML, self.on_menu, self.menu)):
            connection.register_object(
                path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0], call,
                lambda _c, _s, _p, _i, name, values=values: values.get(name), None)
        # also runs when the desktop shell restarts
        Gio.bus_watch_name_on_connection(
            connection, WATCHER, Gio.BusNameWatcherFlags.NONE, self.on_watcher, None)

    def on_watcher(self, connection, _name, _owner):
        connection.call(
            WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (ITEM_PATH,)), None, Gio.DBusCallFlags.NONE, -1, None, None)

    def on_item(self, _c, _s, _p, _i, method, _params, invocation):
        invocation.return_value(None)
        if method == "Activate":
            self.run(1)

    def run(self, number):
        if number in self.entries:
            # after the D-Bus reply, since Quit ends the connection
            def invoke():
                self.entries[number][1]()
                return False
            GLib.idle_add(invoke)

    def properties(self, number):
        if number in self.entries:
            return {"label": GLib.Variant("s", self.entries[number][0])}
        return {"children-display": GLib.Variant("s", "submenu")}

    def on_menu(self, _c, _s, _p, _i, method, params, invocation):
        args = params.unpack()
        reply = None
        if method == "GetLayout":
            parent = args[0]
            children = [] if parent else [
                GLib.Variant("(ia{sv}av)", (n, self.properties(n), [])) for n in self.entries]
            reply = GLib.Variant("(u(ia{sv}av))", (1, (parent, self.properties(parent), children)))
        elif method == "GetGroupProperties":
            numbers = args[0] or [0, *self.entries]
            reply = GLib.Variant("(a(ia{sv}))", ([(n, self.properties(n)) for n in numbers],))
        elif method == "GetProperty":
            props = self.properties(args[0])
            if args[1] not in props:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.InvalidArgs",
                    f"Unknown property {args[1]!r} for item {args[0]}")
                return
            reply = GLib.Variant("(v)", (props[args[1]],))
        elif method == "AboutToShow":
            reply = GLib.Variant("(b)", (False,))
        elif method == "AboutToShowGroup":
            reply = GLib.Variant("(aiai)", ([], []))
        elif method == "EventGroup":
            reply = GLib.Variant("(ai)", ([],))
        invocation.return_value(reply)
        events = [args] if method == "Event" else args[0] if method == "EventGroup" else []
        for number, event, *_ in events:
            if event == "clicked":
                self.run(number)
