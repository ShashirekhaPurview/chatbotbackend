# main.py (UPDATED)
from fastapi import FastAPI, UploadFile, WebSocket, Request, HTTPException, Depends
from fastapi.responses import PlainTextResponse, JSONResponse, HTMLResponse
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Dict, Optional
from src import config
from services import services
import logging, os, json, traceback, uuid, time
import asyncio

# Import media bridge
try:
    from src.media_bridge import start_media_bridge
    MEDIA_BRIDGE_AVAILABLE = True
except ImportError as e:
    MEDIA_BRIDGE_AVAILABLE = False
    logging.warning(f"Media bridge not available: {e}")

# ---------------------------
# Logging & DEBUG utilities
# ---------------------------
DEBUG = str(getattr(config, "DEBUG", os.getenv("DEBUG", "0"))).lower() in ("1", "true", "yes")

LOG_LEVEL = logging.DEBUG if DEBUG else logging.INFO
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("purview.callbot")

def _new_req_id() -> str:
    return uuid.uuid4().hex[:8]

# Request/Response logging middleware (skip chatty endpoints)
SKIP_LOG_PATHS = {"/health/voipstudio", "/health/ai", "/health/all", "/webhook"}

app = FastAPI(title="Purview Call Bot")

# ========================================
# CORS MIDDLEWARE
# ========================================
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=3600,
)
log.info("✅ CORS middleware enabled")

# ========================================
# STARTUP EVENT - Start Media Bridge
# ========================================
@app.on_event("startup")
async def startup_event():
    """Start media bridge on server startup"""
    log.info("=" * 60)
    log.info("🚀 Starting Purview Call Bot Server")
    log.info("=" * 60)
    
    config.print_config()
    
    if MEDIA_BRIDGE_AVAILABLE:
        log.info("[STARTUP] Starting SIP Media Bridge...")
        try:
            # Start media bridge in background task
            asyncio.create_task(start_media_bridge(config))
            log.info("[STARTUP] ✅ Media Bridge task started")
        except Exception as e:
            log.error(f"[STARTUP] ❌ Media Bridge failed: {e}")
            log.warning("[STARTUP] ⚠️  AI calls will NOT work without media bridge!")
    else:
        log.warning("[STARTUP] ⚠️  Media Bridge not available - install: pip install pyVoIP websockets")
    
    log.info("=" * 60)

@app.middleware("http")
async def log_requests(request: Request, call_next):
    if request.url.path in SKIP_LOG_PATHS:
        return await call_next(request)

    rid = request.headers.get("x-request-id", _new_req_id())
    request.state.req_id = rid
    start = time.time()
    try:
        body_preview = ""
        if request.method in ("POST", "PUT", "PATCH"):
            try:
                body_bytes = await request.body()
                body_preview = body_bytes[:512].decode(errors="ignore")
            except Exception:
                body_preview = "<unreadable>"
        log.info(f"[{rid}] → {request.method} {request.url.path} q={dict(request.query_params)} body≈{body_preview!r}")
        response = await call_next(request)
        dur_ms = int((time.time() - start) * 1000)
        log.info(f"[{rid}] ← {response.status_code} ({dur_ms} ms) {request.url.path}")
        return response
    except Exception as e:
        dur_ms = int((time.time() - start) * 1000)
        log.exception(f"[{rid}] !! Unhandled exception after {dur_ms} ms: {e}")
        raise

# Global exception handlers
@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException):
    rid = getattr(request.state, "req_id", _new_req_id())
    payload = {"detail": exc.detail, "status_code": exc.status_code, "req_id": rid}
    if DEBUG or request.query_params.get("trace") == "1":
        payload["trace"] = traceback.format_exc()
    return JSONResponse(status_code=exc.status_code, content=payload)

@app.exception_handler(RequestValidationError)
async def validation_exc_handler(request: Request, exc: RequestValidationError):
    rid = getattr(request.state, "req_id", _new_req_id())
    payload = {"detail": exc.errors(), "status_code": 422, "req_id": rid}
    return JSONResponse(status_code=422, content=payload)

# ---------------------------
# App endpoints
# ---------------------------
log.info(f"DEBUG={DEBUG}")

@app.get("/")
def status():
    return {
        "status": "running",
        "media_bridge": "active" if MEDIA_BRIDGE_AVAILABLE else "unavailable",
        "message": "Purview Call Bot - Ready for AI calls"
    }

@app.post("/upload_contacts")
async def upload_contacts(file: UploadFile, request: Request):
    try:
        payload = await file.read()
        if not payload:
            raise HTTPException(status_code=400, detail="Empty file")
        contacts = services.process_uploaded_file(payload, file.filename or "")
        config.contacts = contacts
        config.save_contacts()
        log.info(f"[{request.state.req_id}] Uploaded {len(contacts)} contacts from {file.filename}")
        return {"status": "success", "count": len(contacts)}
    except HTTPException:
        raise
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/dial_all")
async def dial_all():
    _require_env("VOIPSTUDIO_API_KEY", "PUBLIC_BASE")
    return await services.dial_all_contacts()

class DialOneBody(BaseModel):
    phone: str = Field(..., description="E.164 or local format")
    name: Optional[str] = Field(default="", description="Contact name (optional)")

@app.post("/dial_one")
async def dial_one(payload: DialOneBody, request: Request):
    """Dial a single contact - AI will answer when customer picks up"""
    _require_env("VOIPSTUDIO_API_KEY", "PUBLIC_BASE")
    
    if not MEDIA_BRIDGE_AVAILABLE:
        raise HTTPException(
            status_code=503, 
            detail="Media bridge not available. Install: pip install pyVoIP websockets"
        )
    
    phone = payload.phone.strip()
    name = (payload.name or "").strip()
    rid = getattr(request.state, "req_id", _new_req_id())
    log.info(f"[{rid}] /dial_one phone={phone!r} name={name!r}")
    
    # Store name for when call connects
    if name:
        config.active_call_names[phone] = name

    try:
        result = services.dial_contact(phone, name)
        if result.get("status") == "error":
            raise HTTPException(status_code=400, detail=result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        log.exception(f"[{rid}] /dial_one failed: {e}")
        detail = {"message": str(e)}
        if DEBUG or request.query_params.get("trace") == "1":
            detail["trace"] = traceback.format_exc()
        raise HTTPException(status_code=500, detail=detail)

# API v1 endpoint
class InitiateCallBody(BaseModel):
    from_number: str = Field(..., description="Caller ID (E.164 format)")
    to_number: str = Field(..., description="Destination number (E.164 format)")
    name: Optional[str] = Field(default="", description="Contact name (optional)")

@app.post("/api/v1/calls/initiate-call")
async def initiate_call_api_v1(payload: InitiateCallBody, request: Request):
    """API v1 endpoint - initiates AI-powered call"""
    _require_env("VOIPSTUDIO_API_KEY", "PUBLIC_BASE")
    
    if not MEDIA_BRIDGE_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "media_bridge_unavailable",
                "message": "Media bridge not available. Install: pip install pyVoIP websockets"
            }
        )
    
    to_number = payload.to_number.strip()
    name = (payload.name or "").strip()
    rid = getattr(request.state, "req_id", _new_req_id())
    
    log.info(f"[{rid}] /api/v1/calls/initiate-call to={to_number!r} name={name!r}")
    
    # Store name for when call connects
    if name:
        config.active_call_names[to_number] = name
    
    try:
        result = services.dial_contact(to_number, name)
        
        if result.get("status") == "error":
            raise HTTPException(status_code=400, detail={
                "error": "call_failed",
                "message": result.get("message", "Failed to initiate call"),
                "details": result.get("detail", {})
            })
        
        return {
            "success": True,
            "call_id": result.get("call_id"),
            "status": result.get("status"),
            "from": payload.from_number,
            "to": result.get("to"),
            "name": result.get("name"),
            "provider": result.get("provider"),
            "note": "AI will connect when customer answers"
        }
    except HTTPException:
        raise
    except Exception as e:
        log.exception(f"[{rid}] /api/v1/calls/initiate-call failed: {e}")
        raise HTTPException(status_code=500, detail={
            "error": "internal_error",
            "message": str(e)
        })

@app.post("/webhook")
async def voipstudio_webhook(request: Request):
    """VoIPStudio webhook - notifies when call connects"""
    return await services.handle_voipstudio_webhook(request)

@app.websocket("/media-stream")
async def media_stream(ws: WebSocket):
    await ws.accept()
    await ws.send_text(json.dumps({
        "type": "info", 
        "message": "Media handled via SIP bridge"
    }))
    await ws.close()

@app.get("/contacts")
def list_contacts():
    return JSONResponse({"count": len(config.contacts), "sample": config.contacts[:5]})

@app.get("/health/voipstudio")
def voipstudio_health():
    return services.check_voipstudio_health()

@app.get("/health/ai")
def ai_health():
    return services.check_ai_health()

@app.get("/health/all")
async def health_check_all():
    voip = services.check_voipstudio_health()
    ai = services.check_ai_health()
    provider = "Gemini" if config.USE_GEMINI else "OpenAI"
    return JSONResponse({
        "voipstudio": voip,
        "ai": ai,
        "media_bridge": "active" if MEDIA_BRIDGE_AVAILABLE else "unavailable",
        "provider": provider,
        "contacts_loaded": len(config.contacts),
        "expected_latency": "<1s"
    })

# Debug endpoints
REDACT_KEYS = {"VOIPSTUDIO_API_KEY", "VOIPSTUDIO_SIP_PASSWORD", "OPENAI_API_KEY"}

@app.get("/_debug/env")
def debug_env():
    safe = {}
    for k in ("PUBLIC_BASE", "VOIPSTUDIO_FROM_NUMBER", "VOIPSTUDIO_SIP_USERNAME", 
              "OPENAI_REALTIME_MODEL", "OPENAI_VOICE"):
        v = getattr(config, k, "")
        if not v: continue
        if k in REDACT_KEYS:
            safe[k] = "***"
        elif k.endswith("_PASSWORD") and isinstance(v, str):
            safe[k] = v[:6] + "..."  
        else:
            safe[k] = v
    return {
        "env": safe, 
        "contacts_loaded": len(config.contacts),
        "media_bridge": "active" if MEDIA_BRIDGE_AVAILABLE else "unavailable"
    }

@app.post("/_debug/echo")
async def debug_echo(request: Request):
    b = await request.body()
    return {
        "query": dict(request.query_params), 
        "headers": dict(request.headers), 
        "body": b.decode(errors="ignore")[:2048]
    }

# Helpers
def _require_env(*keys: str):
    missing = [k for k in keys if not getattr(config, k, "")]
    if missing:
        raise HTTPException(status_code=500, detail=f"Missing env vars: {', '.join(missing)}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app", 
        host="0.0.0.0", 
        port=8000, 
        reload=False, 
        log_level="debug" if DEBUG else "info"
    )