"""Optional Hermes event collector. Only numeric usage and the requested model are stored."""
import hashlib
import logging
import math
import os
from pathlib import Path
import sqlite3
from contextlib import closing


def _home():
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except ImportError:
        return Path(os.environ.get('HERMES_HOME') or Path.home()/'.hermes')


def record(*, api_request_id=None, provider=None, model=None, usage=None, ended_at=None, **_):
    # Never inspect prompts, messages, credentials, URLs, session IDs or raw responses.
    if (provider != 'ollama-cloud' or not isinstance(api_request_id, str) or not api_request_id
            or not isinstance(model, str) or not model.strip() or len(model) > 256
            or not isinstance(usage, dict) or type(ended_at) not in (int, float)
            or not math.isfinite(ended_at) or ended_at <= 0):
        return
    counts = (usage.get('input_tokens'), usage.get('cache_read_tokens', 0),
              usage.get('output_tokens'), usage.get('cache_write_tokens', 0))
    if any(type(n) is not int or not 0 <= n < 2**53 for n in counts) or not sum(counts):
        return
    uncached, cached, output, writes = counts
    # Canonical output already includes reasoning. One completion, not api_call_count.
    event = hashlib.sha256(api_request_id.encode()).hexdigest()
    try:
        path = _home()/'ollama-usage-events.sqlite3'
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.15)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS events (
                event TEXT PRIMARY KEY, ts REAL NOT NULL, model TEXT NOT NULL,
                uncached INTEGER NOT NULL, cached INTEGER NOT NULL, output INTEGER NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS by_time ON events(ts)')
            db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?)',
                       (event, ended_at, model, uncached+writes, cached, output))
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning('Ollama usage event not recorded; local ledger unavailable')


def register(ctx):
    ctx.register_hook('post_api_request', record)
