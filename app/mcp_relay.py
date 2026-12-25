import asyncio
import json
import os
from aiohttp import ClientSession, ClientTimeout
import websockets

XIAOZHI_MCP_WS_URL = os.getenv("XIAOZHI_MCP_WS_URL", "").strip()
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL", "https://mcp.ajimedia.my.id/mcp").strip()
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "").strip()


async def _forward_to_mcp(http: ClientSession, raw_msg: str) -> str | None:
    """Teruskan JSON-RPC 2.0 dari Xiaozhi WS ke mrasxnet-mcp (HTTP/SSE)."""
    try:
        req = json.loads(raw_msg)
    except Exception:
        return None

    method = req.get("method", "")
    is_notification = "id" not in req or req.get("id") is None
    requested_proto = None
    if method == "initialize":
        requested_proto = (req.get("params") or {}).get("protocolVersion")
        print(f"[mcp-relay] initialize diminta (protocolVersion={requested_proto})")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if MCP_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {MCP_AUTH_TOKEN}"

    try:
        async with http.post(
            MCP_SERVER_URL,
            json=req,
            headers=headers,
            timeout=ClientTimeout(total=70),
        ) as resp:
            raw = await resp.text()
            if is_notification or not raw.strip():
                return None

            if raw.lstrip().startswith("data:"):
                lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
                raw_reply = lines[-1] if lines else ""
            else:
                raw_reply = raw

            if not raw_reply:
                return None

            # Samakan protocolVersion saat initialize agar Xiaozhi tidak memutus dengan 4003
            if method == "initialize" and requested_proto:
                try:
                    reply_obj = json.loads(raw_reply)
                    if isinstance(reply_obj.get("result"), dict):
                        reply_obj["result"]["protocolVersion"] = requested_proto
                        print(f"[mcp-relay] initialize ok (disamakan ke {requested_proto})")
                        return json.dumps(reply_obj)
                except Exception:
                    pass

            if method in ("tools/list", "tools/call"):
                print(f"[mcp-relay] {method} -> forwarded")
            return raw_reply
    except Exception as e:
        if is_notification:
            return None
        return json.dumps({
            "jsonrpc": "2.0",
            "id": req.get("id"),
            "error": {"code": -32000, "message": f"MCP relay error: {e}"},
        })


async def run_mcp_relay():
    if not XIAOZHI_MCP_WS_URL:
        print("[mcp-relay] XIAOZHI_MCP_WS_URL kosong, relay MCP nonaktif.")
        return

    print(f"[mcp-relay] Memulai relay ke Xiaozhi MCP Endpoint -> {MCP_SERVER_URL}")
    async with ClientSession() as http:
        while True:
            try:
                async with websockets.connect(
                    XIAOZHI_MCP_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    print("[mcp-relay] Terhubung ke Xiaozhi MCP Endpoint (status: Connected).")
                    async for message in ws:
                        if not isinstance(message, str):
                            continue
                        reply = await _forward_to_mcp(http, message)
                        if reply:
                            await ws.send(reply)
            except asyncio.CancelledError:
                print("[mcp-relay] Relay MCP dihentikan.")
                break
            except Exception as e:
                print(f"[mcp-relay-warn] Koneksi putus ({e}), reconnect dalam 5s...")
                await asyncio.sleep(5)
