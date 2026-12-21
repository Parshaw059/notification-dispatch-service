-- UTC Unix seconds for scheduling. Business records are retained for audit.
CREATE TABLE templates (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    channel TEXT NOT NULL CHECK (channel IN ('email','sms','whatsapp')),
    version INTEGER NOT NULL CHECK (version > 0),
    body TEXT NOT NULL CHECK (length(trim(body)) > 0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    created_by TEXT NOT NULL DEFAULT (audit_actor()) CHECK (length(trim(created_by)) > 0),
    UNIQUE (name, channel, version),
    UNIQUE (id, channel)
) STRICT;

-- A notification is also its durable queue entry. No second status to synchronize.
CREATE TABLE notifications (
    id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
    template_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL CHECK (length(trim(recipient)) > 0),
    variables TEXT NOT NULL CHECK (json_valid(variables) AND json_type(variables) = 'object'),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','processing','retry','sent','dead_letter')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts >= 1 AND attempts <= max_attempts),
    available_at INTEGER DEFAULT (unixepoch()),
    lease_until INTEGER,
    error_code TEXT,
    FOREIGN KEY (template_id, channel) REFERENCES templates(id, channel),
    CHECK ((status IN ('queued','retry')) = (available_at IS NOT NULL)),
    CHECK ((status = 'processing') = (lease_until IS NOT NULL)),
    CHECK ((status IN ('retry','dead_letter')) = (error_code IS NOT NULL)),
    CHECK (error_code IS NULL OR length(trim(error_code)) BETWEEN 1 AND 64),
    CHECK ((status = 'queued') = (attempts = 0)),
    CHECK (status <> 'retry' OR attempts < max_attempts)
) STRICT;

CREATE INDEX queue_due ON notifications(channel, available_at, id)
    WHERE status IN ('queued','retry');
CREATE INDEX expired_leases ON notifications(lease_until) WHERE status = 'processing';
CREATE INDEX by_status ON notifications(status, created_at DESC, id);
CREATE INDEX by_template ON notifications(template_id, channel);

CREATE TABLE notification_events (
    sequence INTEGER PRIMARY KEY,
    notification_id TEXT NOT NULL REFERENCES notifications(id),
    occurred_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    actor TEXT NOT NULL CHECK (length(trim(actor)) > 0),
    previous_state TEXT CHECK (previous_state IS NULL OR json_valid(previous_state)),
    new_state TEXT NOT NULL CHECK (json_valid(new_state))
) STRICT;

CREATE INDEX history_by_job ON notification_events(notification_id, sequence);
