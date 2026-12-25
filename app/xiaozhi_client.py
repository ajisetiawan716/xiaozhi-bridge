from pathlib import Path
import asyncio
import json
import os
import subprocess
import time
import websockets
from opuslib import Decoder
from config import AUDIO_MODE, ALSA_CAPTURE_DEVICE, BT_A2DP_SINK, BT_HFP_SOURCE
from bt_guard import is_a2dp_available, hfp_capture_session, resume_tubify

WS_URL = os.getenv("XIAOZHI_WS_URL", "wss://api.tenclass.net/xiaozhi/v1/")
DEVICE_ID = os.getenv("XIAOZHI_DEVICE_ID", "02:b3:e2:2e:fd:32")
CLIENT_ID = os.getenv("XIAOZHI_CLIENT_ID", "63e8e057-9eac-4063-8986-723271116656")
TOKEN = os.getenv("XIAOZHI_TOKEN", "").strip()
SAMPLE_RATE = int(os.getenv("AUDIO_SAMPLE_RATE", "16000"))
TTS_SAMPLE_RATE = 24000


def _build_headers() -> dict:
    headers = {
        "Device-Id": DEVICE_ID,
        "Client-Id": CLIENT_ID,
        "Protocol-Version": "1",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    return headers


def _start_tts_player() -> subprocess.Popen:
    if is_a2dp_available():
        cmd = [
            "paplay",
            "--device", BT_A2DP_SINK,
            "--raw",
            "--format=s16le",
            f"--rate={TTS_SAMPLE_RATE}",
            "--channels=1",
        ]
    else:
        cmd = [
            "aplay",
            "-D", "plug:dmixer",
            "-t", "raw",
            "-f", "S16_LE",
            "-r", str(TTS_SAMPLE_RATE),
            "-c", "1",
        ]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def _record_audio_once(wav_path: str, duration_sec: int = 4) -> None:
    if AUDIO_MODE == "hfp_ptt":
        hfp_capture_session(wav_path, source=BT_HFP_SOURCE, duration_sec=duration_sec)
    else:
        subprocess.run(
            [
                "arecord",
                "-D", ALSA_CAPTURE_DEVICE,
                "-f", "S16_LE",
                "-r", str(SAMPLE_RATE),
                "-c", "1",
                "-d", str(duration_sec),
                wav_path,
            ],
            check=True,
        )


async def interactive_chat(duration_sec: int = 4) -> None:
    wav_in = "/tmp/xiaozhi/in_turn.wav"
    headers = _build_headers()
    print(f"[info] Menghubungkan ke {WS_URL} ...")

    async with websockets.connect(WS_URL, additional_headers=headers) as ws:
        # 1. Handshake sekali di awal sesi
        await ws.send(json.dumps({
            "type": "hello",
            "version": 1,
            "transport": "websocket",
            "audio_params": {
                "format": "pcm",
                "sample_rate": SAMPLE_RATE,
                "channels": 1,
                "frame_duration": 60,
            },
        }))

        hello_resp = await asyncio.wait_for(ws.recv(), timeout=10.0)
        session_id = "?"
        if isinstance(hello_resp, str):
            data = json.loads(hello_resp)
            if data.get("type") == "hello":
                session_id = data.get("session_id", "?")
                print(f"[info] Sesi aktif (session_id={session_id})")

        opus_decoder = Decoder(TTS_SAMPLE_RATE, 1)

        # 2. Loop percakapan dalam 1 sesi yang sama
        while True:
            cmd = await asyncio.to_thread(input, "\n[Enter] untuk bicara (4s) | [q] keluar: ")
            if cmd.strip().lower() == "q":
                break

            print(f"[info] Merekam suara ({AUDIO_MODE}) selama {duration_sec} detik...")
            await asyncio.to_thread(_record_audio_once, wav_in, duration_sec)

            await ws.send(json.dumps({
                "type": "listen",
                "state": "start",
                "mode": "manual",
            }))

            t_send = time.monotonic()
            with open(wav_in, "rb") as f:
                f.seek(44)
                while chunk := f.read(1920):
                    await ws.send(chunk)
                    await asyncio.sleep(0.02)

            await ws.send(json.dumps({"type": "listen", "state": "stop"}))
            print(f"[info] Audio terkirim ({time.monotonic() - t_send:.2f}s), menunggu balasan...")

            player = None
            total_pcm = 0
            t_wait = time.monotonic()

            try:
                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=15.0)
                    except asyncio.TimeoutError:
                        print("[warn] Timeout menunggu balasan server.")
                        break

                    if isinstance(msg, bytes):
                        try:
                            pcm = opus_decoder.decode(msg, 1440)
                            if player is None:
                                print(f"[timer] Audio pertama tiba dalam {time.monotonic() - t_wait:.2f}s")
                                player = _start_tts_player()
                            if player.stdin:
                                player.stdin.write(pcm)
                                player.stdin.flush()
                                total_pcm += len(pcm)
                        except Exception as e:
                            print(f"[warn] Gagal decode/stream frame Opus: {e}")
                    else:
                        data = json.loads(msg)
                        msg_type = data.get("type")
                        if msg_type == "stt":
                            print(f"[STT] Kamu: {data.get('text', '')}")
                        elif msg_type == "llm":
                            print(f"[LLM] Xiaozhi: {data.get('text', '')}")
                        elif msg_type == "tts":
                            if data.get("text"):
                                print(f"[TTS] {data.get('text')}")
                            if data.get("state") == "stop":
                                break
            finally:
                if player is not None:
                    if player.stdin:
                        player.stdin.close()
                    player.wait(timeout=10)
                    print(f"[info] Stream TTS selesai ({total_pcm} byte PCM).")

            if AUDIO_MODE == "hfp_ptt":
                resume_tubify()


if __name__ == "__main__":
    asyncio.run(interactive_chat(duration_sec=4))


# ============================================================
# KONFIGURASI MODE OUTPUT AUDIO (AUTO / BLUETOOTH / ALSA / MUTE)
# ============================================================
AUDIO_MODE_FILE = os.getenv("AUDIO_MODE_FILE", "/tmp/xiaozhi_audio_mode")
VALID_AUDIO_MODES = ("auto", "bluetooth", "alsa", "mute")

def get_audio_mode() -> str:
    try:
        if os.path.exists(AUDIO_MODE_FILE):
            val = Path(AUDIO_MODE_FILE).read_text().strip().lower()
            if val in VALID_AUDIO_MODES:
                return val
    except Exception:
        pass
    env_mode = os.getenv("AUDIO_OUTPUT_MODE", "auto").strip().lower()
    return env_mode if env_mode in VALID_AUDIO_MODES else "auto"

def set_audio_mode(mode: str) -> str:
    mode = (mode or "auto").strip().lower()
    if mode not in VALID_AUDIO_MODES:
        raise ValueError(f"Mode audio tidak valid: {mode}")
    try:
        Path(AUDIO_MODE_FILE).write_text(mode)
    except Exception as e:
        print(f"[audio-warn] Gagal menyimpan mode audio: {e}")
    print(f"[audio] Mode output diubah ke: {mode}")
    return mode
