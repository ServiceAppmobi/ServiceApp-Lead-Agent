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

Wyszukiwanie Gemini wykonuje dwa przebiegi dla każdej kategorii, każdy dla rotowanej grupy maksymalnie 4 miast. Plan obejmuje wszystkie 43 miasta dla każdej kategorii w ciągu 6 kolejnych zaplanowanych uruchomień, bez zwiększania liczby 24 wywołań Gemini na cykl. Raport odróżnia miasta zaplanowane od nazw miast w rzeczywiście wykonanych zapytaniach Google; obecność nazwy w zapytaniu nie gwarantuje pobrania wszystkich wpisów z miasta.

Odkrywanie kandydatów jest oddzielone od zatwierdzania: Gemini może zwrócić potencjalną prośbę z nieznaną datą, ale aplikacja odrzuca ją przed zapisem leada. Wymagane pozostają świeżość, dokładna data, publiczny URL i rzeczywista intencja klienta. Lokalizację można potwierdzić treścią wpisu, lokalną społecznością Reddit `r/saopaulo` lub sprawdzonym fragmentem tej samej publicznej strony wpisu na Threads, Bluesky lub Facebook. Sama nazwa miasta w zapytaniu nie jest dowodem lokalizacji; oryginalny tekst nie jest zmieniany.

Bluesky wyszukuje także nazwy usług bez miasta, potoczne prośby i opisy problemów; nie wymaga oznaczenia języka przez autora. Nadal odrzuca spam, wiadomości, stare wpisy i prośby bez lokalizacji. Raport Actions i raport e-mail pokazują lejek każdego źródła: pobrane wpisy, kandydatów po filtrach, nowe wpisy, duplikaty, zatwierdzone leady, statusy HTTP i przyczyny odrzucenia oraz wyniki według miasta. `not_evaluated` oznacza wyniki ponad limit przetwarzania, a `duplicates` obejmuje również powtarzające się wpisy w odpowiedziach na różne zapytania.

Wiadomości wysyłane przez `--test-email` używają bezpośrednich linków do landing page (`SERVICEAPP_DOWNLOAD_URL`), bez śledzenia kliknięć i otwarć. Zwykłe wiadomości zachowują dotychczasowy tracking.

Opcja ręcznego uruchomienia Actions `diagnostic_only` sprawdza dostępność źródeł, metadane wyszukiwania Gemini oraz różnicę między restrykcyjnym i diagnostycznym zapytaniem. Nie zapisuje leadów, nie wysyła wiadomości i nie synchronizuje danych. Lokalnie: `python run_search_diagnostics.py`.

Opcjonalny crawler publicznego indeksu WWW (`--public-web-search`) obsługuje Serper lub Brave, szuka świeżych próśb według rotowanych grup miast i kategorii oraz wymaga dokładnej daty, publicznego URL-a, intencji klienta i lokalizacji w oryginalnym tytule/fragmencie. Jest domyślnie wyłączony, aby nie wykonywać płatnych zapytań bez decyzji operatora. Po skonfigurowaniu `SERPER_API_KEY` lub `BRAVE_SEARCH_API_KEY` można go włączyć wejściem `public_web_search` przy ręcznym uruchomieniu Actions.

## Zasięg geograficzny

Wyszukiwanie obejmuje 43 miasta, których siedziby gmin leżą w promieniu 50 km w linii prostej od centrum São Paulo: São Paulo, São Caetano do Sul, Taboão da Serra, Diadema, Guarulhos, Osasco, Santo André, São Bernardo do Campo, Carapicuíba, Mauá, Caieiras, Embu das Artes, Barueri, Mairiporã, Ferraz de Vasconcelos, Franco da Rocha, Jandira, Ribeirão Pires, Poá, Itapecerica da Serra, Cotia, Itaquaquecetuba, Itapevi, Santana de Parnaíba, Francisco Morato, Rio Grande da Serra, Suzano, Cajamar, Embu-Guaçu, Arujá, Vargem Grande Paulista, Pirapora do Bom Jesus, Campo Limpo Paulista, Várzea Paulista, Cubatão, Araçariguama, Mogi das Cruzes, São Lourenço da Serra, Nazaré Paulista, Jundiaí, Atibaia, Bom Jesus dos Perdões i Santa Isabel. Współrzędne siedzib gmin pochodzą z [publicznego zbioru danych gmin Brazylii](https://github.com/PNLBrasil/Municipios-Brasileiros).

## Szybki start (tryb bezpieczny `DRY_RUN=true`)

```bash
cd /Users/pawelkarolak/.gemini/antigravity/scratch/serviceapp-lead-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.marketing_app:app --reload --port 8000
```

Otwórz w przeglądarce `http://127.0.0.1:8000` (konsola testowa operatora) i kliknij **„Uruchom test São Paulo (5 zawodów)”**, aby zobaczyć pełny przepływ i podgląd HTML wygenerowanych maili po portugalsku.

## Przejście na produkcję
1. W pliku `.env` ustaw `GEMINI_API_KEY=...` (używa oficjalnego `google-genai` z modelem `gemini-3.5-flash-lite`).
2. Skonfiguruj SPF, DKIM, DMARC na domenie `serviceapp.mobi` i dodaj `RESEND_API_KEY` (lub `SENDGRID_API_KEY`).
3. Zmień `DRY_RUN=false` oraz `ENFORCE_SEND_HOURS=true` (okno 8:00–20:00 czasu São Paulo).
4. Podłącz zewnętrzny crawler (np. Apify / Make / n8n) do webhooka `POST /api/ingest`.


## WhatsApp Twilio — hardening / AWS

- Endpoint `POST /api/webhooks/twilio-whatsapp` wymaga prawidłowego nagłówka `X-Twilio-Signature`; walidacja używa `TWILIO_AUTH_TOKEN` i kanonicznego `PUBLIC_BASE_URL`.
- `PUBLIC_BASE_URL` musi wskazywać publiczny adres HTTPS, np. `https://leads.serviceapp.mobi`. Brak tokenu lub HTTPS powoduje odmowę obsługi (fail closed).
- Webhook zapisuje przychodzące wiadomości, ale nie uruchamia automatycznie pipeline'u ani wysyłki e-mail/WhatsApp. Komendy STOP/SAIR/PARAR nie są przetwarzane jako leady.
- `GET /healthz` jest prostym health checkiem dla AWS Elastic Beanstalk / load balancera.
- AWS Elastic Beanstalk może uruchomić aplikację przez `Procfile`; przed wdrożeniem produkcyjnym trzeba skonfigurować trwałe współdzielone miejsce dla `DATABASE_PATH` (np. EFS) i ustawić sekrety w konfiguracji środowiska AWS. Nie wolno polegać na lokalnym dysku instancji jako trwałej bazie.
- Nie włączaj `ENABLE_TWILIO_ALERTS` ani automatycznego pipeline'u bez osobnego przeglądu zgód, rezygnacji, szablonów WhatsApp i limitów wysyłki.


## Private API access

- All operational API routes and endpoints exposing lead/provider/email data require the `X-Admin-Token` header.
- Configure a long, random `ADMIN_API_TOKEN` only in the AWS environment secret configuration. If it is absent, these routes return HTTP 503; an incorrect token returns HTTP 403.
- The GitHub Actions -> application lead-sync endpoint separately requires `CRON_SYNC_TOKEN` in both GitHub Actions secrets and the AWS environment. If it is missing, sync fails closed with HTTP 503.
- Keep the Twilio webhook and Stripe webhook as their own signature-verified public entry points. The Facebook POST receiver is admin-protected until a proper Meta signature-validation implementation is added.
- Never put either token in source control, Docker build context, URLs, or chat messages.


## WhatsApp marketing — consent-gated pilot (Brazil)

The marketing dispatcher is separate from operational alerts and is deliberately inactive by default.

- `POST /api/whatsapp/marketing/consent` (admin token): record an explicit marketing-only opt-in with E.164 phone, capture source, and evidence. Call this only after a real affirmative opt-in has been captured in the app/site; do not infer consent from registration, an inbound support message, or an existing phone number.
- `POST /api/whatsapp/marketing/send-template` (admin token): sends to one recipient only, requires active marketing consent and a Twilio-approved WhatsApp Content Template SID (`HX...`). Free-form body marketing is not supported.
- `ENABLE_WHATSAPP_MARKETING=false` and `WHATSAPP_MARKETING_DRY_RUN=true` are the defaults. Both must be deliberately configured for a live test. The single-recipient `send-template` route is distinct from the campaign batch dispatch route described below.
- The production entrypoint `app.marketing_app:app` mounts these routes. The inbound Twilio middleware verifies the signature, deduplicates accepted MessageSid values, and persists STOP/STOPALL/UNSUBSCRIBE/CANCEL/END/QUIT/SAIR/PARAR as marketing opt-outs.
- Opt-out is channel-specific and remains separate from transactional/service messages. Re-consent must be explicitly captured and audited; a START/UNSTOP keyword alone does not grant marketing consent.
- The SQLite consent tables use the configured `DATABASE_PATH`. Production must use the existing durable shared database location; do not rely on ephemeral instance storage.

This code does not create or submit Meta templates, change Twilio sender configuration, deploy to AWS, or start campaigns. Before launch, add an explicit WhatsApp marketing consent control to the customer/provider UX, define the final Portuguese consent text and privacy notice, submit/approve the appropriate Meta Marketing template, and validate delivery/opt-out behavior with a small internal test.


### Campaign segmentation and existing Dynamics audience

- `POST /api/whatsapp/marketing/audience/sync-from-crm` pulls the existing registered ServiceApp customer/provider contacts from the private backend export endpoint. Required configuration: `MARKETING_CRM_AUDIENCE_URL`, `MARKETING_CRM_SYNC_TOKEN`, and the separately scoped `MARKETING_CRM_PROVIDER_SYNC_TOKEN` for the provider-service reconciliation write.
- The sync carries contact ID, E.164 phone, country, city and customer/provider role. It marks these CRM app accounts as registered. It does **not** guess whether the app is currently installed.
- Importing a CRM phone number never creates WhatsApp marketing consent. All existing contacts remain excluded until an explicit, evidenced WhatsApp marketing opt-in is captured.
- `POST /api/whatsapp/marketing/audience/sync` supports a secure CRM sync payload; consent is only stored when both explicit opt-in and consent evidence/source are present.
- Campaign segments: `customers` (not registered), `providers` (not registered), and `reactivation` (registered app users). Country and optional city filters support São Paulo-first targeting.
- `POST /api/whatsapp/marketing/campaigns/prepare` snapshots eligible, consented, deduplicated contacts and creates UTM campaign attribution. Twilio template placeholders can use `{{first_name}}`, `{{city}}`, and `{{download_url}}` through numbered Content Template variables.
- `POST /api/whatsapp/marketing/campaigns/{id}/dispatch` processes batches of up to 50. A hard application safety cap of 250 unique recipients per rolling 24 hours applies across campaigns; Meta's actual account-level limit may be lower and must also be respected.
- Twilio status callbacks update queued/sent/delivered/read/failed outcomes. Campaign events can record clicks, app installs, app registrations and successful lead conversions; app install/registration callbacks still need to be connected to the mobile/web attribution flow.
- Reports are available at `GET /api/whatsapp/marketing/campaigns/{id}/report`.

The CRM export endpoint only exports existing registered ServiceApp customers and providers. New prospect leads from other sources remain a separate audience stream. The marketing consent field is intentionally not written into Dynamics until the authoritative CRM field has been confirmed. No live campaign is activated by these changes.


### Campaign scheduling and cost reporting

- A campaign may include a timezone-aware `scheduled_at` timestamp when prepared. Campaigns without it remain in `prepared` state and are never picked up automatically.
- The GitHub Actions workflow `.github/workflows/whatsapp-campaign-scheduler.yml` checks every 30 minutes for campaigns explicitly marked `scheduled`. It calls `POST /api/whatsapp/marketing/campaigns/dispatch-due`.
- Configure GitHub repository secrets `SERVICEAPP_LEAD_AGENT_URL` and `SERVICEAPP_MARKETING_ADMIN_TOKEN`. The dispatcher remains paused unless the server has `ENABLE_WHATSAPP_MARKETING=true` and `WHATSAPP_MARKETING_DRY_RUN=false`.
- Each scheduler pass processes up to 25 recipients per due campaign; the global rolling 24-hour safety cap remains 250 unique recipients across all campaigns.
- Estimated Meta messaging cost and cost per registration are reported using `WHATSAPP_MARKETING_COST_PER_MESSAGE_BRL` (default R$0.3217 from the initial planning estimate; update this setting to the current Meta tariff before launch).


### Dynamics device and provider service sync

- The CRM sync first calls the authenticated backend `/api/internal/marketing/sync-provider-services` route to reconcile existing provider service links from Account to Contact, then fetches the audience export.
- All Dynamics Contacts and Leads are mirrored into `whatsapp_marketing_crm_records`, including records without phone numbers. Active registered devices are stored as `Android`, `iOS`, or `Windows`; no active device record is reported as `Unknown`.
- Lead platform is populated only from a linked Contact or an exact phone-digit match to a Contact. Otherwise it remains `Unknown`.
- Provider service names are imported only from the English service catalogue translation (`new_Jezyk=100000001`); stable Subject IDs are retained for reconciliation.
- WhatsApp marketing consent is still never inferred from device platform, CRM presence, or phone number.

- The separate `.github/workflows/dynamics-crm-audience-sync.yml` workflow refreshes the full Dynamics Contact/Lead mirror and reconciles provider service links every six hours, plus on manual dispatch. It uses the same existing Agent URL/admin-token GitHub secrets; no new infrastructure is required.
