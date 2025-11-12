# src/media_bridge.py
"""
SIP + OpenAI Realtime API Bridge
Handles bidirectional audio streaming for AI voice bot calls
"""

import asyncio
import websockets
import json
import base64
import logging
from typing import Optional, Dict
import audioop

log = logging.getLogger("purview.media_bridge")

# Try to import pyVoIP - if not installed, provide helpful error
try:
    from pyVoIP.VoIP import VoIPPhone, CallState
    PYVOIP_AVAILABLE = True
except ImportError:
    PYVOIP_AVAILABLE = False
    log.warning("[MEDIA] pyVoIP not installed. Run: pip install pyVoIP")
    # Define dummy classes for type hints
    class VoIPPhone: pass
    class CallState:
        ANSWERED = "ANSWERED"

class AICallBridge:
    """Bridges SIP audio (VoIPStudio) with OpenAI Realtime API"""
    
    def __init__(self, config):
        self.config = config
        self.active_sessions: Dict[str, 'CallSession'] = {}
        
    async def start_sip_server(self):
        """Start SIP server to receive calls from VoIPStudio"""
        sip_phone = VoIPPhone(
            server=self.config.VOIPSTUDIO_SIP_DOMAIN,
            port=self.config.VOIPSTUDIO_SIP_PORT,
            username=self.config.VOIPSTUDIO_SIP_USERNAME,
            password=self.config.VOIPSTUDIO_SIP_PASSWORD,
            callCallback=self.handle_incoming_call
        )
        sip_phone.start()
        log.info(f"[SIP] Server started on {self.config.VOIPSTUDIO_SIP_DOMAIN}")
        
    def handle_incoming_call(self, call):
        """Handle incoming SIP call from VoIPStudio"""
        call_id = call.call_id
        customer_number = call.request.headers.get('From')
        
        log.info(f"[SIP] Incoming call: {call_id} from {customer_number}")
        
        # Create new call session
        session = CallSession(call_id, customer_number, call, self.config)
        self.active_sessions[call_id] = session
        
        # Answer and start AI bridge
        call.answer()
        asyncio.create_task(session.start_ai_bridge())


class CallSession:
    """Manages a single call session with AI integration"""
    
    def __init__(self, call_id: str, customer_number: str, sip_call, config):
        self.call_id = call_id
        self.customer_number = customer_number
        self.sip_call = sip_call
        self.config = config
        self.openai_ws: Optional[websockets.WebSocketClientProtocol] = None
        self.customer_name = config.get_customer_name(customer_number)
        
    async def start_ai_bridge(self):
        """Connect OpenAI Realtime API and bridge audio"""
        try:
            # Connect to OpenAI Realtime API
            self.openai_ws = await websockets.connect(
                f"wss://api.openai.com/v1/realtime?model={self.config.OPENAI_REALTIME_MODEL}",
                extra_headers={
                    "Authorization": f"Bearer {self.config.OPENAI_API_KEY}",
                    "OpenAI-Beta": "realtime=v1"
                }
            )
            log.info(f"[{self.call_id}] Connected to OpenAI Realtime API")
            
            # Configure session
            await self.configure_openai_session()
            
            # Start bidirectional audio streaming
            await asyncio.gather(
                self.stream_sip_to_openai(),
                self.stream_openai_to_sip()
            )
            
        except Exception as e:
            log.error(f"[{self.call_id}] Bridge error: {e}")
            self.cleanup()
    
    async def configure_openai_session(self):
        """Configure OpenAI session with instructions and voice"""
        config_msg = {
            "type": "session.update",
            "session": {
                "modalities": ["text", "audio"],
                "instructions": self.get_system_prompt(),
                "voice": self.config.OPENAI_VOICE,
                "input_audio_format": "pcm16",
                "output_audio_format": "pcm16",
                "input_audio_transcription": {"model": "whisper-1"},
                "turn_detection": self.config.TURN_DETECTION,
                "temperature": self.config.AI_TEMPERATURE,
                "max_response_output_tokens": self.config.MAX_RESPONSE_TOKENS
            }
        }
        await self.openai_ws.send(json.dumps(config_msg))
        log.info(f"[{self.call_id}] OpenAI session configured")
    
    def get_system_prompt(self) -> str:
        """Generate personalized system prompt"""
        name_context = f"Customer name: {self.customer_name}" if self.customer_name else "Unknown customer"
        
        return f"""You are Priya, a professional loan consultant at Digi Loans.

{name_context}
Customer phone: {self.customer_number}

Your goal:
1. Greet warmly and introduce yourself
2. Ask about their loan requirements (amount, purpose, income)
3. Gather: monthly salary, employment type, CIBIL score (if known)
4. Explain loan options briefly
5. Schedule callback or ask to send details via SMS

Keep responses under 30 seconds. Be conversational and helpful."""
    
    async def stream_sip_to_openai(self):
        """Stream audio from SIP call to OpenAI"""
        try:
            while self.sip_call.state == CallState.ANSWERED:
                # Read audio from SIP (8kHz μ-law)
                audio_chunk = self.sip_call.read_audio(chunk_size=320)  # 20ms at 8kHz
                
                if audio_chunk:
                    # Convert μ-law to PCM16
                    pcm_audio = self.mulaw_to_pcm16(audio_chunk)
                    
                    # Resample 8kHz → 24kHz (OpenAI requirement)
                    pcm_24k = self.resample_audio(pcm_audio, 8000, 24000)
                    
                    # Send to OpenAI
                    audio_b64 = base64.b64encode(pcm_24k).decode()
                    msg = {
                        "type": "input_audio_buffer.append",
                        "audio": audio_b64
                    }
                    await self.openai_ws.send(json.dumps(msg))
                
                await asyncio.sleep(0.02)  # 20ms cadence
                
        except Exception as e:
            log.error(f"[{self.call_id}] SIP→OpenAI error: {e}")
    
    async def stream_openai_to_sip(self):
        """Stream audio from OpenAI back to SIP call"""
        try:
            async for message in self.openai_ws:
                data = json.loads(message)
                msg_type = data.get("type")
                
                if msg_type == "response.audio.delta":
                    # Receive AI audio chunk (PCM16 @ 24kHz)
                    audio_b64 = data.get("delta")
                    if audio_b64:
                        pcm_24k = base64.b64decode(audio_b64)
                        
                        # Resample 24kHz → 8kHz for SIP
                        pcm_8k = self.resample_audio(pcm_24k, 24000, 8000)
                        
                        # Convert to μ-law
                        mulaw_audio = self.pcm16_to_mulaw(pcm_8k)
                        
                        # Write to SIP
                        self.sip_call.write_audio(mulaw_audio)
                
                elif msg_type == "response.audio_transcript.done":
                    transcript = data.get("transcript", "")
                    log.info(f"[{self.call_id}] AI: {transcript}")
                
                elif msg_type == "conversation.item.input_audio_transcription.completed":
                    transcript = data.get("transcript", "")
                    log.info(f"[{self.call_id}] User: {transcript}")
                
                elif msg_type == "error":
                    log.error(f"[{self.call_id}] OpenAI error: {data}")
                    
        except Exception as e:
            log.error(f"[{self.call_id}] OpenAI→SIP error: {e}")
    
    def mulaw_to_pcm16(self, mulaw_data: bytes) -> bytes:
        """Convert μ-law to PCM16"""
        import audioop
        return audioop.ulaw2lin(mulaw_data, 2)
    
    def pcm16_to_mulaw(self, pcm_data: bytes) -> bytes:
        """Convert PCM16 to μ-law"""
        import audioop
        return audioop.lin2ulaw(pcm_data, 2)
    
    def resample_audio(self, audio: bytes, from_rate: int, to_rate: int) -> bytes:
        """Resample audio to different sample rate"""
        import audioop
        resampled, _ = audioop.ratecv(audio, 2, 1, from_rate, to_rate, None)
        return resampled
    
    def cleanup(self):
        """Clean up resources"""
        if self.openai_ws:
            asyncio.create_task(self.openai_ws.close())
        if self.sip_call:
            self.sip_call.hangup()
        log.info(f"[{self.call_id}] Session cleaned up")


# Integration with main.py
async def start_media_bridge(config):
    """Start the media bridge server"""
    bridge = AICallBridge(config)
    await bridge.start_sip_server()
    
    # Keep running
    while True:
        await asyncio.sleep(1)