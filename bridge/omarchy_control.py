#!/usr/bin/env python3
"""OS Control Plane helpers for Omarchy Wizard Bridge.

Reads system telemetry, audio/media, display, Hyprland workspaces, Omarchy toggles,
themes, and security state, and dispatches allowlisted OS control actions via
native Omarchy CLI scripts and standard desktop utilities.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import os
import re
import shutil
import socket
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any


_UPDATES_CACHE: dict[str, Any] = {"checked_at": 0.0, "available": False, "count": 0, "items": []}
_USAGE_CACHE: dict[str, Any] = {"checked_at": 0.0, "agents": []}


_SELECTED_MEDIA_BUS: str = ""
_MPRIS_PREFIX = "org.mpris.MediaPlayer2."
_MPRIS_OBJ = "/org/mpris/MediaPlayer2"
_MPRIS_ROOT_IFACE = "org.mpris.MediaPlayer2"
_MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"


def _run_cmd(cmd: list[str], timeout: float = 4.0) -> tuple[int, str, str]:
    """Run a quick command synchronously and capture (returncode, stdout, stderr)."""
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
        return 127, "", str(exc)


def _spawn_detached(cmd: list[str]) -> bool:
    """Launch a desktop GUI/session command detached without blocking the bridge."""
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


def _read_uptime_seconds() -> int:
    try:
        raw = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
        return int(float(raw))
    except Exception:
        return 0


def _read_memory_info() -> dict[str, float]:
    total_kb = 0
    avail_kb = 0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
    except Exception:
        return {"used_gb": 0.0, "total_gb": 0.0, "percent": 0.0}
    if total_kb <= 0:
        return {"used_gb": 0.0, "total_gb": 0.0, "percent": 0.0}
    used_kb = max(0, total_kb - avail_kb)
    return {
        "used_gb": round(used_kb / 1024 / 1024, 1),
        "total_gb": round(total_kb / 1024 / 1024, 1),
        "percent": round((used_kb / total_kb) * 100.0, 1),
    }


def _read_cpu_and_load() -> dict[str, Any]:
    load_avg = "0.00"
    try:
        load_avg = Path("/proc/loadavg").read_text(encoding="utf-8").split()[0]
    except Exception:
        pass

    cpu_percent = 0.0
    if shutil.which("omarchy-system-stats"):
        rc, out, _ = _run_cmd(["omarchy-system-stats"], timeout=3.0)
        if rc == 0:
            for line in out.splitlines():
                if line.startswith("cpu\t"):
                    raw_val = line.split("\t", 1)[1].rstrip("%").strip()
                    try:
                        cpu_percent = float(raw_val)
                    except ValueError:
                        pass
                    break
    return {"cpu_percent": cpu_percent, "load_avg": load_avg}


def _read_battery() -> dict[str, Any]:
    supply_dir = Path("/sys/class/power_supply")
    if not supply_dir.is_dir():
        return {"present": False, "percent": 0, "status": "none"}
    for child in sorted(supply_dir.iterdir()):
        if not child.name.startswith("BAT"):
            continue
        try:
            cap = int((child / "capacity").read_text(encoding="utf-8").strip())
            status = (child / "status").read_text(encoding="utf-8").strip()
            return {"present": True, "percent": cap, "status": status}
        except Exception:
            continue
    return {"present": False, "percent": 0, "status": "none"}


def _parse_wpctl_volume(target: str) -> tuple[int, bool]:
    if not shutil.which("wpctl"):
        return 0, False
    rc, out, _ = _run_cmd(["wpctl", "get-volume", target], timeout=2.0)
    if rc != 0 or not out:
        return 0, False
    muted = "MUTED" in out
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)", out)
    percent = int(round(float(match.group(1)) * 100)) if match else 0
    return max(0, min(150, percent)), muted


def _busctl_get_prop(bus_name: str, iface: str, prop: str) -> Any:
    if not shutil.which("busctl"):
        return None
    rc, out, _ = _run_cmd(
        ["busctl", "--user", "--json=short", "get-property", bus_name, _MPRIS_OBJ, iface, prop],
        timeout=1.5,
    )
    if rc != 0 or not out:
        return None
    try:
        decoded = json.loads(out)
        if isinstance(decoded, dict) and "data" in decoded:
            return decoded["data"]
    except json.JSONDecodeError:
        pass
    return None


def _mpris_unwrap(val: Any) -> Any:
    """Extract raw value from a busctl --json=short variant wrapper."""
    if isinstance(val, dict) and "type" in val and "data" in val:
        return val["data"]
    return val


def _list_mpris_buses() -> list[str]:
    if not shutil.which("busctl"):
        return []
    rc, out, _ = _run_cmd(["busctl", "--user", "list"], timeout=2.0)
    if rc != 0 or not out:
        return []
    buses: set[str] = set()
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        name = parts[0].strip()
        if name.startswith(_MPRIS_PREFIX) and re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            buses.add(name)
    return sorted(buses)


def _read_mpris_player(bus_name: str) -> dict[str, Any]:
    raw_id = _busctl_get_prop(bus_name, _MPRIS_ROOT_IFACE, "Identity")
    fallback_id = bus_name[len(_MPRIS_PREFIX) :].split(".", 1)[0].capitalize()
    identity = str(raw_id).strip() if isinstance(raw_id, str) and raw_id.strip() else fallback_id

    raw_status = _busctl_get_prop(bus_name, _MPRIS_PLAYER_IFACE, "PlaybackStatus")
    status = str(raw_status).strip() if isinstance(raw_status, str) and raw_status.strip() else "Stopped"

    raw_meta = _busctl_get_prop(bus_name, _MPRIS_PLAYER_IFACE, "Metadata")
    meta = raw_meta if isinstance(raw_meta, dict) else {}

    title = str(_mpris_unwrap(meta.get("xesam:title")) or "").strip()
    album = str(_mpris_unwrap(meta.get("xesam:album")) or "").strip()
    art_url = str(_mpris_unwrap(meta.get("mpris:artUrl")) or "").strip()

    raw_artist = _mpris_unwrap(meta.get("xesam:artist"))
    if isinstance(raw_artist, list):
        artist = ", ".join(str(a).strip() for a in raw_artist if str(a).strip())
    elif isinstance(raw_artist, str):
        artist = raw_artist.strip()
    else:
        artist = ""

    raw_len = _mpris_unwrap(meta.get("mpris:length"))
    length_ms = int(raw_len // 1000) if isinstance(raw_len, (int, float)) and raw_len > 0 else 0

    raw_pos = _busctl_get_prop(bus_name, _MPRIS_PLAYER_IFACE, "Position")
    position_ms = int(raw_pos // 1000) if isinstance(raw_pos, (int, float)) and raw_pos >= 0 else 0

    raw_shuffle = _busctl_get_prop(bus_name, _MPRIS_PLAYER_IFACE, "Shuffle")
    shuffle = bool(raw_shuffle) if isinstance(raw_shuffle, bool) else None

    raw_loop = _busctl_get_prop(bus_name, _MPRIS_PLAYER_IFACE, "LoopStatus")
    loop_status = str(raw_loop).strip() if isinstance(raw_loop, str) and raw_loop.strip() else None

    return {
        "available": True,
        "bus_name": bus_name,
        "identity": identity,
        "status": status,
        "title": title,
        "artist": artist,
        "album": album,
        "art_url": art_url,
        "length_ms": length_ms,
        "position_ms": position_ms,
        "shuffle": shuffle,
        "loop_status": loop_status,
    }


def _read_media_players() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    global _SELECTED_MEDIA_BUS
    buses = _list_mpris_buses()
    players = [_read_mpris_player(bus) for bus in buses]

    if players:
        chosen = None
        if _SELECTED_MEDIA_BUS:
            for p in players:
                if p["bus_name"] == _SELECTED_MEDIA_BUS:
                    chosen = p
                    break
        if chosen is None:
            for desired in ("Playing", "Paused"):
                for p in players:
                    if p["status"] == desired:
                        chosen = p
                        break
                if chosen is not None:
                    break
        if chosen is None:
            chosen = players[0]
        _SELECTED_MEDIA_BUS = chosen["bus_name"]
        return chosen, players

    # Legacy playerctl fallback when D-Bus busctl isn't available
    if shutil.which("playerctl"):
        rc, status_out, _ = _run_cmd(["playerctl", "status"], timeout=1.5)
        if rc == 0 and status_out:
            _, meta_out, _ = _run_cmd(
                ["playerctl", "metadata", "--format", "{{playerName}}\t{{title}}\t{{artist}}\t{{album}}"],
                timeout=1.5,
            )
            parts = meta_out.split("\t") if meta_out else []
            identity = parts[0].strip().capitalize() if len(parts) > 0 and parts[0].strip() else "Player"
            title = parts[1].strip() if len(parts) > 1 else ""
            artist = parts[2].strip() if len(parts) > 2 else ""
            album = parts[3].strip() if len(parts) > 3 else ""
            player = {
                "available": True,
                "bus_name": "",
                "identity": identity,
                "status": status_out.strip(),
                "title": title,
                "artist": artist,
                "album": album,
                "art_url": "",
                "length_ms": 0,
                "position_ms": 0,
                "shuffle": None,
                "loop_status": None,
            }
            return player, [player]

    return {
        "available": False,
        "bus_name": "",
        "identity": "",
        "status": "Stopped",
        "title": "",
        "artist": "",
        "album": "",
        "art_url": "",
        "length_ms": 0,
        "position_ms": 0,
        "shuffle": None,
        "loop_status": None,
    }, []


def _read_audio_state() -> dict[str, Any]:
    vol, muted = _parse_wpctl_volume("@DEFAULT_AUDIO_SINK@")
    _, mic_muted = _parse_wpctl_volume("@DEFAULT_AUDIO_SOURCE@")

    default_sink = ""
    if shutil.which("omarchy-audio-output-sink"):
        rc, out, _ = _run_cmd(["omarchy-audio-output-sink"], timeout=2.0)
        if rc == 0:
            default_sink = out.strip()
    if not default_sink and shutil.which("pactl"):
        rc, out, _ = _run_cmd(["pactl", "get-default-sink"], timeout=2.0)
        if rc == 0:
            default_sink = out.strip()

    sinks: list[dict[str, Any]] = []
    if shutil.which("pactl"):
        env_rc, out, _ = _run_cmd(["env", "LC_ALL=C", "pactl", "list", "sinks"], timeout=2.5)
        if env_rc == 0 and out:
            current: dict[str, Any] | None = None
            for line in out.splitlines():
                if line.startswith("Sink #"):
                    if current and current.get("name"):
                        sinks.append(current)
                    current = {"id": line.split("#", 1)[1].strip(), "name": "", "description": "", "active": False}
                elif current is not None:
                    stripped = line.strip()
                    if stripped.startswith("Name:"):
                        name = stripped.split(":", 1)[1].strip()
                        current["name"] = name
                        current["active"] = (name == default_sink)
                    elif stripped.startswith("Description:"):
                        current["description"] = stripped.split(":", 1)[1].strip()
            if current and current.get("name"):
                sinks.append(current)

    player, players = _read_media_players()

    return {
        "volume": vol,
        "muted": muted,
        "mic_muted": mic_muted,
        "default_sink": default_sink,
        "sinks": sinks,
        "player": player,
        "players": players,
    }


def _read_brightness() -> dict[str, Any]:
    if shutil.which("omarchy-brightness-display"):
        rc, out, _ = _run_cmd(["omarchy-brightness-display"], timeout=2.0)
        if rc == 0 and out:
            match = re.search(r"([0-9]+)", out)
            if match:
                return {"available": True, "percent": max(0, min(100, int(match.group(1))))}
    if shutil.which("brightnessctl"):
        rc, out, _ = _run_cmd(["brightnessctl", "--class=backlight", "-m"], timeout=1.5)
        if rc == 0 and out:
            parts = out.splitlines()[0].split(",")
            if len(parts) >= 4 and parts[3].endswith("%"):
                try:
                    return {"available": True, "percent": int(parts[3].rstrip("%"))}
                except ValueError:
                    pass
    return {"available": False, "percent": 0}


def _read_hyprland_state() -> dict[str, Any]:
    workspaces: list[dict[str, Any]] = []
    active_window: dict[str, Any] = {"title": "", "class": "", "address": ""}
    if not shutil.which("hyprctl"):
        return {"workspaces": workspaces, "active_window": active_window}

    active_ws_id: int | None = None
    rc, ws_out, _ = _run_cmd(["hyprctl", "activeworkspace", "-j"], timeout=2.0)
    if rc == 0 and ws_out:
        try:
            active_ws_id = int(json.loads(ws_out).get("id"))
        except Exception:
            pass

    rc, list_out, _ = _run_cmd(["hyprctl", "workspaces", "-j"], timeout=2.0)
    if rc == 0 and list_out:
        try:
            raw_list = json.loads(list_out)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    ws_id = int(item.get("id", 0))
                    if ws_id <= 0:
                        continue
                    workspaces.append({
                        "id": ws_id,
                        "name": str(item.get("name", ws_id)),
                        "windows": int(item.get("windows", 0)),
                        "active": ws_id == active_ws_id,
                    })
                workspaces.sort(key=lambda w: w["id"])
        except Exception:
            pass

    rc, win_out, _ = _run_cmd(["hyprctl", "activewindow", "-j"], timeout=2.0)
    if rc == 0 and win_out:
        try:
            win = json.loads(win_out)
            if isinstance(win, dict):
                active_window = {
                    "title": str(win.get("title") or ""),
                    "class": str(win.get("class") or ""),
                    "address": str(win.get("address") or ""),
                }
        except Exception:
            pass

    return {"workspaces": workspaces, "active_window": active_window}


def _toggle_flag_exists(name: str) -> bool:
    return (Path.home() / ".local" / "state" / "omarchy" / "toggles" / name).exists()


def _read_toggles_state() -> dict[str, Any]:
    nightlight = False
    if shutil.which("omarchy-toggle-nightlight"):
        rc, out, _ = _run_cmd(["omarchy-toggle-nightlight", "--status"], timeout=2.0)
        if rc == 0 and out.startswith("{"):
            try:
                nightlight = bool(json.loads(out).get("enabled", False))
            except Exception:
                pass

    stay_awake = False
    if shutil.which("omarchy-toggle-idle"):
        rc, out, _ = _run_cmd(["omarchy-toggle-idle", "status"], timeout=2.0)
        if rc == 0 and out.startswith("{"):
            try:
                stay_awake = bool(json.loads(out).get("enabled", False))
            except Exception:
                pass

    animations_off = False
    if shutil.which("omarchy-hyprland-toggle-enabled"):
        rc, _, _ = _run_cmd(["omarchy-hyprland-toggle-enabled", "no-animations"], timeout=1.5)
        animations_off = (rc == 0)

    dnd = _toggle_flag_exists("notification-silencing") or _toggle_flag_exists("dnd")
    return {
        "nightlight": nightlight,
        "stay_awake": stay_awake,
        "bar_hidden": _toggle_flag_exists("bar-off"),
        "screensaver_off": _toggle_flag_exists("screensaver-off"),
        "animations_off": animations_off,
        "dnd": dnd,
    }


def theme_slug_from_name(name: str) -> str:
    """Convert an Omarchy display name (e.g. 'Catppuccin Latte') to a theme slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return cleaned


def theme_display_name(slug: str) -> str:
    """Convert a theme slug (e.g. 'catppuccin-latte') to Title Case display name."""
    if not slug:
        return "Unknown"
    return " ".join(part.capitalize() for part in slug.split("-") if part)


def read_theme_generation() -> tuple[str, str]:
    """Read (theme_slug, generation_token) cheaply without spawning subprocesses."""
    state_dir = Path.home() / ".local" / "state" / "omarchy" / "current"
    slug = ""
    gen = ""
    try:
        name_path = state_dir / "theme.name"
        if name_path.is_file():
            slug = name_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    try:
        gen_path = state_dir / "theme.generation"
        if gen_path.is_file():
            gen = gen_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return slug, gen


def _find_colors_toml(slug: str | None) -> Path | None:
    state_current = Path.home() / ".local" / "state" / "omarchy" / "current" / "theme" / "colors.toml"
    if not slug:
        if state_current.is_file():
            return state_current
        return None
    candidates = [
        Path.home() / ".config" / "omarchy" / "themes" / slug / "colors.toml",
        Path("/usr/share/omarchy/themes") / slug / "colors.toml",
    ]
    current_slug, _ = read_theme_generation()
    if current_slug == slug and state_current.is_file():
        candidates.insert(0, state_current)
    for path in candidates:
        if path.is_file():
            return path
    return None


def read_theme_palette_sync(theme_name: str | None = None) -> dict[str, Any]:
    """Parse Omarchy's active or named theme colors.toml into a JSON-ready palette."""
    current_slug, generation = read_theme_generation()
    slug = theme_slug_from_name(theme_name) if theme_name else current_slug
    if not slug and shutil.which("omarchy-theme-current"):
        rc, out, _ = _run_cmd(["omarchy-theme-current"], timeout=2.0)
        if rc == 0 and out.strip():
            slug = theme_slug_from_name(out.strip())

    toml_path = _find_colors_toml(slug) if slug else _find_colors_toml(None)
    colors: dict[str, str] = {}
    mode = "dark"
    if toml_path is not None:
        try:
            parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            raw_mode = str(parsed.get("mode", "dark")).strip().lower()
            if raw_mode in {"dark", "light"}:
                mode = raw_mode
            for key, val in parsed.items():
                if key == "mode":
                    continue
                if isinstance(val, str) and re.fullmatch(r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", val.strip()):
                    colors[key] = val.strip().lower()
        except Exception:
            pass

    return {
        "slug": slug or "tokyo-night",
        "name": theme_display_name(slug) if slug else "Tokyo Night",
        "mode": mode,
        "generation": generation,
        "colors": colors,
    }


async def read_theme_palette(theme_name: str | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(read_theme_palette_sync, theme_name)


def _read_theme_state() -> dict[str, Any]:
    current = ""
    themes: list[str] = []
    if shutil.which("omarchy-theme-current"):
        rc, out, _ = _run_cmd(["omarchy-theme-current"], timeout=2.0)
        if rc == 0:
            current = out.strip()
    if shutil.which("omarchy-theme-list"):
        rc, out, _ = _run_cmd(["omarchy-theme-list"], timeout=2.0)
        if rc == 0:
            themes = [line.strip() for line in out.splitlines() if line.strip()]
    palette = read_theme_palette_sync()
    if not current and palette.get("name"):
        current = str(palette["name"])
    return {"current": current, "themes": themes, "palette": palette}


def detect_tailscale_ip() -> str:
    if not shutil.which("tailscale"):
        return ""
    rc, out, _ = _run_cmd(["tailscale", "ip", "-4"], timeout=1.5)
    if rc == 0 and out:
        return out.splitlines()[0].strip()
    return ""


def _read_bluetooth_devices() -> list[dict[str, Any]]:
    """Read paired BlueZ devices quickly over D-Bus without hanging bluetoothctl."""
    if not shutil.which("busctl"):
        return []
    rc, out, _ = _run_cmd(
        [
            "busctl",
            "--system",
            "--json=short",
            "call",
            "org.bluez",
            "/",
            "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects",
        ],
        timeout=2.0,
    )
    if rc != 0 or not out.startswith("{"):
        return []
    try:
        parsed = json.loads(out)
        data = parsed.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return []
        devices: list[dict[str, Any]] = []
        for obj_path, ifaces in data[0].items():
            if not isinstance(ifaces, dict) or "org.bluez.Device1" not in ifaces:
                continue
            props = ifaces["org.bluez.Device1"]
            if not isinstance(props, dict):
                continue

            def _val(key: str, default: Any = None) -> Any:
                entry = props.get(key)
                if isinstance(entry, dict) and "data" in entry:
                    return entry["data"]
                return default

            addr = str(_val("Address", "") or "").strip()
            paired = bool(_val("Paired", False))
            if not addr or not paired:
                continue
            name = str(_val("Alias", "") or _val("Name", "") or addr).strip()
            devices.append({
                "address": addr,
                "name": name,
                "connected": bool(_val("Connected", False)),
                "icon": str(_val("Icon", "") or ""),
            })
        devices.sort(key=lambda d: (not d["connected"], d["name"].lower()))
        return devices[:20]
    except Exception:
        return []


def _read_capture_state() -> dict[str, Any]:
    recording = False
    if shutil.which("omarchy-capture-screenrecording"):
        rc, out, _ = _run_cmd(["omarchy-capture-screenrecording", "--status"], timeout=1.5)
        if rc == 0:
            lower = out.strip().lower()
            if lower.startswith("{"):
                try:
                    j = json.loads(out)
                    recording = bool(j.get("recording") or j.get("active") or j.get("enabled"))
                except Exception:
                    pass
            elif lower in {"1", "true", "recording", "active"}:
                recording = True
    return {"recording": recording}


def _read_reminders_state() -> dict[str, Any]:
    if not shutil.which("omarchy-reminder"):
        return {"count": 0, "active": False, "reminders": []}
    rc, out, _ = _run_cmd(["omarchy-reminder", "show", "--json"], timeout=2.0)
    if rc == 0 and out.startswith("{"):
        try:
            data = json.loads(out)
            if isinstance(data, dict):
                items = data.get("reminders")
                return {
                    "count": int(data.get("count", len(items) if isinstance(items, list) else 0)),
                    "active": bool(data.get("active", False)),
                    "reminders": items if isinstance(items, list) else [],
                }
        except Exception:
            pass
    return {"count": 0, "active": False, "reminders": []}


def _read_updates_state(force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    if not force and (now - float(_UPDATES_CACHE["checked_at"])) < 900.0:
        return {
            "available": bool(_UPDATES_CACHE["available"]),
            "count": int(_UPDATES_CACHE["count"]),
            "items": list(_UPDATES_CACHE["items"]),
        }
    items: list[str] = []
    if shutil.which("omarchy-update-available"):
        rc, out, _ = _run_cmd(["omarchy-update-available"], timeout=4.0)
        if rc == 0 and out:
            items = [line.strip() for line in out.splitlines() if line.strip()][:10]
    _UPDATES_CACHE["checked_at"] = now
    _UPDATES_CACHE["available"] = len(items) > 0
    _UPDATES_CACHE["count"] = len(items)
    _UPDATES_CACHE["items"] = items
    return {"available": len(items) > 0, "count": len(items), "items": items}


def read_agents_usage_sync(force: bool = False) -> list[dict[str, Any]]:
    """Collect Omarchy AI agent usage & quota summaries (cached 60s)."""
    now = time.monotonic()
    if not force and (now - float(_USAGE_CACHE["checked_at"])) < 60.0:
        return list(_USAGE_CACHE["agents"])

    results: list[dict[str, Any]] = []
    for agent_id in ("agy", "claude", "codex", "kimi", "copilot"):
        script = shutil.which(f"omarchy-agent-usage-{agent_id}")
        if not script:
            continue
        rc, out, _ = _run_cmd([script], timeout=3.5)
        if rc != 0 or not out.startswith("{"):
            continue
        try:
            raw = json.loads(out)
            if not isinstance(raw, dict):
                continue
            if not raw.get("ready") and not raw.get("hasLocalStats"):
                continue
            limits = []
            for lim in raw.get("limits") or []:
                if isinstance(lim, dict):
                    limits.append({
                        "title": str(lim.get("title") or lim.get("label") or "Quota"),
                        "percent": float(lim.get("percent", 0.0)),
                        "resets_at": str(lim.get("resetsAt") or ""),
                    })
            results.append({
                "id": str(raw.get("id") or agent_id),
                "name": str(raw.get("name") or agent_id.capitalize()),
                "tier_label": str(raw.get("tierLabel") or ""),
                "today_prompts": int(raw.get("todayPrompts") or 0),
                "today_tokens": int(raw.get("todayTotalTokens") or 0),
                "limits": limits,
            })
        except Exception:
            continue

    _USAGE_CACHE["checked_at"] = now
    _USAGE_CACHE["agents"] = results
    return results


async def read_agents_usage(force: bool = False) -> list[dict[str, Any]]:
    return await asyncio.to_thread(read_agents_usage_sync, force)


def _read_security_state() -> dict[str, Any]:
    passwordless_sudo = False
    if shutil.which("omarchy-sudo-passwordless"):
        rc, _, _ = _run_cmd(["omarchy-sudo-passwordless", "--active"], timeout=2.5)
        passwordless_sudo = (rc == 0)

    bluetooth_powered: bool | None = None
    if shutil.which("bluetoothctl"):
        rc, out, _ = _run_cmd(["bluetoothctl", "show"], timeout=2.0)
        if rc == 0 and out:
            for line in out.splitlines():
                if "Powered:" in line:
                    bluetooth_powered = line.strip().endswith("yes")
                    break

    tailscale_active: bool | None = None
    if shutil.which("tailscale"):
        rc, out, _ = _run_cmd(["tailscale", "status", "--json"], timeout=2.0)
        if rc == 0 and out.startswith("{"):
            try:
                tailscale_active = str(json.loads(out).get("BackendState", "")) == "Running"
            except Exception:
                pass

    return {
        "passwordless_sudo": passwordless_sudo,
        "bluetooth_powered": bluetooth_powered,
        "bluetooth_devices": _read_bluetooth_devices(),
        "tailscale_active": tailscale_active,
        "tailscale_ip": detect_tailscale_ip() if tailscale_active else "",
    }


def read_system_state_sync() -> dict[str, Any]:
    """Collect full OS control-plane snapshot synchronously (called via thread)."""
    os_version = "unknown"
    if shutil.which("omarchy-version"):
        rc, out, _ = _run_cmd(["omarchy-version"], timeout=1.5)
        if rc == 0 and out:
            os_version = out.splitlines()[0].strip()

    cpu_load = _read_cpu_and_load()
    return {
        "hostname": socket.gethostname(),
        "os_version": os_version,
        "uptime_seconds": _read_uptime_seconds(),
        "cpu_percent": cpu_load["cpu_percent"],
        "load_avg": cpu_load["load_avg"],
        "memory": _read_memory_info(),
        "battery": _read_battery(),
        "audio": _read_audio_state(),
        "brightness": _read_brightness(),
        "hyprland": _read_hyprland_state(),
        "toggles": _read_toggles_state(),
        "theme": _read_theme_state(),
        "security": _read_security_state(),
        "capture": _read_capture_state(),
        "reminders": _read_reminders_state(),
        "updates": _read_updates_state(force=False),
    }


async def read_system_state() -> dict[str, Any]:
    return await asyncio.to_thread(read_system_state_sync)


def _action_result(ok: bool, message: str, *, state: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": ok, "message": message}
    if state is not None:
        payload["state"] = state
    return payload


def _validate_theme(name: str) -> str | None:
    themes = _read_theme_state()["themes"]
    for item in themes:
        if item == name:
            return item
    return None


# Hyprland 0.55+ with a Lua config turned `hyprctl dispatch` into
# `hl.dispatch(<lua expression>)`; the old `hyprctl dispatch workspace 2` form now
# errors out. Try the Lua form first and fall back to the legacy form (an unknown
# "dispatcher" is a harmless error on older Hyprland), remembering what worked.
_HYPR_LUA_DISPATCH: bool | None = None


def hypr_dispatch(
    lua_expr: str,
    legacy_args: list[str],
    env: dict[str, str] | None = None,
    timeout: float = 3.0,
) -> tuple[bool, str]:
    """Run a Hyprland dispatcher on both Lua (0.55+) and legacy hyprlang setups."""
    global _HYPR_LUA_DISPATCH
    if not shutil.which("hyprctl"):
        return False, "hyprctl not found"
    lua_cmd = ["hyprctl", "dispatch", lua_expr]
    legacy_cmd = ["hyprctl", "dispatch", *legacy_args]
    order = [legacy_cmd, lua_cmd] if _HYPR_LUA_DISPATCH is False else [lua_cmd, legacy_cmd]
    last = "dispatch failed"
    for cmd in order:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            last = str(exc)
            continue
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out.lower().startswith("ok"):
            _HYPR_LUA_DISPATCH = cmd is lua_cmd
            return True, out
        last = out or (proc.stderr or "").strip() or f"exit {proc.returncode}"
    return False, last


def _hypr_window_selector(address: str) -> str | None:
    """'address:0x…' for a validated Hyprland window address, else None."""
    addr = address.strip()
    return f"address:{addr}" if re.fullmatch(r"0x[0-9a-fA-F]+", addr) else None


def _run_omarchy_action(cmd: list[str], success_msg: str, fail_prefix: str = "Action failed") -> tuple[bool, str]:
    rc, out, err = _run_cmd(cmd, timeout=6.0)
    if rc == 0:
        return True, success_msg
    detail = err or out or f"exit {rc}"
    return False, f"{fail_prefix}: {detail}"


# Mapping for simple zero-argument Omarchy toggle/restart/system actions.
_SIMPLE_COMMANDS: dict[str, tuple[list[str], str]] = {
    "audio.toggle_mute": (["omarchy-audio-output-volume", "mute-toggle"], "Toggled audio mute"),
    "audio.toggle_mic_mute": (["omarchy-audio-input-mute"], "Toggled microphone mute"),
    "theme.next_bg": (["omarchy-theme-bg-next"], "Cycled desktop wallpaper"),
    "toggle.nightlight": (["omarchy-toggle-nightlight"], "Toggled nightlight"),
    "toggle.idle": (["omarchy-toggle-idle"], "Toggled stay-awake mode"),
    "toggle.bar": (["omarchy-toggle-bar"], "Toggled Omarchy top bar"),
    "toggle.screensaver": (["omarchy-toggle-screensaver"], "Toggled screensaver lock"),
    "toggle.animations": (["omarchy-toggle-animations"], "Toggled Hyprland animations"),
    "toggle.dnd": (["omarchy-toggle-notification-silencing"], "Toggled Do Not Disturb"),
    "toggle.bluetooth": (["omarchy-bluetooth-power", "toggle"], "Toggled Bluetooth power"),
    "system.lock": (["omarchy-system-lock"], "Locked desktop session"),
    "system.restart_audio": (["omarchy-restart-audio"], "Restarted audio stack"),
    "system.restart_wifi": (["omarchy-restart-wifi"], "Restarted Wi-Fi stack"),
    "system.restart_bluetooth": (["omarchy-restart-bluetooth"], "Restarted Bluetooth stack"),
    "system.restart_shell": (["omarchy-restart-shell"], "Restarted Omarchy shell"),
    "system.logout": (["omarchy-system", "logout"], "Logging out session"),
    "system.reboot": (["omarchy-system", "reboot"], "Rebooting machine"),
    "system.shutdown": (["omarchy-system", "shutdown"], "Shutting down machine"),
    "security.sudo_disable": (["omarchy-sudo-passwordless", "--disable"], "Disabled passwordless sudo"),
}


def _resolve_target_mpris_bus(requested: str | None = None) -> str | None:
    buses = _list_mpris_buses()
    if not buses:
        return None
    if requested and requested in buses:
        return requested
    primary, _ = _read_media_players()
    bus = primary.get("bus_name")
    return bus if bus in buses else buses[0]


def _dispatch_media_action(action: str, params: dict[str, Any]) -> tuple[bool, str]:
    global _SELECTED_MEDIA_BUS
    requested_bus = str(params.get("bus_name") or "").strip()

    if action == "media.select_player":
        buses = _list_mpris_buses()
        if requested_bus not in buses:
            return False, "Requested media player is no longer active"
        _SELECTED_MEDIA_BUS = requested_bus
        info = _read_mpris_player(requested_bus)
        return True, f"Selected {info['identity']} as active media player"

    mpris_methods = {
        "media.play_pause": ("PlayPause", "Toggled playback"),
        "media.play": ("Play", "Started playback"),
        "media.pause": ("Pause", "Paused playback"),
        "media.next": ("Next", "Skipped to next track"),
        "media.previous": ("Previous", "Returned to previous track"),
        "media.stop": ("Stop", "Stopped playback"),
    }

    target_bus = _resolve_target_mpris_bus(requested_bus or None)
    if action in mpris_methods:
        method, label = mpris_methods[action]
        if target_bus and shutil.which("busctl"):
            ok, msg = _run_omarchy_action(
                ["busctl", "--user", "call", target_bus, _MPRIS_OBJ, _MPRIS_PLAYER_IFACE, method],
                label,
            )
            return ok, msg
        if shutil.which("playerctl"):
            pc_map = {
                "PlayPause": "play-pause",
                "Play": "play",
                "Pause": "pause",
                "Next": "next",
                "Previous": "previous",
                "Stop": "stop",
            }
            return _run_omarchy_action(["playerctl", pc_map[method]], label)
        return False, "No active MPRIS2 media player found"

    if not target_bus:
        return False, "No active MPRIS2 media player found"

    if action == "media.toggle_shuffle":
        cur = _busctl_get_prop(target_bus, _MPRIS_PLAYER_IFACE, "Shuffle")
        nxt = "false" if cur is True else "true"
        return _run_omarchy_action(
            ["busctl", "--user", "set-property", target_bus, _MPRIS_OBJ, _MPRIS_PLAYER_IFACE, "Shuffle", "b", nxt],
            f"Shuffle {'on' if nxt == 'true' else 'off'}",
        )

    if action == "media.cycle_loop":
        cur = str(_busctl_get_prop(target_bus, _MPRIS_PLAYER_IFACE, "LoopStatus") or "None")
        order = ["None", "Playlist", "Track"]
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "Playlist"
        return _run_omarchy_action(
            ["busctl", "--user", "set-property", target_bus, _MPRIS_OBJ, _MPRIS_PLAYER_IFACE, "LoopStatus", "s", nxt],
            f"Loop mode: {nxt}",
        )

    return False, f"Unsupported media action: {action}"


def execute_control_action_sync(action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch an allowlisted OS control plane action synchronously."""
    params = params or {}

    if action.startswith("media."):
        ok, status_msg = _dispatch_media_action(action, params)
        return _action_result(ok, status_msg, state=read_system_state_sync())

    if action in _SIMPLE_COMMANDS:
        cmd, msg = _SIMPLE_COMMANDS[action]
        ok, status_msg = _run_omarchy_action(cmd, msg)
        return _action_result(ok, status_msg, state=read_system_state_sync())

    if action == "audio.set_volume":
        try:
            pct = max(0, min(100, int(params.get("percent", 50))))
        except (TypeError, ValueError):
            return _action_result(False, "Invalid volume percent")
        rc, sink, err = _run_cmd(["omarchy-audio-output-sink"], timeout=2.0)
        if rc != 0 or not sink:
            return _action_result(False, f"No active audio sink: {err}")
        _run_cmd(["pactl", "set-sink-mute", sink, "0"], timeout=2.0)
        ok, msg = _run_omarchy_action(["pactl", "set-sink-volume", sink, f"{pct}%"], f"Volume set to {pct}%")
        if ok and shutil.which("omarchy-osd"):
            _spawn_detached(["omarchy-osd", "-i", "volume-muted" if pct == 0 else "volume-high", "-p", str(pct)])
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "audio.step_volume":
        try:
            delta = int(params.get("delta", 5))
        except (TypeError, ValueError):
            return _action_result(False, "Invalid volume delta")
        delta = max(-25, min(25, delta))
        arg = f"+{delta}" if delta >= 0 else str(delta)
        ok, msg = _run_omarchy_action(["omarchy-audio-output-volume", arg], f"Adjusted volume ({arg}%)")
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "audio.set_sink":
        node_id = str(params.get("id", "")).strip()
        sink_name = str(params.get("name", "")).strip()
        if not re.fullmatch(r"[0-9]+", node_id) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", sink_name):
            return _action_result(False, "Invalid audio sink identifier")
        ok, msg = _run_omarchy_action(
            ["omarchy-audio-output-set-default", node_id, sink_name],
            f"Switched audio output to {sink_name}",
        )
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "brightness.step":
        delta = str(params.get("delta", "+10%")).strip()
        if not re.fullmatch(r"(\+[0-9]{1,3}%|[0-9]{1,3}%-|[0-9]{1,3}%|on|off)", delta):
            return _action_result(False, "Invalid brightness step")
        ok, msg = _run_omarchy_action(["omarchy-brightness-display", delta], f"Brightness updated ({delta})")
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "theme.set":
        name = str(params.get("name", "")).strip()
        valid_name = _validate_theme(name)
        if not valid_name:
            return _action_result(False, "Unknown Omarchy theme")
        ok, msg = _run_omarchy_action(["omarchy-theme-set", valid_name], f"Theme set to {valid_name}")
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "hyprland.workspace":
        try:
            ws_id = int(params.get("id", 1))
        except (TypeError, ValueError):
            return _action_result(False, "Invalid workspace id")
        if ws_id < 1 or ws_id > 20:
            return _action_result(False, "Workspace id out of range")
        ok, detail = hypr_dispatch(f'hl.dsp.focus({{ workspace = "{ws_id}" }})', ["workspace", str(ws_id)])
        msg = f"Switched to workspace {ws_id}" if ok else f"Action failed: {detail}"
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "hyprland.close_active":
        ok, detail = hypr_dispatch("hl.dsp.window.close()", ["killactive"])
        return _action_result(ok, "Closed active window" if ok else f"Action failed: {detail}")

    if action == "hyprland.launch_files":
        target_dir = str(params.get("path") or Path.home()).strip()
        resolved = Path(target_dir).expanduser()
        if not resolved.is_dir():
            resolved = Path.home()
        ok = _spawn_detached(["uwsm-app", "--", "nautilus", "--new-window", str(resolved)])
        return _action_result(ok, f"Opened Files at {resolved}" if ok else "Failed to launch Files")

    if action == "hyprland.launch_terminal":
        target_dir = str(params.get("path") or Path.home()).strip()
        resolved = Path(target_dir).expanduser()
        if not resolved.is_dir():
            resolved = Path.home()
        ok = _spawn_detached(["uwsm-app", "--", "xdg-terminal-exec", f"--working-directory={resolved}"])
        return _action_result(ok, f"Opened Terminal in {resolved}" if ok else "Failed to launch Terminal")

    if action == "hyprland.launch_browser":
        ok = _spawn_detached(["omarchy-launch-browser"])
        return _action_result(ok, "Launched browser on desktop" if ok else "Failed to launch browser")

    if action == "system.screensaver":
        ok = _spawn_detached(["omarchy-launch-screensaver"])
        return _action_result(ok, "Launched Omarchy screensaver" if ok else "Failed to launch screensaver")

    if action in {"system.screenshot", "capture.screenshot"}:
        shots_dir = Path.home() / "Pictures" / "Screenshots"
        shots_dir.mkdir(parents=True, exist_ok=True)
        ts_str = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dest = shots_dir / f"omalink-{ts_str}.png"
        if shutil.which("grim"):
            rc, _, err = _run_cmd(["grim", str(dest)], timeout=5.0)
            if rc == 0 and dest.is_file():
                preview_b64 = ""
                try:
                    p_res = subprocess.run(
                        ["grim", "-t", "jpeg", "-q", "60", "-s", "0.30", "-"],
                        capture_output=True,
                        timeout=4.0,
                    )
                    if p_res.returncode == 0 and p_res.stdout:
                        preview_b64 = base64.b64encode(p_res.stdout).decode("ascii")
                except Exception:
                    pass
                res = _action_result(True, f"Saved screenshot {dest.name}", state=read_system_state_sync())
                res["path"] = str(dest)
                res["name"] = dest.name
                if preview_b64:
                    res["preview_base64"] = preview_b64
                return res
            return _action_result(False, f"Screenshot failed: {err}")
        ok = _spawn_detached(["omarchy-capture-screenshot", "smart"])
        return _action_result(ok, "Triggered Omarchy screenshot capture" if ok else "Failed to capture screenshot")

    if action == "capture.screenrecord_toggle":
        is_rec = _read_capture_state()["recording"]
        if is_rec:
            ok, msg = _run_omarchy_action(
                ["omarchy-capture-screenrecording", "--stop-recording"],
                "Stopped screen recording",
            )
            return _action_result(ok, msg, state=read_system_state_sync())
        ok = _spawn_detached(
            ["omarchy-capture-screenrecording", "--fullscreen", "--with-desktop-audio"]
        )
        return _action_result(
            ok,
            "Started fullscreen screen recording" if ok else "Failed to start screen recording",
            state=read_system_state_sync(),
        )

    if action == "reminder.add":
        try:
            minutes = max(1, min(1440, int(params.get("minutes", 10))))
        except (TypeError, ValueError):
            return _action_result(False, "Invalid reminder minutes")
        message = str(params.get("message", "")).strip()[:160]
        cmd = ["omarchy-reminder", str(minutes)]
        if message:
            cmd.append(message)
        ok, msg = _run_omarchy_action(cmd, f"Reminder set for {minutes}m")
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "reminder.clear":
        ok, msg = _run_omarchy_action(["omarchy-reminder", "clear"], "Cleared reminders")
        return _action_result(ok, msg, state=read_system_state_sync())

    if action in {"bluetooth.connect", "bluetooth.disconnect"}:
        address = str(params.get("address", "")).strip()
        if not re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", address):
            return _action_result(False, "Invalid Bluetooth MAC address")
        verb = "connect" if action == "bluetooth.connect" else "disconnect"
        ok, msg = _run_omarchy_action(
            ["omarchy-bluetooth-device", verb, address],
            f"{verb.capitalize()}ed Bluetooth device {address}",
        )
        return _action_result(ok, msg, state=read_system_state_sync())

    if action == "updates.check":
        updates = _read_updates_state(force=True)
        msg = (
            f"{updates['count']} update(s) available"
            if updates["available"]
            else "Omarchy is up to date"
        )
        return _action_result(True, msg, state=read_system_state_sync())

    if action == "security.sudo_prompt":
        duration = str(params.get("duration", "15")).strip()
        if duration not in {"15", "60", "1440", "permanent"}:
            return _action_result(False, "Duration must be 15, 60, 1440, or permanent")
        # Omarchy enforces an explicit local tty + sudo password confirmation boundary;
        # launch Omarchy's official presentation prompt on the desktop rather than bypassing sudo.
        ok = _spawn_detached([
            "omarchy-launch-floating-terminal-with-presentation",
            "omarchy-sudo-passwordless",
            duration,
        ])
        return _action_result(
            ok,
            f"Opened desktop confirmation prompt for passwordless sudo ({duration})"
            if ok
            else "Failed to open sudo prompt",
            state=read_system_state_sync(),
        )

    return _action_result(False, f"Unsupported control action: {action}")


async def execute_control_action(action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(execute_control_action_sync, action, params)
