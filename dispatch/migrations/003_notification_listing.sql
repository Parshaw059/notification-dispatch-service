-- The existing by_status index covers queries filtered by state.
CREATE INDEX notifications_by_time ON notifications(created_at DESC, id);
CREATE INDEX notifications_by_channel ON notifications(channel, created_at DESC, id);
