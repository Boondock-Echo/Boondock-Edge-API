"""Device event types and table definition shared by setup and upgrades."""

CLOUD_EVENT_TYPES = (
    "ping", "online", "offline", "record_begin", "record_end", "warning", "error", "fatal_error",
)
_EVENT_TYPE_SQL = ", ".join(f"'{event_type}'" for event_type in CLOUD_EVENT_TYPES)
CLOUD_EVENT_SCHEMA = f"""
    CREATE TABLE IF NOT EXISTS cloud_device_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mac TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK (event_type IN ({_EVENT_TYPE_SQL})),
        payload TEXT,
        created_at TEXT NOT NULL
    )
"""
