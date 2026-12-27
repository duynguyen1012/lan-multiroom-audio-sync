"""FastAPI + WebSocket server v2 for LAN Multi-Room Audio Sync (Windows WASAPI Loopback)."""

from __future__ import annotations

import asyncio
import collections
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import segno
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from audio_capture import AUDIO_MODES, AudioCaptureEngine, server_now_ms

def parse_port(raw: str | int | None, default: int = 8000) -> int:
    """Parse a valid TCP port (1..65535), falling back to `default` on invalid values."""
    if raw is None:
        return default
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CONFIG_FILE = BASE_DIR / "config.json"
SERVER_PORT = parse_port(os.environ.get("LAN_AUDIO_PORT"), 8000)

VIRTUAL_ADAPTER_RE = re.compile(
    r"(vmware|vmnet|vethernet|wsl|hyper-v|virtualbox|vbox|docker|loopback|tailscale|zerotier|hamachi|bluetooth|npcap)",
    re.IGNORECASE,
)


def _get_udp_route_ip() -> str | None:
    """Determine the primary outbound LAN IPv4 address using the UDP connect trick."""
    for target in (("8.8.8.8", 80), ("10.255.255.255", 1)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.5)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    return None


def _parse_windows_ipconfig() -> list[tuple[str, str]]:
    """Return list of (adapter_name, ipv4) pairs parsed from Windows ipconfig output."""
    pairs: list[tuple[str, str]] = []
    try:
        proc = subprocess.run(
            ["ipconfig"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        current_adapter = "Network"
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if not raw_line.startswith(" ") and line.endswith(":"):
                current_adapter = line[:-1].strip()
                current_adapter = re.sub(
                    r"^(Wireless LAN adapter|Ethernet adapter|Unknown adapter)\s+",
                    "",
                    current_adapter,
                    flags=re.IGNORECASE,
                )
                continue
            if "IPv4" in line and ":" in line:
                ip_part = line.split(":", 1)[1].strip()
                match = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", ip_part)
                if match:
                    pairs.append((current_adapter, match.group(1)))
    except Exception:
        pass
    return pairs


def detect_lan_ips(port: int = SERVER_PORT) -> tuple[str, list[dict[str, Any]], set[str]]:
    """Detect best LAN IP, sorted candidate list, and full set of local IPs for feedback checks."""
    route_ip = _get_udp_route_ip()
    adapter_map: dict[str, str] = {}
    all_local_ips: set[str] = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}

    for adapter_name, ip in _parse_windows_ipconfig():
        all_local_ips.add(ip)
        all_local_ips.add(f"::ffff:{ip}")
        if ip not in adapter_map:
            adapter_map[ip] = adapter_name

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            all_local_ips.add(ip)
            all_local_ips.add(f"::ffff:{ip}")
            adapter_map.setdefault(ip, "Mạng nội bộ")
    except OSError:
        pass

    if route_ip:
        all_local_ips.add(route_ip)
        all_local_ips.add(f"::ffff:{route_ip}")
        adapter_map.setdefault(route_ip, "Kết nối chính")

    scored: list[tuple[int, dict[str, Any]]] = []
    for ip, adapter_name in adapter_map.items():
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        score = 0
        if route_ip and ip == route_ip:
            score += 100
        lower_name = adapter_name.lower()
        if any(k in lower_name for k in ("wi-fi", "wifi", "wireless", "wlan")):
            score += 40
        elif "ethernet" in lower_name and not VIRTUAL_ADAPTER_RE.search(adapter_name):
            score += 25
        if ip.startswith("192.168."):
            score += 20
        if VIRTUAL_ADAPTER_RE.search(adapter_name):
            score -= 80
        if ip.endswith(".1") and ip != route_ip:
            score -= 30

        scored.append(
            (
                score,
                {
                    "ip": ip,
                    "label": adapter_name,
                    "client_url": f"http://{ip}:{port}/client",
                    "is_primary": False,
                },
            )
        )

    scored.sort(key=lambda item: item[0], reverse=True)
    candidates = [item[1] for item in scored]
    if candidates:
        candidates[0]["is_primary"] = True
        primary_ip = candidates[0]["ip"]
    else:
        primary_ip = route_ip or "127.0.0.1"
        candidates = [
            {
                "ip": primary_ip,
                "label": "Localhost",
                "client_url": f"http://{primary_ip}:{port}/client",
                "is_primary": True,
            }
        ]

    return primary_ip, candidates, all_local_ips


def generate_qr_svg(url: str) -> str:
    """Generate crisp inline SVG QR code completely offline."""
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=5, border=2, dark="#0f172a", light="#ffffff", xmldecl=False)
    return buf.getvalue().decode("utf-8")


_CACHED_ICON_PNG: bytes | None = None


def generate_app_icon_png(size: int = 192) -> bytes:
    """Generate a crisp PWA / apple-touch-icon PNG in memory using Pillow."""
    global _CACHED_ICON_PNG
    if size == 192 and _CACHED_ICON_PNG is not None:
        return _CACHED_ICON_PNG

    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (11, 17, 32, 255))
    draw = ImageDraw.Draw(img)
    pad = int(size * 0.08)
    r = int(size * 0.18)
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad], radius=r, fill=(14, 165, 233, 255)
    )
    # Speaker body
    s = size
    draw.rounded_rectangle(
        [int(s * 0.23), int(s * 0.40), int(s * 0.42), int(s * 0.60)],
        radius=max(2, int(s * 0.03)),
        fill=(7, 19, 36, 255),
    )
    draw.polygon(
        [
            (int(s * 0.36), int(s * 0.40)),
            (int(s * 0.57), int(s * 0.25)),
            (int(s * 0.57), int(s * 0.75)),
            (int(s * 0.36), int(s * 0.60)),
        ],
        fill=(7, 19, 36, 255),
    )
    w = max(3, int(s * 0.055))
    draw.arc(
        [int(s * 0.48), int(s * 0.36), int(s * 0.70), int(s * 0.64)],
        start=-52,
        end=52,
        fill=(7, 19, 36, 255),
        width=w,
    )
    draw.arc(
        [int(s * 0.44), int(s * 0.24), int(s * 0.82), int(s * 0.76)],
        start=-52,
        end=52,
        fill=(7, 19, 36, 255),
        width=w,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    if size == 192:
        _CACHED_ICON_PNG = data
    return data


def compute_auto_level_volumes(
    measured_db: dict[str, float],
    ambient_db: float,
    names: dict[str, str] | None = None,
) -> tuple[dict[str, float], list[dict[str, Any]]]:
    """Compute per-speaker volume multipliers (0.15..2.00) from measured Pink Noise dB levels."""
    if not measured_db:
        return {}, []

    names = names or {}
    audible_ids = [cid for cid, db in measured_db.items() if (db - ambient_db) >= 2.5]
    ref_vals = [measured_db[cid] for cid in (audible_ids if audible_ids else measured_db.keys())]
    max_db = max(ref_vals)
    min_db = min(ref_vals)
    # Match speakers near the quieter end + headroom (up to +6dB boost from min) so all converge cleanly
    target_db = min(max_db, min_db + 6.0)

    volumes: dict[str, float] = {}
    results: list[dict[str, Any]] = []
    for cid, db in measured_db.items():
        audible = (db - ambient_db) >= 2.5
        if audible:
            gain = 10.0 ** ((target_db - db) / 20.0)
            gain = max(0.15, min(2.0, round(gain / 0.02) * 0.02))
        else:
            gain = 1.0
        volumes[cid] = round(gain, 3)
        results.append(
            {
                "client_id": cid,
                "name": names.get(cid, cid),
                "measured_db": round(db, 1),
                "target_db": round(target_db, 1),
                "volume": round(gain, 3),
                "volume_pct": int(round(gain * 100)),
                "audible": audible,
            }
        )
    return volumes, results


async def _safe_close_ws(ws: WebSocket, code: int = 1000, reason: str = "") -> None:
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass


@dataclass
class SpeakerClient:
    client_id: str
    name: str
    ip: str
    is_local_feedback: bool
    ws: WebSocket
    # Single-writer 2-tier priority queues: control messages always beat binary PCM/ADPCM.
    control_queue: collections.deque[dict[str, Any]] = field(
        default_factory=lambda: collections.deque(maxlen=64)
    )
    audio_queue: collections.deque[bytes] = field(
        default_factory=lambda: collections.deque(maxlen=6)
    )
    send_event: asyncio.Event = field(default_factory=asyncio.Event)
    sender_task: asyncio.Task[None] | None = None
    delay_ms: int = 0
    volume: float = 1.0  # 0.0 .. 2.0 (0% - 200% with client Soft Limiter)
    muted: bool = False
    eq_bass: float = 0.0  # -12.0 .. +12.0 dB (lowshelf ~120Hz)
    eq_mid: float = 0.0  # -12.0 .. +12.0 dB (peaking ~1000Hz)
    eq_treble: float = 0.0  # -12.0 .. +12.0 dB (highshelf ~6500Hz)
    playing: bool = False
    rtt_ms: float = 0.0
    buffer_ms: float = 0.0
    drift_ms: float = 0.0
    status: str = "connected"
    underruns: int = 0
    packets_lost: int = 0
    connected_at: float = field(default_factory=time.time)

    def enqueue_control(self, msg: dict[str, Any]) -> None:
        self.control_queue.append(msg)
        self.send_event.set()

    def enqueue_audio(self, packet: bytes) -> None:
        if len(self.audio_queue) == self.audio_queue.maxlen:
            self.audio_queue.popleft()
        self.audio_queue.append(packet)
        self.send_event.set()

    def clear_audio_queue(self) -> None:
        self.audio_queue.clear()

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "name": self.name,
            "ip": self.ip,
            "is_local_feedback": self.is_local_feedback,
            "delay_ms": int(self.delay_ms),
            "volume": round(float(self.volume), 3),
            "muted": bool(self.muted),
            "eq_bass": round(float(self.eq_bass), 1),
            "eq_mid": round(float(self.eq_mid), 1),
            "eq_treble": round(float(self.eq_treble), 1),
            "playing": bool(self.playing),
            "rtt_ms": round(float(self.rtt_ms), 1),
            "buffer_ms": round(float(self.buffer_ms), 1),
            "drift_ms": round(float(self.drift_ms), 1),
            "status": self.status,
            "underruns": int(self.underruns),
            "packets_lost": int(self.packets_lost),
            "connected_at": self.connected_at,
        }


# Global runtime state
engine = AudioCaptureEngine()
clients: dict[str, SpeakerClient] = {}
admin_sockets: set[WebSocket] = set()
primary_ip, candidate_ips, all_local_ips = detect_lan_ips(SERVER_PORT)
selected_ip = primary_ip
base_buffer_ms: int = 100
preferred_mic_name: str = ""

loopback_devices: list[dict[str, Any]] = []
default_device_index: int | None = None
input_devices: list[dict[str, Any]] = []
default_input_index: int | None = None
output_devices: list[dict[str, Any]] = []
default_output_index: int | None = None


def load_persisted_config(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or CONFIG_FILE
    try:
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_persisted_config(path: Path | None = None, payload: dict[str, Any] | None = None) -> None:
    if path is None and os.environ.get("LAN_AUDIO_NO_SAVE") == "1":
        return
    cfg_path = path or CONFIG_FILE
    data = payload if payload is not None else {
        "audio_mode": engine.audio_mode,
        "base_buffer_ms": base_buffer_ms,
        "capture_device_name": engine.selected_device_name,
        "selected_ip": selected_ip,
        "mic_device_name": preferred_mic_name,
        "local_output": {
            "enabled": engine.local_output_enabled,
            "device_name": engine.local_output_device_name,
            "delay_ms": engine.local_output_delay_ms,
            "volume": round(float(engine.local_output_volume), 3),
            "muted": bool(engine.local_output_muted),
        },
    }
    try:
        tmp_path = cfg_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp_path), str(cfg_path))
    except Exception:
        pass


MIC_SILENCE_ERROR_DB = -75.0
LOCAL_OUTPUT_CALIB_ID = "__local_output__"


def check_mic_ambient_valid(ambient_db: float) -> str | None:
    """Return a clear Vietnamese warning if microphone reads near-digital zero (< -75 dBFS)."""
    if ambient_db < MIC_SILENCE_ERROR_DB:
        return (
            f"Cảnh báo: Tín hiệu Micro gần như bằng 0 ({ambient_db:.1f} dBFS < -75 dBFS)! "
            "Hãy kiểm tra phím Mute Micro, quyền Windows Privacy (Settings → Privacy → Microphone), "
            "hoặc chọn đúng Micro vật lý trong danh sách."
        )
    return None

# Auto Leveling calibration state
calibration_target_client_id: str | None = None
_auto_level_task: asyncio.Task[None] | None = None
_auto_level_cancel_ev: threading.Event | None = None
auto_level_state: dict[str, Any] = {
    "running": False,
    "phase": "idle",  # idle | ambient | measuring | done | cancelled | error
    "message": "",
    "step": 0,
    "total": 0,
    "current_name": "",
    "live_db": -60.0,
    "ambient_db": None,
    "results": [],
    "error": None,
}

_audio_pump_task: asyncio.Task[None] | None = None
_telemetry_task: asyncio.Task[None] | None = None
_auto_recover_task: asyncio.Task[None] | None = None


def _build_client_url(ip: str | None = None) -> str:
    chosen = ip or selected_ip or primary_ip
    return f"http://{chosen}:{SERVER_PORT}/client"


def _serialize_clients() -> list[dict[str, Any]]:
    ordered = sorted(clients.values(), key=lambda c: c.connected_at)
    return [c.to_dict() for c in ordered]


def _clamp_eq(val: float) -> float:
    return max(-12.0, min(12.0, round(float(val) * 2.0) / 2.0))


def _clamp_vol(val: float) -> float:
    return max(0.0, min(2.0, round(float(val), 3)))


def _resolve_preferred_mic_index() -> int | None:
    if preferred_mic_name:
        matched_mic = next((d for d in input_devices if d["name"] == preferred_mic_name), None)
        if matched_mic is not None:
            return matched_mic["index"]
    return default_input_index


def _build_snapshot(ip: str | None = None) -> dict[str, Any]:
    chosen_ip = ip or selected_ip or primary_ip
    client_url = _build_client_url(chosen_ip)
    return {
        "primary_ip": primary_ip,
        "selected_ip": chosen_ip,
        "candidate_ips": candidate_ips,
        "client_url": client_url,
        "qr_svg": generate_qr_svg(client_url),
        "port": SERVER_PORT,
        "base_buffer_ms": base_buffer_ms,
        "devices": loopback_devices,
        "default_device_index": default_device_index,
        "input_devices": input_devices,
        "default_input_index": _resolve_preferred_mic_index(),
        "output_devices": output_devices,
        "default_output_index": default_output_index,
        "audio": engine.get_status(),
        "auto_level": dict(auto_level_state),
        "clients": _serialize_clients(),
        "server_ts_ms": server_now_ms(),
    }


def broadcast_audio_packet(packet: bytes) -> None:
    """Enqueue binary audio packet to active speakers (or only target speaker during Auto Leveling)."""
    target_id = calibration_target_client_id
    if target_id is not None:
        target = clients.get(target_id)
        if target is not None and target.playing:
            target.enqueue_audio(packet)
        return
    for client in list(clients.values()):
        if not client.playing:
            continue
        client.enqueue_audio(packet)


async def _client_sender_loop(client: SpeakerClient) -> None:
    """Single-writer per-client WebSocket sender prioritizing control JSON over binary audio."""
    try:
        while True:
            if client.control_queue:
                msg = client.control_queue.popleft()
                await client.ws.send_json(msg)
                continue
            if client.audio_queue:
                packet = client.audio_queue.popleft()
                await client.ws.send_bytes(packet)
                continue
            client.send_event.clear()
            if client.control_queue or client.audio_queue:
                continue
            await client.send_event.wait()
    except (asyncio.CancelledError, WebSocketDisconnect):
        pass
    except Exception:
        pass


async def broadcast_admin(payload: dict[str, Any]) -> None:
    if not admin_sockets:
        return
    dead: list[WebSocket] = []
    for ws in list(admin_sockets):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        admin_sockets.discard(ws)


async def broadcast_clients_list() -> None:
    await broadcast_admin({"type": "clients", "clients": _serialize_clients()})


async def broadcast_auto_level() -> None:
    await broadcast_admin({"type": "auto_level", "auto_level": dict(auto_level_state)})


async def broadcast_stream_info() -> None:
    audio_status = engine.get_status()
    msg = {
        "type": "stream_info",
        "sample_rate": audio_status["sample_rate"],
        "channels": audio_status["channels"],
        "stereo": audio_status["stereo"],
        "audio_mode": audio_status["audio_mode"],
        "click_test": audio_status["click_test"],
        "pink_noise": audio_status["pink_noise"],
        "base_buffer_ms": base_buffer_ms,
    }
    for client in list(clients.values()):
        client.enqueue_control(msg)
    await broadcast_admin({"type": "vu", "audio": audio_status})


async def _admin_telemetry_loop() -> None:
    tick = 0
    try:
        while True:
            await asyncio.sleep(0.070)  # ~14Hz VU updates
            if not admin_sockets:
                continue
            await broadcast_admin({"type": "vu", "audio": engine.get_status()})
            tick += 1
            if tick >= 14:  # ~1Hz full client list telemetry sync
                tick = 0
                await broadcast_admin({"type": "clients", "clients": _serialize_clients()})
    except asyncio.CancelledError:
        pass


async def _apply_client_params(
    client_id: str,
    delay_ms: int | None = None,
    volume: float | None = None,
    muted: bool | None = None,
    name: str | None = None,
    eq_bass: float | None = None,
    eq_mid: float | None = None,
    eq_treble: float | None = None,
    notify_admins: bool = True,
) -> dict[str, Any]:
    client = clients.get(client_id)
    if client is None:
        raise KeyError(client_id)

    payload: dict[str, Any] = {"type": "set_params"}
    if delay_ms is not None:
        val = max(0, min(600, int(round(delay_ms / 5.0) * 5)))
        client.delay_ms = val
        payload["delay_ms"] = val
    if volume is not None:
        val_f = _clamp_vol(volume)
        client.volume = val_f
        payload["volume"] = val_f
    if muted is not None:
        client.muted = bool(muted)
        payload["muted"] = client.muted
    if name is not None:
        clean = str(name).strip()[:40]
        if clean:
            client.name = clean
            payload["name"] = clean
    if eq_bass is not None:
        v = _clamp_eq(eq_bass)
        client.eq_bass = v
        payload["eq_bass"] = v
    if eq_mid is not None:
        v = _clamp_eq(eq_mid)
        client.eq_mid = v
        payload["eq_mid"] = v
    if eq_treble is not None:
        v = _clamp_eq(eq_treble)
        client.eq_treble = v
        payload["eq_treble"] = v

    if len(payload) > 1:
        client.enqueue_control(payload)
        if notify_admins:
            await broadcast_clients_list()

    return client.to_dict()


async def _set_base_buffer(buffer_ms: int) -> int:
    global base_buffer_ms
    base_buffer_ms = max(60, min(200, int(buffer_ms)))
    engine.set_base_buffer_ms(base_buffer_ms)
    save_persisted_config()
    await broadcast_stream_info()
    await broadcast_admin({"type": "config", "base_buffer_ms": base_buffer_ms})
    return base_buffer_ms


async def _scale_all_volumes(factor: float) -> list[dict[str, Any]]:
    f = max(0.5, min(1.5, float(factor)))
    for cid in list(clients.keys()):
        c = clients.get(cid)
        if c is not None:
            new_vol = _clamp_vol(max(0.05, c.volume * f) if c.volume > 0 else 0.0)
            await _apply_client_params(client_id=cid, volume=new_vol, notify_admins=False)
    await broadcast_clients_list()
    return _serialize_clients()


async def _reset_all_delays() -> list[dict[str, Any]]:
    for cid in list(clients.keys()):
        if cid in clients:
            await _apply_client_params(client_id=cid, delay_ms=0, notify_admins=False)
    await broadcast_clients_list()
    return _serialize_clients()


async def _refresh_network_ips() -> dict[str, Any]:
    global primary_ip, candidate_ips, all_local_ips, selected_ip
    primary_ip, candidate_ips, all_local_ips = detect_lan_ips(SERVER_PORT)
    valid_ips = {c["ip"] for c in candidate_ips}
    if selected_ip not in valid_ips:
        selected_ip = primary_ip
    url = _build_client_url(selected_ip)
    payload = {
        "type": "network",
        "primary_ip": primary_ip,
        "selected_ip": selected_ip,
        "candidate_ips": candidate_ips,
        "client_url": url,
        "qr_svg": generate_qr_svg(url),
    }
    await broadcast_admin(payload)
    return payload


async def _run_auto_leveling(mic_device_index: int | None) -> None:
    global calibration_target_client_id, auto_level_state, _auto_level_cancel_ev

    cancel_ev = threading.Event()
    _auto_level_cancel_ev = cancel_ev
    loop = asyncio.get_running_loop()

    targets = [c for c in sorted(clients.values(), key=lambda x: x.connected_at) if c.playing]
    include_local = bool(engine.local_output_enabled and engine._local_output.active)
    total_steps = len(targets) + (1 if include_local else 0)
    if total_steps == 0:
        auto_level_state = {
            "running": False,
            "phase": "error",
            "message": "",
            "step": 0,
            "total": 0,
            "current_name": "",
            "live_db": -60.0,
            "ambient_db": None,
            "results": [],
            "error": "Chưa có loa nào đang phát. Hãy bật ít nhất 1 loa điện thoại hoặc Local Output trước khi cân tự động!",
        }
        await broadcast_auto_level()
        return

    prior_params = {c.client_id: (c.muted, c.volume) for c in targets}
    old_lo_muted = bool(engine.local_output_muted)
    old_lo_vol = float(engine.local_output_volume)
    prior_click = engine.click_test
    applied_ok = False
    measured_db: dict[str, float] = {}
    names = {c.client_id: c.name for c in targets}
    if include_local:
        names[LOCAL_OUTPUT_CALIB_ID] = f"Loa máy tính ({engine.local_output_device_name or 'Windows'})"

    last_push = [0.0]

    def on_mic_progress(db_val: float) -> None:
        if cancel_ev.is_set():
            return
        now = time.perf_counter()
        if now - last_push[0] >= 0.08 and not loop.is_closed():
            last_push[0] = now
            auto_level_state["live_db"] = db_val
            try:
                loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(broadcast_auto_level())
                )
            except RuntimeError:
                pass

    try:
        # Suppress & flush local laptop speaker immediately during ambient & remote measurements
        engine.set_suppress_local_output(True)
        engine.set_click_test(False)
        calibration_target_client_id = "__silence__"

        for c in targets:
            await _apply_client_params(c.client_id, muted=True, notify_admins=False)
        await broadcast_clients_list()

        auto_level_state = {
            "running": True,
            "phase": "ambient",
            "message": "Đang đo độ ồn nền phòng (0.8s)...",
            "step": 0,
            "total": total_steps,
            "current_name": "",
            "live_db": -60.0,
            "ambient_db": None,
            "results": [],
            "error": None,
        }
        await broadcast_auto_level()

        # Brief settle so flushed speaker tail / room echo clears before measuring ambient
        await asyncio.sleep(0.25)
        if cancel_ev.is_set():
            raise asyncio.CancelledError()

        ambient_db = await asyncio.to_thread(
            engine.measure_mic_db, mic_device_index, 0.8, cancel_ev, on_mic_progress
        )
        if cancel_ev.is_set():
            raise asyncio.CancelledError()

        auto_level_state["ambient_db"] = ambient_db

        # Silent microphone guard BEFORE playing Pink Noise
        mic_err = check_mic_ambient_valid(ambient_db)
        if mic_err:
            raise RuntimeError(mic_err)

        engine.set_pink_noise(True)
        await broadcast_stream_info()

        step_num = 0
        for c in targets:
            if cancel_ev.is_set():
                raise asyncio.CancelledError()
            cid = c.client_id
            if cid not in clients:
                continue
            step_num += 1
            calibration_target_client_id = cid
            for other in targets:
                if other.client_id in clients:
                    if other.client_id == cid:
                        await _apply_client_params(cid, volume=1.0, muted=False, notify_admins=False)
                    else:
                        await _apply_client_params(other.client_id, muted=True, notify_admins=False)
            await broadcast_clients_list()

            auto_level_state.update(
                {
                    "phase": "measuring",
                    "step": step_num,
                    "current_name": c.name,
                    "message": f"Đang phát Pink Noise trên '{c.name}' ({step_num}/{total_steps})...",
                }
            )
            await broadcast_auto_level()

            await asyncio.sleep(0.45)
            if cancel_ev.is_set():
                raise asyncio.CancelledError()

            spk_db = await asyncio.to_thread(
                engine.measure_mic_db, mic_device_index, 2.05, cancel_ev, on_mic_progress
            )
            measured_db[cid] = spk_db

        # Measure Local Output alongside phone speakers when enabled
        if include_local:
            if cancel_ev.is_set():
                raise asyncio.CancelledError()
            step_num += 1
            calibration_target_client_id = "__silence__"
            for other in targets:
                if other.client_id in clients:
                    await _apply_client_params(other.client_id, muted=True, notify_admins=False)
            await broadcast_clients_list()

            engine.set_suppress_local_output(False)
            engine.configure_local_output(enabled=True, volume=1.0, muted=False)
            auto_level_state.update(
                {
                    "phase": "measuring",
                    "step": step_num,
                    "current_name": names[LOCAL_OUTPUT_CALIB_ID],
                    "message": f"Đang phát Pink Noise trên '{names[LOCAL_OUTPUT_CALIB_ID]}' ({step_num}/{total_steps})...",
                }
            )
            await broadcast_auto_level()

            await asyncio.sleep(0.45)
            if cancel_ev.is_set():
                raise asyncio.CancelledError()

            lo_db = await asyncio.to_thread(
                engine.measure_mic_db, mic_device_index, 2.05, cancel_ev, on_mic_progress
            )
            measured_db[LOCAL_OUTPUT_CALIB_ID] = lo_db

        engine.set_pink_noise(False)
        calibration_target_client_id = None

        volumes, results = compute_auto_level_volumes(measured_db, ambient_db, names)
        for cid, (old_muted, old_vol) in prior_params.items():
            if cid in clients:
                new_vol = volumes.get(cid, old_vol)
                await _apply_client_params(
                    cid, volume=new_vol, muted=old_muted, notify_admins=False
                )
        if include_local and LOCAL_OUTPUT_CALIB_ID in volumes:
            engine.configure_local_output(
                enabled=True,
                volume=volumes[LOCAL_OUTPUT_CALIB_ID],
                muted=old_lo_muted,
            )
            save_persisted_config()
            await broadcast_admin({"type": "vu", "audio": engine.get_status()})
        applied_ok = True
        await broadcast_clients_list()

        auto_level_state.update(
            {
                "running": False,
                "phase": "done",
                "message": f"Đã cân âm lượng tự động xong cho {len(results)} loa!",
                "current_name": "",
                "results": results,
                "error": None,
            }
        )
        await broadcast_auto_level()

    except asyncio.CancelledError:
        auto_level_state.update(
            {
                "running": False,
                "phase": "cancelled",
                "message": "Đã hủy đo cân âm lượng tự động.",
                "current_name": "",
                "error": None,
            }
        )
        await broadcast_auto_level()
    except Exception as exc:
        auto_level_state.update(
            {
                "running": False,
                "phase": "error",
                "message": "",
                "current_name": "",
                "results": [],
                "error": str(exc),
            }
        )
        await broadcast_auto_level()
    finally:
        calibration_target_client_id = None
        engine.set_pink_noise(False)
        engine.set_click_test(prior_click)
        engine.set_suppress_local_output(False)
        if not applied_ok:
            for cid, (old_muted, old_vol) in prior_params.items():
                if cid in clients:
                    await _apply_client_params(
                        cid, volume=old_vol, muted=old_muted, notify_admins=False
                    )
            if include_local:
                engine.configure_local_output(
                    enabled=True,
                    volume=old_lo_vol,
                    muted=old_lo_muted,
                )
            await broadcast_clients_list()
        await broadcast_stream_info()
        _auto_level_cancel_ev = None


def _start_auto_level_task(mic_device_index: int | None) -> bool:
    global _auto_level_task, preferred_mic_name
    if _auto_level_task is not None and not _auto_level_task.done():
        return False
    if mic_device_index is not None:
        m = next((d for d in input_devices if d["index"] == int(mic_device_index)), None)
        if m:
            preferred_mic_name = m["name"]
            save_persisted_config()
    _auto_level_task = asyncio.create_task(_run_auto_leveling(mic_device_index))
    return True


def _cancel_auto_level_task() -> None:
    if _auto_level_cancel_ev is not None:
        _auto_level_cancel_ev.set()
    if _auto_level_task is not None and not _auto_level_task.done():
        _auto_level_task.cancel()


def _validate_ip_param(ip: str | None) -> str:
    if not ip:
        return selected_ip
    ip = ip.strip()
    try:
        parsed = ipaddress.IPv4Address(ip)
        return str(parsed)
    except ValueError:
        raise HTTPException(status_code=400, detail="Địa chỉ IPv4 không hợp lệ.")


def _refresh_all_cached_devices() -> dict[str, Any]:
    global loopback_devices, default_device_index
    global input_devices, default_input_index
    global output_devices, default_output_index
    devices, def_idx, audio_status = engine.refresh_devices()
    loopback_devices = devices
    default_device_index = def_idx
    input_devices, default_input_index = engine.list_input_devices()
    output_devices, default_output_index = engine.list_output_devices()
    return audio_status


async def _auto_recover_audio_loop() -> None:
    """Periodically attempt to recover WASAPI loopback capture after sleep/unplug errors."""
    consecutive_failures = 0
    try:
        while True:
            wait_sec = 10.0 if consecutive_failures >= 3 else 5.0
            await asyncio.sleep(wait_sec)
            if engine.click_test or engine.pink_noise:
                continue
            if engine.status != "error":
                consecutive_failures = 0
                continue
            try:
                audio_status = await asyncio.to_thread(_refresh_all_cached_devices)
            except Exception:
                consecutive_failures += 1
                continue
            if engine.status != "error":
                consecutive_failures = 0
                await broadcast_admin(
                    {
                        "type": "devices",
                        "devices": loopback_devices,
                        "default_device_index": default_device_index,
                        "input_devices": input_devices,
                        "default_input_index": _resolve_preferred_mic_index(),
                        "output_devices": output_devices,
                        "default_output_index": default_output_index,
                        "audio": audio_status,
                    }
                )
                await broadcast_stream_info()
            else:
                consecutive_failures += 1
    except asyncio.CancelledError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    global loopback_devices, default_device_index
    global input_devices, default_input_index
    global output_devices, default_output_index
    global _audio_pump_task, _telemetry_task, _auto_recover_task
    global primary_ip, candidate_ips, all_local_ips, selected_ip
    global base_buffer_ms, preferred_mic_name

    primary_ip, candidate_ips, all_local_ips = detect_lan_ips(SERVER_PORT)
    selected_ip = primary_ip

    loopback_devices, default_device_index = engine.list_loopback_devices()
    input_devices, default_input_index = engine.list_input_devices()
    output_devices, default_output_index = engine.list_output_devices()

    # Restore persisted configuration (if any)
    saved = load_persisted_config()
    if isinstance(saved.get("base_buffer_ms"), (int, float)):
        base_buffer_ms = max(60, min(200, int(saved["base_buffer_ms"])))
        engine.set_base_buffer_ms(base_buffer_ms)
    if saved.get("audio_mode") in AUDIO_MODES:
        engine.set_audio_mode(str(saved["audio_mode"]))
    if saved.get("selected_ip") in {c["ip"] for c in candidate_ips}:
        selected_ip = str(saved["selected_ip"])
    if isinstance(saved.get("mic_device_name"), str):
        preferred_mic_name = saved["mic_device_name"]

    target_cap_idx = default_device_index
    saved_cap_name = saved.get("capture_device_name")
    if saved_cap_name:
        matched_cap = next((d for d in loopback_devices if d["name"] == saved_cap_name), None)
        if matched_cap is not None:
            target_cap_idx = matched_cap["index"]

    if target_cap_idx is not None:
        engine.start_device(target_cap_idx)
    else:
        engine.start_device(None)

    saved_lo = saved.get("local_output")
    if isinstance(saved_lo, dict):
        lo_name = saved_lo.get("device_name")
        lo_idx = None
        if lo_name:
            matched_out = next((d for d in output_devices if d["name"] == lo_name), None)
            if matched_out is not None:
                lo_idx = matched_out["index"]
        engine.configure_local_output(
            enabled=bool(saved_lo.get("enabled", False)) and lo_idx is not None,
            device_index=lo_idx,
            delay_ms=int(saved_lo.get("delay_ms", 0)),
            volume=float(saved_lo.get("volume", 0.8)),
            muted=bool(saved_lo.get("muted", False)),
        )

    _audio_pump_task = asyncio.create_task(engine.run_pump(broadcast_audio_packet))
    _telemetry_task = asyncio.create_task(_admin_telemetry_loop())
    _auto_recover_task = asyncio.create_task(_auto_recover_audio_loop())

    print(
        f"[LAN Audio Sync v2] Dashboard: http://127.0.0.1:{SERVER_PORT} | "
        f"Client (QR): http://{selected_ip}:{SERVER_PORT}/client | "
        f"Mode: {engine.audio_mode} | Buffer: {base_buffer_ms}ms | "
        f"Device: {engine.selected_device_name or 'None'} | Deflate: OFF"
    )

    yield

    _cancel_auto_level_task()
    for task in (_auto_recover_task, _telemetry_task, _audio_pump_task):
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    for client in list(clients.values()):
        if client.sender_task is not None:
            client.sender_task.cancel()
    clients.clear()
    engine.shutdown()


app = FastAPI(title="LAN Multi-Room Audio Sync v2", lifespan=lifespan)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- Request Schemas ---
class DeviceRequest(BaseModel):
    device_index: int


class ModeRequest(BaseModel):
    mode: str | None = None
    stereo: bool | None = None


class BufferRequest(BaseModel):
    buffer_ms: int


class ClickTestRequest(BaseModel):
    enabled: bool


class ClientParamsRequest(BaseModel):
    delay_ms: int | None = None
    volume: float | None = None
    muted: bool | None = None
    name: str | None = None
    eq_bass: float | None = None
    eq_mid: float | None = None
    eq_treble: float | None = None


class MuteAllRequest(BaseModel):
    muted: bool


class AutoLevelStartRequest(BaseModel):
    mic_device_index: int | None = None


class LocalOutputRequest(BaseModel):
    enabled: bool
    device_index: int | None = None
    delay_ms: int | None = None
    volume: float | None = None
    muted: bool | None = None


class ScaleVolumeRequest(BaseModel):
    factor: float


# --- HTML & PWA Routes ---
@app.get("/")
async def admin_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "admin.html")


@app.get("/client")
async def client_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "client.html")


@app.get("/manifest.json")
async def pwa_manifest() -> FileResponse:
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/apple-touch-icon.png")
@app.get("/static/icon-192.png")
async def pwa_icon_192() -> Response:
    return Response(content=generate_app_icon_png(192), media_type="image/png")


# --- REST API ---
@app.get("/api/status")
async def api_status() -> JSONResponse:
    return JSONResponse(_build_snapshot())


@app.get("/api/qr")
async def api_qr(ip: str | None = Query(default=None)) -> JSONResponse:
    global selected_ip
    chosen_ip = _validate_ip_param(ip)
    if chosen_ip != selected_ip:
        selected_ip = chosen_ip
        save_persisted_config()
    url = _build_client_url(chosen_ip)
    return JSONResponse(
        {
            "ip": chosen_ip,
            "client_url": url,
            "qr_svg": generate_qr_svg(url),
        }
    )


@app.post("/api/network/refresh")
async def api_refresh_network() -> JSONResponse:
    payload = await _refresh_network_ips()
    return JSONResponse(payload)


@app.post("/api/devices/refresh")
async def api_refresh_devices() -> JSONResponse:
    audio_status = _refresh_all_cached_devices()
    pref_mic_idx = _resolve_preferred_mic_index()
    await broadcast_admin(
        {
            "type": "devices",
            "devices": loopback_devices,
            "default_device_index": default_device_index,
            "input_devices": input_devices,
            "default_input_index": pref_mic_idx,
            "output_devices": output_devices,
            "default_output_index": default_output_index,
            "audio": audio_status,
        }
    )
    await broadcast_stream_info()
    return JSONResponse(
        {
            "devices": loopback_devices,
            "default_device_index": default_device_index,
            "input_devices": input_devices,
            "default_input_index": pref_mic_idx,
            "output_devices": output_devices,
            "audio": audio_status,
        }
    )


@app.post("/api/device")
async def api_select_device(req: DeviceRequest) -> JSONResponse:
    audio_status = engine.start_device(req.device_index)
    save_persisted_config()
    await broadcast_stream_info()
    return JSONResponse({"audio": audio_status})


@app.post("/api/mode")
async def api_set_mode(req: ModeRequest) -> JSONResponse:
    if req.mode in AUDIO_MODES:
        audio_status = engine.set_audio_mode(req.mode)
    elif req.stereo is not None:
        audio_status = engine.set_stereo(req.stereo)
    else:
        raise HTTPException(status_code=400, detail="Chế độ âm thanh không hợp lệ.")
    save_persisted_config()
    await broadcast_stream_info()
    return JSONResponse({"audio": audio_status})


@app.post("/api/buffer")
async def api_set_buffer(req: BufferRequest) -> JSONResponse:
    val = await _set_base_buffer(req.buffer_ms)
    return JSONResponse({"base_buffer_ms": val})


@app.post("/api/click-test")
async def api_click_test(req: ClickTestRequest) -> JSONResponse:
    audio_status = engine.set_click_test(req.enabled)
    await broadcast_stream_info()
    return JSONResponse({"audio": audio_status})


@app.post("/api/mic")
async def api_select_mic(req: DeviceRequest) -> JSONResponse:
    global preferred_mic_name
    matched = next((d for d in input_devices if d["index"] == req.device_index), None)
    if matched is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy thiết bị Micro này.")
    preferred_mic_name = matched["name"]
    save_persisted_config()
    return JSONResponse({"mic_device_index": req.device_index, "mic_device_name": preferred_mic_name})


@app.post("/api/local-output")
async def api_local_output(req: LocalOutputRequest) -> JSONResponse:
    lo_status = engine.configure_local_output(
        enabled=req.enabled,
        device_index=req.device_index,
        delay_ms=req.delay_ms,
        volume=req.volume,
        muted=req.muted,
    )
    save_persisted_config()
    await broadcast_admin({"type": "vu", "audio": engine.get_status()})
    return JSONResponse({"local_output": lo_status, "audio": engine.get_status()})


@app.post("/api/auto-level/start")
async def api_auto_level_start(req: AutoLevelStartRequest) -> JSONResponse:
    started = _start_auto_level_task(req.mic_device_index)
    return JSONResponse({"started": started, "auto_level": dict(auto_level_state)})


@app.post("/api/auto-level/cancel")
async def api_auto_level_cancel() -> JSONResponse:
    _cancel_auto_level_task()
    return JSONResponse({"cancelled": True})


@app.post("/api/clients/{client_id}/params")
async def api_update_client_params(client_id: str, req: ClientParamsRequest) -> JSONResponse:
    try:
        updated = await _apply_client_params(
            client_id=client_id,
            delay_ms=req.delay_ms,
            volume=req.volume,
            muted=req.muted,
            name=req.name,
            eq_bass=req.eq_bass,
            eq_mid=req.eq_mid,
            eq_treble=req.eq_treble,
        )
        return JSONResponse({"client": updated})
    except KeyError:
        raise HTTPException(status_code=404, detail="Không tìm thấy loa này.")


@app.post("/api/clients/mute-all")
async def api_mute_all(req: MuteAllRequest) -> JSONResponse:
    for cid in list(clients.keys()):
        if cid in clients:
            await _apply_client_params(client_id=cid, muted=req.muted, notify_admins=False)
    await broadcast_clients_list()
    return JSONResponse({"clients": _serialize_clients(), "muted": req.muted})


@app.post("/api/clients/{client_id}/identify")
async def api_identify_client(client_id: str) -> JSONResponse:
    client = clients.get(client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy loa này.")
    client.enqueue_control({"type": "identify"})
    return JSONResponse({"ok": True, "client_id": client_id})


@app.post("/api/clients/scale-volume")
async def api_scale_volume(req: ScaleVolumeRequest) -> JSONResponse:
    updated = await _scale_all_volumes(req.factor)
    return JSONResponse({"clients": updated})


@app.post("/api/clients/reset-delays")
async def api_reset_delays() -> JSONResponse:
    updated = await _reset_all_delays()
    return JSONResponse({"clients": updated})


# --- WebSocket Endpoints ---
@app.websocket("/ws/client")
async def ws_client_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    client_ip = ws.client.host if ws.client else ""
    is_local_feedback = client_ip in all_local_ips or client_ip.startswith("127.")

    client_id = f"spk-{uuid.uuid4().hex[:6]}"
    session = SpeakerClient(
        client_id=client_id,
        name=f"Loa {client_id[-4:].upper()}",
        ip=client_ip,
        is_local_feedback=is_local_feedback,
        ws=ws,
    )
    session.sender_task = asyncio.create_task(_client_sender_loop(session))
    clients[client_id] = session
    await broadcast_clients_list()

    try:
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")

            if mtype == "ping":
                session.enqueue_control(
                    {
                        "type": "pong",
                        "t0": msg.get("t0", 0),
                        "server_ts": server_now_ms(),
                    }
                )
                continue

            if mtype == "hello":
                requested_id = str(msg.get("client_id", "")).strip()
                if requested_id and re.match(r"^[a-zA-Z0-9_-]{3,40}$", requested_id):
                    old_id = session.client_id
                    if old_id != requested_id:
                        existing = clients.get(requested_id)
                        if existing is not None and existing is not session:
                            if existing.sender_task is not None:
                                existing.sender_task.cancel()
                            asyncio.create_task(
                                _safe_close_ws(existing.ws, code=1000, reason="replaced")
                            )
                        clients.pop(old_id, None)
                        session.client_id = requested_id
                        clients[requested_id] = session

                name = str(msg.get("name", "")).strip()[:40]
                if name:
                    session.name = name
                if "delay_ms" in msg:
                    session.delay_ms = max(0, min(600, int(round(float(msg["delay_ms"]) / 5.0) * 5)))
                if "volume" in msg:
                    session.volume = _clamp_vol(float(msg["volume"]))
                if "muted" in msg:
                    session.muted = bool(msg["muted"])
                if "eq_bass" in msg:
                    session.eq_bass = _clamp_eq(float(msg["eq_bass"]))
                if "eq_mid" in msg:
                    session.eq_mid = _clamp_eq(float(msg["eq_mid"]))
                if "eq_treble" in msg:
                    session.eq_treble = _clamp_eq(float(msg["eq_treble"]))
                if "playing" in msg:
                    session.playing = bool(msg["playing"])
                session.status = "playing" if session.playing else "connected"

                audio_status = engine.get_status()
                session.enqueue_control(
                    {
                        "type": "welcome",
                        "client_id": session.client_id,
                        "is_local_feedback": session.is_local_feedback,
                        "server_ts": server_now_ms(),
                        "sample_rate": audio_status["sample_rate"],
                        "channels": audio_status["channels"],
                        "stereo": audio_status["stereo"],
                        "audio_mode": audio_status["audio_mode"],
                        "click_test": audio_status["click_test"],
                        "pink_noise": audio_status["pink_noise"],
                        "base_buffer_ms": base_buffer_ms,
                    }
                )
                await broadcast_clients_list()
                continue

            if mtype == "state":
                changed_important = False
                if "name" in msg:
                    clean = str(msg["name"]).strip()[:40]
                    if clean and clean != session.name:
                        session.name = clean
                        changed_important = True
                if "delay_ms" in msg:
                    new_delay = max(0, min(600, int(round(float(msg["delay_ms"]) / 5.0) * 5)))
                    if new_delay != session.delay_ms:
                        session.delay_ms = new_delay
                        changed_important = True
                if "volume" in msg:
                    new_vol = _clamp_vol(float(msg["volume"]))
                    if abs(new_vol - session.volume) > 0.001:
                        session.volume = new_vol
                        changed_important = True
                if "muted" in msg:
                    new_muted = bool(msg["muted"])
                    if new_muted != session.muted:
                        session.muted = new_muted
                        changed_important = True
                for eq_field in ("eq_bass", "eq_mid", "eq_treble"):
                    if eq_field in msg:
                        nv = _clamp_eq(float(msg[eq_field]))
                        if abs(nv - getattr(session, eq_field)) > 0.01:
                            setattr(session, eq_field, nv)
                            changed_important = True
                if "playing" in msg:
                    new_playing = bool(msg["playing"])
                    if new_playing != session.playing:
                        session.playing = new_playing
                        changed_important = True
                        if not session.playing:
                            session.clear_audio_queue()
                if "rtt_ms" in msg:
                    session.rtt_ms = max(0.0, float(msg["rtt_ms"]))
                if "buffer_ms" in msg:
                    session.buffer_ms = float(msg["buffer_ms"])
                if "drift_ms" in msg:
                    session.drift_ms = float(msg["drift_ms"])
                if "underruns" in msg:
                    session.underruns = max(0, int(msg["underruns"]))
                if "packets_lost" in msg:
                    session.packets_lost = max(0, int(msg["packets_lost"]))
                if "status" in msg:
                    session.status = str(msg["status"])[:24]

                if changed_important:
                    await broadcast_clients_list()
                continue

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if session.sender_task is not None:
            session.sender_task.cancel()
        if clients.get(session.client_id) is session:
            clients.pop(session.client_id, None)
            await broadcast_clients_list()


@app.websocket("/ws/admin")
async def ws_admin_endpoint(ws: WebSocket) -> None:
    global selected_ip
    await ws.accept()
    admin_sockets.add(ws)
    try:
        snapshot = _build_snapshot()
        await ws.send_json({"type": "snapshot", **snapshot})

        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")

            if mtype == "set_device":
                idx = msg.get("device_index")
                if idx is not None:
                    engine.start_device(int(idx))
                    save_persisted_config()
                    await broadcast_stream_info()

            elif mtype == "refresh_devices":
                audio_status = _refresh_all_cached_devices()
                await broadcast_admin(
                    {
                        "type": "devices",
                        "devices": loopback_devices,
                        "default_device_index": default_device_index,
                        "input_devices": input_devices,
                        "default_input_index": _resolve_preferred_mic_index(),
                        "output_devices": output_devices,
                        "default_output_index": default_output_index,
                        "audio": audio_status,
                    }
                )
                await broadcast_stream_info()

            elif mtype == "set_mode":
                mode = str(msg.get("mode", "stereo_pcm"))
                if mode in AUDIO_MODES:
                    engine.set_audio_mode(mode)
                    save_persisted_config()
                    await broadcast_stream_info()

            elif mtype == "set_stereo":
                engine.set_stereo(bool(msg.get("stereo", True)))
                save_persisted_config()
                await broadcast_stream_info()

            elif mtype == "set_buffer":
                raw_buf = msg.get("buffer_ms")
                if raw_buf is not None:
                    await _set_base_buffer(int(raw_buf))

            elif mtype == "set_click_test":
                engine.set_click_test(bool(msg.get("enabled", False)))
                await broadcast_stream_info()

            elif mtype == "set_mic":
                idx = msg.get("device_index")
                if idx is not None:
                    matched = next((d for d in input_devices if d["index"] == int(idx)), None)
                    if matched is not None:
                        global preferred_mic_name
                        preferred_mic_name = matched["name"]
                        save_persisted_config()

            elif mtype == "set_local_output":
                engine.configure_local_output(
                    enabled=bool(msg.get("enabled", False)),
                    device_index=msg.get("device_index"),
                    delay_ms=msg.get("delay_ms"),
                    volume=msg.get("volume"),
                    muted=msg.get("muted"),
                )
                save_persisted_config()
                await broadcast_admin({"type": "vu", "audio": engine.get_status()})

            elif mtype == "identify_client":
                cid = str(msg.get("client_id", ""))
                c_obj = clients.get(cid)
                if c_obj is not None:
                    c_obj.enqueue_control({"type": "identify"})

            elif mtype == "scale_all_volumes":
                raw_factor = msg.get("factor")
                if raw_factor is not None:
                    await _scale_all_volumes(float(raw_factor))

            elif mtype == "start_auto_level":
                mic_idx = msg.get("mic_device_index")
                _start_auto_level_task(int(mic_idx) if mic_idx is not None else None)

            elif mtype == "cancel_auto_level":
                _cancel_auto_level_task()

            elif mtype == "update_client":
                cid = str(msg.get("client_id", ""))
                if cid in clients:
                    await _apply_client_params(
                        client_id=cid,
                        delay_ms=msg.get("delay_ms"),
                        volume=msg.get("volume"),
                        muted=msg.get("muted"),
                        name=msg.get("name"),
                        eq_bass=msg.get("eq_bass"),
                        eq_mid=msg.get("eq_mid"),
                        eq_treble=msg.get("eq_treble"),
                    )

            elif mtype == "mute_all":
                muted_val = bool(msg.get("muted", True))
                for cid in list(clients.keys()):
                    if cid in clients:
                        await _apply_client_params(
                            client_id=cid, muted=muted_val, notify_admins=False
                        )
                await broadcast_clients_list()

            elif mtype == "reset_all_delays":
                await _reset_all_delays()

            elif mtype == "refresh_ips":
                await _refresh_network_ips()

            elif mtype == "select_ip":
                raw_ip = str(msg.get("ip", "")).strip()
                try:
                    ipaddress.IPv4Address(raw_ip)
                    selected_ip = raw_ip
                    save_persisted_config()
                    url = _build_client_url(selected_ip)
                    await broadcast_admin(
                        {
                            "type": "qr",
                            "ip": selected_ip,
                            "client_url": url,
                            "qr_svg": generate_qr_svg(url),
                        }
                    )
                except ValueError:
                    pass

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        admin_sockets.discard(ws)


if __name__ == "__main__":
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="LAN Multi-Room Audio Sync v2 Server")
    parser.add_argument("--port", type=int, default=SERVER_PORT, help="Cổng server (mặc định 8000)")
    args = parser.parse_args()
    SERVER_PORT = parse_port(args.port, SERVER_PORT)

    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=SERVER_PORT,
        reload=False,
        ws_per_message_deflate=False,
        ws_ping_interval=15.0,
        ws_ping_timeout=15.0,
        access_log=False,
    )
