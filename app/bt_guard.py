import stat
import os
import array
import math
import subprocess
import time
import wave
import requests
from config import BT_CARD, BT_A2DP_SINK, TUBIFY_PAUSE_URL, TUBIFY_RESUME_URL


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def is_pulse_ready(socket_path: str | None = None) -> bool:
    """Cek apakah socket PulseAudio tersedia dan valid sebelum memanggil pactl/paplay."""
    if not socket_path:
        pulse_env = os.getenv("PULSE_SERVER", "unix:/run/pulse/native").strip()
        if pulse_env.startswith("unix:"):
            socket_path = pulse_env[5:]
        else:
            return True
    try:
        st = os.stat(socket_path)
        return stat.S_ISSOCK(st.st_mode)
    except OSError:
        return False


def is_a2dp_available(sink_name: str | None = None) -> bool:
    """Cek ketersediaan sink Bluetooth A2DP secara aman tanpa error saat socket/speaker putus."""
    if not is_pulse_ready():
        return False
    target = sink_name or globals().get("BT_A2DP_SINK", "")
    try:
        res = subprocess.run(
            ["pactl", "list", "short", "sinks"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return False
        out = res.stdout or ""
        if target:
            return target in out
        return "bluez_sink." in out and "a2dp_sink" in out
    except Exception:
        return False


def set_profile(profile: str) -> None:
    _run(["pactl", "set-card-profile", BT_CARD, profile])


def pause_tubify() -> None:
    if TUBIFY_PAUSE_URL:
        try:
            requests.post(TUBIFY_PAUSE_URL, timeout=2)
        except Exception as e:
            print(f"[warn] Gagal pause Tubify: {e}")


def resume_tubify() -> None:
    if TUBIFY_RESUME_URL:
        try:
            requests.post(TUBIFY_RESUME_URL, timeout=2)
        except Exception as e:
            print(f"[warn] Gagal resume Tubify: {e}")


def _filter_hfp_wav(wav_path: str, sample_rate: int = 16000) -> None:
    """
    Filter ringan untuk audio HFP Olike SF9 (pure Python, hemat RAM):
    1. Hapus DC offset
    2. High-pass (~250 Hz) + Low-pass (~3200 Hz)
    3. Noise gate adaptif agar jeda diam tidak terbaca sebagai kata oleh STT
    """
    try:
        with wave.open(wav_path, "rb") as wf:
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())

        if sampwidth != 2 or n_channels != 1 or not raw:
            return

        samples = array.array("h")
        samples.frombytes(raw)
        n = len(samples)
        if n == 0:
            return

        # 1. Hapus DC offset
        mean = sum(samples) / n

        # Koefisien 1-pole filter
        dt = 1.0 / float(sr or sample_rate)
        rc_hp = 1.0 / (2.0 * math.pi * 250.0)
        alpha_hp = rc_hp / (rc_hp + dt)

        rc_lp = 1.0 / (2.0 * math.pi * 3200.0)
        alpha_lp = dt / (rc_lp + dt)

        # 2. Band-pass 250–3200 Hz
        filtered = [0.0] * n
        prev_x = 0.0
        prev_hp = 0.0
        prev_lp = 0.0
        for i, s in enumerate(samples):
            x = float(s) - mean
            hp = alpha_hp * (prev_hp + x - prev_x)
            lp = prev_lp + alpha_lp * (hp - prev_lp)
            filtered[i] = lp
            prev_x = x
            prev_hp = hp
            prev_lp = lp

        # 3. Noise gate berbasis RMS global
        rms = math.sqrt(sum(v * v for v in filtered) / n)
        gate_thresh = 0.0

        out = array.array("h", [0] * n)
        for i, v in enumerate(filtered):
            if abs(v) < gate_thresh:
                out[i] = 0
            else:
                # Soft limiter
                if v > 32767.0:
                    out[i] = 32767
                elif v < -32768.0:
                    out[i] = -32768
                else:
                    out[i] = int(v)

        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(out.tobytes())

        print(f"[hfp-filter] Selesai (sr={sr}Hz, rms={rms:.1f}, gate={gate_thresh:.1f})")
    except Exception as e:
        print(f"[hfp-filter-warn] Gagal filter WAV: {e}")


def hfp_capture_session(output_wav: str, source: str, duration_sec: int = 5) -> None:
    """
    Alur aman Push-to-Talk HFP Olike SF9:
    1. Pause Tubify
    2. Switch ke handsfree_head_unit
    3. Capture mic di-resample langsung ke 16kHz mono s16le via parec
    4. Jeda 1.2 detik setelah capture selesai
    5. Kembali ke a2dp_sink (output HFP Olike SF9 silent)
    6. Terapkan filter suara ringan di output_wav
    """
    pause_tubify()
    try:
        set_profile("handsfree_head_unit")
        time.sleep(0.5)  # Tunggu sink/source HFP siap

        cmd = [
            "parec",
            "--device", source,
            "--format=s16le",
            "--rate=16000",
            "--channels=1",
            "--file-format=wav",
            output_wav,
        ]
        proc = subprocess.Popen(cmd)
        try:
            proc.wait(timeout=duration_sec)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=2)

        # Jeda wajib >= 1 detik sebelum switch balik ke A2DP
        time.sleep(1.2)
    finally:
        set_profile("a2dp_sink")
        time.sleep(0.5)

    _filter_hfp_wav(output_wav, sample_rate=16000)


def get_bt_speaker_info() -> dict:
    """Ambil nama dan sink Bluetooth A2DP yang aktif secara dinamis dari PulseAudio."""
    if not is_pulse_ready():
        return {"connected": False, "sink": "", "name": ""}
    try:
        res = subprocess.run(
            ["pactl", "list", "sinks"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return {"connected": False, "sink": "", "name": ""}

        blocks = res.stdout.split("Sink #")
        for block in blocks[1:]:
            sink_name = ""
            desc = ""
            for line in block.splitlines():
                s = line.strip()
                if s.startswith("Name:") and not sink_name:
                    sink_name = s.split(":", 1)[1].strip()
                elif s.startswith("Description:") and not desc:
                    desc = s.split(":", 1)[1].strip()
                elif s.startswith("device.description =") and not desc:
                    desc = s.split("=", 1)[1].strip().strip('"')
                elif s.startswith("bluez.alias =") and not desc:
                    desc = s.split("=", 1)[1].strip().strip('"')
            if sink_name.startswith("bluez_sink.") or "bluez" in sink_name:
                clean_name = desc or sink_name
                return {"connected": True, "sink": sink_name, "name": clean_name}
    except Exception:
        pass
    return {"connected": False, "sink": "", "name": ""}
