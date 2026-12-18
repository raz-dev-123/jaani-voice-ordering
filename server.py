"""Twilio ConversationRelay <-> Claude phone ordering server.

Twilio handles the phone line, speech-to-text and (ElevenLabs) text-to-speech.
This server receives the caller's words as text over a WebSocket, runs the Claude agent, and streams text back.
"""
import asyncio
import json
import logging
import os
from xml.sax.saxutils import quoteattr

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from twilio.request_validator import RequestValidator

load_dotenv()
from agent import CallSession  # noqa: E402  (after load_dotenv so env is set)
from menu import Menu  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("server")

MENU_PATH = os.getenv("MENU_PATH", "menu.json")
MENU = Menu.load(MENU_PATH)
if MENU.placeholder and os.getenv("ALLOW_PLACEHOLDER_MENU") != "1":
    raise SystemExit(
        f"{MENU_PATH} is sample data. Run sync_square.py to build the real menu "
        "(or set ALLOW_PLACEHOLDER_MENU=1 for a demo that is not taking real orders)."
    )

app = FastAPI()
VALIDATE = os.getenv("VALIDATE_TWILIO", "1") == "1"


def base_url() -> str:
    return os.environ["PUBLIC_BASE_URL"].rstrip("/")  # e.g. https://abcd.ngrok.app


def _validator() -> RequestValidator:
    return RequestValidator(os.environ["TWILIO_AUTH_TOKEN"])


@app.get("/health")
async def health():
    return {"ok": True, "items": len(MENU.items)}


@app.post("/voice")
async def voice(request: Request):
    form = dict(await request.form())
    if VALIDATE and not _validator().validate(f"{base_url()}/voice", form, request.headers.get("X-Twilio-Signature", "")):
        return Response("Forbidden", status_code=403)
    name = MENU.restaurant["name"]
    greeting = f"G'day, thanks for calling {name}. I'm an AI assistant, and this call may be recorded. What can I get for you?"
    ws_url = base_url().replace("https://", "wss://").replace("http://", "ws://") + "/ws"
    attrs = {
        "url": ws_url,
        "welcomeGreeting": greeting,
        "language": os.getenv("TWILIO_LANGUAGE", "en-AU"),
        "ttsProvider": "ElevenLabs",
        "voice": os.getenv("ELEVENLABS_VOICE", "UgBBYS2sOqTuMpoF3BR0-flash_v2_5-1.0_0.5_0.8"),
        "transcriptionProvider": os.getenv("TRANSCRIPTION_PROVIDER", "Deepgram"),
        "speechModel": os.getenv("SPEECH_MODEL", "nova-3-general"),
        "interruptible": "true",
        "dtmfDetection": "true",
    }
    attr_str = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    twiml = (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        f'<Connect action={quoteattr(base_url() + "/after-call")}><ConversationRelay {attr_str}/></Connect>'
        "</Response>"
    )
    return Response(twiml, media_type="text/xml")


@app.post("/after-call")
async def after_call(request: Request):
    """Runs when the relay session ends. If Claude asked for a transfer, dial the restaurant."""
    form = dict(await request.form())
    if VALIDATE and not _validator().validate(f"{base_url()}/after-call", form, request.headers.get("X-Twilio-Signature", "")):
        return Response("Forbidden", status_code=403)
    handoff = {}
    try:
        handoff = json.loads(form.get("HandoffData") or "{}")
    except json.JSONDecodeError:
        pass
    phone = MENU.restaurant.get("human_phone")
    if handoff.get("transfer") and phone:
        body = f"<Response><Say voice=\"Polly.Olivia-Neural\" language=\"en-AU\">One moment.</Say><Dial>{phone}</Dial></Response>"
    else:
        body = "<Response><Hangup/></Response>"
    return Response(body, media_type="text/xml")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if VALIDATE:
        url = base_url() + "/ws"
        if not _validator().validate(url, {}, ws.headers.get("x-twilio-signature", "")):
            await ws.close(code=1008)
            return
    await ws.accept()
    session: CallSession | None = None
    task: asyncio.Task | None = None

    async def send(obj: dict):
        await ws.send_text(json.dumps(obj))

    async def send_token(t: str):
        await send({"type": "text", "token": t, "last": False})

    async def run_turn(text: str):
        spoken_len = 0

        async def counting_send(t: str):
            nonlocal spoken_len
            spoken_len += len(t)
            await send_token(t)

        try:
            result = await session.respond(text, counting_send)
            await send({"type": "text", "token": "", "last": True})
            if result.end:
                await asyncio.sleep(min(8.0, 1.0 + spoken_len * 0.07))  # let the final sentence finish playing
                await send({"type": "end", "handoffData": json.dumps(result.handoff or {})})
        except asyncio.CancelledError:
            session.interrupted = True
            raise
        except Exception:
            log.exception("turn failed")
            await send({"type": "text", "token": "Sorry, I had a technical problem. Could you say that again?", "last": True})

    async def cancel_turn():
        nonlocal task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    try:
        while True:
            msg = json.loads(await ws.receive_text())
            kind = msg.get("type")
            if kind == "setup":
                session = CallSession(MENU, caller=msg.get("from", ""), call_sid=msg.get("callSid", ""))
                log.info("call started %s from %s", session.call_sid, session.caller)
            elif kind == "prompt" and session:
                await cancel_turn()
                task = asyncio.create_task(run_turn(msg.get("voicePrompt", "")))
            elif kind == "interrupt":
                await cancel_turn()
            elif kind == "error":
                log.error("relay error: %s", msg.get("description"))
    except WebSocketDisconnect:
        pass
    finally:
        await cancel_turn()
        log.info("call ended %s", session.call_sid if session else "-")
