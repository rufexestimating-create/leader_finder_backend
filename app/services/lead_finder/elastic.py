"""Per-agent email results (Delivered / Opened / Clicked / Bounced) from Elastic Email.
Elastic keeps its log only a short while, so every minute the result of each recently sent email is copied onto its
contact (mail_status), matched by the recipient's address; each agent's counts are then read from our own tables."""
from datetime import datetime, timedelta, timezone

import httpx

from app.core.config import settings
from app.db.supabase import get_supabase

LOG_URL = "https://api.elasticemail.com/v2/log/load"
PAGE = 1000
MAX_PAGES = 20
LOOKBACK_DAYS = 3
STATUSES = ("delivered", "opened", "clicked", "bounced")


def status_of(row: dict) -> str | None:
    """One Elastic log row as the furthest thing that happened to the email"""
    if row.get("status") == "Bounced":
        return "bounced"
    if row.get("dateclicked"):
        return "clicked"
    if row.get("dateopened"):
        return "opened"
    if row.get("status") in ("Sent", "Opened", "Clicked"):
        return "delivered"
    return None


def _log(since: str) -> list[dict]:
    rows: list[dict] = []
    for page in range(MAX_PAGES):
        res = httpx.post(LOG_URL, data={"apikey": settings.ELASTIC_STATS_KEY, "from": since, "statuses": "0",
                                        "limit": PAGE, "offset": page * PAGE}, timeout=20)
        res.raise_for_status()
        body = res.json()
        if not body.get("success"):
            raise httpx.HTTPError(f"Elastic log: {body.get('error')}")
        batch = (body.get("data") or {}).get("recipients") or []
        rows += batch
        if len(batch) < PAGE:
            break
    return rows


def sync() -> int:
    """Copy Elastic's result onto every contact emailed in the last few days; returns how many changed.
    shortcut: matches by address across all users, as one Elastic account sends for this server; filter by sender if that changes."""
    if not settings.ELASTIC_STATS_KEY:
        return 0
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    db = get_supabase()
    contacts = (db.table("prospect_contacts").select("id, email, sent_to, mail_status").gte("sent_at", since.isoformat())
                .not_.is_("email", "null").limit(5000).execute().data)
    if not contacts:
        return 0
    latest: dict[str, str] = {}
    for row in sorted(_log(since.strftime("%Y-%m-%dT%H:%M:%S")), key=lambda r: r.get("date") or ""):
        s = status_of(row)
        if s and row.get("to"):
            latest[row["to"].strip().lower()] = s
    changed = 0
    for c in contacts:
        # use sent_to (test mode address) when present, else the contact's real email
        match_addr = (c.get("sent_to") or c.get("email") or "").strip().lower()
        s = latest.get(match_addr)
        if s and s != c.get("mail_status"):
            db.table("prospect_contacts").update({"mail_status": s}).eq("id", c["id"]).execute()
            changed += 1
    return changed


def count(statuses: list[str]) -> dict:
    """Opened includes clicked; delivered includes opened and clicked"""
    m = dict.fromkeys(STATUSES, 0)
    for s in statuses:
        m["bounced" if s == "bounced" else "delivered"] += 1
        m["opened"] += s in ("opened", "clicked")
        m["clicked"] += s == "clicked"
    return m


def run_mail(run_ids: list[str]) -> dict[str, dict]:
    """{run id: {delivered, opened, clicked, bounced}} for the runs that have any result yet"""
    if not run_ids:
        return {}
    try:
        rows = (get_supabase().table("prospect_companies").select("agent_run_id, prospect_contacts!inner(mail_status)")
                .in_("agent_run_id", run_ids).not_.is_("prospect_contacts.mail_status", "null").execute().data)
    except Exception:  # migration 010_mail_status.sql not run yet: no numbers rather than a broken dashboard
        return {}
    by_run: dict[str, list[str]] = {}
    for r in rows:
        by_run.setdefault(r["agent_run_id"], []).extend(c["mail_status"] for c in r.get("prospect_contacts") or [] if c.get("mail_status"))
    return {rid: count(ss) for rid, ss in by_run.items()}
