"""Multi-tenant social media workspace and approval workflow.

Platform publishing is intentionally separated from draft planning: no content is
published or sent until an approved, credentialed platform adapter is available.
"""
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = os.getenv("SOCIAL_MEDIA_DB_PATH", "social_media.db")
PLATFORMS = {"instagram", "facebook", "tiktok", "linkedin", "x"}


def _connect():
    path = Path(DB_PATH)
    if path.parent != Path("."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _workspace(platform, user_id):
    if platform not in {"telegram", "discord"} or user_id is None:
        raise ValueError("A valid bot platform and user ID are required.")
    return f"{platform}:{int(user_id)}"


def init_db():
    with _connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sm_brands (
            id TEXT PRIMARY KEY, workspace TEXT NOT NULL, name TEXT NOT NULL,
            niche TEXT NOT NULL DEFAULT '', audience TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, UNIQUE(workspace, name)
        );
        CREATE TABLE IF NOT EXISTS sm_drafts (
            id TEXT PRIMARY KEY, workspace TEXT NOT NULL,
            brand_id TEXT NOT NULL REFERENCES sm_brands(id) ON DELETE CASCADE,
            platform TEXT NOT NULL, caption TEXT NOT NULL, hashtags TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            scheduled_for TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sm_approvals (
            id TEXT PRIMARY KEY, workspace TEXT NOT NULL,
            draft_id TEXT NOT NULL REFERENCES sm_drafts(id) ON DELETE CASCADE,
            status TEXT NOT NULL, requested_by TEXT NOT NULL,
            decided_by TEXT, created_at TEXT NOT NULL, decided_at TEXT
        );
        CREATE TABLE IF NOT EXISTS sm_metrics (
            id TEXT PRIMARY KEY, workspace TEXT NOT NULL,
            brand_id TEXT NOT NULL REFERENCES sm_brands(id) ON DELETE CASCADE,
            platform TEXT NOT NULL, followers INTEGER NOT NULL DEFAULT 0,
            reach INTEGER NOT NULL DEFAULT 0, engagement_rate REAL NOT NULL DEFAULT 0,
            period TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS sm_drafts_workspace_status ON sm_drafts(workspace, status);
        CREATE INDEX IF NOT EXISTS sm_approvals_workspace_status ON sm_approvals(workspace, status);
        """)


def add_brand(platform, user_id, name, niche="", audience=""):
    workspace = _workspace(platform, user_id)
    name = str(name).strip()[:100]
    if not name:
        raise ValueError("Brand name is required.")
    brand_id = uuid.uuid4().hex[:12]
    with _connect() as db:
        db.execute("INSERT INTO sm_brands VALUES (?, ?, ?, ?, ?, ?)",
                   (brand_id, workspace, name, str(niche)[:120], str(audience)[:180], _now()))
    return brand_id


def list_brands(platform, user_id):
    workspace = _workspace(platform, user_id)
    with _connect() as db:
        return [dict(row) for row in db.execute(
            "SELECT id,name,niche,audience,created_at FROM sm_brands WHERE workspace=? ORDER BY created_at",
            (workspace,)).fetchall()]


def create_draft(platform, user_id, brand_id, target_platform, caption, hashtags=""):
    workspace = _workspace(platform, user_id)
    target_platform = str(target_platform).lower().strip()
    if target_platform not in PLATFORMS:
        raise ValueError("Platform must be Instagram, Facebook, TikTok, LinkedIn or X.")
    caption = str(caption).strip()
    if not caption or len(caption) > 5000:
        raise ValueError("Caption must contain 1-5000 characters.")
    with _connect() as db:
        brand = db.execute("SELECT id FROM sm_brands WHERE id=? AND workspace=?",
                           (brand_id, workspace)).fetchone()
        if not brand:
            raise ValueError("Brand not found in your workspace.")
        draft_id = uuid.uuid4().hex[:12]
        now = _now()
        db.execute("INSERT INTO sm_drafts VALUES (?, ?, ?, ?, ?, ?, 'draft', NULL, ?, ?)",
                   (draft_id, workspace, brand_id, target_platform, caption,
                    str(hashtags)[:1200], now, now))
    return draft_id


def list_drafts(platform, user_id, status=None):
    workspace = _workspace(platform, user_id)
    sql = """SELECT d.id,b.name AS brand,d.platform,d.caption,d.hashtags,d.status,
                    d.scheduled_for,d.created_at
             FROM sm_drafts d JOIN sm_brands b ON b.id=d.brand_id
             WHERE d.workspace=?"""
    params = [workspace]
    if status:
        sql += " AND d.status=?"
        params.append(status)
    sql += " ORDER BY COALESCE(d.scheduled_for,d.created_at) DESC LIMIT 30"
    with _connect() as db:
        return [dict(row) for row in db.execute(sql, params).fetchall()]


def submit_for_approval(platform, user_id, draft_id):
    workspace = _workspace(platform, user_id)
    with _connect() as db:
        draft = db.execute("SELECT status FROM sm_drafts WHERE id=? AND workspace=?",
                           (draft_id, workspace)).fetchone()
        if not draft:
            raise ValueError("Draft not found in your workspace.")
        if draft["status"] not in {"draft", "rejected"}:
            raise ValueError("Only a draft or rejected item can be submitted.")
        now = _now()
        db.execute("UPDATE sm_drafts SET status='pending_approval',updated_at=? WHERE id=?",
                   (now, draft_id))
        db.execute("INSERT INTO sm_approvals VALUES (?, ?, ?, 'pending', ?, NULL, ?, NULL)",
                   (uuid.uuid4().hex[:12], workspace, draft_id, str(user_id), now))


def decide_approval(platform, user_id, draft_id, approve):
    workspace = _workspace(platform, user_id)
    decision = "approved" if approve else "rejected"
    with _connect() as db:
        approval = db.execute(
            "SELECT id FROM sm_approvals WHERE draft_id=? AND workspace=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 1", (draft_id, workspace)).fetchone()
        if not approval:
            raise ValueError("No pending approval exists for that draft.")
        now = _now()
        db.execute("UPDATE sm_approvals SET status=?,decided_by=?,decided_at=? WHERE id=?",
                   (decision, str(user_id), now, approval["id"]))
        db.execute("UPDATE sm_drafts SET status=?,updated_at=? WHERE id=? AND workspace=?",
                   (decision, now, draft_id, workspace))


def schedule_draft(platform, user_id, draft_id, scheduled_for):
    workspace = _workspace(platform, user_id)
    try:
        scheduled = datetime.fromisoformat(str(scheduled_for).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Use an ISO date/time, for example 2027-01-15T10:00+01:00.") from exc
    if scheduled.tzinfo is None:
        raise ValueError("Include a timezone offset, for example +01:00.")
    if scheduled <= datetime.now(timezone.utc):
        raise ValueError("Scheduled time must be in the future.")
    with _connect() as db:
        draft = db.execute("SELECT status FROM sm_drafts WHERE id=? AND workspace=?",
                           (draft_id, workspace)).fetchone()
        if not draft:
            raise ValueError("Draft not found in your workspace.")
        if draft["status"] != "approved":
            raise ValueError("Only approved drafts can be scheduled.")
        db.execute("UPDATE sm_drafts SET status='scheduled',scheduled_for=?,updated_at=? "
                   "WHERE id=? AND workspace=?",
                   (scheduled.isoformat(timespec="minutes"), _now(), draft_id, workspace))


def record_metrics(platform, user_id, brand_id, target_platform, followers, reach, engagement_rate, period):
    workspace = _workspace(platform, user_id)
    target_platform = str(target_platform).lower().strip()
    if target_platform not in PLATFORMS:
        raise ValueError("Unsupported platform.")
    followers, reach, engagement_rate = int(followers), int(reach), float(engagement_rate)
    if followers < 0 or reach < 0 or not 0 <= engagement_rate <= 100:
        raise ValueError("Metrics must be non-negative; engagement rate must be 0-100.")
    with _connect() as db:
        if not db.execute("SELECT 1 FROM sm_brands WHERE id=? AND workspace=?",
                          (brand_id, workspace)).fetchone():
            raise ValueError("Brand not found in your workspace.")
        db.execute("INSERT INTO sm_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (uuid.uuid4().hex[:12], workspace, brand_id, target_platform,
                    followers, reach, engagement_rate, str(period)[:40], _now()))


def get_analytics(platform, user_id):
    workspace = _workspace(platform, user_id)
    with _connect() as db:
        rows = db.execute(
            "SELECT b.name AS brand,m.platform,m.followers,m.reach,m.engagement_rate,m.period "
            "FROM sm_metrics m JOIN sm_brands b ON b.id=m.brand_id "
            "WHERE m.workspace=? ORDER BY m.created_at DESC LIMIT 30", (workspace,)).fetchall()
        return [dict(row) for row in rows]


def workspace_summary(platform, user_id):
    workspace = _workspace(platform, user_id)
    with _connect() as db:
        return {
            "brands": db.execute("SELECT COUNT(*) FROM sm_brands WHERE workspace=?", (workspace,)).fetchone()[0],
            "drafts": db.execute("SELECT COUNT(*) FROM sm_drafts WHERE workspace=?", (workspace,)).fetchone()[0],
            "pending": db.execute("SELECT COUNT(*) FROM sm_drafts WHERE workspace=? AND status='pending_approval'", (workspace,)).fetchone()[0],
            "scheduled": db.execute("SELECT COUNT(*) FROM sm_drafts WHERE workspace=? AND status='scheduled'", (workspace,)).fetchone()[0],
        }


def help_text():
    return (
        "📣 Social Media Manager\n"
        "/sm brandadd <brand name> | create a brand workspace\n"
        "/sm brands | list your brands\n"
        "/sm draft <brand_id> <platform> | <caption> | create a draft\n"
        "/sm drafts | list your drafts\n"
        "/sm submit <draft_id> | request approval\n"
        "/sm approve <draft_id> | approve a draft\n"
        "/sm reject <draft_id> | reject a draft\n"
        "/sm schedule <draft_id> <ISO datetime> | schedule an approved draft\n"
        "/sm summary | workspace overview\n"
        "/sm analytics | view manually entered metrics\n\n"
        "Publishing, account inboxes and automatic analytics require official platform API access; "
        "this module never claims to publish without a configured integration."
    )


def handle_command(platform, user_id, args):
    """Return a safe text response for Telegram or Discord command adapters."""
    if not args:
        return help_text()
    action = args[0].lower()
    rest = args[1:]
    try:
        if action == "brandadd":
            if not rest:
                return "Usage: brandadd <brand name>"
            brand_id = add_brand(platform, user_id, " ".join(rest))
            return f"Brand saved. ID: {brand_id}"
        if action == "brands":
            rows = list_brands(platform, user_id)
            return "\n".join(f"{r['id']} — {r['name']}" for r in rows) or "No brands yet. Use /sm brandadd <name>."
        if action == "draft":
            raw = " ".join(rest)
            parts = [part.strip() for part in raw.split("|", 2)]
            if len(parts) != 3:
                return "Usage: /sm draft <brand_id> <platform> | <caption>"
            head = parts[0].split()
            if len(head) != 2:
                return "Usage: /sm draft <brand_id> <platform> | <caption>"
            draft_id = create_draft(platform, user_id, head[0], head[1], parts[1] + " | " + parts[2])
            return f"Draft saved as {draft_id}. It has NOT been published. Use /sm submit {draft_id}."
        if action == "drafts":
            rows = list_drafts(platform, user_id)
            return "\n\n".join(
                f"{r['id']} | {r['brand']} | {r['platform']} | {r['status']}\n{r['caption'][:240]}"
                for r in rows) or "No drafts yet."
        if action in {"submit", "approve", "reject"}:
            if not rest:
                return f"Usage: {action} <draft_id>"
            draft_id = rest[0]
            if action == "submit":
                submit_for_approval(platform, user_id, draft_id)
                return f"Draft {draft_id} submitted for approval. Nothing has been published."
            decide_approval(platform, user_id, draft_id, action == "approve")
            return f"Draft {draft_id} {('approved' if action == 'approve' else 'rejected')}. Approval does not publish it."
        if action == "schedule":
            if len(rest) < 2:
                return "Usage: schedule <draft_id> <ISO datetime with timezone>"
            schedule_draft(platform, user_id, rest[0], " ".join(rest[1:]))
            return f"Draft {rest[0]} scheduled in your calendar. Automatic publishing is not enabled."
        if action == "summary":
            s = workspace_summary(platform, user_id)
            return f"Workspace summary\nBrands: {s['brands']}\nDrafts: {s['drafts']}\nAwaiting approval: {s['pending']}\nScheduled: {s['scheduled']}"
        if action == "analytics":
            rows = get_analytics(platform, user_id)
            return "\n".join(f"{r['brand']} · {r['platform']} · followers {r['followers']} · reach {r['reach']} · engagement {r['engagement_rate']}% · {r['period']}" for r in rows) or "No metrics entered yet. Automated analytics needs platform API access."
        return help_text()
    except (ValueError, sqlite3.IntegrityError) as exc:
        return f"Couldn't complete that action: {exc}"


init_db()
