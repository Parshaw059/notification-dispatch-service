-- Shared by all worker processes. A successful reservation consumes one slot.
CREATE TABLE delivery_claims (
    job_id TEXT NOT NULL REFERENCES notifications(id),
    attempt INTEGER NOT NULL CHECK (attempt > 0),
    channel TEXT NOT NULL CHECK (channel IN ('email','sms','whatsapp')),
    claimed_at_ms INTEGER NOT NULL,
    actor TEXT NOT NULL DEFAULT (audit_actor()),
    PRIMARY KEY (job_id, attempt)
) STRICT;
CREATE INDEX claims_by_channel_time ON delivery_claims(channel, claimed_at_ms);

CREATE TRIGGER validate_claim BEFORE INSERT ON delivery_claims
WHEN NEW.actor IS NOT audit_actor() OR NOT EXISTS (
    SELECT 1 FROM notifications WHERE id=NEW.job_id AND status='processing'
    AND channel=NEW.channel AND attempts=NEW.attempt
)
BEGIN
    SELECT RAISE(ABORT, 'claim must match a processing attempt');
END;
CREATE TRIGGER keep_claim BEFORE DELETE ON delivery_claims BEGIN
    SELECT RAISE(ABORT, 'claims are append-only');
END;
CREATE TRIGGER preserve_claim BEFORE UPDATE ON delivery_claims BEGIN
    SELECT RAISE(ABORT, 'claims are append-only');
END;
