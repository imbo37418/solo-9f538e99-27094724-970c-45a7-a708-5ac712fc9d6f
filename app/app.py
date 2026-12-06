"""Shared CI build cache with conflict quarantine, maintainer re-verification
and atomic GROUP release receipts (a manifest of 2..8 cache keys + SHA-256).

Per-key state machine (rounds):
  round 1 ("normal"):
    empty       -- first upload confirms the digest -> available
    available   -- an upload with a different digest -> quarantined
    quarantined -- downloads blocked; maintainer may open a re-verification
  round >= 2 ("re-verification", opened by a maintainer):
    reverifying -- downloads blocked; restored to available only when TWO
                   DISTINCT workers submit the SAME digest in this round.
                   Old receipts (previous rounds) are rejected.

Group release receipts:
  POST /api/group-receipts carries a manifest of 2..8 {cache_key, sha256}.
  One receipt is issued only when, inside a single transactional snapshot,
  every member is `available` on its current round with the requested digest.
  The receipt stores the claimed (round, digest) snapshot per member; any later
  quarantine, round bump (re-verification) or digest change makes the whole
  receipt void -- even if a re-verification restores the original digest in a
  new round, a fresh receipt must be claimed. The receipt authorizes one
  download per member package; single-key download/query/reverify stay intact.
"""
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import quote as urlquote

from flask import Flask, jsonify, render_template, request, send_file

DB_PATH = os.environ.get("DB_PATH", "/data/cache.db")
MAINTAINER_TOKEN = os.environ.get("MAINTAINER_TOKEN", "dev-token")
MAX_WAIT_SECONDS = 30

GROUP_MIN_ITEMS = 2
GROUP_MAX_ITEMS = 8
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024 * 1024  # 256 MiB bundle cap

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    cache_key   TEXT PRIMARY KEY,
    round       INTEGER NOT NULL DEFAULT 1,
    state       TEXT NOT NULL DEFAULT 'empty',  -- empty|available|quarantined|reverifying
    digest      TEXT,                            -- confirmed digest when available
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    token      TEXT PRIMARY KEY,
    cache_key  TEXT NOT NULL,
    worker_id  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    consumed   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bundles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    worker_id  TEXT NOT NULL,
    digest     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    data       BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bundles_key ON bundles(cache_key, round, digest);
CREATE TABLE IF NOT EXISTS group_receipts (
    token      TEXT PRIMARY KEY,
    manifest   TEXT NOT NULL,   -- JSON: [{cache_key, sha256, round}](claimed snapshot)
    created_at TEXT NOT NULL
);
"""

MISS_REASONS = {
    "empty": "no_artifact",
    "quarantined": "quarantined",
    "reverifying": "reverifying",
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_writable_db_path(path):
    """Use `path` when its directory is writable; otherwise fall back to
    `<repo>/cache.db` so a bare local `python app.py` works without /data."""
    parent = os.path.dirname(path)
    probe_dir = parent or "."
    try:
        os.makedirs(probe_dir, exist_ok=True)
        probe = os.path.join(probe_dir, ".cache-write-probe")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return path
    except OSError:
        fallback = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "cache.db")
        os.makedirs(os.path.dirname(fallback), exist_ok=True)
        return fallback


def init_db():
    global DB_PATH
    DB_PATH = ensure_writable_db_path(DB_PATH)
    with get_db() as conn:
        conn.executescript(SCHEMA)


def err(status, message, **extra):
    payload = {"error": message}
    payload.update(extra)
    return jsonify(payload), status


def key_payload(row):
    """Public JSON view of a key row."""
    if row is None:
        return {"hit": False, "state": "empty", "miss_reason": "no_artifact",
                "round": None, "digest": None}
    hit = row["state"] == "available"
    return {
        "hit": hit,
        "state": row["state"],
        "miss_reason": None if hit else MISS_REASONS.get(row["state"]),
        "round": row["round"],
        "digest": row["digest"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------- receipts

@app.post("/api/receipts")
def claim_receipt():
    body = request.get_json(silent=True) or request.form
    cache_key = (body.get("cache_key") or "").strip()
    worker_id = (body.get("worker_id") or "").strip()
    if not cache_key or not worker_id:
        return err(400, "cache_key and worker_id are required")
    token = secrets.token_urlsafe(24)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT round FROM keys WHERE cache_key=?",
                           (cache_key,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO keys(cache_key, round, state, updated_at)"
                " VALUES(?, 1, 'empty', ?)", (cache_key, now()))
            rnd = 1
        else:
            rnd = row["round"]
        conn.execute(
            "INSERT INTO receipts(token, cache_key, worker_id, round, created_at)"
            " VALUES(?,?,?,?,?)", (token, cache_key, worker_id, rnd, now()))
    return jsonify({"receipt": token, "cache_key": cache_key,
                    "worker_id": worker_id, "round": rnd})


# ------------------------------------------------------------------ upload

@app.post("/api/upload")
def upload():
    token = request.form.get("receipt", "")
    f = request.files.get("bundle")
    if not token or f is None:
        return err(400, "receipt and bundle file are required")
    data = f.read()
    if not data:
        return err(400, "empty bundle")
    digest = hashlib.sha256(data).hexdigest()

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM receipts WHERE token=?",
                         (token,)).fetchone()
        if r is None:
            return err(404, "unknown receipt")
        if r["consumed"]:
            return err(409, "receipt already used")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (r["cache_key"],)).fetchone()
        if k is None or r["round"] != k["round"]:
            return err(409, "stale receipt: key moved to a new round",
                       cache_key=r["cache_key"], receipt_round=r["round"],
                       current_round=None if k is None else k["round"])

        conn.execute("UPDATE receipts SET consumed=1 WHERE token=?", (token,))
        conn.execute(
            "INSERT INTO bundles(cache_key, round, worker_id, digest, size,"
            " data, created_at) VALUES(?,?,?,?,?,?,?)",
            (r["cache_key"], r["round"], r["worker_id"], digest, len(data),
             data, now()))

        state, confirmed = k["state"], k["digest"]
        new_state, new_digest = state, confirmed
        if state in ("empty", "reverifying"):
            if r["round"] == 1:
                # normal round: first package of a new key becomes downloadable
                new_state, new_digest = "available", digest
            else:
                # re-verification round: need 2 DISTINCT workers, same digest
                n = conn.execute(
                    "SELECT COUNT(DISTINCT worker_id) AS c FROM bundles"
                    " WHERE cache_key=? AND round=? AND digest=?",
                    (r["cache_key"], r["round"], digest)).fetchone()["c"]
                if n >= 2:
                    new_state, new_digest = "available", digest
                else:
                    new_state, new_digest = "reverifying", None
        elif state == "available" and digest != confirmed:
            # same round, different digest -> quarantine, stop downloads
            new_state, new_digest = "quarantined", None
        # quarantined: bundle is recorded but state does not change

        conn.execute("UPDATE keys SET state=?, digest=?, updated_at=?"
                     " WHERE cache_key=?",
                     (new_state, new_digest, now(), r["cache_key"]))

    return jsonify({"cache_key": r["cache_key"], "round": r["round"],
                    "worker_id": r["worker_id"], "sha256": digest,
                    "size": len(data), "state": new_state})


# ------------------------------------------------------------------- query

@app.get("/api/keys/<cache_key>")
def query_key(cache_key):
    try:
        wait = min(float(request.args.get("wait", 0) or 0), MAX_WAIT_SECONDS)
    except ValueError:
        return err(400, "wait must be a number of seconds")
    deadline = time.monotonic() + max(wait, 0)
    while True:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                               (cache_key,)).fetchone()
        payload = key_payload(row)
        payload["cache_key"] = cache_key
        # Only re-verification misses are worth waiting out.
        if payload["state"] != "reverifying" or time.monotonic() >= deadline:
            if payload["hit"]:
                payload["download_url"] = f"/download/{cache_key}"
            return jsonify(payload)
        time.sleep(0.2)


@app.get("/api/keys")
def list_keys():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM keys ORDER BY updated_at DESC").fetchall()
        bundles = conn.execute(
            "SELECT cache_key, round, worker_id, digest, size, created_at"
            " FROM bundles ORDER BY id DESC LIMIT 50").fetchall()
    return jsonify({
        "keys": [dict(key_payload(r), cache_key=r["cache_key"]) for r in rows],
        "recent_bundles": [dict(b) for b in bundles],
    })


# ----------------------------------------------------------------- download

@app.get("/download/<cache_key>")
def download(cache_key):
    with get_db() as conn:
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        if k is None or k["state"] != "available":
            payload = key_payload(k)
            return err(409, "not downloadable",
                       cache_key=cache_key, miss_reason=payload["miss_reason"])
        b = conn.execute(
            "SELECT data, digest FROM bundles"
            " WHERE cache_key=? AND round=? AND digest=?"
            " ORDER BY id DESC LIMIT 1",
            (cache_key, k["round"], k["digest"])).fetchone()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", cache_key)
    return send_file(io.BytesIO(b["data"]), mimetype="application/zip",
                     as_attachment=True,
                     download_name=f"{safe}-{b['digest'][:12]}.zip")


# ---------------------------------------------------------------- re-verify

@app.post("/api/keys/<cache_key>/reverify")
def reverify(cache_key):
    body = request.get_json(silent=True) or request.form
    token = request.headers.get("X-Maintainer-Token") or body.get("token", "")
    if token != MAINTAINER_TOKEN:
        return err(403, "invalid maintainer token")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        if k is None:
            return err(404, "unknown cache key")
        if k["state"] != "quarantined":
            return err(409, "only quarantined keys can be re-verified",
                       state=k["state"])
        conn.execute(
            "UPDATE keys SET round=round+1, state='reverifying', digest=NULL,"
            " updated_at=? WHERE cache_key=?", (now(), cache_key))
        rnd = k["round"] + 1
    return jsonify({"cache_key": cache_key, "round": rnd,
                    "state": "reverifying"})


# ------------------------------------------------------------- group release

class ManifestError(ValueError):
    """The release manifest is malformed (count / key / digest shape)."""


def parse_manifest(body):
    """Validate the 2..8 item release manifest; return normalized items."""
    raw = body.get("items") if hasattr(body, "get") else None
    if not isinstance(raw, list):
        raise ManifestError("items must be a list of {cache_key, sha256}")
    if not (GROUP_MIN_ITEMS <= len(raw) <= GROUP_MAX_ITEMS):
        raise ManifestError(
            f"manifest must contain {GROUP_MIN_ITEMS}..{GROUP_MAX_ITEMS} keys, "
            f"got {len(raw)}")
    items, seen = [], set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ManifestError(f"items[{i}] must be an object")
        key = str(entry.get("cache_key") or "").strip()
        digest = str(entry.get("sha256") or entry.get("digest") or "").strip().lower()
        if not key:
            raise ManifestError(f"items[{i}].cache_key is required")
        if not SHA256_HEX_RE.match(digest):
            raise ManifestError(
                f"items[{i}] ({key or '?'}) sha256 must be 64 hex characters")
        if key in seen:
            raise ManifestError(f"duplicate cache_key in manifest: {key}")
        seen.add(key)
        items.append({"cache_key": key, "sha256": digest})
    return items


def failure_view(key, reason, expected, row):
    return {
        "cache_key": key,
        "reason": reason,
        "expected_sha256": expected,
        "actual_sha256": None if row is None else row["digest"],
        "state": None if row is None else row["state"],
        "round": None if row is None else row["round"],
        "miss_reason": None if row is None else MISS_REASONS.get(row["state"]),
    }


def evaluate_manifest_now(conn, items):
    """Claim-time check against one consistent transaction snapshot.

    Every key must be `available` at the CURRENT round with the requested
    digest. Returns (snapshot, failures); snapshot records the round that the
    group receipt will be bound to.
    """
    snapshot, failures = [], []
    for it in items:
        key, expected = it["cache_key"], it["sha256"]
        row = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                           (key,)).fetchone()
        if row is None:
            failures.append(failure_view(key, "missing", expected, None))
        elif row["state"] != "available":
            failures.append(failure_view(key, row["state"], expected, row))
        elif row["digest"] != expected:
            failures.append(failure_view(key, "digest_mismatch", expected, row))
        else:
            snapshot.append({"cache_key": key, "sha256": expected,
                             "round": row["round"]})
    return snapshot, failures


def evaluate_group_receipt(conn, manifest):
    """Re-check an issued group receipt against live key state.

    A member is valid only when the key exists, is `available`, still sits on
    the round snapshotted at claim time, and still carries the expected
    digest. Thus quarantine / re-verification round bumps / rotation void the
    receipt immediately; restoring the original digest in a NEW round does not
    revive it (round mismatch -> ``rotated``).
    """
    members = []
    for m in manifest:
        key = m["cache_key"]
        expected, snap_round = m["sha256"], m["round"]
        row = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                           (key,)).fetchone()
        cur = key_payload(row)
        if row is None:
            ok, reason = False, "missing"
        elif row["state"] != "available":
            ok, reason = False, row["state"]
        elif row["round"] != snap_round:
            ok, reason = False, "rotated"
        elif row["digest"] != expected:
            ok, reason = False, "digest_mismatch"
        else:
            ok, reason = True, None
        members.append({
            "cache_key": key,
            "expected_sha256": expected,
            "snapshot_round": snap_round,
            "ok": ok,
            "reason": reason,
            "current": {
                "hit": cur["hit"],
                "state": cur["state"],
                "miss_reason": cur["miss_reason"],
                "round": cur["round"],
                "digest": cur["digest"],
            },
        })
    return members


@app.post("/api/group-receipts")
def claim_group_receipt():
    """Claim ONE group receipt for a 2..8 key release manifest."""
    body = request.get_json(silent=True) or request.form
    try:
        items = parse_manifest(body)
    except ManifestError as exc:
        return err(400, str(exc))

    token = secrets.token_urlsafe(24)
    ts = now()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot, failures = evaluate_manifest_now(conn, items)
        if failures:
            app.logger.info(
                "group claim rejected: %s",
                [(f["cache_key"], f["reason"]) for f in failures])
            return err(
                409,
                "release manifest not satisfied at the same point in time; "
                "no group receipt issued",
                failures=failures,
                checked=[{"cache_key": i["cache_key"], "sha256": i["sha256"]}
                         for i in items])
        conn.execute(
            "INSERT INTO group_receipts(token, manifest, created_at)"
            " VALUES(?,?,?)",
            (token, json.dumps(snapshot, separators=(",", ":")), ts))
    app.logger.info("group receipt issued token=%s members=%d",
                    token[:10], len(snapshot))
    return jsonify({
        "group_receipt": token,
        "created_at": ts,
        "member_count": len(snapshot),
        "members": [{"cache_key": m["cache_key"], "sha256": m["sha256"],
                     "round": m["round"]} for m in snapshot],
    })


@app.get("/api/group-receipts/<token>")
def verify_group_receipt(token):
    """Check whether a group receipt is still valid before assembly."""
    with get_db() as conn:
        conn.execute("BEGIN")  # one consistent read snapshot across all members
        gr = conn.execute("SELECT * FROM group_receipts WHERE token=?",
                          (token,)).fetchone()
        if gr is None:
            return err(404, "unknown group receipt")
        created_at = gr["created_at"]
        manifest = json.loads(gr["manifest"])
        members = evaluate_group_receipt(conn, manifest)

    for m in members:
        if m["ok"]:
            m["download_url"] = (
                f"/api/group-receipts/{token}/download/"
                f"{urlquote(m['cache_key'], safe='')}")
    return jsonify({
        "group_receipt": token,
        "valid": all(m["ok"] for m in members),
        "created_at": created_at,
        "member_count": len(members),
        "members": members,
        "failures": [m for m in members if not m["ok"]],
    })


@app.get("/api/group-receipts/<token>/download/<cache_key>")
def group_download(token, cache_key):
    """Fetch one member package using a group receipt (one per member)."""
    with get_db() as conn:
        conn.execute("BEGIN")  # consistent snapshot for membership/verdict/fetch
        gr = conn.execute("SELECT * FROM group_receipts WHERE token=?",
                          (token,)).fetchone()
        if gr is None:
            return err(404, "unknown group receipt")
        manifest = json.loads(gr["manifest"])
        member = next((m for m in manifest if m["cache_key"] == cache_key), None)
        if member is None:
            return err(404, "cache_key is not a member of this group receipt",
                       group_receipt=token, cache_key=cache_key,
                       members=[m["cache_key"] for m in manifest])
        members = evaluate_group_receipt(conn, manifest)
        if not all(m["ok"] for m in members):
            app.logger.info("group download denied (void receipt) token=%s key=%s",
                            token[:10], cache_key)
            return err(409,
                       "group receipt is void: at least one member was "
                       "quarantined or rotated; no member may be fetched with it",
                       reason="group_void", cache_key=cache_key,
                       failures=[m for m in members if not m["ok"]])
        bundle = conn.execute(
            "SELECT data, digest FROM bundles"
            " WHERE cache_key=? AND round=? AND digest=?"
            " ORDER BY id DESC LIMIT 1",
            (cache_key, member["round"], member["sha256"])).fetchone()
        if bundle is None:
            return err(409, "snapshotted bundle artifact is missing",
                       reason="artifact_missing", cache_key=cache_key)
        data, digest = bundle["data"], bundle["digest"]

    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", cache_key)
    return send_file(io.BytesIO(data), mimetype="application/zip",
                      as_attachment=True,
                      download_name=f"group-{safe}-{digest[:12]}.zip")


# --------------------------------------------------------------------- page

@app.get("/")
def index():
    return render_template("index.html")


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
            threaded=True)
