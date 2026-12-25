import asyncio
import json
import os

EDGE_TTS_VOICE = os.getenv("EDGE_TTS_VOICE", "en-US-AvaMultilingualNeural").strip()
import re
from aiohttp import ClientSession, ClientTimeout

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_IDS = {
    cid.strip()
    for cid in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",")
    if cid.strip()
}
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL", "https://mcp.ajimedia.my.id/mcp").strip()
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "").strip()
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"


def _clean_tts_text(text: str) -> str:
    """Buang prefix status tool dari server Xiaozhi seperti '% web_search...' atau '% get_weather...'."""
    if not text:
        return ""
    cleaned = re.sub(r"%\s*[a-zA-Z0-9_]+\.{0,3}\s*", "", text)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def _format_mcp_tools(result: dict) -> str:
    tools = result.get("tools", [])
    if not tools:
        return "Tidak ada tool MCP yang terdaftar."
    lines = ["Daftar Tool mrasxnet-mcp:"]
    for t in tools:
        name = t.get("name", "-")
        desc = (t.get("description") or "").split("\n")[0].strip()
        if len(desc) > 120:
            desc = desc[:117] + "..."
        lines.append(f"• {name}\n  {desc}")
    return "\n".join(lines)


def _format_mcp_call(result: dict) -> str:
    content = result.get("content", [])
    is_err = result.get("isError", False)
    if isinstance(content, list) and content:
        parts = []
        for item in content:
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
        text = "\n".join(p for p in parts if p).strip()
        if text:
            return f"⚠️ {text}" if is_err else text
    return json.dumps(result, ensure_ascii=False, indent=2)


async def _send_message(http: ClientSession, chat_id: int | str, text: str):
    if not text:
        return
    try:
        await http.post(
            f"{API_BASE}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000]},
            timeout=ClientTimeout(total=10),
        )
    except Exception as e:
        print(f"[tg-warn] Gagal kirim pesan: {e}")


async def _send_typing(http: ClientSession, chat_id: int | str):
    try:
        await http.post(
            f"{API_BASE}/sendChatAction",
            json={"chat_id": chat_id, "action": "typing"},
            timeout=ClientTimeout(total=5),
        )
    except Exception:
        pass


async def _mcp_rpc(http: ClientSession, method: str, params: dict | None = None) -> tuple[bool, dict | str]:
    """Panggil endpoint JSON-RPC mrasxnet-mcp dan kembalikan dict result."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if MCP_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {MCP_AUTH_TOKEN}"

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params or {},
    }
    try:
        async with http.post(
            MCP_SERVER_URL,
            json=payload,
            headers=headers,
            timeout=ClientTimeout(total=20),
        ) as resp:
            raw = await resp.text()
            if resp.status >= 400:
                return False, f"HTTP {resp.status}: {raw[:500]}"
            if raw.lstrip().startswith("data:"):
                lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
                data = json.loads(lines[-1]) if lines else {}
            else:
                data = json.loads(raw)
            if "error" in data:
                return False, f"MCP Error: {data['error']}"
            return True, data.get("result", data)
    except Exception as e:
        return False, f"Gagal terhubung ke MCP ({MCP_SERVER_URL}): {e}"


async def run_telegram_bot(daemon):
    if not BOT_TOKEN:
        print("[tg] TELEGRAM_BOT_TOKEN kosong, bot Telegram nonaktif.")
        return

    print(f"[tg] Telegram bot aktif (long-polling, MCP={MCP_SERVER_URL})...")
    offset = 0
    async with ClientSession() as http:
        while True:
            try:
                async with http.get(
                    f"{API_BASE}/getUpdates",
                    params={"offset": offset, "timeout": 25},
                    timeout=ClientTimeout(total=35),
                ) as resp:
                    if resp.status != 200:
                        await asyncio.sleep(3)
                        continue
                    data = await resp.json()

                for update in data.get("result", []):
                    offset = update["update_id"] + 1
                    msg = update.get("message") or update.get("edited_message")
                    if not msg:
                        continue

                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
                        print(f"[tg-warn] Ditolak chat_id tidak dikenal: {chat_id}")
                        continue

                    text = (msg.get("text") or "").strip()
                    if not text:
                        await _send_message(http, chat_id, "Sementara kirim pesan teks dulu ya, Mas Ajii.")
                        continue

                    if text == "/start":
                        await _send_message(
                            http,
                            chat_id,
                            "Halo Mas Ajii! Hana siap (edge-tts + MCP).\n"
                            "- Kirim teks biasa: dibalas suara di Olike SF9 + teks di sini.\n"
                            "- /host : cek uptime & RAM MrAsxNet via mrasxnet-mcp.\n"
                            "- /mcp tools : lihat daftar tool MCP.\n"
                            "- /mcp <tool> <json_args> : panggil tool MCP.",
                        )
                        continue

                    # --- Shortcut /host (tanpa operator && agar lolos safe_command) ---
                    if text == "/host":
                        await _send_typing(http, chat_id)
                        ok_up, res_up = await _mcp_rpc(http, "tools/call", {
                            "name": "run_safe_command",
                            "arguments": {"command": "uptime"},
                        })
                        ok_mem, res_mem = await _mcp_rpc(http, "tools/call", {
                            "name": "run_safe_command",
                            "arguments": {"command": "free -h"},
                        })
                        up_txt = _format_mcp_call(res_up) if ok_up else str(res_up)
                        mem_txt = _format_mcp_call(res_mem) if ok_mem else str(res_mem)
                        reply = f"Kondisi Host MrAsxNet:\n\n[Uptime]\n{up_txt}\n\n[Memory]\n{mem_txt}"
                        await _send_message(http, chat_id, reply)
                        continue

                    # --- Perintah /mcp ---
                    if text.startswith("/mcp"):
                        await _send_typing(http, chat_id)
                        parts = text.split(maxsplit=2)
                        if len(parts) == 1 or parts[1] == "tools":
                            ok, res = await _mcp_rpc(http, "tools/list", {})
                            reply = _format_mcp_tools(res) if ok and isinstance(res, dict) else f"Error: {res}"
                            await _send_message(http, chat_id, reply)
                            continue
                        tool_name = parts[1]
                        args = {}
                        if len(parts) >= 3:
                            try:
                                args = json.loads(parts[2])
                            except json.JSONDecodeError as je:
                                await _send_message(http, chat_id, f"Format JSON args salah: {je}")
                                continue
                        ok, res = await _mcp_rpc(http, "tools/call", {
                            "name": tool_name,
                            "arguments": args,
                        })
                        reply = _format_mcp_call(res) if ok and isinstance(res, dict) else f"Error: {res}"
                        await _send_message(http, chat_id, reply)
                        continue

                    # --- Pesan Biasa ke Hana via edge-tts (audio stream) ---
                    if daemon.state != "idle":
                        await _send_message(http, chat_id, f"Sebentar ya, Hana lagi {daemon.state}...")
                        continue

                    await _send_typing(http, chat_id)
                    stt, tts, err = await daemon.run_text_as_audio_turn(text)
                    if err:
                        await _send_message(http, chat_id, f"Error: {err}")
                    else:
                        reply = _clean_tts_text(tts) or "(Hana tidak mengirim teks balasan)"
                        await _send_message(http, chat_id, reply)

            except asyncio.CancelledError:
                print("[tg] Telegram bot dihentikan.")
                break
            except Exception as e:
                print(f"[tg-error] {e}")
                await asyncio.sleep(3)
