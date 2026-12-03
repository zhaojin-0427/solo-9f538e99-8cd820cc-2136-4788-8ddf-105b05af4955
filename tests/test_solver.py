"""求解器纯函数测试：容差、空组合、最多三根、判别点、找不到判别点。"""
from app import solver


def make_points(tols=(0.1, 0.1, 0.1, 0.1)):
    return [
        {"id": i, "name": f"P{i}", "initial": 100.0, "tolerance": t}
        for i, t in enumerate(tols, start=1)
    ]


def make_actions():
    # 三个辐条各一个动作
    return [
        {"id": 1, "spoke_id": 1, "direction": "紧", "half_turns": 2},
        {"id": 2, "spoke_id": 2, "direction": "松", "half_turns": 1},
        {"id": 3, "spoke_id": 3, "direction": "紧", "half_turns": 1},
    ]


def make_delta():
    return {
        1: {1: 0.6, 2: 0.3, 3: -0.2, 4: 0.1},
        2: {1: -0.1, 2: 0.4, 3: 0.5, 4: 0.0},
        3: {1: 0.2, 2: -0.1, 3: 0.3, 4: 0.4},
    }


def solve(measurements):
    pts = make_points()
    acts = make_actions()
    delta = make_delta()
    res = solver.explain(pts, acts, delta, measurements)
    disc = solver.discriminating_point(pts, acts, delta, res)
    return res, disc


def keys(res):
    return {tuple(sorted(c["actions"])) for c in res["candidates"]}


def test_no_measurements_every_combination_is_candidate():
    # 一个复测都没有：全部组合（含空）都成立
    res, _ = solve({})
    # 0 根:1，1 根:3，2 根:3，3 根:1 → 8
    assert len(res["candidates"]) == 8
    assert () in keys(res)
    assert res["candidates"][0]["actions"] == []  # 空组合排第一


def test_empty_combo_explains_readings_within_tolerance():
    # 全部复测等于初读（偏差 0 <= tol）：空组合必在候选中
    res, _ = solve({1: 100.0, 2: 100.05, 3: 99.95, 4: 100.1})
    assert () in keys(res)


def test_exact_match_single_action_is_unique_explanation():
    # 观测增量恰为动作1：(0.6, 0.3, -0.2, 0.1)
    res, _ = solve({1: 100.6, 2: 100.3, 3: 99.8, 4: 100.1})
    assert keys(res) == {(1,)}


def test_tolerance_boundary_inclusive():
    # 偏差恰好在 tol 边界上（0.1）也算成立
    res, _ = solve({1: 100.1, 2: 99.9, 3: 100.1, 4: 99.9})
    assert () in keys(res)
    # 超出边界则空组合不成立
    res2, _ = solve({1: 100.11})
    assert () not in keys(res2)


def test_at_most_three_spokes_enforced():
    # 构造 4 根辐条各一个动作，确认任何候选最多含 3 个动作
    pts = make_points()
    acts = make_actions() + [
        {"id": 4, "spoke_id": 4, "direction": "松", "half_turns": 2}
    ]
    delta = make_delta()
    delta[4] = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
    res = solver.explain(pts, acts, delta, {})
    assert all(len(c["actions"]) <= 3 for c in res["candidates"])
    # 4 个动作全选的组合不应出现；组合数 = C(4,0)+C(4,1)+C(4,2)+C(4,3)=15
    assert len(res["candidates"]) == 15


def test_one_spoke_only_one_action_even_with_multiple_action_choices():
    # 同辐条两个动作，不能同时被选
    pts = make_points()
    acts = make_actions() + [
        {"id": 4, "spoke_id": 1, "direction": "松", "half_turns": 3}
    ]
    delta = make_delta()
    delta[4] = {1: -0.3, 2: 0.0, 3: 0.0, 4: 0.0}
    res = solver.explain(pts, acts, delta, {})
    for c in res["candidates"]:
        s1_actions = [a for a in c["actions"] if a in (1, 4)]
        assert len(s1_actions) <= 1


def test_two_actions_increments_add():
    # 动作1+动作2 的增量和：(0.5, 0.7, 0.3, 0.1)
    res, _ = solve({1: 100.5, 2: 100.7, 3: 100.3, 4: 100.1})
    assert keys(res) == {(1, 2)}


def test_no_explanation_when_readings_implausible():
    # 单个测点就出现极大偏差，任何组合都解释不了
    res, _ = solve({1: 200.0})
    assert res["candidates"] == []


def test_discriminating_point_found():
    # 只测 P1=100.2（shift 0.2，tol 0.31）时，空、{2}、{3}、{2,3}、{1,2}
    # 都在 P1 容差内（多解）。未测点 P2 上：
    #   空组合预测 100.0，动作{2}预测 100.4，tol=0.1 → 区间无交集
    # 故 P2 是“无论测到什么都能排除至少一组”的判别点。
    pts = make_points(tols=(0.31, 0.1, 0.1, 0.1))
    acts = make_actions()
    delta = make_delta()
    res = solver.explain(pts, acts, delta, {1: 100.2})
    assert len(res["candidates"]) >= 2
    disc = solver.discriminating_point(pts, acts, delta, res)
    assert disc == 2


def test_no_discriminating_point_when_intervals_overlap():
    # 两个动作在所有未测点上的可接受区间都有公共交集
    pts = [
        {"id": 1, "name": "P1", "initial": 0.0, "tolerance": 1.0},
        {"id": 2, "name": "P2", "initial": 0.0, "tolerance": 1.0},
    ]
    acts = [
        {"id": 1, "spoke_id": 1, "direction": "紧", "half_turns": 1},
        {"id": 2, "spoke_id": 2, "direction": "紧", "half_turns": 1},
    ]
    # 两个动作的增量完全相同 → 任何测点都无法区分
    delta = {1: {1: 0.5, 2: 0.5}, 2: {1: 0.5, 2: 0.5}}
    res = solver.explain(pts, acts, delta, {})
    assert len(res["candidates"]) == 4  # 空、{1}、{2}、{1,2}
    disc = solver.discriminating_point(pts, acts, delta, res)
    assert disc is None


def test_discriminating_point_none_for_single_candidate():
    res, disc = solve({1: 100.6, 2: 100.3, 3: 99.8, 4: 100.1})
    assert len(res["candidates"]) == 1
    assert disc is None


def test_dfs_matches_fallback_enumeration():
    import random
    random.seed(7)
    pts = make_points()
    acts = make_actions()
    delta = make_delta()
    measurements = {1: 100.3, 3: 100.05}
    res = solver.explain(pts, acts, delta, measurements)
    by_spoke = {}
    for a in acts:
        by_spoke.setdefault(a["spoke_id"], []).append(a)
    shifts = solver.observed_shifts(pts, measurements)
    tol = {p["id"]: p["tolerance"] for p in pts}
    fallback = solver._fallback_explain(
        pts, sorted(acts, key=lambda a: a["id"]), by_spoke,
        sorted(by_spoke), delta, shifts, tol
    )
    assert keys(res) == {tuple(sorted(c["actions"])) for c in fallback}
