"""试拧标定全流程：试拧读数、复位容差、配置变化失效、入账替换、
同一批复测对照、验算补录、新复测再确认、退回保留增量与复测。"""
import re

import pytest

from app import solver
from tests.conftest import seed_demo_data


def count_badges(html):
    """提取核对页对照表里的“能解释的动作组合数”。"""
    seg = html.split("新旧增量各能解释几组动作")[1]
    return [int(n) for n in re.findall(r"<b>(\d+)</b>\s*组", seg)]


def register(client, name="李师傅"):
    return client.post("/operator", data={"name": name}, follow_redirects=True)


def start_cal(client, action_id):
    rv = client.post("/calibrations", data={"action_id": action_id},
                     follow_redirects=True)
    assert rv.status_code == 200
    return rv


def save_reading(client, cid, pid, before, after, restored):
    return client.post(
        f"/calibrations/{cid}/readings",
        data={"point_id": pid, "before": before, "after": after,
              "restored": restored},
        follow_redirects=True,
    )


def test_operator_required_to_start(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    rv = client.post("/calibrations", data={"action_id": a1},
                     follow_redirects=True)
    assert "请先登记" in rv.text
    assert ctx.execute("SELECT COUNT(*) c FROM calibration").fetchone()["c"] == 0


def test_trial_readings_are_not_measurements(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    save_reading(client, cid, pids[0], 100.0, 100.62, 100.01)
    # 试拧读数独立存放，复测表里没有任何数据
    assert ctx.execute("SELECT COUNT(*) c FROM measurement").fetchone()["c"] == 0
    row = ctx.execute(
        "SELECT * FROM calibration_reading WHERE calibration_id=? AND point_id=?",
        (cid, pids[0])).fetchone()
    assert row["after_value"] == 100.62


def test_full_calibration_adopt_replaces_all_deltas(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    v0 = int(ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"])
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    # 试拧差值：(0.62, 0.28, -0.25, 0.09)，复位偏差均在 tol 内
    trial = [(100.0, 100.62, 100.01),
             (100.0, 100.28, 99.99),
             (100.0, 99.75, 100.05),
             (100.0, 100.09, 100.10)]
    for i, (b, a, r) in enumerate(trial):
        rv = save_reading(client, cid, pids[i], b, a, r)
        assert "试拧读数已保存" in rv.text
    rv = client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    assert "已按（拧后−拧前）整体替换" in rv.text
    # 全部 4 个测点的增量被试拧差值替换
    got = {
        r["point_id"]: r["delta"]
        for r in ctx.execute(
            "SELECT point_id, delta FROM action_delta WHERE action_id=?", (a1,))
    }
    assert got.keys() == set(pids)
    assert got[pids[0]] == pytest.approx(0.62)
    assert got[pids[1]] == pytest.approx(0.28)
    assert got[pids[2]] == pytest.approx(-0.25)
    assert got[pids[3]] == pytest.approx(0.09)
    # 只升 1 次配置版本
    v1 = int(ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"])
    assert v1 == v0 + 1
    # 留痕：新旧各 4 行
    assert ctx.execute(
        "SELECT COUNT(*) c FROM calibration_delta_history "
        "WHERE calibration_id=?", (cid,)).fetchone()["c"] == 4
    cal = ctx.execute("SELECT status FROM calibration WHERE id=?",
                      (cid,)).fetchone()
    assert cal["status"] == "adopted"


def test_incomplete_readings_block_adopt(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    # 只录 1 个点
    save_reading(client, cid, pids[0], 100.0, 100.6, 100.0)
    rv = client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    assert "读数未齐全" in rv.text
    assert ctx.execute(
        "SELECT status FROM calibration WHERE id=?", (cid,)
    ).fetchone()["status"] == "draft"


def test_reset_out_of_tolerance_blocks_adopt(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    # P1 tol=0.1，复位偏差 0.15 > 0.1 → 超差
    save_reading(client, cid, pids[0], 100.0, 100.6, 100.15)
    for i in range(1, 4):
        save_reading(client, cid, pids[i], 100.0, 100.3, 100.0)
    rv = client.get(f"/calibrations/{cid}")
    assert "复位超差" in rv.text
    rv = client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    assert "复位超差" in rv.text or "不能采用" in rv.text
    # 增量未被改动
    got = ctx.execute(
        "SELECT delta FROM action_delta WHERE action_id=? AND point_id=?",
        (a1, pids[0])).fetchone()["delta"]
    assert got == 0.6


def test_reset_boundary_equals_tolerance_is_ok(client, ctx):
    # 复位偏差恰好等于容差（含 EPS）也判定合格
    pts = [
        {"id": 1, "name": "P1", "initial": 100.0, "tolerance": 0.1},
    ]
    readings = [{"point_id": 1, "before_value": 100.0,
                 "after_value": 100.5, "restored_value": 100.1}]
    out = solver.trial_results(pts, readings)
    assert out["complete"] and out["all_reset_ok"] and out["adoptable"]
    assert out["trial_deltas"][1] == 0.5


def test_config_change_invalidates_draft(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    save_reading(client, cid, pids[0], 100.0, 100.6, 100.0)
    # 试拧期间改一个增量 → 配置版本前进
    client.post("/deltas", data={
        "action_id": a2,
        f"delta_{pids[0]}": -0.2, f"delta_{pids[1]}": 0.4,
        f"delta_{pids[2]}": 0.5, f"delta_{pids[3]}": 0.0,
    }, follow_redirects=True)
    rv = client.get(f"/calibrations/{cid}")
    assert "配置已变" in rv.text or "重新试拧" in rv.text
    # 即使补齐合格读数也不能入账
    for i in range(1, 4):
        save_reading(client, cid, pids[i], 100.0, 100.3, 100.0)
    rv = client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    assert "重新试拧" in rv.text
    assert ctx.execute(
        "SELECT status FROM calibration WHERE id=?", (cid,)
    ).fetchone()["status"] == "draft"


def test_one_open_draft_per_action(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    start_cal(client, a1)
    rv = start_cal(client, a1)
    assert "已有进行中的试拧标定" in rv.text
    assert ctx.execute("SELECT COUNT(*) c FROM calibration").fetchone()["c"] == 1


def test_check_page_compares_old_and_new_explanations(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    # 先录一批复测：按旧增量，a1 是唯一解释
    for i, v in enumerate([100.6, 100.3, 99.8, 100.1]):
        client.post("/measurements", data={"point_id": pids[i], "value": v},
                    follow_redirects=True)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    # 新试拧差值与真实读数不吻合 → 新矩阵下 a1 不再解释，组合数变化
    trial = [(100.0, 100.9, 100.0),
             (100.0, 100.9, 100.0),
             (100.0, 100.9, 100.0),
             (100.0, 100.9, 100.0)]
    for i, (b, a, r) in enumerate(trial):
        save_reading(client, cid, pids[i], b, a, r)
    client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    rv = client.get(f"/calibrations/{cid}/check")
    # 旧矩阵能解释 1 组，新矩阵解释不了该复测 → 0 组
    assert "旧预计增量（标定前）" in rv.text
    assert count_badges(rv.text) == [1, 0]


def test_supplementary_measurement_during_check_and_reconfirm(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    # 入账前只测 1 点
    client.post("/measurements", data={"point_id": pids[0], "value": 100.6},
                follow_redirects=True)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    trial = [(100.0, 100.6, 100.0),
             (100.0, 100.3, 100.0),
             (100.0, 99.8, 100.0),
             (100.0, 100.1, 100.0)]
    for i, (b, a, r) in enumerate(trial):
        save_reading(client, cid, pids[i], b, a, r)
    client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    # 验算时补录其余复测（新复测先入账）
    for i, v in enumerate([100.3, 99.8, 100.1], start=1):
        rv = client.post(
            "/measurements",
            data={"point_id": pids[i], "value": v,
                  "next": f"/calibrations/{cid}/check"},
            follow_redirects=True)
        assert rv.request.path == f"/calibrations/{cid}/check"
    rv = client.get(f"/calibrations/{cid}/check")
    assert "入账后复测有新增或更正" in rv.text
    assert "按最新复测再确认" in rv.text
    # 再确认：留痕，不升配置版本，增量不变
    v_before = int(ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"])
    rv = client.post(f"/calibrations/{cid}/reconfirm", follow_redirects=True)
    assert "已按最新复测重算" in rv.text
    v_after = int(ctx.execute(
        "SELECT value FROM meta WHERE key='config_version'"
    ).fetchone()["value"])
    assert v_before == v_after
    cal = ctx.execute("SELECT * FROM calibration WHERE id=?",
                      (cid,)).fetchone()
    assert cal["reconfirmed_at"] is not None
    assert cal["reconfirm_meas"] != ""
    # 新复测与新增量（=试拧差值，恰好等于旧 a1 增量）吻合 → 1 组解释
    rv = client.get(f"/calibrations/{cid}/check")
    assert count_badges(rv.text) == [1, 1]


def test_withdraw_calibration_keeps_deltas_and_measurements(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    client.post("/measurements", data={"point_id": pids[0], "value": 100.6},
                follow_redirects=True)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    trial = [(100.0, 100.62, 100.0),
             (100.0, 100.28, 100.0),
             (100.0, 99.75, 100.0),
             (100.0, 100.09, 100.0)]
    for i, (b, a, r) in enumerate(trial):
        save_reading(client, cid, pids[i], b, a, r)
    client.post(f"/calibrations/{cid}/adopt", follow_redirects=True)
    rv = client.post(f"/calibrations/{cid}/withdraw",
                     data={"reason": "复查怀疑试拧手法"},
                     follow_redirects=True)
    assert "已退回" in rv.text
    # 生效中的增量保留（仍是试拧差值）
    got = ctx.execute(
        "SELECT delta FROM action_delta WHERE action_id=? AND point_id=?",
        (a1, pids[0])).fetchone()["delta"]
    assert got == pytest.approx(0.62)
    # 复测保留
    assert ctx.execute("SELECT COUNT(*) c FROM measurement").fetchone()["c"] == 1
    cal = ctx.execute("SELECT * FROM calibration WHERE id=?",
                      (cid,)).fetchone()
    assert cal["status"] == "withdrawn"
    assert cal["withdraw_reason"] == "复查怀疑试拧手法"
    # 试拧读数留痕仍在
    assert ctx.execute(
        "SELECT COUNT(*) c FROM calibration_reading WHERE calibration_id=?",
        (cid,)).fetchone()["c"] == 4


def test_deleted_action_keeps_calibration_audit(client, ctx):
    pids, sids, (a1, a2, a3) = seed_demo_data(ctx)
    register(client)
    start_cal(client, a1)
    cid = ctx.execute("SELECT id FROM calibration").fetchone()["id"]
    save_reading(client, cid, pids[0], 100.0, 100.6, 100.0)
    # 删除动作：标定记录不被级联删除
    client.post(f"/actions/{a1}/delete", follow_redirects=True)
    cal = ctx.execute("SELECT * FROM calibration WHERE id=?",
                      (cid,)).fetchone()
    assert cal is not None and cal["action_id"] == a1
    rv = client.get(f"/calibrations/{cid}")
    assert "已删除" in rv.text


def test_compare_delta_variants_pure_function():
    points = [
        {"id": 1, "name": "P1", "initial": 100.0, "tolerance": 0.1},
        {"id": 2, "name": "P2", "initial": 100.0, "tolerance": 0.1},
    ]
    actions = [
        {"id": 1, "spoke_id": 1, "direction": "紧", "half_turns": 2},
        {"id": 2, "spoke_id": 2, "direction": "松", "half_turns": 1},
    ]
    base = {1: {1: 0.6, 2: 0.3}, 2: {1: -0.1, 2: 0.4}}
    # 复测 shift = 0.6/0.3：旧矩阵下 {1} 唯一；把动作1改成 0 增量后无解释
    measurements = {1: 100.6, 2: 100.3}
    out = solver.compare_delta_variants(
        points, actions, base, 1, {1: 0.0, 2: 0.0}, measurements)
    assert out["old"]["count"] == 1
    assert (1,) in out["old"]["keys"]
    assert out["new"]["count"] == 0
