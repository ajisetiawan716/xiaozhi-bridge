import os

AUDIO_MODE = os.getenv("AUDIO_MODE", "usb")
BT_CARD = os.getenv("BT_CARD", "bluez_card.41_42_A2_D7_16_AC")
BT_A2DP_SINK = os.getenv("BT_A2DP_SINK", "bluez_sink.41_42_A2_D7_16_AC.a2dp_sink")
BT_HFP_SOURCE = os.getenv("BT_HFP_SOURCE", "bluez_source.41_42_A2_D7_16_AC.handsfree_head_unit")
ALSA_CAPTURE_DEVICE = os.getenv("ALSA_CAPTURE_DEVICE", "dsnooped")
TTS_FALLBACK_DEVICE = os.getenv("TTS_FALLBACK_DEVICE", "dmixer")
TUBIFY_PAUSE_URL = os.getenv("TUBIFY_PAUSE_URL", "").strip()
TUBIFY_RESUME_URL = os.getenv("TUBIFY_RESUME_URL", "").strip()
