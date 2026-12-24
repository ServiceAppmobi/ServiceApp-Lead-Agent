"""Learning loop Lead Agenta (autoryzacja Pawła 24.12.2026).

Agent uczy się z wyników własnych przebiegów i chroni reputację domeny
serviceapp.mobi, w twardych granicach ustalonych wcześniej:

- warmup/cap dzienny (10/dzień/region od 24.12, +5/tydzień, max 20),
  nadawca new.lead@serviceapp.mobi, R$30, max 3 usługodawców/lead,
  adresy osobiste dozwolone — tego modułu NIE wolno podnieść;
- adaptacja może tylko: zmieniać kolejność źródeł/zapytań (wagi
  ograniczone, eksploracja zachowana), zaostrzać weryfikację, zwalniać
  albo pauzować wysyłkę. Nigdy nie wysyła na suppression/bounce/complaint
  (to egzekwuje email_verification) i nigdy nie przekracza capów.

Dane persystują w tej samej bazie SQLite co suppression, przywracanej
między przebiegami GitHub Actions przez actions/cache. Każda adaptacja
trafia do learning_journal (powód + liczby) i jest eksportowana do
learning_journal.md, czytanego przez raport tygodniowy.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.database import Database, utc_now_iso

# --- Stałe polityki (lustro polityki agenta firmowego, PR #47/#48) ---
COMPLAINT_PAUSE_WINDOW_DAYS = 7       # >=1 complaint w 7d -> pauza wysyłki
BOUNCE_PAUSE_RATE = 0.20              # bounce >20% ...
BOUNCE_PAUSE_MIN_SENDS = 20           # ... przy >=20 wysyłkach w 7d -> pauza
BOUNCE_SLOW_RATE = 0.10               # bounce >10% przy >=10 wysyłkach:
BOUNCE_SLOW_MIN_SENDS = 10            #   cap dzienny /2 + ścisła weryfikacja
WEIGHT_MIN, WEIGHT_MAX = 0.2, 2.0     # wagi źródeł/zapytań zawsze w tym zakresie
EXPLORATION_EVERY_N_RUNS = 4          # co 4. przebieg kolejność odwrócona:
                                      # downweightowane źródła dostają wczesny
                                      # slot (>=25% eksploracji, nic nie ginie)
ZERO_YIELD_MIN_RAW = 50               # zero yield przy >=50 raw/28d -> downweight
REAL_SEND_MODES = ("resend", "outlook_smtp")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _window_start(days: int, now: Optional[datetime] = None) -> str:
    return ((now or _now()) - timedelta(days=days)).isoformat()


def query_key(query: str) -> str:
    """Szablon zapytania bez miast/dat, żeby yield agregował się między
    przebiegami (rotujące grupy miast zmieniają treść zapytania co godzinę)."""
    q = re.sub(r"after:\d{4}-\d{2}-\d{2}", "", query or "")
    q = re.sub(r"when:\d+d", "", q)
    # Grupa miast: ("São Paulo" OR "Campinas" OR ...) -> <cities>; zostaw
    # grupy intencji/usług (krótsze, bez nazw własnych z wielkiej litery
    # w cudzysłowie powtarzanych >3 razy traktujemy jako miasta).
    def _collapse(match: "re.Match[str]") -> str:
        inner = match.group(1)
        quoted = re.findall(r'"([^"]+)"', inner)
        if len(quoted) > 3 and all(q[:1].isupper() for q in quoted):
            return "(<cities>)"
        return match.group(0)

    q = re.sub(r"\(([^()]*)\)", _collapse, q)
    return re.sub(r"\s+", " ", q).strip()[:300]


# ---------------------------------------------------------------------------
# Wyniki wysyłki (okna kroczące) — podstawa guardrailów reputacji
# ---------------------------------------------------------------------------

def delivery_outcomes(db: Database, days: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Sends/bounces/complaints/opens/clicks z istniejących danych
    (sent_emails + email_delivery_events z pollingu/webhooka Resend).
    Odpowiedzi (replies) nie mają źródła danych w tym agencie — raportowane
    jawnie jako unavailable, nigdy jako 0. Płatności = leady 'sold'
    (brak sold_at w schemacie, okno liczone po created_at leada)."""
    since = _window_start(days, now)
    modes = ",".join("?" * len(REAL_SEND_MODES))
    sends = db.fetch_one(
        f"SELECT COUNT(*) AS c FROM sent_emails WHERE sent_at >= ? "
        f"AND delivery_mode IN ({modes})",
        (since, *REAL_SEND_MODES),
    )["c"]
    events = {
        r["event_type"]: int(r["c"])
        for r in db.fetch_all(
            "SELECT event_type, COUNT(DISTINCT email) AS c "
            "FROM email_delivery_events WHERE created_at >= ? GROUP BY event_type",
            (since,),
        )
    }
    tracked = db.fetch_one(
        "SELECT COALESCE(SUM(opened),0) AS opened, "
        "COALESCE(SUM(clicked_buy),0) AS clicked_buy, "
        "COALESCE(SUM(clicked_download),0) AS clicked_download "
        "FROM sent_emails WHERE sent_at >= ?",
        (since,),
    )
    sold = db.fetch_one(
        "SELECT COUNT(*) AS c FROM leads WHERE status = 'sold' AND created_at >= ?",
        (since,),
    )["c"]
    bounces = int(events.get("bounced", 0))
    return {
        "window_days": days,
        "sends": int(sends),
        "bounces": bounces,
        "bounce_rate": round(bounces / sends, 4) if sends else 0.0,
        "complaints": int(events.get("complained", 0)),
        "delivered_events": int(events.get("delivered", 0)),
        "opens_resend_events": int(events.get("opened", 0)),
        "clicks_resend_events": int(events.get("clicked", 0)),
        "opens_tracked": int(tracked["opened"]),
        "clicks_buy_tracked": int(tracked["clicked_buy"]),
        "clicks_download_tracked": int(tracked["clicked_download"]),
        "payments_sold_leads": int(sold),
        "replies": "unavailable",  # brak źródła: skrzynka odpowiedzi nie jest czytana
    }


def reputation_state(db: Database, now: Optional[datetime] = None) -> Dict[str, Any]:
    """paused / slowed / strict_verification wg polityki 7d. Czysta funkcja
    odczytu — decyzję egzekwują verifier i sender przy każdej wysyłce."""
    out7 = delivery_outcomes(db, COMPLAINT_PAUSE_WINDOW_DAYS, now)
    paused, reasons = False, []
    if out7["complaints"] >= 1:
        paused = True
        reasons.append(
            f"complaints_7d={out7['complaints']} >= 1 (pauza do ustąpienia z okna 7d)"
        )
    if out7["sends"] >= BOUNCE_PAUSE_MIN_SENDS and out7["bounce_rate"] > BOUNCE_PAUSE_RATE:
        paused = True
        reasons.append(
            f"bounce_rate_7d={out7['bounce_rate']:.1%} > {BOUNCE_PAUSE_RATE:.0%} "
            f"przy sends_7d={out7['sends']} >= {BOUNCE_PAUSE_MIN_SENDS}"
        )
    slowed = (
        not paused
        and out7["sends"] >= BOUNCE_SLOW_MIN_SENDS
        and out7["bounce_rate"] > BOUNCE_SLOW_RATE
    )
    if slowed:
        reasons.append(
            f"bounce_rate_7d={out7['bounce_rate']:.1%} > {BOUNCE_SLOW_RATE:.0%} "
            f"przy sends_7d={out7['sends']}: cap dzienny /2, ścisła weryfikacja "
            "(adres 'unverified' odrzucany)"
        )
    return {
        "paused": paused,
        "slowed": slowed,
        "strict_verification": bool(paused or slowed),
        "reasons": reasons,
        "outcomes_7d": out7,
    }


def effective_daily_limit(db: Database, base_limit: int) -> Tuple[int, Dict[str, Any]]:
    """Nigdy powyżej base_limit (warmup/hard cap); pauza -> 0, slow -> /2."""
    state = reputation_state(db)
    if state["paused"]:
        return 0, state
    if state["slowed"]:
        return max(1, base_limit // 2), state
    return base_limit, state


# ---------------------------------------------------------------------------
# Wagi źródeł/zapytań z yielda 28d (bounded, eksploracja zachowana)
# ---------------------------------------------------------------------------

def _weight_for(raw: int, approved: int, offers: int) -> Tuple[float, str]:
    if raw >= ZERO_YIELD_MIN_RAW and approved == 0 and offers == 0:
        return 0.3, f"zero yield: raw_28d={raw} approved=0 offers=0 -> downweight"
    if offers > 0 or approved > 0:
        rate = (approved + 2 * offers) / max(raw, 1)
        weight = max(WEIGHT_MIN, min(WEIGHT_MAX, 1.0 + min(1.0, rate * 5)))
        return round(weight, 3), (
            f"converting: raw_28d={raw} approved={approved} offers={offers} "
            f"rate={rate:.3f} -> upweight"
        )
    return 1.0, f"insufficient data: raw_28d={raw} approved={approved} offers={offers}"


def compute_weights(db: Database, now: Optional[datetime] = None) -> Dict[Tuple[str, str], Dict[str, Any]]:
    since = _window_start(28, now)
    rows = db.fetch_all(
        "SELECT source, query_key, SUM(raw) AS raw, SUM(kept) AS kept, "
        "SUM(inserted) AS inserted, SUM(approved_leads) AS approved, "
        "SUM(offers_sent) AS offers FROM learning_source_yield "
        "WHERE created_at >= ? GROUP BY source, query_key",
        (since,),
    )
    weights: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in rows:
        weight, reason = _weight_for(int(r["raw"]), int(r["approved"]), int(r["offers"]))
        weights[(r["source"], r["query_key"])] = {
            "weight": weight, "reason": reason,
            "raw_28d": int(r["raw"]), "kept_28d": int(r["kept"]),
            "inserted_28d": int(r["inserted"]),
            "approved_28d": int(r["approved"]), "offers_28d": int(r["offers"]),
        }
    return weights


def source_weights(db: Database) -> Dict[str, float]:
    return {
        source: info["weight"]
        for (source, qk), info in compute_weights(db).items() if qk == ""
    }


def order_sources(sources: Sequence[str], weights: Dict[str, float],
                  run_index: int) -> Tuple[List[str], bool]:
    """Kolejność crawlerów wg wag; ŻADNE źródło nie jest usuwane.
    Co EXPLORATION_EVERY_N_RUNS przebieg kolejność jest odwracana, więc
    downweightowane źródła regularnie dostają wczesny slot przed
    deadline'em (min. eksploracja 25% przebiegów)."""
    ordered = sorted(sources, key=lambda s: -weights.get(s, 1.0))
    exploration = run_index % EXPLORATION_EVERY_N_RUNS == EXPLORATION_EVERY_N_RUNS - 1
    if exploration:
        ordered = list(reversed(ordered))
    return ordered, exploration


def run_index(db: Database) -> int:
    row = db.fetch_one("SELECT COUNT(*) AS c FROM learning_runs")
    return int(row["c"]) if row else 0


# ---------------------------------------------------------------------------
# Dziennik adaptacji + zapis przebiegu
# ---------------------------------------------------------------------------

def journal(db: Database, kind: str, reason: str, numbers: Dict[str, Any]) -> None:
    db.execute(
        "INSERT INTO learning_journal (created_at, kind, reason, numbers_json) "
        "VALUES (?, ?, ?, ?)",
        (utc_now_iso(), kind, reason, json.dumps(numbers, ensure_ascii=False, default=str)),
    )
    print(f"[learning] {kind}: {reason} {numbers}")


def _persist_weights_and_journal_changes(
    db: Database, weights: Dict[Tuple[str, str], Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Zapisuje wagi; do dziennika trafia tylko realna zmiana wagi
    (nie co godzinę ten sam wpis)."""
    changes = []
    for (source, qk), info in sorted(weights.items()):
        prev = db.fetch_one(
            "SELECT weight FROM learning_weights WHERE source = ? AND query_key = ?",
            (source, qk),
        )
        db.execute(
            "INSERT INTO learning_weights (source, query_key, weight, reason, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(source, query_key) DO UPDATE SET "
            "weight=excluded.weight, reason=excluded.reason, updated_at=excluded.updated_at",
            (source, qk, info["weight"], info["reason"], utc_now_iso()),
        )
        if prev is None or abs(float(prev["weight"]) - info["weight"]) >= 0.01:
            entry = {"source": source, "query_key": qk,
                     "weight_from": float(prev["weight"]) if prev else None,
                     "weight_to": info["weight"], **info}
            journal(db, "weight_change", f"{source} {qk or '(source)'}: {info['reason']}", entry)
            changes.append(entry)
    return changes


def baseline_comparison(db: Database, now: Optional[datetime] = None) -> Dict[str, Any]:
    """7d vs poprzednie 7d oraz suma 28d — baseline do raportu tygodniowego."""
    now = now or _now()
    current = delivery_outcomes(db, 7, now)
    # Poprzednie 7d: okno 14d minus bieżące 7d (liczniki, nie rate'y).
    wider = delivery_outcomes(db, 14, now)
    previous = {
        k: (wider[k] - current[k]) if isinstance(current.get(k), int) else current.get(k)
        for k in current if k != "window_days"
    }
    prev_sends = previous.get("sends") or 0
    previous["bounce_rate"] = (
        round((previous.get("bounces") or 0) / prev_sends, 4) if prev_sends else 0.0
    )
    yields = {}
    for days in (7, 28):
        row = db.fetch_one(
            "SELECT COALESCE(SUM(raw),0) AS raw, COALESCE(SUM(kept),0) AS kept, "
            "COALESCE(SUM(approved_leads),0) AS approved, "
            "COALESCE(SUM(offers_sent),0) AS offers FROM learning_source_yield "
            "WHERE query_key = '' AND created_at >= ?",
            (_window_start(days, now),),
        )
        yields[f"yield_{days}d"] = {k: int(row[k]) for k in row}
    return {"outcomes_7d": current, "outcomes_prev_7d": previous,
            "outcomes_28d": delivery_outcomes(db, 28, now), **yields}


def record_run(db: Database, summary: Dict[str, Any], region: str = "",
               dry_run: bool = True) -> Dict[str, Any]:
    """Zapisuje wynik cyklu: yield per źródło i per zapytanie, baseline,
    stan reputacji i adaptacje (wagi) z wpisami do dziennika."""
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    now_iso = utc_now_iso()
    diagnostics = summary.get("crawl_diagnostics") or {}
    db.execute(
        "INSERT INTO learning_runs (run_id, region, dry_run, started_at, summary_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, region, 1 if dry_run else 0, now_iso,
         json.dumps({k: summary.get(k) for k in (
             "crawl_sources", "crawled_raw_posts", "cleaned_leads",
             "approved_leads", "emails_skipped_verification")},
             ensure_ascii=False, default=str)),
    )
    for source, stats in diagnostics.items():
        db.execute(
            "INSERT INTO learning_source_yield (run_id, source, query_key, raw, kept, "
            "inserted, approved_leads, offers_sent, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, source, "", int(stats.get("fetched", 0)),
             int(stats.get("candidates", 0)), int(stats.get("inserted", 0)),
             int(stats.get("approved_leads", 0)), int(stats.get("offers_sent", 0)),
             now_iso),
        )
        for qk, counts in (stats.get("by_query") or {}).items():
            db.execute(
                "INSERT INTO learning_source_yield (run_id, source, query_key, raw, kept, "
                "inserted, approved_leads, offers_sent, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, source, qk, int(counts.get("raw", 0)),
                 int(counts.get("kept", 0)), int(counts.get("kept", 0)), 0, 0, now_iso),
            )

    weights = compute_weights(db)
    changes = _persist_weights_and_journal_changes(db, weights)
    state = reputation_state(db)
    prev_state_row = db.fetch_one(
        "SELECT numbers_json FROM learning_journal WHERE kind = 'reputation_state' "
        "ORDER BY id DESC LIMIT 1"
    )
    prev_state = {}
    if prev_state_row:
        try:
            prev_state = json.loads(prev_state_row["numbers_json"])
        except (ValueError, TypeError):
            prev_state = {}
    if (state["paused"], state["slowed"]) != (prev_state.get("paused"), prev_state.get("slowed")):
        journal(db, "reputation_state",
                "; ".join(state["reasons"]) or "reputacja OK: brak pauzy/spowolnienia",
                {"paused": state["paused"], "slowed": state["slowed"],
                 "strict_verification": state["strict_verification"],
                 "outcomes_7d": state["outcomes_7d"]})
    result = {
        "run_id": run_id,
        "reputation": state,
        "weight_changes": changes,
        "baseline": baseline_comparison(db),
    }
    export_journal_markdown(db)
    return result


def journal_entries(db: Database, limit: int = 100) -> List[Dict[str, Any]]:
    rows = db.fetch_all(
        "SELECT * FROM learning_journal ORDER BY id DESC LIMIT ?", (limit,)
    )
    for r in rows:
        try:
            r["numbers"] = json.loads(r.pop("numbers_json") or "{}")
        except (ValueError, TypeError):
            r["numbers"] = {}
    return rows


def export_journal_markdown(db: Database, path: Optional[str] = None) -> str:
    """Eksport dziennika do pliku (cache'owanego w Actions obok bazy),
    czytelnego dla raportu tygodniowego i człowieka."""
    path = path or os.getenv("LEARNING_JOURNAL_PATH", "learning_journal.md")
    lines = ["# Learning journal — ServiceApp Lead Agent", "",
             "_Każda adaptacja: powód + liczby. Źródło prawdy: tabela "
             "learning_journal w bazie stanu._", ""]
    for entry in reversed(journal_entries(db, limit=500)):
        lines.append(f"- `{entry['created_at']}` **{entry['kind']}** — {entry['reason']}")
        lines.append(f"  - liczby: `{json.dumps(entry['numbers'], ensure_ascii=False, default=str)}`")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as exc:  # dziennik w bazie jest źródłem prawdy, plik to eksport
        print(f"[learning] journal export failed ({path}): {exc}")
    return path


def weekly_learning_report(db: Database) -> str:
    """Sekcja raportu tygodniowego: baseline 7/28d, wagi, ostatnie adaptacje."""
    base = baseline_comparison(db)
    state = reputation_state(db)
    lines = ["### 🧠 Learning loop (7/28 dni)", ""]
    o7, op, o28 = base["outcomes_7d"], base["outcomes_prev_7d"], base["outcomes_28d"]
    lines += [
        "| Metric | 7d | prev 7d | 28d |", "|---|---:|---:|---:|",
        f"| Sends (real) | {o7['sends']} | {op['sends']} | {o28['sends']} |",
        f"| Bounces (rate) | {o7['bounces']} ({o7['bounce_rate']:.1%}) | "
        f"{op['bounces']} ({op['bounce_rate']:.1%}) | {o28['bounces']} ({o28['bounce_rate']:.1%}) |",
        f"| Complaints | {o7['complaints']} | {op['complaints']} | {o28['complaints']} |",
        f"| Opens (Resend/tracked) | {o7['opens_resend_events']}/{o7['opens_tracked']} | "
        f"{op['opens_resend_events']}/{op['opens_tracked']} | "
        f"{o28['opens_resend_events']}/{o28['opens_tracked']} |",
        f"| Clicks buy (tracked) | {o7['clicks_buy_tracked']} | {op['clicks_buy_tracked']} | {o28['clicks_buy_tracked']} |",
        f"| Payments (sold leads) | {o7['payments_sold_leads']} | {op['payments_sold_leads']} | {o28['payments_sold_leads']} |",
        "| Replies | unavailable | unavailable | unavailable |",
        f"| Discovery raw/kept/approved/offers | "
        f"{base['yield_7d']['raw']}/{base['yield_7d']['kept']}/{base['yield_7d']['approved']}/{base['yield_7d']['offers']} | — | "
        f"{base['yield_28d']['raw']}/{base['yield_28d']['kept']}/{base['yield_28d']['approved']}/{base['yield_28d']['offers']} |",
        "",
        f"Reputation: paused={state['paused']} slowed={state['slowed']} "
        f"strict_verification={state['strict_verification']}"
        + (f" — {'; '.join(state['reasons'])}" if state["reasons"] else ""),
        "",
        "Source/query weights (28d, bounded "
        f"{WEIGHT_MIN}–{WEIGHT_MAX}, exploration every {EXPLORATION_EVERY_N_RUNS} runs):",
    ]
    weights = compute_weights(db)
    if weights:
        for (source, qk), info in sorted(weights.items()):
            lines.append(
                f"- {source}{' :: ' + qk if qk else ''}: weight={info['weight']} "
                f"(raw={info['raw_28d']} approved={info['approved_28d']} "
                f"offers={info['offers_28d']}) — {info['reason']}"
            )
    else:
        lines.append("- (brak danych yielda — pierwszy przebieg po wdrożeniu)")
    lines += ["", "Ostatnie adaptacje (learning journal):"]
    entries = journal_entries(db, limit=20)
    if entries:
        for e in entries:
            lines.append(f"- `{e['created_at']}` **{e['kind']}** — {e['reason']}")
    else:
        lines.append("- (brak wpisów)")
    return "\n".join(lines) + "\n"
