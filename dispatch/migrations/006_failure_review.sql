CREATE INDEX failure_by_code ON notifications(error_code, created_at DESC, id)
    WHERE error_code IS NOT NULL;

-- Each terminal job has exactly one final event. Do not copy the original payload.
CREATE VIEW dead_letters AS
SELECT n.id AS job_id, n.template_id, n.channel, n.status, n.attempts,
       n.max_attempts, n.created_at, n.available_at, n.error_code,
       e.sequence AS final_sequence, e.occurred_at AS failed_at,
       CASE
           WHEN n.error_code IN ('INVALID_MESSAGE', 'PROVIDER_REJECTED') THEN 'permanent'
           WHEN n.attempts = n.max_attempts THEN 'exhausted'
           ELSE 'other'
       END AS reason
FROM notifications AS n
JOIN notification_events AS e ON e.sequence = (
    SELECT sequence FROM notification_events
    WHERE notification_id=n.id ORDER BY sequence DESC LIMIT 1
)
WHERE n.status='dead_letter';
