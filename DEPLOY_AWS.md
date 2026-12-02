# Wdrożenie ServiceApp Lead Agent na Twoim serwerze AWS

Dzięki uruchomieniu backendu FastAPI na Twoim serwerze AWS (np. pod subdomeną `https://leads.serviceapp.mobi`):
- Po opłaceniu w **Stripe Checkout** (`R$ 29,99`) usługodawca automatycznie zobaczy kartę **`/lead/{id}/success`** z numerem telefonu klienta oraz przyciskami **📞 Zadzwoń (Tel)** i **💬 Zadzwoń / Napisz na WhatsApp**.
- Działają statystyki otwarć, kliknięć i wypisania (LGPD).

---

## Wariant A: AWS Linux (EC2 / Lightsail) z Dockerem (najprostszy)

```bash
git clone git@github.com:ServiceAppmobi/ServiceApp-Lead-Agent.git
cd ServiceApp-Lead-Agent
cp .env.example .env
nano .env
```

Uzupełnij w `.env`:
- `DRY_RUN=false` *(gdy gotowy na produkcję)*
- `PUBLIC_BASE_URL=https://leads.serviceapp.mobi`
- `GEMINI_API_KEY=...`
- `RESEND_API_KEY=...`
- `STRIPE_SECRET_KEY=...`
- `STRIPE_PRODUCT_ID=prod_ScqCtPDg6FFrTI`
- `AWS_PROVIDERS_API_URL=...` i `AWS_PROVIDERS_API_KEY=...`

Uruchom w tle 24/7:
```bash
docker compose up -d --build
```

Sprawdź działanie:
```bash
curl http://127.0.0.1:8000/api/stats
```

---

## Wariant B: AWS Windows Server (jeśli SQL Express stoi na Windows)

1. Zainstaluj Python 3.11 (zaznacz *Add Python to PATH*).
2. W PowerShell:
```powershell
git clone https://github.com/ServiceAppmobi/ServiceApp-Lead-Agent.git
cd ServiceApp-Lead-Agent
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
notepad .env
```
3. Uruchom serwer na porcie 8000:
```powershell
.venv\Scripts\uvicorn app.main:app --host 0.0.0.0 --port 8000
```
*(Możesz podpiąć jako usługę Windows przez NSSM lub odwrócone proxy w IIS → `http://127.0.0.1:8000`.)*

---

## Podpięcie domeny i SSL (`https://leads.serviceapp.mobi`)
1. W DNS domeny `serviceapp.mobi` dodaj rekord **A** dla `leads` wskazujący na publiczne IP Twojego serwera AWS.
2. Skieruj ruch HTTPS (Nginx / Caddy / IIS / AWS ALB) na `http://127.0.0.1:8000`.
3. W **GitHub Secrets** (repozytorium `ServiceApp-Lead-Agent`) ustaw:
   - `PUBLIC_BASE_URL` = `https://leads.serviceapp.mobi`
4. W panelu **Stripe → Developers → Webhooks** dodaj endpoint:
   - URL: `https://leads.serviceapp.mobi/api/webhooks/stripe`
   - Zdarzenie: `checkout.session.completed`
   - Skopiuj `whsec_...` do `STRIPE_WEBHOOK_SECRET` w `.env`.
