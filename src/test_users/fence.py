"""Keeps a throwaway app inside its fence: loaded first in its Python, it refuses calls to the rest of the family.

Apps look for the Hub, Faustus and the local models at well-known addresses when nobody tells them otherwise, so
taking the variables away is not enough. On this machine and the local network only the app's own port and the
temporary ports (32768 and up) answer; the internet stays open. ``fence.cjs`` does the same for Node.
"""
import ipaddress
import os
import socket


def refused(host, port, own):
    if not isinstance(port, int) or port in own or port >= 32768 or port in (0, 53):
        return False
    name = str(host or "").split("%")[0].lower()
    if name in ("localhost", ""):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name.endswith((".local", ".lan", ".localhost"))
    return address.is_loopback or address.is_private or address.is_link_local or address.is_unspecified


def install():
    own = {int(port) for port in os.environ.get("TEST_USERS_PORTS", "").split(",") if port.isdigit()}
    if not own or getattr(socket.socket, "_fenced", False):
        return

    class Fenced(socket.socket):
        _fenced = True

        def connect(self, address):
            if self.family in (socket.AF_INET, socket.AF_INET6) and refused(address[0], address[1], own):
                raise ConnectionRefusedError(111, "Outside the fence of this test instance")
            return super().connect(address)

        def connect_ex(self, address):
            if self.family in (socket.AF_INET, socket.AF_INET6) and refused(address[0], address[1], own):
                return 111
            return super().connect_ex(address)

    socket.socket = Fenced


install()
