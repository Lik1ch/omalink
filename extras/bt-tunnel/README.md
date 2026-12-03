# OmaLink Bluetooth tunnel

Fallback transport for routers that isolate Wi‑Fi clients (phone and PC on the
same Wi‑Fi but unable to reach each other).

```
OmaLink app ──HTTPS/WSS──▶ 127.0.0.1:<port> (BtTunnel.kt)
                     ══ one RFCOMM link, multiplexed streams ══▶
            omalink_bt_tunnel.py ──▶ 127.0.0.1:7842 (OmaLink bridge)
```

The tunnel only moves bytes: TLS with certificate pinning and the bearer token
stay end-to-end between the app and the bridge. The Bluetooth link itself is
authenticated and encrypted (the phone must be bonded with the PC).

## Setup

PC:

```bash
./extras/bt-tunnel/install.sh          # bluez + python-gobject, user service
journalctl --user -u omalink-bt-tunnel -f
```

Pair the phone with the PC once (Bluetooth settings / `bluetoothctl`), then in
the app: **Settings → Bluetooth fallback → Choose PC**.

The app tries Wi‑Fi first (2 s TCP probe to host:port); if that fails it opens
the Bluetooth tunnel and points every request at it. Remote desktop and large
file transfers work but are slow over Bluetooth (~100–200 KB/s).

## Protocol

Frames, big endian: `u8 type` (1 OPEN, 2 DATA, 3 CLOSE) · `u32 stream id` ·
`u32 length` · payload. Service UUID `8c3f0a8e-6d2b-4b1e-9f4a-0b7e5c2d1a01`.

Tests: `python3 extras/bt-tunnel/test_bt_tunnel.py`
