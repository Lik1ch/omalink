"""Tests the tunnel's multiplexing with a socketpair standing in for RFCOMM.

    python3 extras/bt-tunnel/test_bt_tunnel.py
"""

import os
import socket
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import omalink_bt_tunnel as t  # noqa: E402


class FakePhone:
    """Plays the Android side of the protocol over one end of a socketpair."""

    def __init__(self, sock):
        self.sock = sock
        self.frames = []
        self.cv = threading.Condition()
        threading.Thread(target=self._reader, daemon=True).start()

    def send(self, ftype, sid, payload=b""):
        self.sock.sendall(t.HDR.pack(ftype, sid, len(payload)) + payload)

    def _read_exact(self, n):
        buf = b""
        while len(buf) < n:
            c = self.sock.recv(n - len(buf))
            if not c:
                raise EOFError
            buf += c
        return buf

    def _reader(self):
        try:
            while True:
                ftype, sid, ln = t.HDR.unpack(self._read_exact(t.HDR.size))
                payload = self._read_exact(ln) if ln else b""
                with self.cv:
                    self.frames.append((ftype, sid, payload))
                    self.cv.notify_all()
        except (EOFError, OSError):
            pass

    def data_for(self, sid, want, timeout=5):
        deadline = time.time() + timeout
        with self.cv:
            while True:
                got = b"".join(p for f, s, p in self.frames if f == t.T_DATA and s == sid)
                if len(got) >= want or time.time() > deadline:
                    return got
                self.cv.wait(0.1)

    def closed(self, sid, timeout=5):
        deadline = time.time() + timeout
        with self.cv:
            while time.time() < deadline:
                if any(f == t.T_CLOSE and s == sid for f, s, _ in self.frames):
                    return True
                self.cv.wait(0.1)
        return False


class EchoBridge:
    """Stands in for the OmaLink bridge: echoes bytes back, upper-cased."""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen()
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            c, _ = self.srv.accept()
            threading.Thread(target=self._echo, args=(c,), daemon=True).start()

    @staticmethod
    def _echo(c):
        with c:
            while True:
                d = c.recv(65536)
                if not d:
                    return
                c.sendall(d.upper())


class TunnelTest(unittest.TestCase):
    def setUp(self):
        self.bridge = EchoBridge()
        a, b = socket.socketpair()
        self.phone = FakePhone(a)
        self.link_sock = b
        fd = os.dup(b.fileno())
        os.set_blocking(fd, False)  # like the fd BlueZ passes to NewConnection
        self.link = t.Link(fd, "/org/bluez/hci0/dev_TEST", self.bridge.port)
        threading.Thread(target=self.link.run, daemon=True).start()

    def tearDown(self):
        self.phone.sock.close()
        self.link_sock.close()

    def test_two_parallel_streams(self):
        self.phone.send(t.T_OPEN, 1)
        self.phone.send(t.T_OPEN, 2)
        self.phone.send(t.T_DATA, 1, b"hello")
        self.phone.send(t.T_DATA, 2, b"world")
        self.assertEqual(self.phone.data_for(1, 5), b"HELLO")
        self.assertEqual(self.phone.data_for(2, 5), b"WORLD")

    def test_large_payload_is_chunked_and_complete(self):
        blob = os.urandom(300_000).hex().encode()[:400_000]
        self.phone.send(t.T_OPEN, 7)
        for i in range(0, len(blob), 30_000):
            self.phone.send(t.T_DATA, 7, blob[i:i + 30_000])
        self.assertEqual(self.phone.data_for(7, len(blob), timeout=10), blob.upper())

    def test_close_from_phone_then_bridge_side_close_notifies(self):
        self.phone.send(t.T_OPEN, 3)
        self.phone.send(t.T_DATA, 3, b"x")
        self.assertEqual(self.phone.data_for(3, 1), b"X")
        self.phone.send(t.T_CLOSE, 3)
        time.sleep(0.3)
        self.assertNotIn(3, self.link._streams)

    def test_open_fails_when_bridge_down(self):
        self.link.port = 1  # nothing listens there
        self.phone.send(t.T_OPEN, 9)
        self.assertTrue(self.phone.closed(9))

    def test_oversized_frame_drops_link(self):
        self.phone.sock.sendall(struct.pack(">BII", t.T_DATA, 1, t.MAX_FRAME + 1))
        # the tunnel must hang up: the phone's reader thread then sees EOF
        self.link_sock.close()
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                os.fstat(self.link.fd)
            except OSError:
                return  # link fd closed by the tunnel
            time.sleep(0.05)
        self.fail("tunnel kept an oversized-frame link open")


class BeaconTest(unittest.TestCase):
    def test_p2p_broadcast_parsing(self):
        sample = [
            {"ifname": "wlp4s0", "addr_info": [{"family": "inet", "local": "192.168.18.114", "broadcast": "192.168.18.255"}]},
            {"ifname": "p2p-wlp4s0-0", "addr_info": [{"family": "inet", "local": "192.168.49.200", "broadcast": "192.168.49.255"}]},
        ]
        import subprocess as sp
        orig = sp.run
        sp.run = lambda *a, **k: type("R", (), {"stdout": __import__("json").dumps(sample)})()
        try:
            self.assertEqual(t.p2p_broadcasts(), [("p2p-wlp4s0-0", "192.168.49.255")])
        finally:
            sp.run = orig

    def test_fingerprint_of_missing_cert_is_empty(self):
        self.assertEqual(t.cert_fingerprint("/nonexistent/cert.pem"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
