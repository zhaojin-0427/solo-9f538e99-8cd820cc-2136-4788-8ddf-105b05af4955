"""端到端流程：配置 → 补测 → 唯一解释入账 → 改数重试 → 退回保留复测。"""
from tests.conftest import seed_demo_data


def register(client, name="王师傅"):
    return client.post("/operator", data={"name": name}, follow_redirects=True)


def test_pages_render_empty(client):
    for url in ("/", "/config"):
        rv = client.get(url)
        assert rv.status_code == 200


def test_operator_required_for_measurement(client, ctx):
    seed_demo_data(ctx)
    pids = [r["id"] for r in ctx.execute("SELECT id FROM point ORDER BY id")]
    rv = client.post("/measurements",
                     data={"point_id": pids[0], "value": 100.6},
                     follow_redirects=True)
    assert "请先登记" in rv.text
    # 未入账
    assert ctx.execute("SELECT COUNT(*) c FROM measurement").fetchone()["c"] == 0


def test_full_workflow_unique_then_handover(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)

    # 逐点补录动作1对应的复测：增量 (0.6, 0.3, -0.2, 0.1)
    readings = {0: 100.6, 1: 100.3, 2: 99.8, 3: 100.1}
    for i, v in readings.items():
        rv = client.post("/measurements",
                         data={"point_id": pids[i], "value": v},
                         follow_redirects=True)
        assert rv.status_code == 200
        assert "复测已入账" in rv.text

    # 主页应只剩 1 组解释，且就是动作 a1
    rv = client.get("/")
    assert "共 1 组" in rv.text
    assert "紧" in rv.text and "2半圈" in rv.text

    # 入账
    rv = client.post("/handovers", data={"note": "手感正常"},
                     follow_redirects=True)
    assert rv.status_code == 200
    assert "已入账" in rv.text
    assert "当前仍为唯一解释" in rv.text
    h = ctx.execute("SELECT * FROM handover").fetchone()
    assert h is not None and h["withdrawn"] == 0
    assert h["operator_name"] == "王师傅"


def test_handover_blocked_when_multiple_explanations(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    # 只测一个点且值与多个动作兼容（100.2，shift 0.2）
    client.post("/measurements",
                data={"point_id": pids[0], "value": 100.2},
                follow_redirects=True)
    rv = client.post("/handovers", data={"note": ""},
                     follow_redirects=True)
    assert "不能记入交接" in rv.text
    assert ctx.execute("SELECT COUNT(*) c FROM handover").fetchone()["c"] == 0


def test_measurement_correction_keeps_history(client, ctx):
    pids, *_ = seed_demo_data(ctx)
    register(client)
    client.post("/measurements",
                data={"point_id": pids[0], "value": 100.5},
                follow_redirects=True)
    rv = client.post("/measurements",
                     data={"point_id": pids[0], "value": 100.6},
                     follow_redirects=True)
    assert "100.5 → 100.6" in rv.text
    hist = ctx.execute(
        "SELECT value FROM measurement_history WHERE point_id=? ORDER BY id",
        (pids[0],)).fetchall()
    assert [r["value"] for r in hist] == [100.5, 100.6]
    current = ctx.execute(
        "SELECT value FROM measurement WHERE point_id=?", (pids[0],)
    ).fetchone()
    assert current["value"] == 100.6


def test_config_change_marks_old_handover_stale(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    for i, v in enumerate([100.6, 100.3, 99.8, 100.1]):
        client.post("/measurements",
                    data={"point_id": pids[i], "value": v},
                    follow_redirects=True)
    client.post("/handovers", data={"note": ""}, follow_redirects=True)
    hid = ctx.execute("SELECT id FROM handover").fetchone()["id"]
    old_version = ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"]

    # 改一个预计增量（0.6→0.9，动作1 在 P1 上超出容差）→ 版本 +1
    client.post("/deltas", data={
        "action_id": a1,
        f"delta_{pids[0]}": 0.9,
        f"delta_{pids[1]}": 0.3,
        f"delta_{pids[2]}": -0.2,
        f"delta_{pids[3]}": 0.1,
    }, follow_redirects=True)
    rv = client.get("/")
    assert "待核对" in rv.text
    rv = client.get(f"/handovers/{hid}")
    assert "读数/配置有变" in rv.text
    assert "重试核对" in rv.text
    assert "当前已不是唯一解释" in rv.text

    # 再改回去 → 又变回唯一解释
    client.post("/deltas", data={
        "action_id": a1,
        f"delta_{pids[0]}": 0.6,
        f"delta_{pids[1]}": 0.3,
        f"delta_{pids[2]}": -0.2,
        f"delta_{pids[3]}": 0.1,
    }, follow_redirects=True)
    rv = client.get(f"/handovers/{hid}")
    assert "当前仍为唯一解释" in rv.text
    new_version = ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"]
    # 两次整表保存各 +1
    assert int(new_version) == int(old_version) + 2


def test_withdraw_keeps_measurements(client, ctx):
    pids, *_ = seed_demo_data(ctx)
    register(client)
    for i, v in enumerate([100.6, 100.3, 99.8, 100.1]):
        client.post("/measurements",
                    data={"point_id": pids[i], "value": v},
                    follow_redirects=True)
    client.post("/handovers", data={"note": ""}, follow_redirects=True)
    hid = ctx.execute("SELECT id FROM handover").fetchone()["id"]

    rv = client.post(f"/handovers/{hid}/withdraw",
                     data={"reason": "接班复查存疑"},
                     follow_redirects=True)
    assert "已退回" in rv.text
    h = ctx.execute("SELECT * FROM handover WHERE id=?", (hid,)).fetchone()
    assert h["withdrawn"] == 1
    assert h["withdraw_reason"] == "接班复查存疑"
    # 复测全部保留
    assert ctx.execute("SELECT COUNT(*) c FROM measurement").fetchone()["c"] == 4
    assert ctx.execute(
        "SELECT COUNT(*) c FROM measurement_history"
    ).fetchone()["c"] == 4
    # 退回后仍可继续补录/更正
    rv = client.post("/measurements",
                     data={"point_id": pids[0], "value": 100.59},
                     follow_redirects=True)
    assert "复测已更正" in rv.text


def test_supplementary_measurement_narrows_candidates(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    # 先只测 P1=100.2（tol 0.1）→ {3} 与 {2,3} 两组
    client.post("/measurements",
                data={"point_id": pids[0], "value": 100.2},
                follow_redirects=True)
    rv = client.get("/")
    assert "共 2 组" in rv.text
    # 再补 P4=100.4：动作2 在 P4 增量为 0，{2,3} 预测 100.4 仍成立 →
    # 改用 P2=99.9 区分：{3} 预测 99.9 成立，{2,3} 预测 100.3 超差
    client.post("/measurements",
                data={"point_id": pids[1], "value": 99.9},
                follow_redirects=True)
    rv = client.get("/")
    assert "共 1 组" in rv.text


def test_config_crud_and_version_bump(client, ctx):
    seed_demo_data(ctx)
    v0 = int(ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"])
    # 新增测点（同时为已有动作补 0 增量）
    client.post("/points", data={
        "name": "P5", "initial": "50", "tolerance": "0.2"
    }, follow_redirects=True)
    v1 = int(ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"])
    assert v1 == v0 + 1
    # 非法输入不入库
    client.post("/points", data={
        "name": "P6", "initial": "abc", "tolerance": "0.1"
    }, follow_redirects=True)
    assert ctx.execute(
        "SELECT COUNT(*) c FROM point WHERE name='P6'"
    ).fetchone()["c"] == 0
    # 动作半圈数边界 1..12
    sid = ctx.execute("SELECT id FROM spoke LIMIT 1").fetchone()["id"]
    rv = client.post("/actions", data={
        "spoke_id": sid, "direction": "紧", "half_turns": "13"
    }, follow_redirects=True)
    assert "不能大于 12" in rv.text


def test_action_half_turns_lower_bound(client, ctx):
    seed_demo_data(ctx)
    sid = ctx.execute("SELECT id FROM spoke LIMIT 1").fetchone()["id"]
    rv = client.post("/actions", data={
        "spoke_id": sid, "direction": "松", "half_turns": "0"
    }, follow_redirects=True)
    assert "不能小于 1" in rv.text
