"""메일 본문의 표시 설정. 모델·원본 자료를 건드리지 않는다."""

import json
import sqlite3

KEY = "viewer.block_external_images"


def viewer_settings(conn: sqlite3.Connection) -> dict[str, bool]:
    row = conn.execute("SELECT value FROM setting WHERE key=?", (KEY,)).fetchone()
    return {"block_external_images": bool(row and row[0] == "true")}


def save_viewer_settings(conn: sqlite3.Connection, block: bool) -> dict[str, bool]:
    conn.execute(
        "INSERT INTO setting(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(block)),
    )
    return viewer_settings(conn)
