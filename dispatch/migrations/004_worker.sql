-- The first worker polls all channels in one ordered queue.
CREATE INDEX next_due_job ON notifications(available_at, id)
    WHERE status IN ('queued','retry');
