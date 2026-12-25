import os
import json
import requests

OTA_URL = os.getenv("XIAOZHI_OTA_URL", "https://api.tenclass.net/xiaozhi/ota/")
DEVICE_ID = os.getenv("XIAOZHI_DEVICE_ID", "02:b3:e2:2e:fd:32")
CLIENT_ID = os.getenv("XIAOZHI_CLIENT_ID", "mrasxnet-openwrt-01")


def register_ota() -> None:
    headers = {
        "Device-Id": DEVICE_ID,
        "Client-Id": CLIENT_ID,
        "Content-Type": "application/json",
    }

    # Payload device info standar yang diminta server Xiaozhi
    payload = {
        "application": {
            "version": "1.0.0",
            "elf_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
        },
        "board": {
            "type": "openwrt-linux",
            "name": "mrasxnet-bridge",
        },
    }

    print(f"[info] Mengirim Device Info ke OTA: {OTA_URL}")
    print(f"[info] Device-Id: {DEVICE_ID} | Client-Id: {CLIENT_ID}")

    resp = requests.post(OTA_URL, headers=headers, json=payload, timeout=15)
    print(f"[info] HTTP Status: {resp.status_code}")

    try:
        data = resp.json()
        print(json.dumps(data, indent=2, ensure_ascii=False))
        activation = data.get("activation")
        if activation and activation.get("code"):
            print("\n========================================")
            print(f"KODE AKTIVASI 6 DIGIT: {activation['code']}")
            print("========================================\n")
    except Exception:
        print(resp.text)


if __name__ == "__main__":
    register_ota()
