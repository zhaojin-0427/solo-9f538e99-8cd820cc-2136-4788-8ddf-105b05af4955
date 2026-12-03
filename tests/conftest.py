import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import db as store  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"))
    app.config["TESTING"] = True
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def ctx(app):
    """提供请求上下文内可用的 db 连接与建数辅助。"""
    with app.app_context():
        from flask import g
        g.db = store.get_db(app.config["DATABASE"])
        store.init_db(g.db)
        yield g.db


def seed_demo_data(conn):
    """4 测点（初读 100，tol 0.1）+ 3 辐条 + 3 动作 + 增量矩阵。"""
    pids = [
        store.create_point(conn, "P1", 100.0, 0.1),
        store.create_point(conn, "P2", 100.0, 0.1),
        store.create_point(conn, "P3", 100.0, 0.1),
        store.create_point(conn, "P4", 100.0, 0.1),
    ]
    sids = [store.create_spoke(conn, f"S{i}") for i in (1, 2, 3)]
    a1 = store.create_action(conn, sids[0], "紧", 2)
    a2 = store.create_action(conn, sids[1], "松", 1)
    a3 = store.create_action(conn, sids[2], "紧", 1)
    inc = {
        a1: {pids[0]: 0.6, pids[1]: 0.3, pids[2]: -0.2, pids[3]: 0.1},
        a2: {pids[0]: -0.1, pids[1]: 0.4, pids[2]: 0.5, pids[3]: 0.0},
        a3: {pids[0]: 0.2, pids[1]: -0.1, pids[2]: 0.3, pids[3]: 0.4},
    }
    for aid, m in inc.items():
        for pid, v in m.items():
            store.set_delta(conn, aid, pid, v)
    return pids, sids, (a1, a2, a3)
