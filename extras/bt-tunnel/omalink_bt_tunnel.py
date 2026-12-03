#!/usr/bin/env python3
"""OmaLink Bluetooth tunnel (+ Wi-Fi Direct beacon).

Lets the OmaLink Android app reach the bridge over Bluetooth RFCOMM when the
Wi-Fi network isolates clients (no LAN route between phone and PC).

The phone opens ONE RFCOMM link and multiplexes every HTTP/WebSocket
connection of the app over it. Each logical stream is forwarded unchanged to
the local bridge (127.0.0.1:<port>), so TLS, certificate pinning and bearer
token auth stay end-to-end between the app and the bridge — this tunnel only
moves opaque bytes.

Frame format (big endian), identical in BtTunnel.kt:
    u8  type      1 = OPEN, 2 = DATA, 3 = CLOSE
    u32 stream id
    u32 payload length
    ... payload (DATA only)

The phone must be bonded with this PC (normal Bluetooth pairing); BlueZ then
requires an authenticated + encrypted link for this profile.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import socket
import ssl
import subprocess
import time
import struct
import sys
import threading

SERVICE_UUID = "8c3f0a8e-6d2b-4b1e-9f4a-0b7e5c2d1a01"  # must match BtTunnel.kt
RFCOMM_CHANNEL = 22  # fixed so the phone can fall back to a direct channel connect
PROFILE_PATH = "/io/github/omalink/bt_tunnel"

BEACON_PORT = 47843  # Wi-Fi Direct discovery beacon (UDP), must match bridge_client.dart
T_OPEN, T_DATA, T_CLOSE = 1, 2, 3
HDR = struct.Struct(">BII")
CHUNK = 16 * 1024
MAX_FRAME = 1024 * 1024

log = logging.getLogger("omalink-bt-tunnel")


class Link:
    """One RFCOMM link from a phone, carrying many multiplexed TCP streams."""

    def __init__(self, fd: int, device: str, port: int) -> None:
        # BlueZ hands the RFCOMM socket over in non-blocking mode; this class
        # uses plain blocking reads/writes in its own threads.
        os.set_blocking(fd, True)
        self.fd = fd
        self.device = device
        self.port = port
        self._wlock = threading.Lock()
        self._streams: dict[int, socket.socket] = {}
        self._slock = threading.Lock()

    # ---- link I/O -------------------------------------------------------
    def send(self, ftype: int, sid: int, payload: bytes = b"") -> None:
        data = memoryview(HDR.pack(ftype, sid, len(payload)) + payload)
        with self._wlock:
            while data:
                n = os.write(self.fd, data)
                data = data[n:]

    def _read_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = os.read(self.fd, n - len(buf))
            if not chunk:
                raise EOFError("link closed")
            buf += chunk
        return bytes(buf)

    def run(self) -> None:
        log.info("phone connected: %s", self.device)
        try:
            while True:
                ftype, sid, length = HDR.unpack(self._read_exact(HDR.size))
                if length > MAX_FRAME:
                    raise ValueError(f"frame too large ({length} bytes)")
                payload = self._read_exact(length) if length else b""
                if ftype == T_OPEN:
                    self._open(sid)
                elif ftype == T_DATA:
                    sock = self._streams.get(sid)
                    if sock is not None:
                        try:
                            sock.sendall(payload)
                        except OSError:
                            self._close(sid, notify=True)
                elif ftype == T_CLOSE:
                    self._close(sid, notify=False)
        except (EOFError, OSError, ValueError) as exc:
            log.info("phone disconnected: %s (%s)", self.device, exc)
        finally:
            with self._slock:
                streams = list(self._streams.values())
                self._streams.clear()
            for sock in streams:
                _hard_close(sock)
            try:
                os.close(self.fd)
            except OSError:
                pass

    # ---- streams --------------------------------------------------------
    def _open(self, sid: int) -> None:
        try:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            log.warning("bridge not reachable on 127.0.0.1:%d: %s", self.port, exc)
            self._safe_send(T_CLOSE, sid)
            return
        with self._slock:
            self._streams[sid] = sock
        threading.Thread(target=self._pump, args=(sid, sock), daemon=True).start()

    def _pump(self, sid: int, sock: socket.socket) -> None:
        """Bridge -> phone."""
        try:
            while True:
                data = sock.recv(CHUNK)
                if not data:
                    break
                self.send(T_DATA, sid, data)
        except OSError:
            pass
        finally:
            with self._slock:
                still_open = self._streams.pop(sid, None) is not None
            if still_open:
                self._safe_send(T_CLOSE, sid)
            _hard_close(sock)

    def _close(self, sid: int, notify: bool) -> None:
        with self._slock:
            sock = self._streams.pop(sid, None)
        if sock is not None:
            _hard_close(sock)
        if notify:
            self._safe_send(T_CLOSE, sid)

    def _safe_send(self, ftype: int, sid: int) -> None:
        try:
            self.send(ftype, sid)
        except OSError:
            pass


def _hard_close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


# ---------------------------------------------------------------------------
# Wi-Fi Direct beacon
# ---------------------------------------------------------------------------
# When the PC is on a Wi-Fi Direct link with the phone (e.g. connected from
# Kerma / NetworkManager), the phone is usually the group owner and hands the
# PC a random 192.168.49.x address it has no API to look up. Broadcasting a
# small beacon on every p2p-* interface lets the app find the bridge there.


def cert_fingerprint(path: str) -> str:
    try:
        with open(path, encoding="ascii") as f:
            der = ssl.PEM_cert_to_DER_cert(f.read())
        return hashlib.sha256(der).hexdigest()
    except (OSError, ValueError):
        return ""


def p2p_broadcasts() -> list[tuple[str, str]]:
    """(interface, broadcast address) for every IPv4 address on a p2p-* interface."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
        links = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    result = []
    for link in links:
        name = link.get("ifname", "")
        if not name.startswith("p2p-"):
            continue
        for a in link.get("addr_info", []):
            bcast = a.get("broadcast")
            if a.get("family") == "inet" and bcast:
                result.append((name, bcast))
    return result


def beacon_loop(port: int, cert_path: str, interval: float = 2.0) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    announced: set[str] = set()
    while True:
        payload = json.dumps({"omalink": 1, "port": port, "fp": cert_fingerprint(cert_path)}).encode()
        current = p2p_broadcasts()
        for name, bcast in current:
            try:
                sock.sendto(payload, (bcast, BEACON_PORT))
                if name not in announced:
                    log.info("Wi-Fi Direct link %s up — announcing bridge on %s:%d", name, bcast, BEACON_PORT)
            except OSError as exc:
                log.debug("beacon on %s failed: %s", name, exc)
        announced = {name for name, _ in current}
        time.sleep(interval)


# ---------------------------------------------------------------------------
# BlueZ profile registration (needs python-gobject)
# ---------------------------------------------------------------------------

INTROSPECTION = """
<node>
  <interface name="org.bluez.Profile1">
    <method name="Release"/>
    <method name="NewConnection">
      <arg type="o" name="device" direction="in"/>
      <arg type="h" name="fd" direction="in"/>
      <arg type="a{sv}" name="fd_properties" direction="in"/>
    </method>
    <method name="RequestDisconnection">
      <arg type="o" name="device" direction="in"/>
    </method>
  </interface>
</node>
"""


def serve(port: int) -> int:
    try:
        from gi.repository import Gio, GLib  # type: ignore
    except ImportError:
        log.error("python-gobject is missing: sudo pacman -S python-gobject")
        return 1

    test_addr = os.environ.get("OMALINK_BT_TEST_BUS")  # private bus for the D-Bus test only
    if test_addr:
        bus = Gio.DBusConnection.new_for_address_sync(
            test_addr,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None,
        )
    else:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    iface = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION).interfaces[0]

    def on_call(_conn, _sender, _path, _iface, method, params, invocation):
        if method == "NewConnection":
            device, fd_index, _props = params.unpack()
            fd = invocation.get_message().get_unix_fd_list().get(fd_index)
            threading.Thread(target=Link(fd, device, port).run, daemon=True).start()
        invocation.return_value(None)

    bus.register_object(PROFILE_PATH, iface, on_call, None, None)

    def register(*_args) -> None:
        opts = {
            "Name": GLib.Variant("s", "OmaLink"),
            "Role": GLib.Variant("s", "server"),
            "RequireAuthentication": GLib.Variant("b", True),
            "RequireAuthorization": GLib.Variant("b", False),
            "Channel": GLib.Variant("q", RFCOMM_CHANNEL),
        }
        try:
            bus.call_sync(
                "org.bluez", "/org/bluez", "org.bluez.ProfileManager1", "RegisterProfile",
                GLib.Variant("(osa{sv})", (PROFILE_PATH, SERVICE_UUID, opts)),
                None, Gio.DBusCallFlags.NONE, -1, None,
            )
            log.info("RFCOMM service registered (UUID %s, channel %d), forwarding to 127.0.0.1:%d",
                     SERVICE_UUID, RFCOMM_CHANNEL, port)
        except GLib.Error as exc:
            if "AlreadyExists" in str(exc):
                return
            log.error("RegisterProfile failed: %s", exc.message)

    def lost(*_args) -> None:
        log.warning("bluetoothd is not running — waiting for it")

    # (re)register whenever bluetoothd appears, e.g. after a restart
    Gio.bus_watch_name_on_connection(bus, "org.bluez", Gio.BusNameWatcherFlags.NONE, register, lost)
    loop = GLib.MainLoop()
    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="OmaLink Bluetooth RFCOMM tunnel to the local bridge")
    ap.add_argument("--port", type=int, default=7842, help="local bridge port (default 7842)")
    ap.add_argument("--no-p2p-beacon", action="store_true", help="don't announce the bridge on Wi-Fi Direct links")
    ap.add_argument("--cert", default=os.path.expanduser("~/.config/omalink/cert.pem"), help="bridge TLS certificate")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    if not args.no_p2p_beacon:
        threading.Thread(target=beacon_loop, args=(args.port, args.cert), daemon=True).start()
    return serve(args.port)


if __name__ == "__main__":
    sys.exit(main())
