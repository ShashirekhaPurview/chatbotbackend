import os
import json
from typing import List, Dict, Any
from pathlib import Path

from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv(), override=True)


# -----------------------
# Helpers
# -----------------------
def _clean_env(v: str) -> str:
    if not v:
        return ""
    return v.strip().strip('"').strip("'").strip()

def _to_bool(v: str) -> bool:
    return (v or "").strip().lower() in ("true", "1", "yes", "y")

def _clampf(v: str, lo: float, hi: float, default: float) -> float:
    try:
        x = float(str(v))
        if x < lo:
            return lo
        if x > hi:
            return hi
        return x
    except Exception:
        return default


# -----------------------
# Provider selection
# -----------------------
USE_GEMINI = _to_bool(os.getenv("USE_GEMINI", "false"))
TELEPHONY_PROVIDER = "voipstudio"  # Fixed to VoIPStudio


# -----------------------
# OpenAI Realtime config
# -----------------------
OPENAI_API_KEY = _clean_env(os.getenv("OPENAI_API_KEY", ""))
OPENAI_REALTIME_MODEL = _clean_env(
    os.getenv("OPENAI_REALTIME_MODEL", "gpt-4o-realtime-preview")
)
OPENAI_VOICE = _clean_env(os.getenv("OPENAI_VOICE", "shimmer"))

# Realtime tuning - OPTIMIZED FOR FAST INTERRUPTION
AI_TEMPERATURE = _clampf(os.getenv("AI_TEMPERATURE", "0.8"), 0.6, 1.3, 0.8)
try:
    MAX_RESPONSE_TOKENS = int(os.getenv("MAX_RESPONSE_TOKENS", "1000"))
except Exception:
    MAX_RESPONSE_TOKENS = 150

# Server VAD - AGGRESSIVE settings for instant interruption
try:
    VAD_THRESHOLD = float(os.getenv("VAD_THRESHOLD", "0.5"))
except Exception:
    VAD_THRESHOLD = 0.5
try:
    VAD_PREFIX_MS = int(os.getenv("VAD_PREFIX_MS", "300"))
except Exception:
    VAD_PREFIX_MS = 300
try:
    VAD_SILENCE_MS = int(os.getenv("VAD_SILENCE_MS", "500"))
except Exception:
    VAD_SILENCE_MS = 500

TURN_DETECTION = {
    "type": "server_vad",
    "threshold": VAD_THRESHOLD,
    "prefix_padding_ms": VAD_PREFIX_MS,
    "silence_duration_ms": VAD_SILENCE_MS,
    "create_response": True,
}


# -----------------------
# VoIPStudio Configuration
# -----------------------
VOIPSTUDIO_API_KEY = _clean_env(os.getenv("VOIPSTUDIO_API_KEY", ""))
VOIPSTUDIO_FROM_NUMBER = _clean_env(os.getenv("VOIPSTUDIO_FROM_NUMBER", ""))
VOIPSTUDIO_SIP_USERNAME = _clean_env(os.getenv("VOIPSTUDIO_SIP_USERNAME", ""))
VOIPSTUDIO_SIP_PASSWORD = _clean_env(os.getenv("VOIPSTUDIO_SIP_PASSWORD", ""))
VOIPSTUDIO_SIP_DOMAIN = _clean_env(os.getenv("VOIPSTUDIO_SIP_DOMAIN", "sip.voipstudio.com"))
VOIPSTUDIO_SIP_PORT = int(os.getenv("VOIPSTUDIO_SIP_PORT", "5060"))
VOIPSTUDIO_SIP_CODEC = _clean_env(os.getenv("VOIPSTUDIO_SIP_CODEC", "PCMU"))
VOIPSTUDIO_BASE_URL = "https://l7api.com/v1.2/voipstudio"
PUBLIC_BASE = _clean_env(os.getenv("PUBLIC_BASE", ""))

# NOTE: Install pyVoIP for SIP media: pip install pyVoIP
# SIP is used for full real-time audio bridging with OpenAI.


# -----------------------
# Contacts persistence
# -----------------------
CONTACTS_FILE = Path("contacts.json")

def load_contacts() -> List[Dict[str, Any]]:
    if CONTACTS_FILE.exists():
        try:
            data = json.loads(CONTACTS_FILE.read_text(encoding="utf-8"))
            print(f"[BOOT] Loaded {len(data)} contacts")
            return data
        except Exception as e:
            print(f"[BOOT] Failed to load contacts: {e}")
    return []

def save_contacts():
    try:
        CONTACTS_FILE.write_text(json.dumps(contacts, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[PERSIST] Saved {len(contacts)} contacts")
    except Exception as e:
        print(f"[ERROR] Save failed: {e}")

# in-memory
contacts: List[Dict[str, Any]] = load_contacts()

# Track active call names (phone -> name mapping)
active_call_names: Dict[str, str] = {}


# Helper function to get name safely
def get_customer_name(phone: str) -> str:
    """Get customer name from active calls or contacts."""
    if not phone:
        return ""
    # First check active calls
    if phone in active_call_names:
        return active_call_names[phone]
    # Then check uploaded contacts
    return find_name_for_phone(phone)


def find_name_for_phone(phone: str) -> str:
    """Find customer name from contacts by phone number."""
    p = (phone or "").strip()
    for c in contacts:
        if str(c.get("phone", "")).strip() == p:
            return str(c.get("name", "")).strip()
    return ""


# -----------------------
# Pretty boot print
# -----------------------
def print_config():
    provider_name = "OpenAI Realtime API" if not USE_GEMINI else "Gemini Live API"
    print("\n[BOOT] ========== Purview Configuration ==========")
    print(f"[BOOT] AI Provider: {provider_name}")
    print(f"[BOOT] Telephony Provider: VoIPStudio (SIP + OpenAI)")
    print(f"[BOOT] VoIPStudio From Number: {VOIPSTUDIO_FROM_NUMBER}")
    print(f"[BOOT] SIP Username: {VOIPSTUDIO_SIP_USERNAME[:4]}... (if set)")
    print(f"[BOOT] VAD: threshold={TURN_DETECTION['threshold']} prefix={TURN_DETECTION['prefix_padding_ms']}ms silence={TURN_DETECTION['silence_duration_ms']}ms")
    print(f"[BOOT] Temp={AI_TEMPERATURE} MaxTokens={MAX_RESPONSE_TOKENS}")
    print(f"[BOOT] Interruption Mode: AGGRESSIVE (instant cancel)")
    print(f"[BOOT] Contacts Loaded: {len(contacts)}")
    print("[BOOT] =============================================\n")