"""SQLite queue worker with a local, non-networked delivery simulator."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import time
from uuid import uuid4

from .db import connect, transaction
from .providers import (SIMULATED_RESPONSES, Message, RejectedMessage, TemporaryFailure,
                        simulate)
from .recipients import validate_recipient
from .templates import render


DEFAULT_LIMITS = {"email": 60, "sms": 30, "whatsapp": 20}


def retry_delay(attempt):
    """Double the 30-second base delay up to a 15-minute ceiling."""
    return min(900, 30 * 2 ** min(attempt - 1, 5))


def eligible_channels(db, now_ms, limits):
    """Count claims from the last minute while holding the claim transaction."""
    allowed = []
    for channel in DEFAULT_LIMITS:
        limit = limits[channel]
        if type(limit) is not int or limit < 1:
            raise ValueError(f"Invalid per-minute limit for {channel}")
        count = db.execute("""
            SELECT count(*) FROM delivery_claims
            WHERE channel=? AND claimed_at_ms>?
        """, (channel, now_ms - 60_000)).fetchone()[0]
        if count < limit:
            allowed.append(channel)
    return allowed


def recover_expired(db, now):
    """Release a bounded batch of abandoned claims inside the claim transaction."""
    return db.execute("""
        UPDATE notifications
        SET status=CASE WHEN attempts < max_attempts THEN 'retry' ELSE 'dead_letter' END,
            available_at=CASE WHEN attempts < max_attempts THEN ? ELSE NULL END,
            lease_until=NULL, error_code='LEASE_EXPIRED'
        WHERE id IN (
            SELECT id FROM notifications
            WHERE status='processing' AND lease_until<=?
            ORDER BY lease_until, id LIMIT 100
        )
    """, (now, now)).rowcount


def claim(db, lease_seconds=60, *, clock=time.time, limits=None):
    """Reserve at most one due job and commit before calling any provider."""
    if not isinstance(lease_seconds, int) or lease_seconds < 1:
        raise ValueError("lease_seconds must be a positive integer")
    with transaction(db):
        # Read the clock after BEGIN IMMEDIATE has acquired the write lock.
        now_ms = int(clock() * 1000)
        now = now_ms // 1000
        recover_expired(db, now)
        allowed = eligible_channels(db, now_ms, DEFAULT_LIMITS if limits is None else limits)
        if not allowed:
            return None
        params = ",".join("?" for _ in allowed)
        job = db.execute(f"""
            UPDATE notifications
            SET status='processing', attempts=attempts+1, available_at=NULL,
                lease_until=?, error_code=NULL
            WHERE id=(
                SELECT id FROM notifications
                WHERE status IN ('queued','retry') AND available_at<=?
                AND channel IN ({params})
                ORDER BY available_at, id LIMIT 1
            )
            RETURNING id, channel, template_id, recipient, variables, attempts,
                      max_attempts, lease_until
        """, (now + lease_seconds, now, *allowed)).fetchone()
        if job is not None:
            db.execute("""
                INSERT INTO delivery_claims(job_id, attempt, channel, claimed_at_ms)
                VALUES (?, ?, ?, ?)
            """, (job["id"], job["attempts"], job["channel"], now_ms))
    return job


def finish(db, job, *, error=None, clock=time.time):
    """Only the current, unexpired attempt may commit a provider result."""
    with transaction(db):
        now = int(clock())
        available = None
        if error is None:
            status = "sent"
        elif error == "PROVIDER_TEMPORARY" and job["attempts"] < job["max_attempts"]:
            status = "retry"
            available = now + retry_delay(job["attempts"])
        else:
            status = "dead_letter"
        # The attempt counter increases on every claim, including after recovery.
        result = db.execute("""
            UPDATE notifications SET status=?, lease_until=NULL, available_at=?, error_code=?
            WHERE id=? AND status='processing' AND attempts=? AND lease_until=?
              AND lease_until>?
        """, (status, available, error, job["id"], job["attempts"], job["lease_until"], now))
        return status if result.rowcount == 1 else "lease_lost"


def run_once(db, provider=simulate, *, lease_seconds=60, clock=time.time, limits=None):
    """Return a payload-free result for one job, or None when no job is due."""
    job = claim(db, lease_seconds, clock=clock, limits=limits)
    if job is None:
        return None
    template = db.execute("SELECT body FROM templates WHERE id=?", (job["template_id"],)).fetchone()
    error = None
    try:
        validate_recipient(job["channel"], job["recipient"])
        text = render(template["body"], json.loads(job["variables"]))
        message = Message(job["id"], job["channel"], job["recipient"], text)
    except (ValueError, TypeError):
        error = "INVALID_MESSAGE"
    else:
        if int(clock()) >= job["lease_until"]:
            return {"job_id": job["id"], "status": "lease_lost"}
        try:
            provider(message)
        except TemporaryFailure:
            error = "PROVIDER_TEMPORARY"
        except RejectedMessage:
            error = "PROVIDER_REJECTED"
    status = finish(db, job, error=error, clock=clock)
    return {"job_id": job["id"], "status": status}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(os.getenv("DISPATCH_DB", "dispatch.sqlite3")))
    parser.add_argument("--once", action="store_true", help="Poll once, then exit")
    parser.add_argument("--simulate", action="store_true", required=True,
                        help="Record simulated deliveries in this development database")
    parser.add_argument("--lease-seconds", type=int, default=60)
    parser.add_argument("--simulate-result", choices=SIMULATED_RESPONSES, default="accepted",
                        help="Select a local provider outcome for this invocation")
    args = parser.parse_args()
    limits = {}
    for channel, default in DEFAULT_LIMITS.items():
        key = f"DISPATCH_{channel.upper()}_PER_MINUTE"
        try:
            limits[channel] = int(os.getenv(key, str(default)))
        except ValueError:
            parser.error(f"{key} must be a positive integer")
        if limits[channel] < 1:
            parser.error(f"{key} must be a positive integer")
    provider = partial(simulate, outcome=args.simulate_result)
    if args.lease_seconds < 1:
        parser.error("--lease-seconds must be positive")
    if not args.db.is_file():
        parser.error("Run python -m dispatch migrate on the chosen database first.")
    actor = f"worker:local:{uuid4()}"
    with connect(args.db, actor) as db:
        while True:
            outcome = run_once(db, provider, lease_seconds=args.lease_seconds, limits=limits)
            if outcome or args.once:
                print(json.dumps({"worker": actor, "simulated": True,
                                  **(outcome or {"status": "idle"})}), flush=True)
            if args.once:
                return
            if not outcome:
                time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
