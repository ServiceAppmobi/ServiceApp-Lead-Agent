from __future__ import annotations

from urllib.parse import parse_qs

from app.main import app
from app.modules.whatsapp_marketing import init_schema, record_inbound_message, router

init_schema()
app.include_router(router)


class TwilioWhatsAppOptOutMiddleware:
    """Persist inbound STOP/SAIR/PARAR after the existing signature-verified webhook accepts it."""

    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/webhooks/twilio-whatsapp":
            await self.application(scope, receive, send)
            return

        chunks = []
        status_code = 500

        async def capture_receive():
            message = await receive()
            if message.get("type") == "http.request":
                chunks.append(message.get("body", b""))
            return message

        async def capture_send(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = message.get("status", 500)
            await send(message)

        await self.application(scope, capture_receive, capture_send)

        # The underlying route validates X-Twilio-Signature. Never trust/process
        # an inbound payload unless that route accepted it successfully.
        if status_code != 200:
            return
        try:
            form = parse_qs(b"".join(chunks).decode("utf-8", errors="replace"), keep_blank_values=True)
            sid = (form.get("MessageSid") or [""])[0]
            sender = (form.get("From") or [""])[0]
            body = (form.get("Body") or [""])[0]
            if sid and sender and body:
                record_inbound_message(sid, sender, body)
        except Exception:
            # Do not change the Twilio webhook response because of a secondary
            # consent-store failure; alerting/monitoring should surface DB errors.
            return


app.add_middleware(TwilioWhatsAppOptOutMiddleware)
