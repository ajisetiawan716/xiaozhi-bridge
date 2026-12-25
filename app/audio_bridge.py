import subprocess
import sys
import time
from config import (
    AUDIO_MODE,
    ALSA_CAPTURE_DEVICE,
    BT_A2DP_SINK,
    BT_HFP_SOURCE,
    TTS_FALLBACK_DEVICE,
)
from bt_guard import is_a2dp_available, hfp_capture_session, resume_tubify


def record_usb_mic(output_wav: str, duration_sec: int = 5) -> None:
    """Opsi Utama: Rekam dari USB ALSA (dsnooped) tanpa mengganggu Tubify."""
    cmd = [
        "arecord",
        "-D", ALSA_CAPTURE_DEVICE,
        "-f", "S16_LE",
        "-r", "16000",
        "-c", "1",
        "-d", str(duration_sec),
        output_wav,
    ]
    subprocess.run(cmd, check=True)


def play_tts(wav_path: str) -> None:
    """Putar output TTS ke a2dp_sink via PulseAudio host, fallback ke USB dmixer."""
    if is_a2dp_available():
        cmd = ["paplay", "--device", BT_A2DP_SINK, wav_path]
        subprocess.run(cmd, check=True)
    else:
        print(f"[warn] {BT_A2DP_SINK} tidak tersedia, fallback ke {TTS_FALLBACK_DEVICE}")
        cmd = ["aplay", "-D", TTS_FALLBACK_DEVICE, wav_path]
        subprocess.run(cmd, check=True)


def run_self_test() -> None:
    test_wav = "/tmp/xiaozhi/test_capture.wav"
    print(f"[info] Memulai uji audio bridge | mode={AUDIO_MODE}")

    if AUDIO_MODE == "usb":
        print(f"[info] Merekam 5 detik dari ALSA '{ALSA_CAPTURE_DEVICE}'...")
        record_usb_mic(test_wav, duration_sec=5)
        print("[info] Memutar ulang ke A2DP sink (Tubify tetap berjalan)...")
        play_tts(test_wav)
    elif AUDIO_MODE == "hfp_ptt":
        print(f"[info] Merekam 5 detik via HFP PTT '{BT_HFP_SOURCE}'...")
        hfp_capture_session(test_wav, source=BT_HFP_SOURCE, duration_sec=5)
        print("[info] Kembali ke A2DP sink, memutar ulang hasil rekaman...")
        play_tts(test_wav)
        resume_tubify()
    else:
        print(f"[error] AUDIO_MODE tidak dikenal: {AUDIO_MODE}")
        sys.exit(1)

    print("[info] Uji selesai dengan aman.")


if __name__ == "__main__":
    if "--test" in sys.argv:
        run_self_test()
    else:
        print("[info] xiaozhi-bridge idle. Jalankan dengan --test untuk uji audio.")
        while True:
            time.sleep(3600)
