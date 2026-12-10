from __future__ import annotations

from urllib.parse import parse_qs

from twilio.request_validator import RequestValidator

from app.config import settings
from app.main import app
from app.modules.whatsapp_marketing import (
    DB_PATH,
    _connect,
    init_schema,
    record_inbound_message,
    router,
)

init_schema()
app.include_router(router)


class TwilioWhatsAppOptOutMiddleware:
    """Verify Twilio signature, dedupe MessageSid, and persist inbound opt-outs."""

    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/webhooks/twilio-whatsapp":
            await self.application(scope, receive, send)
            return

        chunks = []
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                continue
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        raw_body = b"".join(chunks)
        form = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True)
        params = {key: values[-1] for key, values in form.items()}
        headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        signature = headers.get("x-twilio-signature", "")
        public_url = settings.public_base_url.rstrip("/")
        query = scope.get("query_string", b"").decode("latin1")
        canonical_url = f"{public_url}{scope.get('path', '')}" + (f"?{query}" if query else "")
        signed = False
        if settings.twilio_auth_token and public_url.startswith("https://") and signature:
            signed = RequestValidator(settings.twilio_auth_token).validate(canonical_url, params, signature)

        sid = (form.get("MessageSid") or [""])[0]
        sender = (form.get("From") or [""])[0]
        body = (form.get("Body") or [""])[0]

        if signed and sid:
            with _connect() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM whatsapp_inbound_messages WHERE message_sid=?", (sid,)
                ).fetchone()
            if existing:
                response = b'<?xml version="1.0" encoding="UTF-8"?><Response></Response>'
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/xml")]})
                await send({"type": "http.response.body", "body": response})
                return

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = 500

        async def capture_send(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = message.get("status", 500)
            await send(message)

        await self.application(scope, replay_receive, capture_send)

        # The existing route independently verifies the signature. Only after
        # its successful response do we persist the MessageSid and STOP state.
        if signed and status_code == 200 and sid and sender and body:
            record_inbound_message(sid, sender, body)


app.add_middleware(TwilioWhatsAppOptOutMiddleware)
