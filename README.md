# LAN Multi-Room Audio Sync v2

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-WebSocket-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Windows WASAPI](https://img.shields.io/badge/Windows-WASAPI%20Loopback-0078D6?logo=windows&logoColor=white)](https://github.com/s0d3s/PyAudioWPatch)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> Vietnamese user guide: see [HUONG_DAN.md](HUONG_DAN.md).

## Problem & Solution

Windows and iOS cannot reliably broadcast synchronized Bluetooth A2DP audio to multiple heterogeneous speakers simultaneously — hardware codec buffering varies wildly across brands (50–250 ms), creating distracting echo.

**LAN Multi-Room Audio Sync** captures system audio directly via **Windows WASAPI Loopback** (zero extra drivers required), streams low-latency binary frames over local Wi-Fi WebSockets to any mobile browser connected to a Bluetooth speaker, and eliminates echo with **NTP-style clock sync**, **per-speaker delay compensation (0–600 ms)**, **Click Test metronome**, and **Pink Noise auto-leveling**.

## Architecture

```mermaid
flowchart LR
    A["Windows Audio / VB-Cable"] --> B["WASAPI Loopback (pyaudiowpatch)"]
    B --> C["Audio Engine (PCM / IMA-ADPCM 4-bit + DTX)"]
    C --> D["Local Output Ring Buffer (0–600 ms, Soft-Clip)"]
    C --> E["Per-Client Priority Async Queue (FastAPI WS)"]
    E --> F["Mobile Browser (Web Audio API + Limiter + 3-Band EQ)"]
    F --> G["Bluetooth Speakers"]
    D --> H["Local PC Speakers"]
```

## Key Engineering Highlights

- **Zero-HTTPS Mobile Compatibility:** Runs cleanly over plain `http://<LAN_IP>:8000` on **iOS Safari** and **Android Chrome** using `AudioContext` + `AudioBufferSourceNode` — intentionally avoiding `AudioWorklet` (blocked in non-secure contexts).
- **Per-Client Bounded Priority Queues:** Each speaker gets a single-writer 2-tier queue (`control_queue` prioritized over bounded `audio_queue`, `ws_per_message_deflate=False`) so a weak Wi-Fi phone drops its own stale frame without stalling other speakers or delaying `pong` packets.
- **Self-Contained 4-bit Stereo IMA-ADPCM Codec:** Pure-Python encoder accelerated by C-native `audioop.lin2adpcm` when available (exact bit-for-bit fallback on Python 3.13+) paired with a zero-dependency Vanilla JS decoder. Every 20 ms block carries its pre-block `(pred, idx)` state header (`<hBBhBB`), isolating packet loss.
- **Clock Sync, Smooth Drift Control & Calibration:** Burst NTP-style ping/pong + periodic 5 s sync, jitter buffer (`80 / 100 / 140 ms`), smooth `playbackRate` drift trim (`0.995–1.005` for `8–45 ms` drift, click-free crossfade resync `> 60 ms`), **1 Hz Click Test metronome**, **Pink Noise Auto Leveling** via laptop microphone (with `< -75 dBFS` muted-mic warning and physical mic prioritization), and per-speaker **Identify Chime**.
- **Audio Quality & Bandwidth Efficiency:** `0–200%` per-speaker gain behind a `DynamicsCompressorNode` soft limiter, **3-band `BiquadFilterNode` EQ** (Bass/Mid/Treble + presets), **DTX silence gate** (`1.5 s`), and optional **`LocalDelayedOutput`** ring buffer with feedback-loop safety guard.
- **Background Operations & Mobile UX:** Headless **Windows System Tray** daemon (`pythonw.exe` + Win32 single-instance mutex + Startup shortcut toggle + 1 MB rotating log), atomic `config.json` persistence, **PWA manifest**, **Media Session API** (`MediaStreamAudioDestinationNode` routing with automatic direct-output fallback), and pure `#000000` **OLED black-screen battery-saver mode**.

## Measured Benchmarks

Measured on Windows 11, Python 3.12, 48 kHz audio, 20 ms packet cadence (50 packets/sec), WebSocket `permessage-deflate` disabled:

| Mode | Frame Payload (20 ms) | Bitrate / Speaker | Bandwidth Savings | Measured Encode / Quality |
| --- | ---: | ---: | ---: | --- |
| **Stereo PCM (16-bit / 48 kHz)** | `3,840 B` | `~1,536 kbps` | Baseline | Lossless PCM |
| **Mono PCM (16-bit / 48 kHz)** | `1,920 B` | `~768 kbps` | `-50%` | Lossless Mono |
| **Stereo IMA-ADPCM (4-bit / 48 kHz)** | `968 B` | `~387 kbps` | `-75%` | `~1.48 ms` pure-Python (`~0.12 ms` C-accel) / 20 ms frame · SNR `42.3–46.6 dB` |

*(Each packet includes an additional 16-byte binary header `<IdHBB` containing `seq`, monotonic `server_ts_ms`, `sample_rate`, `channels`, and `flags`.)*

## Project Structure

```text
lan-multiroom-audio-sync/
├── audio_capture.py       # WASAPI Loopback, DTX, Pink Noise, Mic meter & LocalDelayedOutput
├── ima_adpcm.py           # Self-contained Stereo IMA-ADPCM 4-bit codec (C-accel + fallback)
├── server.py              # FastAPI + WebSocket server, QR SVG, Auto Leveling & config.json
├── tray_app.py            # Windows System Tray daemon (pythonw.exe, Mutex, Startup shortcut)
├── static/
│   ├── admin.html         # Responsive Server Dashboard (desktop & mobile)
│   ├── client.html        # Mobile Speaker Receiver PWA (Web Audio API, ADPCM, EQ, Limiter)
│   ├── manifest.json      # Web App Manifest ("Add to Home Screen")
│   └── icon.svg           # Vector app icon
├── tests/
│   └── test_v2.py         # Standalone unit + live E2E verification suite
├── start.bat              # Console launcher (pure ASCII CRLF)
├── start_tray.bat         # System Tray launcher (pure ASCII CRLF)
├── start_tray_hidden.vbs  # Silent zero-console System Tray launcher
├── requirements.txt       # Python dependencies
├── HUONG_DAN.md           # Vietnamese user guide
└── LICENSE                # MIT License
```

## Quick Start

### 1. Run on Windows (Recommended — Silent System Tray)
Double-click **`start_tray_hidden.vbs`** (or **`start_tray.bat`**). It creates `.venv` (Python 3.10–3.13), installs dependencies from `requirements.txt`, starts the server silently in the **System Tray**, and opens the Dashboard at `http://127.0.0.1:8000`.

For a visible console window with live logs, run **`start.bat`** instead.

### 2. Allow Port `8000` Through Windows Firewall (If Phones Cannot Connect)
Run PowerShell as **Administrator**:
```powershell
New-NetFirewallRule -DisplayName "LAN Audio Sync 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
```
Ensure your Wi-Fi profile is set to **Private network**, then scan the QR code on the Dashboard (`http://<LAN_IP>:8000/client`).

### 3. Optional: Local Output Delay via VB-Cable
To play synchronized audio on your PC speakers alongside mobile Bluetooth speakers without echo/feedback loops, install **[VB-Cable](https://vb-audio.com/Cable/)**, set `CABLE Input` as the Windows default playback device, capture `CABLE Input [Loopback]` in the Dashboard, and enable **Local Output Delay** targeting your physical PC speakers.

### 4. Run Automated Tests
```powershell
.venv\Scripts\python.exe tests/test_v2.py
```
The suite validates IMA-ADPCM SNR/packet-loss isolation, batch capture timestamping, atomic `config.json` persistence, soft-clipper DSP, `LocalDelayedOutput` continuous cursor/mute sync, physical microphone prioritization, muted-mic (`< -75 dBFS`) guard, live WebSocket 3-mode streaming, and `AudioWorklet`-free client checks.

## License

MIT License — see [LICENSE](LICENSE).
