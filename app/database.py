from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from app.config import settings


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or settings.database_path
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                -- Tabela 1: raw_posts
                CREATE TABLE IF NOT EXISTS raw_posts (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    text TEXT NOT NULL,
                    author_name TEXT NOT NULL DEFAULT 'Cliente',
                    author_url TEXT NOT NULL DEFAULT '',
                    author_phone TEXT NOT NULL DEFAULT '',
                    found_at TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'pt',
                    processed INTEGER NOT NULL DEFAULT 0
                );

                -- Tabela 2: leads
                CREATE TABLE IF NOT EXISTS leads (
                    lead_id TEXT PRIMARY KEY,
                    raw_post_id TEXT NOT NULL,
                    service_category TEXT NOT NULL,
                    service_detail TEXT NOT NULL,
                    city TEXT NOT NULL,
                    neighborhood TEXT NOT NULL DEFAULT '',
                    country TEXT NOT NULL DEFAULT 'Brasil',
                    lat REAL,
                    lng REAL,
                    urgency TEXT NOT NULL DEFAULT 'esta_semana',
                    language TEXT NOT NULL DEFAULT 'pt',
                    has_location INTEGER NOT NULL DEFAULT 1,
                    has_contact INTEGER NOT NULL DEFAULT 0,
                    is_spam INTEGER NOT NULL DEFAULT 0,
                    is_buy_intent INTEGER NOT NULL DEFAULT 1,
                    estimated_value_brl INTEGER NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0.0,
                    author_name TEXT NOT NULL DEFAULT 'Cliente',
                    author_url TEXT NOT NULL DEFAULT '',
                    author_phone TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    reject_reason TEXT NOT NULL DEFAULT '',
                    sold_to_provider_id TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (raw_post_id) REFERENCES raw_posts(id)
                );

                -- Tabela 3: providers
                CREATE TABLE IF NOT EXISTS providers (
                    provider_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    phone TEXT NOT NULL DEFAULT '',
                    service_category TEXT NOT NULL,
                    city TEXT NOT NULL,
                    neighborhood TEXT NOT NULL DEFAULT '',
                    lat REAL NOT NULL,
                    lng REAL NOT NULL,
                    languages TEXT NOT NULL DEFAULT '["pt"]',
                    has_serviceapp INTEGER NOT NULL DEFAULT 0,
                    provider_source TEXT NOT NULL DEFAULT 'google_maps',
                    created_at TEXT NOT NULL
                );

                -- Tabela 4: sent_emails
                CREATE TABLE IF NOT EXISTS sent_emails (
                    email_id TEXT PRIMARY KEY,
                    lead_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    sequence_step INTEGER NOT NULL DEFAULT 1,
                    subject_version TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    html_body TEXT NOT NULL,
                    distance_km REAL NOT NULL DEFAULT 0.0,
                    delivery_mode TEXT NOT NULL DEFAULT 'dry_run',
                    sent_at TEXT NOT NULL,
                    opened INTEGER NOT NULL DEFAULT 0,
                    clicked_buy INTEGER NOT NULL DEFAULT 0,
                    clicked_download INTEGER NOT NULL DEFAULT 0,
                    unsubscribed INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (lead_id) REFERENCES leads(lead_id),
                    FOREIGN KEY (provider_id) REFERENCES providers(provider_id)
                );

                -- Tabela pomocnicza LGPD / RODO: unsubscribed
                CREATE TABLE IF NOT EXISTS unsubscribed (
                    email TEXT PRIMARY KEY,
                    provider_id TEXT,
                    unsubscribed_at TEXT NOT NULL
                );

                -- Suppression list: adresy, na które NIE wysyłamy ofert.
                -- permanent=1: hard bounce / mailbox full / user unknown /
                -- complained / suppressed w Resend / nieprawidłowa składnia
                -- (nigdy więcej). permanent=0 + paused_until w przyszłości:
                -- pauza po soft bounce (po EMAIL_SOFT_BOUNCE_MAX próbach
                -- wpis staje się permanentny).
                CREATE TABLE IF NOT EXISTS email_suppressions (
                    email TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    permanent INTEGER NOT NULL DEFAULT 1,
                    soft_bounce_count INTEGER NOT NULL DEFAULT 0,
                    paused_until TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );

                -- Cache wyników weryfikacji przed wysyłką (składnia/MX/SMTP
                -- probe), żeby co godzinę nie odpytywać tych samych serwerów.
                CREATE TABLE IF NOT EXISTS email_verification_cache (
                    email TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    confidence TEXT NOT NULL DEFAULT 'medium',
                    is_role INTEGER NOT NULL DEFAULT 0,
                    is_catch_all INTEGER NOT NULL DEFAULT 0,
                    mx_hosts TEXT NOT NULL DEFAULT '[]',
                    smtp_code INTEGER,
                    detail TEXT NOT NULL DEFAULT '',
                    checked_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                -- Zdarzenia dostaw z Resend (webhook / polling statusów):
                -- podstawa suppression i bounce rate w raporcie dziennym.
                CREATE TABLE IF NOT EXISTS email_delivery_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    bounce_type TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    provider_message_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_events_dedupe
                    ON email_delivery_events (provider_message_id, event_type, email)
                    WHERE provider_message_id != '';

                -- Pominięcia przed wysyłką wg powodu (raport dzienny).
                CREATE TABLE IF NOT EXISTS email_send_skips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    lead_id TEXT NOT NULL DEFAULT '',
                    provider_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                -- Learning loop (24.12.2026): wyniki każdego przebiegu,
                -- yield per źródło/zapytanie, dziennik adaptacji i wagi.
                -- Ta sama baza SQLite jest persystowana między przebiegami
                -- GitHub Actions przez actions/cache (jak suppression).
                CREATE TABLE IF NOT EXISTS learning_runs (
                    run_id TEXT PRIMARY KEY,
                    region TEXT NOT NULL DEFAULT '',
                    dry_run INTEGER NOT NULL DEFAULT 1,
                    started_at TEXT NOT NULL,
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS learning_source_yield (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    query_key TEXT NOT NULL DEFAULT '',
                    raw INTEGER NOT NULL DEFAULT 0,
                    kept INTEGER NOT NULL DEFAULT 0,
                    inserted INTEGER NOT NULL DEFAULT 0,
                    approved_leads INTEGER NOT NULL DEFAULT 0,
                    offers_sent INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learning_yield_window
                    ON learning_source_yield (created_at, source, query_key);
                CREATE TABLE IF NOT EXISTS learning_journal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    numbers_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS learning_weights (
                    source TEXT NOT NULL,
                    query_key TEXT NOT NULL DEFAULT '',
                    weight REAL NOT NULL DEFAULT 1.0,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (source, query_key)
                );
                """
            )
            raw_columns = {row["name"] for row in conn.execute("PRAGMA table_info(raw_posts)")}
            for column in ("location_city", "location_evidence", "post_date"):
                if column not in raw_columns:
                    conn.execute(f"ALTER TABLE raw_posts ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            sent_columns = {row["name"] for row in conn.execute("PRAGMA table_info(sent_emails)")}
            for column in ("provider_message_id", "delivery_status"):
                if column not in sent_columns:
                    conn.execute(
                        f"ALTER TABLE sent_emails ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )

    def fetch_all(self, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def fetch_one(self, query: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
            return dict(row) if row else None

    def execute(self, query: str, params: tuple = ()) -> None:
        with self.connect() as conn:
            conn.execute(query, params)

    def upsert_provider(self, provider: Dict[str, Any]) -> None:
        languages_json = (
            provider["languages"]
            if isinstance(provider["languages"], str)
            else json.dumps(provider["languages"])
        )
        self.execute(
            """
            INSERT INTO providers (
                provider_id, name, email, phone, service_category, city,
                neighborhood, lat, lng, languages, has_serviceapp, provider_source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                name=excluded.name,
                service_category=excluded.service_category,
                neighborhood=excluded.neighborhood,
                lat=excluded.lat,
                lng=excluded.lng,
                languages=excluded.languages,
                has_serviceapp=excluded.has_serviceapp
            """,
            (
                provider["provider_id"],
                provider["name"],
                provider["email"].lower().strip(),
                provider.get("phone", ""),
                provider["service_category"],
                provider["city"],
                provider.get("neighborhood", ""),
                float(provider["lat"]),
                float(provider["lng"]),
                languages_json,
                1 if provider.get("has_serviceapp") else 0,
                provider.get("source", provider.get("provider_source", "google_maps")),
                provider.get("created_at", utc_now_iso()),
            ),
        )
