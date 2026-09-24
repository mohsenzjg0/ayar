"""One access decision shared by the Telegram bot and its Mini Apps.

The bot and the Music HTTP API are two entrances to the same private system.
Keeping their allow-list checks separate is how one entrance can accidentally
stay open while the other is closed.
"""

import sqlite3


def user_allowed(db_factory, user_id, admin_id=0, default_mode="private"):
    """Return whether ``user_id`` may use a private bot surface.

    Bans always win, including in ``open`` mode. Missing tables fail closed: a
    boot-order or migration problem must never silently make the system public.
    """
    try:
        uid = int(user_id)
        owner = int(admin_id or 0)
    except (TypeError, ValueError):
        return False
    if owner and uid == owner:
        return True

    conn = None
    try:
        conn = db_factory()
        row = conn.execute(
            "SELECT allowed, banned FROM tg_users WHERE user_id = ?", (uid,)
        ).fetchone()
        setting = conn.execute(
            "SELECT value FROM tg_settings WHERE key = 'access_mode'"
        ).fetchone()
    except (sqlite3.Error, KeyError, TypeError):
        return False
    finally:
        if conn is not None:
            conn.close()

    if row is not None and bool(row["banned"]):
        return False
    mode = setting["value"] if setting is not None else default_mode
    if mode == "open":
        return True
    return bool(row is not None and row["allowed"])
