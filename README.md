# ServiceApp Lead Agent — Pilotaż São Paulo (5 zawodów)

5-modułowy Agent AI, który wyszukuje wpisy typu *"Procuro / Preciso / Alguém indica"* w São Paulo, czyści je do struktury JSON (Google Gemini API), dopasowuje max 3 usługodawców po dzielnicy/odległości/języku, weryfikuje reguły antyspamowe i wysyła sekwencję 3 maili z dwoma przyciskami:
1. **Kup dane kontaktowe leada** (`/lead/{id}/buy`)
2. **Pobierz ServiceApp (3 leady gratis)** → `https://mobile.serviceapp.mobi?ref={lead_id}`

## 5 zawodów w pilotażu (São Paulo)
- `encanador` (Hydraulik)
- `eletricista` (Elektryk)
- `ar_condicionado` (Klimatyzacja)
- `chaveiro` (Ślusarz 24h)
- `marido_de_aluguel` (Złota rączka)

## Szybki start (tryb bezpieczny `DRY_RUN=true`)

```bash
cd /Users/pawelkarolak/.gemini/antigravity/scratch/serviceapp-lead-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

Otwórz w przeglądarce `http://127.0.0.1:8000` (konsola testowa operatora) i kliknij **„Uruchom test São Paulo (5 zawodów)”**, aby zobaczyć pełny przepływ i podgląd HTML wygenerowanych maili po portugalsku.

## Przejście na produkcję
1. W pliku `.env` ustaw `GEMINI_API_KEY=...` (używa oficjalnego `google-genai` z modelem `gemini-3.5-flash-lite`).
2. Skonfiguruj SPF, DKIM, DMARC na domenie `serviceapp.mobi` i dodaj `RESEND_API_KEY` (lub `SENDGRID_API_KEY`).
3. Zmień `DRY_RUN=false` oraz `ENFORCE_SEND_HOURS=true` (okno 8:00–20:00 czasu São Paulo).
4. Podłącz zewnętrzny crawler (np. Apify / Make / n8n) do webhooka `POST /api/ingest`.
