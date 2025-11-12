# services.py
import json
import asyncio
import time
from typing import List, Dict, Any
import io
from datetime import datetime
import pandas as pd
from fastapi import WebSocket, HTTPException, Request
import logging, os
import requests
import uuid
import audioop
import re

from src import config

log = logging.getLogger("purview.services")
DEBUG = str(getattr(config, "DEBUG", os.getenv("DEBUG", "0"))).lower() in ("1", "true", "yes")

# =========================================
# Latency tracker
# =========================================
class LatencyTracker:
    def __init__(self):
        self.last_user_speech_end = None
        self.last_ai_response_start = None

    def mark_user_speech_end(self):
        self.last_user_speech_end = time.time()
        log.info(f"[LATENCY] User speech ended at {datetime.now().strftime('%H:%M:%S.%f')[:-3]}")

    def mark_ai_response_start(self):
        self.last_ai_response_start = time.time()
        if self.last_user_speech_end:
            delay = (self.last_ai_response_start - self.last_user_speech_end) * 1000
            status = "Success" if delay < 1000 else "Warning"
            log.info(f"[LATENCY] {status} AI response delay: {delay:.0f}ms")
        log.info(f"[LATENCY] AI response started at {datetime.now().strftime('%H:%M:%S.%f')[:-3]}")

# =========================================
# Audio utilities
# =========================================
def mulaw_to_pcm(data: bytes) -> bytes:
    try: return audioop.ulaw2lin(bytes(data), 2)
    except Exception as e: log.error(f"[AUDIO] μ-law→PCM error: {e}"); return b""

def pcm_to_mulaw(data: bytes) -> bytes:
    try: return audioop.lin2ulaw(bytes(data), 2)
    except Exception as e: log.error(f"[AUDIO] PCM→μ-law error: {e}"); return b""

def resample_audio(data: bytes, from_rate: int, to_rate: int) -> bytes:
    try:
        if from_rate == to_rate: return data
        resampled, _ = audioop.ratecv(data, 2, 1, from_rate, to_rate, None)
        return resampled
    except Exception as e: log.error(f"[AUDIO] Resample error: {e}"); return data

# =========================================
# File processing
# =========================================
def normalize_headers(df: pd.DataFrame) -> pd.DataFrame:
    norm = lambda s: str(s).strip().lower().replace(" ", "_")
    df.columns = [norm(c) for c in df.columns]
    alias = {"name": "name", "contact_number": "phone", "phone": "phone", "mobile": "phone", "salary": "salary", "cibil": "cibil", "summary_notes": "notes", "notes": "notes"}
    mapped = {c: alias[c] for c in df.columns if c in alias}
    return df.rename(columns=mapped)

def process_uploaded_file(payload: bytes, filename: str) -> List[Dict[str, Any]]:
    fname = (filename or "").lower()
    if fname.endswith((".xls", ".xlsx")):
        df = pd.read_excel(io.BytesIO(payload), engine="openpyxl")
    elif fname.endswith(".csv"):
        try: df = pd.read_csv(io.BytesIO(payload))
        except UnicodeDecodeError: df = pd.read_csv(io.BytesIO(payload), encoding="latin1")
    else:
        raise HTTPException(status_code=415, detail="Unsupported file type")

    if df.empty: raise HTTPException(status_code=400, detail="No rows found")
    df = normalize_headers(df)
    missing = [k for k in ("name", "phone") if k not in df.columns]
    if missing: raise HTTPException(status_code=400, detail=f"Missing: {', '.join(missing)}")

    recs = []
    for _, row in df.iterrows():
        rec = {
            "name": str(row.get("name", "")).strip(),
            "phone": str(row.get("phone", "")).strip(),
            "salary": row.get("salary"),
            "cibil": row.get("cibil"),
            "notes": str(row.get("notes", "") or "").strip(),
        }
        if rec["name"] and rec["phone"]: recs.append(rec)
    if not recs: raise HTTPException(status_code=400, detail="No valid rows")
    return recs

# =========================================
# CALL MANAGEMENT – VoIPStudio REST v1.1
# =========================================
def dial_contact(phone: str, name: str = "") -> Dict[str, Any]:
    if not config.VOIPSTUDIO_API_KEY:
        raise HTTPException(status_code=500, detail="VoIPStudio API key not configured")

    # Clean destination: +918790177967 → 918790177967 (no +)
    phone_clean = str(phone).strip().lstrip('+').replace(" ", "").replace("-", "")
    if not phone_clean.isdigit() or len(phone_clean) < 10:
        raise HTTPException(status_code=400, detail="Invalid destination number")

    name = str(name).strip() if name else config.find_name_for_phone(phone)
    call_id = str(uuid.uuid4())[:8]

    headers = {
        "X-Auth-Token": config.VOIPSTUDIO_API_KEY,
        "Content-Type": "application/json"
    }
    
    # Build base payload
    data = {"to": phone_clean}
    
    # CRITICAL: Try WITHOUT caller_id first (let VoIPStudio use default)
    # Only add caller_id if explicitly configured AND valid
    if config.VOIPSTUDIO_FROM_NUMBER:
        from_number = str(config.VOIPSTUDIO_FROM_NUMBER).strip()
        log.info(f"[VoIPStudio] FROM_NUMBER from config: '{from_number}'")
        
        # Try different formats to find what works
        # Format 1: Keep as-is (with + if present)
        # Format 2: Without + prefix
        # Format 3: With explicit + prefix
        
        # Let's NOT include caller_id and let VoIPStudio use the default
        # associated with your API key
        log.warning(f"[VoIPStudio] NOT sending caller_id - letting VoIPStudio use account default")
    else:
        log.warning("[VoIPStudio] No FROM_NUMBER configured - using VoIPStudio account default")

    log.info(f"[VoIPStudio] Dialing to={phone_clean} name={name!r}")
    log.info(f"[VoIPStudio] Request payload: {json.dumps(data, indent=2)}")
    log.info(f"[VoIPStudio] API URL: https://l7api.com/v1.1/voipstudio/calls")

    try:
        resp = requests.post(
            "https://l7api.com/v1.1/voipstudio/calls",
            headers=headers,
            json=data,
            timeout=15
        )
        
        log.info(f"[VoIPStudio] Response status: {resp.status_code}")
        log.info(f"[VoIPStudio] Response headers: {dict(resp.headers)}")
        
        resp.raise_for_status()
        result = resp.json()
        log.info(f"[VoIPStudio] Response body: {json.dumps(result, indent=2)}")
        
        api_call_id = result.get("data", {}).get("id", call_id)
        log.info(f"[VoIPStudio] ✅ Call initiated: api_call_id={api_call_id}")
        return {
            "status": "dialling",
            "to": f"+{phone_clean}",
            "name": name,
            "call_id": api_call_id,
            "provider": "voipstudio_rest"
        }
    except requests.exceptions.HTTPError as e:
        resp = e.response
        log.error(f"[VoIPStudio] HTTP Error status: {resp.status_code}")
        try: 
            error_detail = resp.json()
            log.error(f"[VoIPStudio] Error response: {json.dumps(error_detail, indent=2)}")
        except: 
            error_detail = resp.text or str(e)
            log.error(f"[VoIPStudio] Error text: {error_detail}")
        
        log.error(f"[VoIPStudio] ❌ API Error: {error_detail}")
        return {
            "status": "error",
            "message": str(e),
            "detail": error_detail,
            "provider": "voipstudio_rest"
        }
    except Exception as e:
        log.exception(f"[VoIPStudio] ❌ Unexpected: {e}")
        return {"status": "error", "message": str(e), "provider": "voipstudio_rest"}

async def dial_all_contacts() -> Dict[str, Any]:
    if not config.contacts:
        raise HTTPException(status_code=400, detail="No contacts loaded")
    ok, fail = 0, 0
    for c in config.contacts:
        try:
            result = dial_contact(c["phone"], c.get("name", ""))
            if result.get("status") == "dialling": ok += 1
            else: fail += 1
            await asyncio.sleep(1.0)
        except Exception: fail += 1
    return {"status": "dialled", "success": ok, "failed": fail, "provider": "voipstudio_rest"}

# =========================================
# Webhook Handler
# =========================================
async def handle_voipstudio_webhook(request: Request):
    try:
        body = await request.body()
        data = json.loads(body) if body else {}
        event = data.get("event", "unknown")
        call_id = data.get("call_id", "unknown")
        customer_name = request.query_params.get("customer_name", "")
        log.info(f"[WEBHOOK] Event={event} call_id={call_id} name={customer_name!r}")
        if event == "call.answered":
            log.info(f"[WEBHOOK] Call answered – ready for AI")
            return {"status": "received", "action": "ai_triggered"}
        return {"status": "received", "event": event}
    except Exception as e:
        log.exception(f"[WEBHOOK] Error: {e}")
        raise HTTPException(status_code=400, detail=str(e))

# =========================================
# System Prompt
# =========================================
def get_system_instructions(customer_name: str = "") -> str:
    name_context = f"The customer's name is {customer_name}." if customer_name else "You don't know the customer's name yet."
    return f"""You are Priya, a professional loan consultant at Digi Loans...

{name_context}

[Rest of your prompt – unchanged]
"""

# =========================================
# Media Stream (placeholder)
# =========================================
async def handle_media_stream(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_text(json.dumps({
        "type": "info",
        "message": "Use VoIPStudio Web Phone or SIP bridge for AI audio."
    }))
    await asyncio.sleep(1)
    await websocket.close()

# =========================================
# Health Checks
# =========================================
def check_voipstudio_health():
    if not config.VOIPSTUDIO_API_KEY:
        return {"ok": False, "msg": "API key missing", "provider": "voipstudio_rest"}
    headers = {"X-Auth-Token": config.VOIPSTUDIO_API_KEY}
    try:
        resp = requests.get("https://l7api.com/v1.1/voipstudio/calls", headers=headers, timeout=10)
        resp.raise_for_status()
        return {"ok": True, "status": "active", "provider": "voipstudio_rest"}
    except Exception as e:
        return {"ok": False, "msg": str(e), "provider": "voipstudio_rest"}

def check_ai_health():
    return {"ok": bool(config.OPENAI_API_KEY), "provider": "OpenAI", "model": config.OPENAI_REALTIME_MODEL}