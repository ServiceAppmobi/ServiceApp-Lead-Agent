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

## Drugi region: Rio de Janeiro + 50 km

Ten sam agent działa też dla metropolii Rio de Janeiro (Rio de Janeiro, Niterói, São Gonçalo, Duque de Caxias, Nova Iguaçu, Belford Roxo, São João de Meriti, Nilópolis, Mesquita, Queimados, Japeri, Itaboraí, Maricá, Magé, Guapimirim, Itaguaí, Seropédica, Paracambi, Tanguá, Cachoeiras de Macacu, Rio Bonito) z dzielnicami Rio i współrzędnymi do dopasowania w promieniu 25 km.

- Przebieg harmonogramowy co godzinę w oknie 8:00–20:00 BRT (raport dzienny o 18:00 BRT) uruchamia São Paulo, a potem automatycznie Rio jako drugi region z tymi samymi źródłami, filtrami, on-demand wyszukiwaniem usługodawców, ceną leada R$30 i przyciskami płatności/pobrania aplikacji. Raport o 18:00 BRT wysyłany jest osobno: „Daily Report — ServiceApp Lead Agent (Rio de Janeiro + 50 km)”.
- Harmonogram GitHub Actions: `cron: "0 11-23 * * *"` (11:00–23:00 UTC = 8:00–20:00 BRT). `DRY_RUN` bez zmian.
- Limit dzienny e-maili: **twardy cap 20/dzień na region** — São Paulo osobno 20 i Rio de Janeiro osobno 20 (osobne bazy, osobny licznik dzienny). Workflow przekazuje literalnie `MAX_DAILY_EMAILS: "20"` (nie sekret; wcześniej domyślne/sekretne `50` pokazywało się w logach, mimo że kod ograniczał wysyłkę do 20 przez `min(wartość, 20)`). Sekret `MAX_DAILY_EMAILS` można usunąć albo ustawić na 20.
- Nadawca ofert: **zawsze `ServiceApp <new.lead@serviceapp.mobi>`**, wymuszony w kodzie (`LEAD_EMAIL_FROM` w `app/config.py`); env/sekret `LEAD_EMAIL_FROM` jest ignorowany, a workflow przekazuje adres literalnie. Raporty do Pawła nadal idą z `office@serviceapp.mobi` (`EMAIL_FROM`). Sekret `LEAD_EMAIL_FROM` można usunąć.
- Martwy backend wyszukiwania nie zeruje źródeł: Serper/Brave po HTTP 400/401/402/403/429 (np. Serper bez kredytów) jest wyłączany do końca przebiegu (circuit breaker), a public-web, free-web i Threads spadają do darmowego DuckDuckGo, Threads dodatkowo do Gemini, Reddit po błędzie OAuth/publicznego JSON do PullPush. Wcześniej sam obecny, ale martwy klucz Serpera blokował te fallbacki i dawał 0 leadów.
- Rio ma osobną bazę `serviceapp_leads_rio.db` (cache workflow; dodatkowo kopia bazy Rio jest zapisywana w głównej bazie, więc stan przetrwa nawet bez zmiany cache).
- Ręcznie: `python run_agent.py --region rio_de_janeiro --gemini-search --google-news-rss --bluesky --reddit --threads --followups` albo `LEAD_AGENT_REGION=rio_de_janeiro`.
- Wyłączenie drugiego regionu: `LEAD_AGENT_REGIONS=sao_paulo`.
- `DRY_RUN` bez zmian: domyślnie `true` = tryb testowy bez prawdziwych e-maili; prawdziwa wysyłka wymaga sekretu `DRY_RUN=false`.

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


## Weryfikacja adresów e-mail przed wysyłką (ochrona domeny)

Każda oferta (Mail 1/2/3, także do usługodawców znalezionych on-demand
w internecie) przechodzi przed wysyłką weryfikację
(`app/modules/email_verification.py`):

1. **Suppression list** w SQLite (`email_suppressions`, wspólna dla
   São Paulo i Rio — scalana między bazami przy każdym przebiegu):
   hard bounce, mailbox full, user unknown, complained, suppressed
   w Resend i nieprawidłowa składnia = adres **nigdy więcej** nie
   dostaje e-maila. Soft bounce = pauza `EMAIL_SOFT_BOUNCE_PAUSE_DAYS`
   dni; po `EMAIL_SOFT_BOUNCE_MAX` próbach suppression na stałe.
   Udostarczony mail kasuje licznik soft bounce'ów.
2. **Składnia** adresu.
3. **MX domeny** przez DNS-over-HTTPS (Cloudflare, zapasowo Google),
   z implicit-MX (A/AAAA) i Null MX. Definicjny brak MX odrzuca adres;
   błąd zapytania DNS daje wynik `unverified` i **nie** odrzuca adresu.
4. **SMTP probe** (`RCPT TO` bez wysyłania wiadomości, krótkie
   timeouty, cache wyników w `email_verification_cache`): wykrywa
   user unknown, mailbox full i catch-all. **Ograniczenie:** w GitHub
   Actions wychodzący port 25 jest zwykle zablokowany, więc probe
   najczęściej kończy się `unverified` — adres nie jest wtedy
   odrzucany, decydują składnia + MX + suppression/bounce z Resend.
   Część serwerów przyjmuje każdy `RCPT TO` i bounce'uje dopiero po
   wysyłce; takie adresy łapie suppression po pierwszym bounce.

Adresy osobiste (Gmail, Hotmail, Outlook, UOL, ...) są w pełni
akceptowane — drobni przedsiębiorcy często mają tylko taką skrzynkę.
Adresy rolowe (`contato@`, `atendimento@`, ...) i catch-all są
oznaczane niższą pewnością, ale nie odrzucane.

Zdarzenia dostaw z Resend trafiają do suppression dwiema drogami:
polling na początku każdego cyklu (lista suppressions Resend +
statusy ostatnich wysyłek; działa w GitHub Actions) oraz opcjonalny
webhook `POST /api/webhooks/resend` na wdrożonym API (podpis Svix,
sekret `RESEND_WEBHOOK_SECRET`; bez sekretu endpoint zwraca 503).

Raport dzienny pokazuje liczbę adresów odrzuconych przed wysyłką
wg powodu, bounce rate (24 h i łącznie), complained/suppressed oraz
rozmiar suppression list. Konfiguracja: zmienne `EMAIL_VERIFICATION_*`,
`EMAIL_SMTP_PROBE_*`, `EMAIL_SOFT_BOUNCE_*`, `RESEND_DELIVERY_SYNC_*`
w `.env.example`.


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

## AI provider policy (cost reduction, 2026-12-16)

- **Chinese text AI (Qwen Singapore / DeepSeek)** is the default for
  classification of public posts (`app/modules/cleaner.py`) when
  `QWEN_API_KEY` or `DEEPSEEK_API_KEY` is set. E-mails and phone numbers
  are stripped from the prompt before sending. Fallback: Gemini, then
  the local heuristic.
- **Gemini stays** for Google-Search-grounded lead/provider discovery
  (Qwen/DeepSeek have no equivalent grounding) and as classification
  fallback.
- Set `AI_TEXT_PROVIDER=gemini` to disable the Chinese provider.
- GitHub Actions secrets to add: `QWEN_API_KEY` (preferred) and/or
  `DEEPSEEK_API_KEY`; the workflow must pass them as env vars.
