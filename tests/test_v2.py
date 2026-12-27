"""Standalone automated test suite for LAN Multi-Room Audio Sync v2.

Run from the repository root:
    python tests/test_v2.py
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import numpy as np
import websockets

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import audio_capture  # noqa: E402
import ima_adpcm  # noqa: E402
import server  # noqa: E402
import tray_app  # noqa: E402

PYTHON_EXE = sys.executable
TEST_PORT = 8014
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"
WS_CLIENT = f"ws://127.0.0.1:{TEST_PORT}/ws/client"
WS_ADMIN = f"ws://127.0.0.1:{TEST_PORT}/ws/admin"
HEADER_STRUCT = audio_capture.HEADER_STRUCT


def _calc_snr(orig: np.ndarray, dec: np.ndarray) -> float:
    s = orig.astype(np.float64)
    e = s - dec.astype(np.float64)
    return 10.0 * math.log10(np.mean(s * s) / max(np.mean(e * e), 1e-12))


def run_unit_tests() -> None:
    # 1. IMA-ADPCM 4-bit codec: payload size, SNR, packet-loss isolation, full-scale safety
    sr = 48000
    chunk = 960
    t = np.arange(chunk * 10, dtype=np.float64) / sr
    left = (
        0.45 * np.sin(2 * np.pi * 220 * t)
        + 0.30 * np.sin(2 * np.pi * 440 * t)
        + 0.15 * np.sin(2 * np.pi * 1200 * t)
    ) * 24000
    right = (
        0.40 * np.sin(2 * np.pi * 330 * t)
        + 0.35 * np.sin(2 * np.pi * 660 * t)
        + 0.15 * np.sin(2 * np.pi * 1800 * t)
    ) * 24000
    music = np.column_stack((left, right)).astype("<i2")

    enc = ima_adpcm.StereoImaAdpcmEncoder()
    packets = [enc.encode_stereo_i16(music[i * chunk : (i + 1) * chunk]) for i in range(10)]
    assert all(len(p) == 968 for p in packets)

    avg_snr_l = float(
        np.mean(
            [
                _calc_snr(
                    music[i * chunk : (i + 1) * chunk, 0],
                    ima_adpcm.decode_stereo_adpcm(packets[i])[:, 0],
                )
                for i in range(2, 10)
            ]
        )
    )
    avg_snr_r = float(
        np.mean(
            [
                _calc_snr(
                    music[i * chunk : (i + 1) * chunk, 1],
                    ima_adpcm.decode_stereo_adpcm(packets[i])[:, 1],
                )
                for i in range(2, 10)
            ]
        )
    )
    assert avg_snr_l > 28.0 and avg_snr_r > 26.0

    # Dropping packet #4 must not affect decoding of packet #5
    dec_direct = ima_adpcm.decode_stereo_adpcm(packets[5])
    _ = ima_adpcm.decode_stereo_adpcm(packets[3])
    dec_after_drop = ima_adpcm.decode_stereo_adpcm(packets[5])
    assert np.array_equal(dec_direct, dec_after_drop)

    # Bit-exact parity between C-accelerated path (when available) and pure-Python fallback
    if ima_adpcm.USING_C_ACCEL:
        enc_c = ima_adpcm.StereoImaAdpcmEncoder()
        enc_py = ima_adpcm.StereoImaAdpcmEncoder()
        edge = np.empty((960, 2), dtype="<i2")
        edge[::2, 0] = 32767
        edge[1::2, 0] = -32768
        edge[::2, 1] = -32768
        edge[1::2, 1] = 32767
        assert enc_c.encode_stereo_i16(edge) == enc_py._encode_stereo_pure(edge)

    print(
        f"[OK] Unit: IMA-ADPCM 4-bit (C-accel={ima_adpcm.USING_C_ACCEL}, 968B/pkt, "
        f"SNR L={avg_snr_l:.1f}dB R={avg_snr_r:.1f}dB)"
    )

    # 2. Batch capture timestamping alignment
    now_ms = 1000.0
    anchor_ms = 0.0
    samples_emitted = 0
    offset = 0
    ts_list = []
    for _ in range(3):
        offset += chunk
        pkt_ts, anchor_ms, samples_emitted = audio_capture.compute_segment_timestamp(
            now_ms=now_ms,
            total_frames=3 * chunk,
            offset_after_seg=offset,
            sr=sr,
            anchor_ms=anchor_ms,
            samples_emitted=samples_emitted,
        )
        samples_emitted += chunk
        ts_list.append(pkt_ts)
    assert ts_list == [960.0, 980.0, 1000.0], ts_list
    print(f"[OK] Unit: Batch capture timestamps exact {ts_list}")

    # 3. Atomic config.json save/load & corrupt JSON fallback + tray log rotation
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "config.json"
        expected_cfg = {
            "audio_mode": "stereo_adpcm",
            "base_buffer_ms": 140,
            "capture_device_name": "CABLE Input (VB-Audio Virtual Cable) [Loopback]",
            "selected_ip": "192.0.2.10",
            "mic_device_name": "Microphone Array (Realtek(R) Audio)",
            "local_output": {
                "enabled": True,
                "device_name": "Speakers (Realtek(R) Audio)",
                "delay_ms": 125,
                "volume": 1.65,
                "muted": True,
            },
        }
        server.save_persisted_config(path=cfg_path, payload=expected_cfg)
        assert server.load_persisted_config(path=cfg_path) == expected_cfg
        assert not cfg_path.with_suffix(".json.tmp").exists()

        cfg_path.write_text("{invalid json", encoding="utf-8")
        assert server.load_persisted_config(path=cfg_path) == {}

        log_f = Path(td) / "tray.log"
        log_f.write_bytes(b"x" * 2048)
        assert tray_app.rotate_log_if_needed(log_f, max_bytes=1024) is True
        assert not log_f.exists() and log_f.with_suffix(".log.old").exists()
    print("[OK] Unit: config.json atomic save/load, corrupt fallback & tray log rotation")

    # 4. Volume 0..200% soft-clipper DSP check
    quiet = np.array([[4000, -4000]], dtype="<i2")
    boosted_quiet = audio_capture.apply_volume_soft_clip(quiet, 2.0)
    assert abs(int(boosted_quiet[0, 0]) - 8000) <= 5
    loud_sine = (np.sin(2 * np.pi * 440 * (np.arange(960) / 48000.0)) * 30000).astype("<i2")
    soft_out = audio_capture.apply_volume_soft_clip(np.column_stack((loud_sine, loud_sine)), 2.0)
    peak_soft = int(np.max(np.abs(soft_out)))
    assert 29000 < peak_soft < 32767
    assert int(np.max(np.abs(audio_capture.apply_volume_soft_clip(soft_out, 0.0)))) == 0
    print(f"[OK] Unit: Soft-clipper (linear below knee, peak={peak_soft} @ 200% boost)")

    # 5. LocalDelayedOutput continuous cursor & mute sync check
    lo = audio_capture.LocalDelayedOutput()
    lo.active = True
    lo._out_sr = 48000
    lo._ring_frames = 57600
    lo._ring = np.zeros((57600, 2), dtype="<i2")
    lo._write_pos = 0
    lo._read_pos = 0
    lo._primed = False
    lo._need_fade_in = False
    lo._delay_ms = 100
    lo._volume = 1.0
    lo._muted = True
    blocks = []
    for k in range(12):
        ramp = np.arange(k * 960, (k + 1) * 960, dtype="<i2")
        lo.push_frames(np.column_stack((ramp, ramp)), 48000)
        lo._need_fade_in = False
        if k == 8:
            lo.set_muted(False)
            lo._need_fade_in = False
        blocks.append(lo.read_next_block(480))
        blocks.append(lo.read_next_block(480))
    out = np.vstack(blocks)[:, 0]
    assert np.all(out[:7680] == 0)
    assert int(out[7680]) == 2880
    assert np.array_equal(out[7680:11520], np.arange(2880, 6720, dtype="<i2"))
    # Flush / re-prime after silence must NOT replay stale samples from previous ring contents
    lo.flush()
    fresh = np.full((960, 2), 1234, dtype="<i2")
    lo.push_frames(fresh, 48000)
    lo._need_fade_in = False
    after_flush = lo.read_next_block(480)[:, 0]
    assert np.all(after_flush == 0), "Stale audio leaked after flush/re-prime!"
    print("[OK] Unit: LocalDelayedOutput continuous cursor, mute sync & flush (zero stale replay)")

    # 5b. Zero-allocation convert_int16_stereo_fast full-scale (-32768 / 32767) accuracy
    extreme = np.array([[-32768, 1000], [500, 32767]], dtype="<i2")
    fast_res = audio_capture.convert_int16_stereo_fast(extreme.tobytes(), stereo=True)
    assert fast_res is not None
    _, max_abs, l_pk, r_pk, _ = fast_res
    assert max_abs == 32768 and abs(l_pk - 1.0) < 1e-6 and r_pk < 1.0
    print("[OK] Unit: convert_int16_stereo_fast handles full-scale -32768 cleanly")

    # 6. Physical microphone priority, preferred mic index resolution & silent mic warning (< -75 dBFS)
    fake_inputs = [
        {"index": 1, "name": "CABLE Output (VB-Audio Virtual Cable)", "is_default": True},
        {"index": 2, "name": "Stereo Mix (Realtek Audio)", "is_default": False},
        {"index": 3, "name": "Microphone Array (Realtek(R) Audio)", "is_default": False},
    ]
    sorted_in, best_idx = audio_capture.select_preferred_input_device(fake_inputs, default_in_idx=1)
    assert best_idx == 3 and sorted_in[0]["is_virtual"] is False
    old_inputs, old_def_in, old_pref = server.input_devices, server.default_input_index, server.preferred_mic_name
    try:
        server.input_devices = [
            {"index": 10, "name": "USB Mic"},
            {"index": 11, "name": "Microphone Array (Realtek(R) Audio)"},
        ]
        server.default_input_index = 11
        server.preferred_mic_name = "USB Mic"
        assert server._resolve_preferred_mic_index() == 10
        server.preferred_mic_name = "Unplugged Mic"
        assert server._resolve_preferred_mic_index() == 11
    finally:
        server.input_devices, server.default_input_index, server.preferred_mic_name = old_inputs, old_def_in, old_pref
    warn = server.check_mic_ambient_valid(-80.0)
    assert warn is not None and "-75 dBFS" in warn and "Privacy" in warn
    assert server.check_mic_ambient_valid(-50.0) is None
    print("[OK] Unit: Physical mic priority, index shift resolution & silent mic (< -75 dBFS) guard")

    # 7. Auto leveling gain calculation including Local Output
    vols, _ = server.compute_auto_level_volumes(
        {"a": -20.0, "b": -24.0, server.LOCAL_OUTPUT_CALIB_ID: -28.0},
        ambient_db=-50.0,
        names={"a": "Speaker A", "b": "Speaker B", server.LOCAL_OUTPUT_CALIB_ID: "Local"},
    )
    assert abs(vols["a"] - 0.80) <= 0.02 and abs(vols["b"] - 1.26) <= 0.02
    assert vols[server.LOCAL_OUTPUT_CALIB_ID] == 2.0
    print(f"[OK] Unit: Auto leveling gain math verified {vols}")

    # 8. Port parsing validation
    assert server.parse_port("8080") == 8080
    assert server.parse_port(8015) == 8015
    assert server.parse_port("0", 8000) == 8000
    assert server.parse_port("99999", 8000) == 8000
    assert server.parse_port("abc", 8000) == 8000
    assert server.parse_port(None, 8000) == 8000
    print("[OK] Unit: server.parse_port validation verified")

    # 9. Windows launcher scripts: pure ASCII, strict CRLF, unified .deps_v2_installed marker
    for fname in ("start.bat", "start_tray.bat", "start_tray_hidden.vbs"):
        raw = (PROJECT_DIR / fname).read_bytes()
        assert all(b < 128 for b in raw), f"Non-ASCII byte found in {fname}"
        assert b"\n" not in raw.replace(b"\r\n", b""), f"Bare LF found in {fname}"
        text = raw.decode("ascii")
        assert ".deps_v2_installed" in text, f"Missing unified marker in {fname}"
    start_bat = (PROJECT_DIR / "start.bat").read_text(encoding="ascii")
    assert "pystray" in start_bat and "PIL" in start_bat
    print("[OK] Unit: Launchers pure ASCII + CRLF + unified .deps_v2_installed verified")


def _http_get(path: str) -> tuple[int, bytes, str]:
    with urllib.request.urlopen(BASE_URL + path, timeout=5) as resp:
        return resp.status, resp.read(), resp.headers.get("Content-Type", "")


def _wait_for_server(timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            code, _, _ = _http_get("/api/status")
            if code == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("Server failed to start within timeout")


async def _collect_until(ws, predicate, timeout: float = 5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.time()))
        if predicate(msg):
            return msg
    raise AssertionError("Timed out waiting for expected WebSocket message")


async def run_live_tests() -> None:
    async with websockets.connect(WS_ADMIN) as admin_ws, websockets.connect(
        WS_CLIENT, max_size=2**20
    ) as c1, websockets.connect(WS_CLIENT, max_size=2**20) as c2:
        # Confirm permessage-deflate is disabled
        ext = ""
        if hasattr(c1, "response") and c1.response is not None:
            ext = c1.response.headers.get("Sec-WebSocket-Extensions", "")
        assert "permessage-deflate" not in ext.lower(), f"Deflate still enabled: {ext}"

        snap = json.loads(await asyncio.wait_for(admin_ws.recv(), timeout=5))
        assert snap["type"] == "snapshot" and "muted" in snap["audio"]["local_output"]

        for ws, cid, vol in ((c1, "test-a", 0.80), (c2, "test-b", 1.50)):
            await ws.send(
                json.dumps(
                    {
                        "type": "hello",
                        "client_id": cid,
                        "name": cid.upper(),
                        "volume": vol,
                        "playing": True,
                    }
                )
            )
            await _collect_until(
                ws, lambda m: isinstance(m, str) and json.loads(m).get("type") == "welcome"
            )

        # Streaming mode size checks with Click Test
        await admin_ws.send(json.dumps({"type": "set_click_test", "enabled": True}))
        for mode, expected_len in (
            ("stereo_pcm", 3840),
            ("mono_pcm", 1920),
            ("stereo_adpcm", 968),
        ):
            await admin_ws.send(json.dumps({"type": "set_mode", "mode": mode}))
            pkt = await _collect_until(
                c1,
                lambda m, el=expected_len: isinstance(m, bytes) and (len(m) - 16) == el,
            )
            assert len(pkt) - 16 == expected_len
        print("[OK] Live: All 3 modes verified (3840B / 1920B / 968B, deflate OFF)")

        # Identify chime & proportional group volume scaling
        await admin_ws.send(json.dumps({"type": "identify_client", "client_id": "test-a"}))
        await _collect_until(
            c1, lambda m: isinstance(m, str) and json.loads(m).get("type") == "identify"
        )
        await admin_ws.send(json.dumps({"type": "scale_all_volumes", "factor": 0.9}))
        p1 = json.loads(
            await _collect_until(
                c1,
                lambda m: isinstance(m, str)
                and json.loads(m).get("type") == "set_params"
                and "volume" in json.loads(m),
            )
        )
        p2 = json.loads(
            await _collect_until(
                c2,
                lambda m: isinstance(m, str)
                and json.loads(m).get("type") == "set_params"
                and "volume" in json.loads(m),
            )
        )
        assert abs(p1["volume"] - 0.72) < 0.01 and abs(p2["volume"] - 1.35) < 0.01
        print("[OK] Live: Identify chime & proportional group volume scaling verified")

        # 3-band EQ & 200% boost sync
        await admin_ws.send(
            json.dumps(
                {
                    "type": "update_client",
                    "client_id": "test-a",
                    "volume": 1.85,
                    "eq_bass": 6.0,
                    "eq_mid": -3.0,
                    "eq_treble": 4.5,
                }
            )
        )
        eq_msg = json.loads(
            await _collect_until(
                c1,
                lambda m: isinstance(m, str)
                and json.loads(m).get("type") == "set_params"
                and json.loads(m).get("volume") == 1.85,
            )
        )
        assert eq_msg["eq_bass"] == 6.0 and eq_msg["eq_mid"] == -3.0 and eq_msg["eq_treble"] == 4.5
        print("[OK] Live: Volume 185% + 3-band EQ sync verified")

        # Local Output feedback safety guard (only if a physical loopback matches an output)
        real_dev_name = audio_capture._strip_loopback_suffix(snap["audio"]["device_name"]).lower()
        same_out = next(
            (
                d
                for d in snap["output_devices"]
                if audio_capture._strip_loopback_suffix(d["name"]).lower() == real_dev_name
            ),
            None,
        )
        if same_out is not None:
            req = urllib.request.Request(
                BASE_URL + "/api/local-output",
                data=json.dumps(
                    {
                        "enabled": True,
                        "device_index": same_out["index"],
                        "delay_ms": 50,
                        "volume": 1.5,
                        "muted": True,
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                lo_resp = json.loads(resp.read().decode("utf-8"))
            assert lo_resp["local_output"]["enabled"] is False
            assert lo_resp["local_output"]["volume"] == 1.5
            assert lo_resp["local_output"]["muted"] is True
            print("[OK] Live: Local Output feedback safety guard verified")

        await admin_ws.send(json.dumps({"type": "set_click_test", "enabled": False}))
        await admin_ws.send(json.dumps({"type": "set_mode", "mode": "stereo_pcm"}))


def main() -> None:
    run_unit_tests()

    env = os.environ.copy()
    env["LAN_AUDIO_NO_SAVE"] = "1"
    proc = subprocess.Popen(
        [
            PYTHON_EXE,
            "-c",
            f"import uvicorn, server; server.SERVER_PORT={TEST_PORT}; "
            f"uvicorn.run(server.app, host='127.0.0.1', port={TEST_PORT}, "
            "ws_per_message_deflate=False, access_log=False)",
        ],
        cwd=str(PROJECT_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    try:
        _wait_for_server(15.0)

        code, body, _ = _http_get("/manifest.json")
        assert code == 200 and json.loads(body.decode("utf-8"))["start_url"] == "/client"
        code, png, ctype = _http_get("/apple-touch-icon.png")
        assert code == 200 and png.startswith(b"\x89PNG") and "image/png" in ctype

        code, c_bytes, _ = _http_get("/client")
        c_html = c_bytes.decode("utf-8")
        script = c_html.split("<script>", 1)[1]
        assert "audioWorklet" not in script and "AudioWorklet" not in script.replace("NO AudioWorklet", "")
        for tok in (
            "DynamicsCompressorNode",
            "createBiquadFilter",
            "createMediaStreamDestination",
            "IMA_STEP_TABLE",
            "blackoutOverlay",
            "rawDriftMs > 30.0",
            "updateVolumeUi",
            "persistAndSyncSoon",
            "lastAudioPacketAt",
            "sinceLastPktMs < 1200",
        ):
            assert tok in c_html, f"Missing '{tok}' in client.html"

        code, a_bytes, _ = _http_get("/")
        a_html = a_bytes.decode("utf-8")
        for tok in ("stereo_adpcm", "loMuteBtn", "alErrorAlert", "@media (max-width: 640px)"):
            assert tok in a_html, f"Missing '{tok}' in admin.html"

        print("[OK] HTTP/PWA/HTML contract checks passed (NO AudioWorklet)")
        asyncio.run(run_live_tests())
        print("\nALL TESTS PASSED!")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


if __name__ == "__main__":
    main()
