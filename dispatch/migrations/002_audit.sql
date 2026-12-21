-- Templates are immutable versions. Publishing a replacement creates a new row.
CREATE TRIGGER template_author BEFORE INSERT ON templates
WHEN NEW.created_by IS NOT audit_actor()
BEGIN
    SELECT RAISE(ABORT, 'invalid template author');
END;
CREATE TRIGGER template_no_edit BEFORE UPDATE ON templates BEGIN
    SELECT RAISE(ABORT, 'publish a new template version');
END;
CREATE TRIGGER template_no_delete BEFORE DELETE ON templates BEGIN
    SELECT RAISE(ABORT, 'keep historical template versions');
END;

CREATE TRIGGER start_queued BEFORE INSERT ON notifications
WHEN NEW.status <> 'queued'
BEGIN
    SELECT RAISE(ABORT, 'notifications must start queued');
END;
CREATE TRIGGER keep_payload BEFORE UPDATE OF
    id, template_id, channel, recipient, variables, created_at, max_attempts ON notifications
BEGIN
    SELECT RAISE(ABORT, 'notification payload is immutable');
END;
CREATE TRIGGER keep_notification BEFORE DELETE ON notifications BEGIN
    SELECT RAISE(ABORT, 'keep notification history');
END;

CREATE TRIGGER valid_transition BEFORE UPDATE ON notifications
WHEN NOT (
    (OLD.status IN ('queued','retry') AND NEW.status = 'processing'
        AND NEW.attempts = OLD.attempts + 1)
    OR
    (OLD.status = 'processing' AND NEW.status IN ('sent','retry','dead_letter')
        AND NEW.attempts = OLD.attempts)
)
BEGIN
    SELECT RAISE(ABORT, 'invalid notification transition');
END;

-- Keep a snapshot of every mutable column. Do not copy recipient data into the log.
CREATE TRIGGER audit_creation AFTER INSERT ON notifications BEGIN
    INSERT INTO notification_events(notification_id, actor, previous_state, new_state)
    VALUES (NEW.id, audit_actor(), NULL,
        json_object('status',NEW.status,'attempts',NEW.attempts,
                    'available_at',NEW.available_at,'lease_until',NEW.lease_until,
                    'error_code',NEW.error_code));
END;
CREATE TRIGGER audit_transition AFTER UPDATE ON notifications BEGIN
    INSERT INTO notification_events(notification_id, actor, previous_state, new_state)
    VALUES (NEW.id, audit_actor(),
        json_object('status',OLD.status,'attempts',OLD.attempts,
                    'available_at',OLD.available_at,'lease_until',OLD.lease_until,
                    'error_code',OLD.error_code),
        json_object('status',NEW.status,'attempts',NEW.attempts,
                    'available_at',NEW.available_at,'lease_until',NEW.lease_until,
                    'error_code',NEW.error_code));
END;
CREATE TRIGGER events_no_edit BEFORE UPDATE ON notification_events BEGIN
    SELECT RAISE(ABORT, 'audit events are append-only');
END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON notification_events BEGIN
    SELECT RAISE(ABORT, 'audit events are append-only');
END;
