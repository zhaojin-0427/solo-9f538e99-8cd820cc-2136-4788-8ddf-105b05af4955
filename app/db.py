"""SQLite 数据访问层。

表结构：
- point    测点：初读数 + 允许绝对误差
- spoke    辐条（动作可选对象）
- action   动作：某根辐条、某方向、1..12 个半圈
- action_delta  动作对每个测点的预计增量（全矩阵）
- measurement  复测值（逐点，保留最新值；history 保留每次更正）
- handover  交接记录（快照 + 当前校验状态）
- calibration  试拧标定（逐点 拧前/拧后/拧回 读数，校验通过后整体替换增量）
- calibration_delta_history  标定时的新旧增量留痕（每次入账/再确认追加，不覆盖）
- meta     配置版本号，基础数据改动即 +1
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS point (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    initial    REAL NOT NULL,
    tolerance  REAL NOT NULL CHECK (tolerance >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spoke (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS action (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    spoke_id   INTEGER NOT NULL REFERENCES spoke(id) ON DELETE CASCADE,
    direction  TEXT NOT NULL CHECK (direction IN ('紧', '松')),
    half_turns INTEGER NOT NULL CHECK (half_turns BETWEEN 1 AND 12),
    created_at TEXT NOT NULL,
    UNIQUE (spoke_id, direction, half_turns)
);

CREATE TABLE IF NOT EXISTS action_delta (
    action_id INTEGER NOT NULL REFERENCES action(id) ON DELETE CASCADE,
    point_id  INTEGER NOT NULL REFERENCES point(id) ON DELETE CASCADE,
    delta     REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (action_id, point_id)
);

CREATE TABLE IF NOT EXISTS measurement (
    point_id   INTEGER PRIMARY KEY REFERENCES point(id) ON DELETE CASCADE,
    value      REAL NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT
);

CREATE TABLE IF NOT EXISTS measurement_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id   INTEGER NOT NULL,
    value      REAL NOT NULL,
    changed_at TEXT NOT NULL,
    changed_by TEXT
);

CREATE TABLE IF NOT EXISTS handover (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_name     TEXT NOT NULL,
    note              TEXT DEFAULT '',
    snapshot          TEXT NOT NULL,   -- 入账时的组合快照 JSON
    config_version    INTEGER NOT NULL,
    created_at        TEXT NOT NULL,
    withdrawn         INTEGER NOT NULL DEFAULT 0,
    withdrawn_at      TEXT,
    withdraw_reason   TEXT DEFAULT ''
);

-- 试拧标定。action_id 不加 ON DELETE CASCADE：动作删除后标定留痕仍要保留。
CREATE TABLE IF NOT EXISTS calibration (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id       INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'adopted', 'withdrawn')),
    config_version  INTEGER NOT NULL,           -- 试拧开始/最后一次读数时的配置版本
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    adopted_at      TEXT,
    adopt_meas      TEXT DEFAULT '',            -- 入账时的复测快照 JSON（同一批复测核对用）
    reconfirmed_at  TEXT,
    reconfirm_meas  TEXT DEFAULT '',            -- 师傅按最新复测再确认时的复测快照
    withdrawn_at    TEXT,
    withdraw_reason TEXT DEFAULT ''
);

-- 逐点试拧读数：拧前 before / 拧后 after / 拧回 restored。
-- 试拧读数独立存放，绝不写入 measurement，不计入复测。
CREATE TABLE IF NOT EXISTS calibration_reading (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    calibration_id INTEGER NOT NULL REFERENCES calibration(id) ON DELETE CASCADE,
    point_id       INTEGER NOT NULL,
    before_value   REAL,
    after_value    REAL,
    restored_value REAL,
    updated_at     TEXT NOT NULL,
    UNIQUE (calibration_id, point_id)
);

-- 标定入账/再确认时的新旧增量留痕，追加不覆盖。
CREATE TABLE IF NOT EXISTS calibration_delta_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    calibration_id INTEGER NOT NULL REFERENCES calibration(id) ON DELETE CASCADE,
    point_id       INTEGER NOT NULL,
    old_delta      REAL,
    new_delta      REAL NOT NULL,
    changed_at     TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key='config_version'").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta(key, value) VALUES ('config_version', '0')")
    conn.commit()


def bump_config_version(conn: sqlite3.Connection) -> int:
    """基础数据（测点/动作/增量）改动后调用，返回新版本号。"""
    row = conn.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()
    version = int(row["value"]) + 1
    conn.execute(
        "UPDATE meta SET value=? WHERE key='config_version'", (str(version),)
    )
    return version


def get_config_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()
    return int(row["value"]) if row else 0


# ---------- 试拧标定 ----------

def list_calibrations(conn):
    """含动作当前信息（动作可能已删除，LEFT JOIN 保留留痕）。"""
    return conn.execute(
        """
        SELECT c.*, a.spoke_id, a.direction, a.half_turns,
               s.name AS spoke_name,
               (a.id IS NULL) AS action_missing
        FROM calibration c
        LEFT JOIN action a ON a.id = c.action_id
        LEFT JOIN spoke s ON s.id = a.spoke_id
        ORDER BY c.id DESC
        """
    ).fetchall()


def get_calibration(conn, calibration_id):
    row = conn.execute(
        """
        SELECT c.*, a.spoke_id, a.direction, a.half_turns,
               s.name AS spoke_name,
               (a.id IS NULL) AS action_missing
        FROM calibration c
        LEFT JOIN action a ON a.id = c.action_id
        LEFT JOIN spoke s ON s.id = a.spoke_id
        WHERE c.id = ?
        """,
        (calibration_id,),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["readings"] = list(conn.execute(
        "SELECT * FROM calibration_reading WHERE calibration_id=? ORDER BY point_id",
        (calibration_id,),
    ))
    d["delta_history"] = list(conn.execute(
        "SELECT * FROM calibration_delta_history WHERE calibration_id=? ORDER BY id",
        (calibration_id,),
    ))
    return d


def open_draft(conn, action_id):
    return conn.execute(
        "SELECT id FROM calibration WHERE action_id=? AND status='draft' "
        "ORDER BY id DESC LIMIT 1",
        (action_id,),
    ).fetchone()


def create_calibration(conn, action_id, operator, config_version):
    cur = conn.execute(
        "INSERT INTO calibration(action_id, status, config_version, "
        "created_by, created_at) VALUES (?,?,?,?,?)",
        (action_id, "draft", config_version, operator, now_iso()),
    )
    cal_id = cur.lastrowid
    # 为每个当前测点建一行空读数；不升配置版本（试拧读数不是配置）
    for p in list_points(conn):
        conn.execute(
            "INSERT INTO calibration_reading(calibration_id, point_id, "
            "updated_at) VALUES (?,?,?)",
            (cal_id, p["id"], now_iso()),
        )
    conn.commit()
    return cal_id


def update_calibration_reading(conn, calibration_id, point_id,
                               before_value, after_value, restored_value):
    conn.execute(
        "UPDATE calibration_reading SET before_value=?, after_value=?, "
        "restored_value=?, updated_at=? WHERE calibration_id=? AND point_id=?",
        (before_value, after_value, restored_value, now_iso(),
         calibration_id, point_id),
    )
    conn.commit()


def adopt_calibration(conn, calibration_id, new_deltas, old_deltas,
                      measurement_snapshot, config_version):
    """一次性整体替换该动作在所有测点的预计增量，只升 1 次配置版本。

    new_deltas/old_deltas: {point_id: float}
    measurement_snapshot:  dict，入账时的复测（同一批复测核对用）
    返回新版本号。
    """
    ts = now_iso()
    row = conn.execute(
        "SELECT action_id FROM calibration WHERE id=?", (calibration_id,)
    ).fetchone()
    action_id = row["action_id"]
    for point_id, value in new_deltas.items():
        conn.execute(
            "INSERT INTO action_delta(action_id, point_id, delta) "
            "VALUES (?,?,?) ON CONFLICT(action_id, point_id) "
            "DO UPDATE SET delta=excluded.delta",
            (action_id, point_id, value),
        )
        conn.execute(
            "INSERT INTO calibration_delta_history(calibration_id, point_id, "
            "old_delta, new_delta, changed_at) VALUES (?,?,?,?,?)",
            (calibration_id, point_id, old_deltas.get(point_id), value, ts),
        )
    version = bump_config_version(conn)
    conn.execute(
        "UPDATE calibration SET status='adopted', adopted_at=?, "
        "adopt_meas=?, config_version=? WHERE id=?",
        (ts, json.dumps(measurement_snapshot, ensure_ascii=False),
         config_version, calibration_id),
    )
    conn.commit()
    return version


def reconfirm_calibration(conn, calibration_id, new_deltas, old_deltas,
                          measurement_snapshot):
    """新复测先入账后，保留试拧读数并请师傅再确认：按最新复测重算核对，
    增量本身不变（只再留一条新旧对照痕迹，不升配置版本）。
    """
    ts = now_iso()
    for point_id, value in new_deltas.items():
        conn.execute(
            "INSERT INTO calibration_delta_history(calibration_id, point_id, "
            "old_delta, new_delta, changed_at) VALUES (?,?,?,?,?)",
            (calibration_id, point_id, old_deltas.get(point_id), value, ts),
        )
    conn.execute(
        "UPDATE calibration SET reconfirmed_at=?, reconfirm_meas=? WHERE id=?",
        (ts, json.dumps(measurement_snapshot, ensure_ascii=False),
         calibration_id),
    )
    conn.commit()


def withdraw_calibration(conn, calibration_id, reason):
    """退回标定：保留生效中的增量与已存复测，只改标定记录状态。"""
    conn.execute(
        "UPDATE calibration SET status='withdrawn', withdrawn_at=?, "
        "withdraw_reason=? WHERE id=?",
        (now_iso(), reason, calibration_id),
    )
    conn.commit()


# ---------- 测点 ----------

def list_points(conn: sqlite3.Connection):
    return conn.execute(
        "SELECT * FROM point ORDER BY id"
    ).fetchall()


def create_point(conn, name, initial, tolerance):
    cur = conn.execute(
        "INSERT INTO point(name, initial, tolerance, created_at) VALUES (?,?,?,?)",
        (name, initial, tolerance, now_iso()),
    )
    point_id = cur.lastrowid
    conn.execute(
        "INSERT INTO action_delta(action_id, point_id, delta) "
        "SELECT id, ?, 0 FROM action",
        (point_id,),
    )
    bump_config_version(conn)
    conn.commit()
    return point_id


def update_point(conn, point_id, name, initial, tolerance):
    conn.execute(
        "UPDATE point SET name=?, initial=?, tolerance=? WHERE id=?",
        (name, initial, tolerance, point_id),
    )
    bump_config_version(conn)
    conn.commit()


def delete_point(conn, point_id):
    conn.execute("DELETE FROM point WHERE id=?", (point_id,))
    bump_config_version(conn)
    conn.commit()


# ---------- 辐条 ----------

def list_spokes(conn):
    return conn.execute("SELECT * FROM spoke ORDER BY id").fetchall()


def create_spoke(conn, name):
    cur = conn.execute(
        "INSERT INTO spoke(name, created_at) VALUES (?,?)", (name, now_iso())
    )
    conn.commit()
    return cur.lastrowid


def delete_spoke(conn, spoke_id):
    conn.execute("DELETE FROM spoke WHERE id=?", (spoke_id,))
    bump_config_version(conn)  # 连带删除动作，增量矩阵变化
    conn.commit()


# ---------- 动作 ----------

def list_actions(conn):
    return conn.execute(
        """
        SELECT a.*, s.name AS spoke_name
        FROM action a JOIN spoke s ON s.id = a.spoke_id
        ORDER BY a.spoke_id, a.direction, a.half_turns
        """
    ).fetchall()


def create_action(conn, spoke_id, direction, half_turns):
    cur = conn.execute(
        "INSERT INTO action(spoke_id, direction, half_turns, created_at) "
        "VALUES (?,?,?,?)",
        (spoke_id, direction, half_turns, now_iso()),
    )
    action_id = cur.lastrowid
    conn.execute(
        "INSERT INTO action_delta(action_id, point_id, delta) "
        "SELECT ?, id, 0 FROM point",
        (action_id,),
    )
    bump_config_version(conn)
    conn.commit()
    return action_id


def delete_action(conn, action_id):
    conn.execute("DELETE FROM action WHERE id=?", (action_id,))
    bump_config_version(conn)
    conn.commit()


def get_delta_matrix(conn):
    """返回 (points, actions, delta[action_id][point_id])。"""
    points = list_points(conn)
    actions = list_actions(conn)
    delta = {a["id"]: {p["id"]: 0.0 for p in points} for a in actions}
    for row in conn.execute("SELECT * FROM action_delta"):
        if row["action_id"] in delta:
            delta[row["action_id"]][row["point_id"]] = row["delta"]
    return points, actions, delta


def set_delta(conn, action_id, point_id, value):
    conn.execute(
        "INSERT INTO action_delta(action_id, point_id, delta) VALUES (?,?,?) "
        "ON CONFLICT(action_id, point_id) DO UPDATE SET delta=excluded.delta",
        (action_id, point_id, value),
    )
    bump_config_version(conn)
    conn.commit()


def set_deltas_bulk(conn, mapping):
    """整表保存预计增量，整批只升一次配置版本。
    mapping: {action_id: {point_id: delta}}
    """
    for action_id, points in mapping.items():
        for point_id, value in points.items():
            conn.execute(
                "INSERT INTO action_delta(action_id, point_id, delta) "
                "VALUES (?,?,?) ON CONFLICT(action_id, point_id) "
                "DO UPDATE SET delta=excluded.delta",
                (action_id, point_id, value),
            )
    bump_config_version(conn)
    conn.commit()


# ---------- 复测 ----------

def list_measurements(conn):
    return conn.execute(
        """
        SELECT m.*, p.name AS point_name
        FROM measurement m JOIN point p ON p.id = m.point_id
        ORDER BY p.id
        """
    ).fetchall()


def get_measurement_map(conn):
    return {
        row["point_id"]: row["value"] for row in conn.execute(
            "SELECT point_id, value FROM measurement"
        )
    }


def upsert_measurement(conn, point_id, value, operator):
    existing = conn.execute(
        "SELECT value FROM measurement WHERE point_id=?", (point_id,)
    ).fetchone()
    ts = now_iso()
    if existing is None:
        conn.execute(
            "INSERT INTO measurement(point_id, value, updated_at, updated_by) "
            "VALUES (?,?,?,?)",
            (point_id, value, ts, operator),
        )
    else:
        conn.execute(
            "UPDATE measurement SET value=?, updated_at=?, updated_by=? "
            "WHERE point_id=?",
            (value, ts, operator, point_id),
        )
    conn.execute(
        "INSERT INTO measurement_history(point_id, value, changed_at, changed_by) "
        "VALUES (?,?,?,?)",
        (point_id, value, ts, operator),
    )
    conn.commit()


def measurement_history(conn, point_id):
    return conn.execute(
        "SELECT * FROM measurement_history WHERE point_id=? ORDER BY id DESC",
        (point_id,),
    ).fetchall()


# ---------- 交接记录 ----------

def create_handover(conn, operator, note, snapshot, config_version):
    cur = conn.execute(
        "INSERT INTO handover(operator_name, note, snapshot, config_version, "
        "created_at) VALUES (?,?,?,?,?)",
        (operator, note, json.dumps(snapshot, ensure_ascii=False),
         config_version, now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def list_handovers(conn):
    rows = conn.execute(
        "SELECT * FROM handover ORDER BY id DESC"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["snapshot_obj"] = json.loads(r["snapshot"])
        out.append(d)
    return out


def get_handover(conn, handover_id):
    row = conn.execute(
        "SELECT * FROM handover WHERE id=?", (handover_id,)
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["snapshot_obj"] = json.loads(row["snapshot"])
    return d


def withdraw_handover(conn, handover_id, reason):
    conn.execute(
        "UPDATE handover SET withdrawn=1, withdrawn_at=?, withdraw_reason=? "
        "WHERE id=?",
        (now_iso(), reason, handover_id),
    )
    conn.commit()
