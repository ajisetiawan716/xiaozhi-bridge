import asyncio
import base64
import hashlib
import hmac
import json
import os
from xiaozhi_client import get_audio_mode, set_audio_mode, VALID_AUDIO_MODES
import secrets
import subprocess
import time
from urllib.parse import urlencode

from aiohttp import ClientSession, web
from opuslib import Decoder
import websockets

from config import AUDIO_MODE, ALSA_CAPTURE_DEVICE, BT_A2DP_SINK, BT_HFP_SOURCE
from bt_guard import is_a2dp_available, get_bt_speaker_info, hfp_capture_session, resume_tubify
from telegram_bot import run_telegram_bot
from mcp_relay import run_mcp_relay

# --- Konfigurasi Xiaozhi ---
WS_URL = os.getenv("XIAOZHI_WS_URL", "wss://api.tenclass.net/xiaozhi/v1/")
DEVICE_ID = os.getenv("XIAOZHI_DEVICE_ID", "02:b3:e2:2e:fd:32")
CLIENT_ID = os.getenv("XIAOZHI_CLIENT_ID", "63e8e057-9eac-4063-8986-723271116656")
TOKEN = os.getenv("XIAOZHI_TOKEN", "").strip()
SAMPLE_RATE = int(os.getenv("AUDIO_SAMPLE_RATE", "16000"))
TTS_SAMPLE_RATE = 24000
WEB_PORT = int(os.getenv("WEB_PORT", "8085"))

# --- Konfigurasi Auth (Lokal + GitHub OAuth) ---
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "true").lower() in ("1", "true", "yes")
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip() or secrets.token_hex(32)
SESSION_COOKIE = "xz_session"
SESSION_TTL = int(os.getenv("SESSION_TTL_SEC", str(7 * 24 * 3600)))

LOCAL_ADMIN_USER = os.getenv("LOCAL_ADMIN_USER", "admin")
LOCAL_ADMIN_PASS = os.getenv("LOCAL_ADMIN_PASS", "")

GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "").strip()
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "").strip()
GITHUB_ALLOWED_USERS = {
    u.strip().lower()
    for u in os.getenv("GITHUB_ALLOWED_USERS", "").split(",")
    if u.strip()
}


# --- Helper Session Cookie HMAC ---
def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def make_session_token(user: str, provider: str) -> str:
    payload = json.dumps({
        "u": user,
        "p": provider,
        "exp": int(time.time()) + SESSION_TTL,
    }, separators=(",", ":")).encode()
    body = _b64e(payload)
    sig = hmac.new(SESSION_SECRET.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64e(sig)}"


def verify_session_token(token: str | None) -> dict | None:
    if not token or "." not in token:
        return None
    body, sig_b64 = token.split(".", 1)
    expected = hmac.new(SESSION_SECRET.encode(), body.encode(), hashlib.sha256).digest()
    try:
        actual = _b64d(sig_b64)
        if not hmac.compare_digest(expected, actual):
            return None
        data = json.loads(_b64d(body).decode())
        if data.get("exp", 0) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def _is_secure_request(request: web.Request) -> bool:
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    return proto == "https"


def _set_session_cookie(resp: web.StreamResponse, request: web.Request, user: str, provider: str):
    token = make_session_token(user, provider)
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="Lax",
        secure=_is_secure_request(request),
        path="/",
    )


def _get_base_url(request: web.Request) -> str:
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{proto}://{host}"


# --- Helper Audio & Xiaozhi ---
def _build_headers() -> dict:
    headers = {
        "Device-Id": DEVICE_ID,
        "Client-Id": CLIENT_ID,
        "Protocol-Version": "1",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    return headers


def _start_tts_player(prefer_bt: bool = True) -> subprocess.Popen | None:
    mode = get_audio_mode()
    if mode == "mute":
        print("[audio] Mode MUTE aktif - output suara dilewati.")
        return None

    candidates = []
    use_bt = (mode in ("auto", "bluetooth")) and prefer_bt
    if use_bt and is_a2dp_available():
        bt_info = get_bt_speaker_info()
        target_sink = bt_info["sink"] if bt_info.get("sink") else BT_A2DP_SINK
        candidates.append((
            "bt_a2dp",
            [
                "paplay",
                "--device", target_sink,
                "--raw",
                "--format=s16le",
                f"--rate={TTS_SAMPLE_RATE}",
                "--channels=1",
            ],
        ))
    candidates.append((
        "alsa_dmixer",
        [
            "aplay", "-q",
            "-D", "plug:dmixer",
            "-t", "raw",
            "-f", "S16_LE",
            "-r", str(TTS_SAMPLE_RATE),
            "-c", "1",
        ],
    ))
    candidates.append((
        "alsa_default",
        [
            "aplay", "-q",
            "-t", "raw",
            "-f", "S16_LE",
            "-r", str(TTS_SAMPLE_RATE),
            "-c", "1",
        ],
    ))

    for label, cmd in candidates:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.05)
            if proc.poll() is None:
                print(f"[audio] Output TTS aktif via {label}")
                return proc
        except Exception as e:
            print(f"[audio-warn] Gagal start {label}: {e}")
    print("[audio-warn] Semua output audio gagal, lanjut mode teks saja.")
    return None


def _write_pcm_safe(player: subprocess.Popen | None, pcm: bytes) -> subprocess.Popen | None:
    """Tulis PCM ke player; jika BrokenPipe (Olike SF9 putus), otomatis fallback ke ALSA."""
    if player is None or player.poll() is not None or not player.stdin:
        player = _start_tts_player(prefer_bt=False)
    if player is None or not player.stdin:
        return None
    try:
        player.stdin.write(pcm)
        player.stdin.flush()
        return player
    except (BrokenPipeError, OSError):
        print("[audio-warn] Broken pipe terdeteksi, fallback ke ALSA...")
        try:
            player.kill()
        except Exception:
            pass
        fallback = _start_tts_player(prefer_bt=False)
        if fallback is not None and fallback.stdin:
            try:
                fallback.stdin.write(pcm)
                fallback.stdin.flush()
                return fallback
            except (BrokenPipeError, OSError):
                return None
        return None



async def _text_to_pcm16k(text: str, voice: str = "id-ID-GadisNeural") -> bytes:
    """Konversi teks Telegram ke PCM 16kHz mono s16le via edge-tts + miniaudio (tanpa ffmpeg)."""
    import edge_tts
    import miniaudio

    mp3_path = "/tmp/xiaozhi/tg_in.mp3"
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(mp3_path)

    decoded = miniaudio.decode_file(
        mp3_path,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=SAMPLE_RATE,
    )
    return decoded.samples.tobytes()


class XiaozhiDaemon:
    def __init__(self):
        self.ws = None
        self.session_id = None
        self.state = "idle"  # idle | recording | processing | speaking
        self.mode = AUDIO_MODE
        self.last_stt = ""
        self.last_tts = ""
        self.last_error = ""
        self.opus_decoder = Decoder(TTS_SAMPLE_RATE, 1)
        self._lock = asyncio.Lock()

    async def ensure_connected(self):
        if self.ws is not None and getattr(self.ws.state, "name", "") == "OPEN":
            return
        print(f"[info] Menghubungkan ke {WS_URL} ...")
        self.ws = await websockets.connect(WS_URL, additional_headers=_build_headers())
        await self.ws.send(json.dumps({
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
        hello_resp = await asyncio.wait_for(self.ws.recv(), timeout=10.0)
        if isinstance(hello_resp, str):
            data = json.loads(hello_resp)
            if data.get("type") == "hello":
                self.session_id = data.get("session_id", "?")
                print(f"[info] Sesi aktif (session_id={self.session_id})")

    def _record_audio(self, wav_path: str, duration_sec: int):
        if self.mode == "hfp_ptt":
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

    async def _send_pcm_and_stream_tts(self, pcm_bytes: bytes):
        self.state = "processing"
        await self.ensure_connected()
        await self.ws.send(json.dumps({
            "type": "listen",
            "state": "start",
            "mode": "manual",
        }))

        t_send = time.monotonic()
        for i in range(0, len(pcm_bytes), 1920):
            await self.ws.send(pcm_bytes[i:i + 1920])
            await asyncio.sleep(0.02)

        await self.ws.send(json.dumps({"type": "listen", "state": "stop"}))
        print(f"[info] Audio terkirim ({len(pcm_bytes)} byte, {time.monotonic() - t_send:.2f}s)")

        player = None
        tts_lines = []
        try:
            while True:
                msg = await asyncio.wait_for(self.ws.recv(), timeout=15.0)
                if isinstance(msg, bytes):
                    pcm = self.opus_decoder.decode(msg, 1440)
                    if player is None:
                        self.state = "speaking"
                        player = _start_tts_player()
                    if player is not None and player.stdin:
                        player.stdin.write(pcm)
                        player.stdin.flush()
                else:
                    data = json.loads(msg)
                    msg_type = data.get("type")
                    if msg_type == "stt":
                        self.last_stt = data.get("text", "")
                        print(f"[STT] {self.last_stt}")
                    elif msg_type == "tts":
                        if data.get("text"):
                            tts_lines.append(data["text"])
                            self.last_tts = " ".join(tts_lines)
                            print(f"[TTS] {data['text']}")
                        if data.get("state") == "stop":
                            break
        finally:
            if player is not None:
                try:
                    if player.stdin:
                        player.stdin.close()
                    player.wait(timeout=10)
                except Exception:
                    pass

    async def _reset_ws(self):
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
            self.session_id = None

    async def run_turn(self, duration_sec: int = 4):
        async with self._lock:
            wav_in = "/tmp/xiaozhi/in_turn.wav"
            self.last_error = ""
            self.last_stt = ""
            self.last_tts = ""
            try:
                self.state = "recording"
                await asyncio.to_thread(self._record_audio, wav_in, duration_sec)
                with open(wav_in, "rb") as f:
                    f.seek(44)
                    pcm_bytes = f.read()
                await self._send_pcm_and_stream_tts(pcm_bytes)
                if self.mode == "hfp_ptt":
                    resume_tubify()
            except Exception as e:
                self.last_error = str(e)
                print(f"[error] {e}")
                await self._reset_ws()
            finally:
                self.state = "idle"

    async def run_browser_turn(self, pcm_bytes: bytes):
        async with self._lock:
            self.last_error = ""
            self.last_stt = ""
            self.last_tts = ""
            try:
                await self._send_pcm_and_stream_tts(pcm_bytes)
            except Exception as e:
                self.last_error = str(e)
                print(f"[error] {e}")
                await self._reset_ws()
            finally:
                self.state = "idle"

    async def run_text_turn(self, text: str) -> tuple[str, str, str]:
        """Kirim teks dari Telegram -> stream TTS ke Olike SF9 -> kembalikan teks balasan."""
        async with self._lock:
            self.last_error = ""
            self.last_stt = text
            self.last_tts = ""
            try:
                self.state = "processing"
                await self.ensure_connected()
                await self.ws.send(json.dumps({
                    "type": "listen",
                    "state": "detect",
                    "text": text,
                }))
                print(f"[TG->Hana] {text}")

                player = None
                tts_lines = []
                llm_lines = []
                try:
                    while True:
                        msg = await asyncio.wait_for(self.ws.recv(), timeout=15.0)
                        if isinstance(msg, bytes):
                            pcm = self.opus_decoder.decode(msg, 1440)
                            if player is None:
                                self.state = "speaking"
                                player = _start_tts_player()
                            player = _write_pcm_safe(player, pcm)
                        else:
                            data = json.loads(msg)
                            msg_type = data.get("type")
                            print(f"[WS-RAW] {msg_type}: {data}")
                            if msg_type == "alert":
                                err_msg = data.get("message") or data.get("status") or "alert dari server"
                                self.last_error = f"Server Xiaozhi: {err_msg}"
                                print(f"[WS-ALERT] {self.last_error}")
                                break
                            if msg_type == "llm" and data.get("text"):
                                llm_lines.append(data["text"])
                            elif msg_type == "tts":
                                if data.get("text"):
                                    tts_lines.append(data["text"])
                                    self.last_tts = " ".join(tts_lines)
                                    print(f"[TTS] {data['text']}")
                                if data.get("state") == "stop":
                                    break
                    if not self.last_tts.strip() and llm_lines:
                        self.last_tts = " ".join(llm_lines)
                finally:
                    if player is not None:
                        if player.stdin:
                            player.stdin.close()
                        player.wait(timeout=10)
            except Exception as e:
                self.last_error = str(e)
                print(f"[error] {e}")
                await self._reset_ws()
            finally:
                self.state = "idle"
            return self.last_stt, self.last_tts, self.last_error

    async def run_text_as_audio_turn(self, text: str) -> tuple[str, str, str]:
        """Kirim teks panjang dari Telegram sebagai audio PCM (bebas limit wake-word detect)."""
        async with self._lock:
            self.last_error = ""
            self.last_stt = text
            self.last_tts = ""
            try:
                self.state = "processing"
                print(f"[TG->edge-tts] {text}")
                pcm_bytes = await _text_to_pcm16k(text)
                await self._send_pcm_and_stream_tts(pcm_bytes)
            except Exception as e:
                self.last_error = str(e)
                print(f"[error] {e}")
                await self._reset_ws()
            finally:
                self.state = "idle"
            return self.last_stt, self.last_tts, self.last_error

daemon = XiaozhiDaemon()


# --- HTML Templates (Tailwind CSS) ---
def render_login_page(error: str = "") -> str:
    err_html = (
        f'<div class="mb-4 flex items-center gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-3.5 py-2.5 text-xs text-red-200">{error}</div>'
        if error else ""
    )
    gh_btn = ""
    if GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET:
        gh_btn = """
        <div class="relative my-5 flex items-center">
          <div class="flex-grow border-t border-slate-700/80"></div>
          <span class="mx-3 text-[11px] uppercase tracking-wider text-slate-500">atau</span>
          <div class="flex-grow border-t border-slate-700/80"></div>
        </div>
        <a href="/auth/github" class="flex w-full items-center justify-center gap-2.5 rounded-xl border border-slate-700 bg-slate-800/80 px-4 py-3 text-sm font-medium text-slate-100 transition hover:bg-slate-700/80">
          <svg class="h-4 w-4 fill-current" viewBox="0 0 24 24"><path d="M12 .5C5.65.5.5 5.65.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56v-2.16c-3.2.7-3.87-1.36-3.87-1.36-.52-1.33-1.28-1.69-1.28-1.69-1.05-.72.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.09-.12-.29-.52-1.46.11-3.04 0 0 .97-.31 3.18 1.18a11.03 11.03 0 0 1 5.8 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.58.23 2.75.11 3.04.74.8 1.19 1.83 1.19 3.09 0 4.42-2.69 5.4-5.25 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.51 11.51 0 0 0 23.5 12C23.5 5.65 18.35.5 12 .5Z"/></svg>
          Masuk dengan GitHub
        </a>"""

    return f"""<!doctype html>
<html lang="id" class="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Login · Hana Voice Bridge</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="min-h-screen bg-slate-950 text-slate-100 flex items-center justify-center p-4 bg-[radial-gradient(ellipse_at_top,_var(--tw-gradient-stops))] from-slate-900 via-slate-950 to-slate-950">
  <div class="w-full max-w-sm rounded-3xl border border-slate-800/80 bg-slate-900/80 p-7 shadow-2xl backdrop-blur-xl">
    <div class="mb-6 flex items-center gap-3">
      <div class="flex h-11 w-11 items-center justify-center rounded-2xl bg-gradient-to-br from-emerald-500 to-cyan-500 shadow-lg shadow-emerald-500/20">
        <svg class="h-6 w-6 text-white" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M12 18.75a6 6 0 006-6v-1.5m-6 7.5a6 6 0 01-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 01-3-3V4.5a3 3 0 116 0v8.25a3 3 0 01-3 3z"/></svg>
      </div>
      <div>
        <h1 class="text-lg font-bold tracking-tight text-white">Hana · Xiaozhi Bridge</h1>
        <p class="text-xs text-slate-400">Panel suara pribadi MrAsxNet</p>
      </div>
    </div>
    {err_html}
    <form method="post" action="/login" class="space-y-3">
      <div>
        <label class="mb-1 block text-xs font-medium text-slate-400">Username</label>
        <input type="text" name="username" placeholder="admin" autocomplete="username" required
          class="w-full rounded-xl border border-slate-700/80 bg-slate-950/70 px-3.5 py-2.5 text-sm text-slate-100 placeholder-slate-500 outline-none transition focus:border-emerald-500 focus:ring-2 focus:ring-emerald-500/20">
      </div>
      <div>
        <label class="mb-1 block text-xs font-medium text-slate-400">Password</label>
        <input type="password" name="password" placeholder="••••••••" autocomplete="current-password" required
          class="w-full rounded-xl border border-slate-700/80 bg-slate-950/70 px-3.5 py-2.5 text-sm text-slate-100 placeholder-slate-500 outline-none transition focus:border-emerald-500 focus:ring-2 focus:ring-emerald-500/20">
      </div>
      <button type="submit" class="mt-2 w-full rounded-xl bg-gradient-to-r from-emerald-600 to-teal-600 py-3 text-sm font-semibold text-white shadow-lg shadow-emerald-600/20 transition hover:from-emerald-500 hover:to-teal-500 active:scale-[0.98]">
        Masuk (Akun Lokal)
      </button>
    </form>
    {gh_btn}
  </div>


</body>
</html>"""


HTML_PAGE = """<!doctype html>
<html lang="id" class="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Hana · Xiaozhi Bridge</title>
  <link rel="manifest" href="/manifest.json">
  <meta name="theme-color" content="#020617">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <link rel="icon" type="image/svg+xml" href="/icon.svg">
  <link rel="apple-touch-icon" href="/icon.svg">
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="min-h-screen bg-slate-950 text-slate-100 flex items-center justify-center p-4 bg-[radial-gradient(ellipse_at_top,_var(--tw-gradient-stops))] from-slate-900 via-slate-950 to-slate-950">
  <div class="w-full max-w-md rounded-3xl border border-slate-800/80 bg-slate-900/80 p-6 shadow-2xl backdrop-blur-xl">

    <!-- Header -->
    <div class="flex items-start justify-between gap-3 mb-5">
      <div class="flex items-center gap-3">
        <div class="flex h-11 w-11 items-center justify-center rounded-2xl bg-gradient-to-br from-emerald-500 to-cyan-500 shadow-lg shadow-emerald-500/20">
          <svg class="h-6 w-6 text-white" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M12 18.75a6 6 0 006-6v-1.5m-6 7.5a6 6 0 01-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 01-3-3V4.5a3 3 0 116 0v8.25a3 3 0 01-3 3z"/></svg>
        </div>
        <div>
          <h1 class="text-lg font-bold tracking-tight text-white">Hana · Xiaozhi</h1>
          <div class="mt-0.5 flex items-center gap-2 text-xs text-slate-400">
            <span id="statusDot" class="inline-block h-2 w-2 rounded-full bg-emerald-400"></span>
            <span id="meta" class="font-medium text-slate-300">idle · Session -</span>
          </div>
        </div>
      </div>
      <a href="/logout" class="rounded-lg border border-slate-700/80 bg-slate-800/60 px-2.5 py-1.5 text-xs font-medium text-slate-300 transition hover:bg-slate-700 hover:text-white">
        Logout
      </a>
    </div>

    <!-- Action Buttons -->
    <div class="space-y-3">
      <button id="browserBtn" onclick="toggleBrowserMic()"
        class="flex w-full items-center justify-center gap-2.5 rounded-2xl bg-gradient-to-r from-emerald-600 to-teal-600 px-4 py-4 text-sm font-semibold text-white shadow-lg shadow-emerald-600/20 transition hover:from-emerald-500 hover:to-teal-500 active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50">
        <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M12 18.75a6 6 0 006-6v-1.5m-6 7.5a6 6 0 01-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 01-3-3V4.5a3 3 0 116 0v8.25a3 3 0 01-3 3z"/></svg>
        <span id="browserBtnTxt">Mulai Bicara (Mic Browser)</span>
      </button>
      <p class="px-1 text-center text-[11px] text-slate-500">Klik untuk merekam, klik lagi untuk kirim (HTTPS / localhost).</p>

      <button id="pttBtn" onclick="talk()"
        class="flex w-full items-center justify-center gap-2.5 rounded-2xl bg-blue-600 px-4 py-3.5 text-sm font-semibold text-white shadow-lg shadow-blue-600/15 transition hover:bg-blue-500 active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50">
        <svg class="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M19.114 5.636a9 9 0 010 12.728M16.463 8.288a5.25 5.25 0 010 7.424M6.75 8.25l4.72-4.72a.75.75 0 011.28.53v15.88a.75.75 0 01-1.28.53l-4.72-4.72H4.51c-.88 0-1.704-.507-1.938-1.354A9.01 9.01 0 012.25 12c0-.83.112-1.633.322-2.396C2.806 8.756 3.63 8.25 4.51 8.25H6.75z"/></svg>
        Tekan untuk Bicara (Mic STB 4s)
      </button>
    </div>

    <!-- Mode Selector -->
    <div class="mt-4">
      <label class="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-slate-500">Mode Input STB</label>
      <select id="modeSel" onchange="setMode()"
        class="w-full rounded-xl border border-slate-700/80 bg-slate-950/70 px-3.5 py-2.5 text-sm text-slate-200 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20">
        <option value="usb">USB Mic (Default · Bersih)</option>
        <option id="hfpOpt" value="hfp_ptt">HFP Bluetooth (Cadangan)</option>
      </select>
      <button id="audioOutBtn" type="button" onclick="openAudioModal()"
        class="mt-3 w-full flex items-center justify-between px-4 py-2.5 rounded-xl bg-slate-800/80 hover:bg-slate-700/80 border border-slate-700 text-sm text-slate-200 transition">
        <span class="flex items-center gap-2">
          <span>&#128266;</span>
          <span>Output Audio TTS</span>
        </span>
        <span id="audioModeLabel" class="text-xs font-medium px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-300 uppercase">auto</span>
      </button>
    </div>

    <!-- Transcripts -->
    <div class="mt-5 space-y-3">
      <div class="rounded-2xl border border-slate-800 bg-slate-950/70 p-4">
        <div class="mb-1 flex items-center justify-between text-[11px] font-semibold uppercase tracking-wider text-slate-500">
          <span>Kamu (STT)</span>
        </div>
        <div id="stt" class="min-h-[24px] text-sm leading-relaxed text-slate-200">-</div>
      </div>

      <div id="ttsCard" class="rounded-2xl border border-slate-800 bg-slate-950/70 p-4 transition-colors">
        <div class="mb-1 flex items-center justify-between text-[11px] font-semibold uppercase tracking-wider text-emerald-400/90">
          <span>Hana (TTS)</span>
        </div>
        <div id="tts" class="min-h-[24px] text-sm leading-relaxed text-slate-100">-</div>
      </div>
    </div>

    <div class="mt-5 text-center text-[11px] text-slate-600">
      MrAsxNet · Output otomatis: <span id="footerBtName">Bluetooth A2DP</span> → Fallback ALSA
    </div>
  </div>

  <script>
    let audioCtx, stream, processor, source, chunks = [], isRec = false;

    function updateStatusDot(state) {
      const dot = document.getElementById('statusDot');
      dot.className = 'inline-block h-2 w-2 rounded-full';
      if (state === 'idle') dot.classList.add('bg-emerald-400');
      else if (state === 'recording') dot.classList.add('bg-red-500', 'animate-pulse');
      else if (state === 'processing') dot.classList.add('bg-amber-400', 'animate-pulse');
      else if (state === 'speaking') dot.classList.add('bg-cyan-400', 'animate-ping');
      else dot.classList.add('bg-slate-500');
    }

    async function refresh() {
      const r = await fetch('/api/status');
      if (r.status === 401) { window.location.href = '/login'; return; }
      const d = await r.json();
      updateStatusDot(isRec ? 'recording' : d.state);
      document.getElementById('meta').textContent = `${d.state} · Session ${d.session_id || '-'} · ${d.mode}`;
      document.getElementById('stt').textContent = d.last_stt || '-';
      const ttsEl = document.getElementById('tts');
      const ttsCard = document.getElementById('ttsCard');
      if (d.last_error) {
        ttsEl.textContent = 'Error: ' + d.last_error;
        ttsEl.classList.add('text-red-300');
        ttsCard.classList.add('border-red-500/40', 'bg-red-950/20');
      } else {
        ttsEl.textContent = d.last_tts || '-';
        ttsEl.classList.remove('text-red-300');
        ttsCard.classList.remove('border-red-500/40', 'bg-red-950/20');
      }
      const modeSel = document.getElementById('modeSel');
      if (modeSel && modeSel.value !== d.mode && document.activeElement !== modeSel) {
        modeSel.value = d.mode;
      }
      const hfpOpt = document.getElementById('hfpOpt');
      if (hfpOpt) {
        const b = d.bt || {};
        const nextTxt = (b.connected && b.name) ? `HFP ${b.name} (Cadangan)` : 'HFP Bluetooth (Cadangan)';
        if (hfpOpt.textContent !== nextTxt) hfpOpt.textContent = nextTxt;
      }
      document.getElementById('pttBtn').disabled = d.state !== 'idle' || isRec;
      document.getElementById('browserBtn').disabled = !isRec && d.state !== 'idle';
    }

    async function talk() {
      await fetch('/api/ptt', { method: 'POST' });
      refresh();
    }

    async function setMode() {
      const mode = document.getElementById('modeSel').value;
      await fetch('/api/mode', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({mode}) });
      refresh();
    }

    function downsampleTo16kPCM(float32Arr, inRate) {
      const ratio = inRate / 16000;
      const outLen = Math.floor(float32Arr.length / ratio);
      const pcm = new Int16Array(outLen);
      for (let i = 0; i < outLen; i++) {
        const s = Math.max(-1, Math.min(1, float32Arr[Math.floor(i * ratio)]));
        pcm[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
      }
      return pcm;
    }

    async function toggleBrowserMic() {
      const btn = document.getElementById('browserBtn');
      const txt = document.getElementById('browserBtnTxt');
      if (!isRec) {
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
          alert('Browser memblokir mic di HTTP biasa. Gunakan HTTPS (Cloudflare Tunnel) atau localhost.');
          return;
        }
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        source = audioCtx.createMediaStreamSource(stream);
        processor = audioCtx.createScriptProcessor(4096, 1, 1);
        chunks = [];
        processor.onaudioprocess = (e) => {
          chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
        };
        source.connect(processor);
        processor.connect(audioCtx.destination);
        isRec = true;
        btn.classList.remove('from-emerald-600', 'to-teal-600', 'hover:from-emerald-500', 'hover:to-teal-500');
        btn.classList.add('from-red-600', 'to-rose-600', 'hover:from-red-500', 'hover:to-rose-500', 'animate-pulse');
        txt.textContent = 'Stop & Kirim (Merekam...)';
      } else {
        isRec = false;
        btn.classList.remove('from-red-600', 'to-rose-600', 'hover:from-red-500', 'hover:to-rose-500', 'animate-pulse');
        btn.classList.add('from-emerald-600', 'to-teal-600', 'hover:from-emerald-500', 'hover:to-teal-500');
        txt.textContent = 'Mengirim...';
        processor.disconnect();
        source.disconnect();
        stream.getTracks().forEach(t => t.stop());
        const inRate = audioCtx.sampleRate;
        await audioCtx.close();

        const total = chunks.reduce((a, b) => a + b.length, 0);
        const merged = new Float32Array(total);
        let offset = 0;
        for (const c of chunks) { merged.set(c, offset); offset += c.length; }
        const pcm16 = downsampleTo16kPCM(merged, inRate);

        await fetch('/api/ptt/browser', {
          method: 'POST',
          headers: { 'Content-Type': 'application/octet-stream' },
          body: pcm16.buffer
        });
        txt.textContent = 'Mulai Bicara (Mic Browser)';
        refresh();
      }
    }

    setInterval(refresh, 800);
    refresh();
  </script>

<!-- XIAOZHI AUDIO OUTPUT DIALOG -->
<div id="audioModal" class="hidden fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4" onclick="if(event.target===this) closeAudioModal()">
  <div class="w-full max-w-sm rounded-2xl bg-slate-900 border border-slate-700 shadow-2xl p-5 text-slate-100">
    <div class="flex items-center justify-between mb-4">
      <h3 class="text-base font-semibold">Output Audio TTS</h3>
      <button type="button" onclick="closeAudioModal()" class="text-slate-400 hover:text-white text-lg leading-none px-1">&times;</button>
    </div>
    <div class="space-y-2" id="audioRadioGroup">
      <label class="flex items-start gap-3 p-3 rounded-xl border border-slate-700/80 bg-slate-800/50 hover:bg-slate-800 cursor-pointer transition">
        <input type="radio" name="audioMode" value="auto" onchange="saveAudioMode(this.value)" class="mt-0.5 accent-emerald-500">
        <div>
          <div class="text-sm font-medium">Otomatis</div>
          <div class="text-xs text-slate-400">Bluetooth A2DP &rarr; fallback ALSA</div>
        </div>
      </label>
      <label class="flex items-start gap-3 p-3 rounded-xl border border-slate-700/80 bg-slate-800/50 hover:bg-slate-800 cursor-pointer transition">
        <input type="radio" name="audioMode" value="bluetooth" onchange="saveAudioMode(this.value)" class="mt-0.5 accent-emerald-500">
        <div>
          <div class="text-sm font-medium">Bluetooth A2DP</div>
          <div class="text-xs text-slate-400"><span id="btSpeakerDesc">Bluetooth belum terhubung</span> (fallback ALSA jika putus)</div>
        </div>
      </label>
      <label class="flex items-start gap-3 p-3 rounded-xl border border-slate-700/80 bg-slate-800/50 hover:bg-slate-800 cursor-pointer transition">
        <input type="radio" name="audioMode" value="alsa" onchange="saveAudioMode(this.value)" class="mt-0.5 accent-emerald-500">
        <div>
          <div class="text-sm font-medium">ALSA Lokal</div>
          <div class="text-xs text-slate-400">plug:dmixer langsung tanpa BT</div>
        </div>
      </label>
      <label class="flex items-start gap-3 p-3 rounded-xl border border-slate-700/80 bg-slate-800/50 hover:bg-slate-800 cursor-pointer transition">
        <input type="radio" name="audioMode" value="mute" onchange="saveAudioMode(this.value)" class="mt-0.5 accent-emerald-500">
        <div>
          <div class="text-sm font-medium">Tanpa Suara (Mute)</div>
          <div class="text-xs text-slate-400">Mode teks saja, hemat daya</div>
        </div>
      </label>
    </div>
    <div class="mt-4 flex justify-end">
      <button type="button" onclick="closeAudioModal()" class="px-4 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-600 text-xs font-medium">Tutup</button>
    </div>
  </div>
</div>
<script>
const AUDIO_MODE_NAMES = { auto: 'auto', bluetooth: 'bt', alsa: 'alsa', mute: 'mute' };
async function loadAudioMode() {
  try {
    const res = await fetch('/api/audio/mode');
    if (!res.ok) return;
    const data = await res.json();
    const m = data.mode || 'auto';
    const lbl = document.getElementById('audioModeLabel');
    if (lbl) lbl.textContent = AUDIO_MODE_NAMES[m] || m;
    const bt = data.bt || {};
    const btDesc = document.getElementById('btSpeakerDesc');
    const footerBt = document.getElementById('footerBtName');
    const descTxt = bt.connected && bt.name ? bt.name : 'Bluetooth tidak terhubung';
    const footTxt = bt.connected && bt.name ? bt.name + ' A2DP' : 'Bluetooth A2DP';
    if (btDesc && btDesc.textContent !== descTxt) btDesc.textContent = descTxt;
    if (footerBt && footerBt.textContent !== footTxt) footerBt.textContent = footTxt;
    document.querySelectorAll('input[name="audioMode"]').forEach(el => {
      const shouldCheck = (el.value === m);
      if (el.checked !== shouldCheck) el.checked = shouldCheck;
    });
  } catch (e) {}
}
function openAudioModal() {
  loadAudioMode();
  const modal = document.getElementById('audioModal');
  if (modal) modal.classList.remove('hidden');
}
function closeAudioModal() {
  const modal = document.getElementById('audioModal');
  if (modal) modal.classList.add('hidden');
}
async function saveAudioMode(mode) {
  try {
    const res = await fetch('/api/audio/mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode })
    });
    if (res.ok) {
      const data = await res.json();
      const lbl = document.getElementById('audioModeLabel');
      if (lbl) lbl.textContent = AUDIO_MODE_NAMES[data.mode] || data.mode;
      setTimeout(closeAudioModal, 180);
    }
  } catch (e) {}
}
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
document.addEventListener('DOMContentLoaded', loadAudioMode);
</script>

</body>
</html>
"""


# --- Middleware Auth ---
PUBLIC_PATHS = {"/login", "/logout", "/auth/github", "/auth/github/callback", "/manifest.json", "/sw.js", "/icon.svg"}


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not AUTH_ENABLED or request.path in PUBLIC_PATHS:
        return await handler(request)

    session = verify_session_token(request.cookies.get(SESSION_COOKIE))
    if session is None:
        if request.path.startswith("/api/"):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        raise web.HTTPFound("/login")

    request["user"] = session
    return await handler(request)


# --- Route Handlers ---
async def handle_login_get(request: web.Request):
    if verify_session_token(request.cookies.get(SESSION_COOKIE)):
        raise web.HTTPFound("/")
    return web.Response(text=render_login_page(), content_type="text/html")


async def handle_login_post(request: web.Request):
    data = await request.post()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))

    if not LOCAL_ADMIN_PASS:
        return web.Response(
            text=render_login_page("Password lokal belum diset di .env (LOCAL_ADMIN_PASS)."),
            content_type="text/html",
            status=500,
        )

    user_ok = hmac.compare_digest(username, LOCAL_ADMIN_USER)
    pass_ok = hmac.compare_digest(password, LOCAL_ADMIN_PASS)
    if user_ok and pass_ok:
        resp = web.HTTPFound("/")
        _set_session_cookie(resp, request, username, "local")
        return resp

    return web.Response(
        text=render_login_page("Username atau password salah."),
        content_type="text/html",
        status=401,
    )


async def handle_logout(request: web.Request):
    resp = web.HTTPFound("/login")
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


async def handle_github_login(request: web.Request):
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return web.Response(
            text=render_login_page("GitHub OAuth belum dikonfigurasi di .env."),
            content_type="text/html",
            status=500,
        )
    state = secrets.token_urlsafe(16)
    callback_url = f"{_get_base_url(request)}/auth/github/callback"
    params = urlencode({
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": callback_url,
        "scope": "read:user",
        "state": state,
    })
    resp = web.HTTPFound(f"https://github.com/login/oauth/authorize?{params}")
    resp.set_cookie("gh_oauth_state", state, max_age=300, httponly=True, samesite="Lax", path="/")
    return resp


async def handle_github_callback(request: web.Request):
    code = request.query.get("code", "")
    state = request.query.get("state", "")
    saved_state = request.cookies.get("gh_oauth_state", "")

    if not code or not state or not hmac.compare_digest(state, saved_state):
        return web.Response(
            text=render_login_page("Sesi OAuth tidak valid atau kedaluwarsa."),
            content_type="text/html",
            status=400,
        )

    callback_url = f"{_get_base_url(request)}/auth/github/callback"
    async with ClientSession() as http:
        async with http.post(
            "https://github.com/login/oauth/access_token",
            json={
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
                "redirect_uri": callback_url,
            },
            headers={"Accept": "application/json"},
        ) as token_resp:
            token_data = await token_resp.json()
            access_token = token_data.get("access_token")

        if not access_token:
            return web.Response(
                text=render_login_page("Gagal mendapatkan token dari GitHub."),
                content_type="text/html",
                status=401,
            )

        async with http.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "xiaozhi-bridge-mrasxnet",
            },
        ) as user_resp:
            gh_user = await user_resp.json()
            login = str(gh_user.get("login", "")).lower()

    if not login:
        return web.Response(
            text=render_login_page("Gagal membaca username GitHub."),
            content_type="text/html",
            status=401,
        )

    if GITHUB_ALLOWED_USERS and login not in GITHUB_ALLOWED_USERS:
        return web.Response(
            text=render_login_page(f"Akun GitHub '{login}' tidak diizinkan mengakses panel ini."),
            content_type="text/html",
            status=403,
        )

    resp = web.HTTPFound("/")
    resp.del_cookie("gh_oauth_state", path="/")
    _set_session_cookie(resp, request, login, "github")
    return resp



PWA_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#10b981"/>
      <stop offset="100%" stop-color="#06b6d4"/>
    </linearGradient>
  </defs>
  <rect width="512" height="512" rx="112" fill="url(#g)"/>
  <g fill="none" stroke="#ffffff" stroke-width="34" stroke-linecap="round" stroke-linejoin="round">
    <rect x="200" y="108" width="112" height="196" rx="56"/>
    <path d="M140 250a116 116 0 0 0 232 0"/>
    <line x1="256" y1="366" x2="256" y2="416"/>
    <line x1="196" y1="416" x2="316" y2="416"/>
  </g>
</svg>"""

PWA_SW_JS = """self.addEventListener('install', (e) => {
  self.skipWaiting();
});
self.addEventListener('activate', (e) => {
  e.waitUntil(self.clients.claim());
});
self.addEventListener('fetch', (e) => {
  // Pass-through ke jaringan (live API & auth tetap real-time)
});
"""

async def handle_manifest(request: web.Request):
    return web.json_response({
        "name": "Hana · Xiaozhi Bridge",
        "short_name": "Hana",
        "description": "Asisten suara pribadi MrAsxNet",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#020617",
        "theme_color": "#020617",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
        ],
    })

async def handle_sw(request: web.Request):
    return web.Response(text=PWA_SW_JS, content_type="application/javascript")

async def handle_icon_svg(request: web.Request):
    return web.Response(text=PWA_ICON_SVG, content_type="image/svg+xml")

async def handle_index(request: web.Request):
    return web.Response(text=HTML_PAGE, content_type="text/html")


async def handle_status(request: web.Request):
    return web.json_response({
        "state": daemon.state,
        "mode": daemon.mode,
        "session_id": daemon.session_id,
        "last_stt": daemon.last_stt,
        "last_tts": daemon.last_tts,
        "last_error": daemon.last_error,
        "bt": get_bt_speaker_info(),
    })



async def handle_audio_mode_get(request: web.Request):
    return web.json_response({
        "mode": get_audio_mode(),
        "options": list(VALID_AUDIO_MODES),
        "bt": get_bt_speaker_info(),
    })

async def handle_audio_mode_set(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    mode = str(data.get("mode", "")).strip().lower()
    if mode not in VALID_AUDIO_MODES:
        return web.json_response(
            {"error": f"Mode harus salah satu dari {VALID_AUDIO_MODES}"},
            status=400,
        )
    saved = set_audio_mode(mode)
    return web.json_response({"ok": True, "mode": saved})

async def handle_ptt(request: web.Request):
    if daemon.state != "idle":
        return web.json_response({"ok": False, "error": "busy"}, status=409)
    asyncio.create_task(daemon.run_turn(duration_sec=4))
    return web.json_response({"ok": True})


async def handle_ptt_browser(request: web.Request):
    if daemon.state != "idle":
        return web.json_response({"ok": False, "error": "busy"}, status=409)
    pcm_bytes = await request.read()
    if len(pcm_bytes) < 3200:
        return web.json_response({"ok": False, "error": "audio terlalu pendek"}, status=400)
    asyncio.create_task(daemon.run_browser_turn(pcm_bytes))
    return web.json_response({"ok": True, "bytes": len(pcm_bytes)})


async def handle_mode(request: web.Request):
    body = await request.json()
    mode = body.get("mode")
    if mode not in ("usb", "hfp_ptt"):
        return web.json_response({"ok": False, "error": "invalid mode"}, status=400)
    daemon.mode = mode
    return web.json_response({"ok": True, "mode": daemon.mode})

async def _on_startup(app: web.Application):
    app["tg_task"] = asyncio.create_task(run_telegram_bot(daemon))
    app["mcp_relay_task"] = asyncio.create_task(run_mcp_relay())


async def _on_cleanup(app: web.Application):
    for key in ("tg_task", "mcp_relay_task"):
        t = app.get(key)
        if t:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
    return
    task = app.get("tg_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

def main():
    app = web.Application(
        middlewares=[auth_middleware],
        client_max_size=10 * 1024 * 1024,
    )
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)    
    app.router.add_get("/login", handle_login_get)
    app.router.add_post("/login", handle_login_post)
    app.router.add_get("/logout", handle_logout)
    app.router.add_get("/auth/github", handle_github_login)
    app.router.add_get("/auth/github/callback", handle_github_callback)

    app.router.add_get("/", handle_index)
    app.router.add_get("/manifest.json", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_get("/icon.svg", handle_icon_svg)
    app.router.add_get("/api/status", handle_status)
    app.router.add_post("/api/ptt", handle_ptt)
    app.router.add_get("/api/audio/mode", handle_audio_mode_get)
    app.router.add_post("/api/audio/mode", handle_audio_mode_set)
    app.router.add_post("/api/ptt/browser", handle_ptt_browser)
    app.router.add_post("/api/mode", handle_mode)

    print(f"[info] Xiaozhi Web API aktif di http://0.0.0.0:{WEB_PORT} (auth={'on' if AUTH_ENABLED else 'off'})")
    web.run_app(app, host="0.0.0.0", port=WEB_PORT, print=None)


if __name__ == "__main__":
    main()
