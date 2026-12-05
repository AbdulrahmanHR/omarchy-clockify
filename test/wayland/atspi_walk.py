"""Walk every node of one app's AT-SPI tree and report where a secret is readable.

Usage: python3 -I atspi_walk.py <app-name-substring> <label=secret>...
Prints one `NODE` line per node and `LEAK <label> <path> <where>` for every place a
secret appears in a name, description, text, value or attribute, then
`RESULT leaks=<n> nodes=<n>`. Never prints a secret itself.
"""
import sys

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402


def attr(fn, *args):
    try:
        return fn(*args)
    except Exception:
        return None


def main():
    app_name = sys.argv[1]
    secrets = [a.split("=", 1) for a in sys.argv[2:]]
    Atspi.init()
    desktop = Atspi.get_desktop(0)
    app = None
    for i in range(desktop.get_child_count()):
        child = attr(desktop.get_child_at_index, i)
        if child is not None and app_name in (attr(child.get_name) or ""):
            app = child
    if app is None:
        print("RESULT no-app; apps=%s" % [attr(desktop.get_child_at_index, i).get_name() for i in range(desktop.get_child_count())])
        return 3
    leaks = 0
    nodes = 0
    stack = [(app, "app")]
    while stack:
        node, path = stack.pop()
        nodes += 1
        fields = {"name": attr(node.get_name), "description": attr(node.get_description)}
        text_len = None
        try:
            ti = node.get_text_iface()
        except Exception:
            ti = None
        if ti is not None:
            text_len = attr(ti.get_character_count)
            fields["text"] = attr(Atspi.Text.get_text, ti, 0, -1 if not text_len else text_len)
        try:
            vi = node.get_value_iface()
        except Exception:
            vi = None
        if vi is not None:
            fields["value"] = str(attr(Atspi.Value.get_current_value, vi))
        try:
            attrs = node.get_attributes() or {}
        except Exception:
            attrs = {}
        for k, v in dict(attrs).items():
            fields["attr:" + k] = v
        role = attr(node.get_role_name)
        print("NODE %s role=%s textIface=%s chars=%s" % (path, role, ti is not None, text_len))
        for k, v in fields.items():
            for label, secret in secrets:
                if v and secret in str(v):
                    leaks += 1
                    print("LEAK %s %s %s role=%s" % (label, path, k, role))
        n = attr(node.get_child_count) or 0
        for i in range(n):
            c = attr(node.get_child_at_index, i)
            if c is not None:
                stack.append((c, "%s/%d" % (path, i)))
    print("RESULT leaks=%d nodes=%d" % (leaks, nodes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
