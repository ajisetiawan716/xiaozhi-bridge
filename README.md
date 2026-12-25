# Xiaozhi Bridge

Self-hosted Docker bridge yang menghubungkan asisten suara **Xiaozhi** ke perangkat Linux/OpenWrt dengan dukungan PulseAudio, Bluetooth A2DP/HFP dinamis, fallback ALSA otomatis, WebUI Tailwind + PWA, login Lokal/GitHub OAuth, Telegram Bot (`edge-tts`), dan MCP relay.

## Fitur Utama
* **Output Audio TTS Dinamis:** Pilihan mode `auto`, `bluetooth`, `alsa`, dan `mute` via modal WebUI (deteksi nama speaker Bluetooth otomatis).
* **Stabilitas PulseAudio & Fallback:** Mount direktori `/run/pulse:/run/pulse` dengan pengecekan socket dan fallback ALSA otomatis.
* **WebUI + PWA:** Mendukung instalasi *standalone* (`/manifest.json`, `/sw.js`, `/icon.svg`) serta proteksi login Lokal dan GitHub OAuth.
* **Integrasi Telegram & MCP:** Mendukung interaksi via Telegram Bot dan relay tool ke server MCP.

## Setup Cepat
1. Salin `.env.example` menjadi `.env` lalu sesuaikan kredensial yang dibutuhkan.
2. Jalankan container:
   ```sh
   docker compose up -d --build
   ```
3. Akses WebUI melalui `http://<HOST_IP>:8085` atau domain HTTPS Anda.

## Troubleshooting Singkat
```sh
docker exec xiaozhi-bridge pactl list short sinks
docker exec xiaozhi-bridge python3 -c "import bt_guard; print(bt_guard.is_pulse_ready(), bt_guard.get_bt_speaker_info())"
```
