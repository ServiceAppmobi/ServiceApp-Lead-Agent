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
                """
            )
            raw_columns = {row["name"] for row in conn.execute("PRAGMA table_info(raw_posts)")}
            for column in ("location_city", "location_evidence", "post_date"):
                if column not in raw_columns:
                    conn.execute(f"ALTER TABLE raw_posts ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")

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
