"""
enrichment.py  —  bounded, evidence-checked metadata for archived summaries

Runs after a job's summary is safely archived, as a separate and separately
recoverable stage (D-008): it reads the stored transcript/OCR text, asks the
local model for categories, topics, key points, claims, recommendations and
entities, and keeps the result only if every excerpt is found in the source
segment it cites. A failed enrichment never touches the summary or its job.

Durable state lives in the `enrichments` table; enriched text is indexed in
`enrichments_fts` for keyword search.
"""

import difflib
import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

log = logging.getLogger(__name__)

PROMPT_VERSION = "enrich-v2-segments"
ENRICHMENT_VERSION = 1
TRANSCRIPT_CAP = 12000
OCR_CAP = 6000
SEGMENT_CHARS = 280
FUZZY_FLOOR = 0.90
MAX_ATTEMPTS = 3
BACKOFF_S = (60, 300)

CATEGORIES = [
    "Technology & Computing", "Artificial Intelligence", "Programming & Software",
    "Business & Entrepreneurship", "Finance & Economics", "Investing & Markets",
    "Career & Professional Development", "Education & Learning",
    "Science & Research", "Health & Wellbeing", "Productivity & Self Improvement",
    "News & Current Affairs", "Media & Content Creation", "Lifestyle & Culture",
    "Marketing & Sales", "Uncategorised / Other",
]
CONTENT_TYPES = [
    "educational_explainer", "tutorial", "interview", "presentation",
    "product_demonstration", "news_commentary", "opinion", "review",
    "case_study", "personal_experience", "promotional_content", "other",
]
ENTITY_TYPES = ["person", "organisation", "product", "technology", "place", "event"]
BOUNDS = {
    "secondary_categories": 3, "topics": 5, "tags": 5, "key_points": 7,
    "claims": 5, "recommendations": 3, "entities": 8,
}
EVIDENCE_FIELDS = ("key_points", "claims", "recommendations")


def _array(items, limit):
    return {"type": "array", "items": items, "maxItems": limit}


_EVIDENCE = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "segment": {"type": "string"},
                   "evidence": {"type": "string"}},
    "required": ["text", "segment", "evidence"],
}
_CATEGORY = {"type": "string", "enum": CATEGORIES}
SCHEMA = {
    "type": "object",
    "properties": {
        "primary_category": _CATEGORY,
        "secondary_categories": _array(_CATEGORY, BOUNDS["secondary_categories"]),
        "topics": _array({"type": "string"}, BOUNDS["topics"]),
        "tags": _array({"type": "string"}, BOUNDS["tags"]),
        "content_type": {"type": "string", "enum": CONTENT_TYPES},
        "key_points": _array(_EVIDENCE, BOUNDS["key_points"]),
        "claims": _array(_EVIDENCE, BOUNDS["claims"]),
        "recommendations": _array(_EVIDENCE, BOUNDS["recommendations"]),
        "entities": _array({
            "type": "object",
            "properties": {"name": {"type": "string"},
                           "type": {"type": "string", "enum": ENTITY_TYPES}},
            "required": ["name", "type"],
        }, BOUNDS["entities"]),
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["primary_category", "secondary_categories", "topics", "tags",
                 "content_type", "key_points", "claims", "recommendations",
                 "entities", "confidence"],
}

PROMPT = """Return one JSON object classifying the source below. Do not invent information. Source claims are not verified facts. OCR text is noisy.
The source is split into numbered segments: [T#] are transcript segments, [O#] are on-screen text (OCR) segments.
Categories (use only these): {categories}
Required shape:
{{"primary_category":"...","secondary_categories":[],"topics":[],"tags":[],"content_type":"{content_types}","key_points":[],"claims":[],"recommendations":[],"entities":[],"confidence":0.0}}
Rules:
- At most 3 secondary_categories, 5 topics, 5 tags, 7 key_points, 5 claims, 3 recommendations, 8 entities. Stay within these limits.
- Each key point, claim and recommendation is {{"text":"...","segment":"T3","evidence":"..."}}. "evidence" must be copied character for character from that one segment, typos included. Do not fix spelling, do not join text from different places. Keep it short (under 120 characters).
- Each entity is {{"name":"...","type":"{entity_types}"}}.
- Tags are retrieval aliases, not repeats of topics. Confidence is 0 to 1. Use "Uncategorised / Other" when evidence is inadequate.
Return JSON only.
SOURCE SEGMENTS:
{segments}"""

REPAIR = """
Your previous answer was rejected for: {errors}.
Return a corrected JSON object. Every evidence excerpt must be copied exactly from the segment it cites."""


class TransientError(Exception):
    """Ollama was unreachable, timed out or failed; worth retrying later."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Source segments and evidence checks
# ---------------------------------------------------------------------------

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def segment(text: Optional[str], prefix: str, cap: int) -> dict:
    """Split source text into numbered segments of at most SEGMENT_CHARS."""
    text = (text or "")[:cap]
    pieces = []
    for line in re.split(r"\n+|(?<=[.!?])\s+", text):
        line = line.strip()
        while len(line) > SEGMENT_CHARS:
            cut = line.rfind(" ", 0, SEGMENT_CHARS)
            cut = cut if cut > 0 else SEGMENT_CHARS
            pieces.append(line[:cut])
            line = line[cut:].strip()
        if line:
            pieces.append(line)
    merged = []
    for piece in pieces:
        if merged and len(merged[-1]) + len(piece) + 1 <= SEGMENT_CHARS:
            merged[-1] += " " + piece
        else:
            merged.append(piece)
    return {f"{prefix}{i}": s for i, s in enumerate(merged, 1)}


def build_segments(transcript: Optional[str], ocr_text: Optional[str]) -> dict:
    segs = segment(transcript, "T", TRANSCRIPT_CAP)
    segs.update(segment(ocr_text, "O", OCR_CAP))
    return segs


def match_evidence(evidence: str, segment_id: str, segs: dict) -> tuple:
    """Return (kind, score): 'exact' or 'fuzzy' when accepted.

    The window is the cited segment plus its successor, since an excerpt may
    straddle a split. Fuzzy matching compares one contiguous window, so text
    assembled from separate places is rejected.
    """
    if segment_id not in segs:
        return "unknown_segment", 0.0
    prefix, number = segment_id[0], int(segment_id[1:])
    window = _norm(segs[segment_id] + " " + segs.get(f"{prefix}{number + 1}", ""))
    ev = _norm(evidence)
    if not ev:
        return "empty", 0.0
    if ev in window:
        return "exact", 1.0
    size, best = len(ev), 0.0
    for start in range(0, max(1, len(window) - size + 1)):
        for width in (size - size // 10, size, size + size // 10):
            ratio = difflib.SequenceMatcher(
                None, ev, window[start:start + width], autojunk=False).ratio()
            best = max(best, ratio)
    return ("fuzzy" if best >= FUZZY_FLOOR else "unmatched"), round(best, 3)


def validate(raw: str, segs: dict) -> tuple:
    """Return (payload, errors). The payload carries each excerpt's match kind."""
    try:
        obj = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None, ["invalid_json"]
    if not isinstance(obj, dict):
        return None, ["not_object"]
    errors = []
    if obj.get("primary_category") not in CATEGORIES:
        errors.append("invalid_category")
    if any(c not in CATEGORIES for c in obj.get("secondary_categories") or []):
        errors.append("invalid_secondary_category")
    if obj.get("content_type") not in CONTENT_TYPES:
        errors.append("invalid_content_type")
    for key, limit in BOUNDS.items():
        value = obj.get(key)
        if not isinstance(value, list):
            errors.append("missing_" + key)
        elif len(value) > limit:
            errors.append("over_bound_" + key)
    for entity in obj.get("entities") or []:
        if (not isinstance(entity, dict) or not entity.get("name")
                or entity.get("type") not in ENTITY_TYPES):
            errors.append("invalid_entity")
            break
    for key in EVIDENCE_FIELDS:
        for entry in obj.get(key) or []:
            if not isinstance(entry, dict) or not entry.get("text") or not entry.get("evidence"):
                errors.append("missing_evidence")
                continue
            kind, score = match_evidence(
                str(entry["evidence"]), str(entry.get("segment", "")), segs)
            entry["match"], entry["match_score"] = kind, score
            if kind not in ("exact", "fuzzy"):
                errors.append("evidence_" + kind)
    confidence = obj.get("confidence")
    if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1):
        errors.append("invalid_confidence")
    errors = sorted(set(errors))
    return (None if errors else obj), errors


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

def _call(prompt: str, model: str, host: str, num_gpu: int, timeout: float) -> str:
    options = {"temperature": 0.1, "num_predict": 1800, "num_ctx": 16384}
    if num_gpu >= 0:
        options["num_gpu"] = num_gpu
    try:
        resp = requests.post(
            f"{host}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False,
                  "think": False, "format": SCHEMA, "options": options},
            timeout=(10, timeout),
        )
    except requests.RequestException as exc:
        raise TransientError(f"ollama request failed: {exc.__class__.__name__}") from exc
    if resp.status_code != 200:
        raise TransientError(f"ollama returned {resp.status_code}")
    return resp.json().get("response", "")


def generate(transcript, ocr_text, model, host, num_gpu=0, timeout=300) -> dict:
    """Enrich one source. Returns {"payload": ...} or {"errors": [...]}.

    Raises TransientError when Ollama fails; a rejected answer gets exactly one
    repair request listing what was wrong.
    """
    segs = build_segments(transcript, ocr_text)
    if not segs:
        return {"errors": ["no_source_text"]}
    prompt = PROMPT.format(
        categories=json.dumps(CATEGORIES), content_types="|".join(CONTENT_TYPES),
        entity_types="|".join(ENTITY_TYPES),
        segments="\n".join(f"[{k}] {v}" for k, v in segs.items()))
    payload, errors = validate(_call(prompt, model, host, num_gpu, timeout), segs)
    if payload is None:
        repair = prompt + REPAIR.format(errors=", ".join(errors))
        payload, errors = validate(_call(repair, model, host, num_gpu, timeout), segs)
    return {"payload": payload} if payload is not None else {"errors": errors}


def search_text(payload: dict) -> str:
    """The enriched text worth keyword-indexing."""
    parts = [payload.get("primary_category", "")]
    parts += payload.get("secondary_categories", [])
    parts += payload.get("topics", []) + payload.get("tags", [])
    parts += [p.get("text", "") for p in payload.get("key_points", [])]
    parts += [e.get("name", "") for e in payload.get("entities", [])]
    return " ".join(p for p in parts if p)


# ---------------------------------------------------------------------------
# Durable state
# ---------------------------------------------------------------------------

def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(db_path: str) -> None:
    """Create the enrichment tables if missing. Additive and idempotent."""
    conn = _connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS enrichments (
                job_id TEXT PRIMARY KEY REFERENCES summaries (job_id),
                owner_id TEXT NOT NULL REFERENCES users (id),
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                model TEXT, prompt_version TEXT, enrichment_version INTEGER,
                primary_category TEXT, content_type TEXT, confidence REAL,
                payload TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_enrichments_owner_category"
            " ON enrichments (owner_id, primary_category)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_enrichments_status"
            " ON enrichments (status, next_attempt_at)")
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS enrichments_fts USING fts5("
            " job_id UNINDEXED, content)")
    finally:
        conn.close()


_MARK_START = (
    "INSERT OR IGNORE INTO app_settings (key, value)"
    " SELECT 'enrichment_since_rowid', CAST(COALESCE(MAX(rowid), 0) AS TEXT)"
    " FROM summaries")


def mark_start(db_path: str) -> None:
    """Record, once, the archive's highest rowid when enrichment is first enabled.

    Only summaries archived after it are enriched automatically; the existing
    archive is left for the Phase 6 backfill. A summary row keeps its rowid when
    a retry updates it, which makes the marker timezone-free.
    """
    conn = _connect(db_path)
    try:
        conn.execute(_MARK_START)
    finally:
        conn.close()


def enqueue_new(db_path: str) -> int:
    """Queue done summaries archived since mark_start() without an enrichment."""
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_MARK_START)
        since = int(conn.execute(
            "SELECT value FROM app_settings WHERE key = 'enrichment_since_rowid'"
        ).fetchone()[0])
        now = _now()
        added = conn.execute(
            """
            INSERT INTO enrichments (job_id, owner_id, status, attempts,
                                     created_at, updated_at)
            SELECT s.job_id, s.owner_id, 'pending', 0, ?, ?
            FROM summaries s
            WHERE s.status = 'done' AND s.owner_id IS NOT NULL AND s.rowid > ?
              AND NOT EXISTS (SELECT 1 FROM enrichments e WHERE e.job_id = s.job_id)
            """, (now, now, since)).rowcount
        conn.execute("COMMIT")
        return added
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def reset_interrupted(db_path: str) -> int:
    """Return enrichments a dead process left 'running' to the queue."""
    conn = _connect(db_path)
    try:
        now = _now()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE enrichments SET status = 'failed', last_error = 'interrupted',"
            " updated_at = ? WHERE status = 'running' AND attempts >= ?",
            (now, MAX_ATTEMPTS))
        count = conn.execute(
            "UPDATE enrichments SET status = 'pending', next_attempt_at = NULL,"
            " updated_at = ? WHERE status = 'running'", (now,)).rowcount
        conn.execute("COMMIT")
        return count
    finally:
        conn.close()


def claim_next(db_path: str) -> Optional[dict]:
    """Mark the next due enrichment 'running' (one attempt) and return its source."""
    conn = _connect(db_path)
    try:
        now = _now()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT e.job_id, e.attempts, s.transcript, s.ocr_text
            FROM enrichments e JOIN summaries s ON s.job_id = e.job_id
            WHERE e.status = 'pending'
              AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= ?)
            ORDER BY e.rowid LIMIT 1
            """, (now,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        conn.execute(
            "UPDATE enrichments SET status = 'running', attempts = attempts + 1,"
            " updated_at = ? WHERE job_id = ?", (now, row["job_id"]))
        conn.execute("COMMIT")
        claimed = dict(row)
        claimed["attempts"] += 1
        return claimed
    finally:
        conn.close()


def complete(db_path: str, job_id: str, payload: dict, model: str) -> None:
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE enrichments SET status = 'done', next_attempt_at = NULL,
                model = ?, prompt_version = ?, enrichment_version = ?,
                primary_category = ?, content_type = ?, confidence = ?,
                payload = ?, last_error = NULL, updated_at = ?
            WHERE job_id = ?
            """,
            (model, PROMPT_VERSION, ENRICHMENT_VERSION,
             payload["primary_category"], payload["content_type"],
             float(payload["confidence"]), json.dumps(payload), _now(), job_id))
        conn.execute("DELETE FROM enrichments_fts WHERE job_id = ?", (job_id,))
        conn.execute("INSERT INTO enrichments_fts (job_id, content) VALUES (?, ?)",
                     (job_id, search_text(payload)))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def fail(db_path: str, job_id: str, attempts: int, error: str, transient: bool) -> str:
    """Record a failed attempt; returns the new status ('pending' or 'failed')."""
    now = _now()
    if transient and attempts < MAX_ATTEMPTS:
        status = "pending"
        delay = BACKOFF_S[min(attempts, len(BACKOFF_S)) - 1]
        next_at = (datetime.fromisoformat(now) + timedelta(seconds=delay)).isoformat(timespec="seconds")
    else:
        status, next_at = "failed", None
    conn = _connect(db_path)
    try:
        conn.execute(
            "UPDATE enrichments SET status = ?, next_attempt_at = ?, last_error = ?,"
            " updated_at = ? WHERE job_id = ?",
            (status, next_at, error[:500], now, job_id))
    finally:
        conn.close()
    return status


def run_next(db_path, model, host, num_gpu=0, timeout=300) -> bool:
    """Enrich at most one item. Returns True when an item was attempted.

    Never raises: the caller is the media worker, which must keep serving jobs.
    """
    try:
        enqueue_new(db_path)
        claimed = claim_next(db_path)
    except Exception as exc:
        log.exception("Enrichment queue unavailable: %s", exc)
        return False
    if claimed is None:
        return False
    job_id, attempts = claimed["job_id"], claimed["attempts"]
    try:
        result = generate(claimed["transcript"], claimed["ocr_text"],
                          model, host, num_gpu, timeout)
        if "payload" in result:
            complete(db_path, job_id, result["payload"], model)
            log.info("Enriched %s (attempt %d).", job_id, attempts)
        else:
            fail(db_path, job_id, attempts, ",".join(result["errors"]), transient=False)
            log.warning("Enrichment rejected for %s: %s", job_id, result["errors"])
    except TransientError as exc:
        status = fail(db_path, job_id, attempts, str(exc), transient=True)
        log.warning("Enrichment attempt %d for %s failed (%s); now %s.",
                    attempts, job_id, exc, status)
    except Exception as exc:
        log.exception("Enrichment for %s crashed: %s", job_id, exc)
        try:
            fail(db_path, job_id, attempts, f"internal error: {exc}", transient=True)
        except Exception:
            log.exception("Could not record the enrichment failure for %s", job_id)
    return True
