"""组合求解器（纯函数，不依赖数据库/Flask）。

问题模型
--------
- 每个测点 p 有初读数 initial_p、允许绝对误差 tol_p。
- 每个动作 a（某根辐条 + 方向 + 半圈数）对各测点有预计增量 d[a][p]。
- 假定至多 3 根辐条被动过，每根至多 1 个动作；增量可加。
- 复测值 r_p 与初读数之差为观测增量，动作组合 C 成立当且仅当
  对每个已测 p：|sum_a∈C d[a][p] - (r_p - initial_p)| <= tol_p。
- “没动过”=空组合，始终参与枚举。

可判别点
--------
多解时，找一个未测点 j：无论 j 测到什么值，都能排除至少一组候选。
候选 c 在 j 上的可接受读数区间为
    [initial_j + sum_c d[a][j] - tol_j, initial_j + sum_c d[a][j] + tol_j]
若所有候选的该区间交集为空，则不存在“所有候选同时成立”的读数，
即任何实测值至少排除一组 → j 可判别。交集为空即
    max(下界) > min(上界)（加 EPS 处理浮点）。
"""
from __future__ import annotations

from itertools import combinations

EPS = 1e-9
MAX_SPOKES_MOVED = 3
# 叶子评估上限：辐条极多、动作极多时防止请求长时间阻塞。
LEAF_CAP = 5_000_000


class SolverLimit(RuntimeError):
    pass


def observed_shifts(points, measurements):
    """measurements: {point_id: 复测值} → {point_id: 复测-初读}。"""
    shifts = {}
    for p in points:
        if p["id"] in measurements and measurements[p["id"]] is not None:
            shifts[p["id"]] = measurements[p["id"]] - p["initial"]
    return shifts


def explain(points, actions, delta, measurements, leaf_cap=LEAF_CAP):
    """枚举所有能解释当前复测的动作组合。

    返回 dict：
      candidates: [{actions:[action_id...], spoke_ids:[...],
                    predicted:{point_id: 预测读数}, fits:[point_id...]}, ...]
      leaf_evaluated, truncated, measured_points, unmeasured_points
    空组合（没动过）若成立会作为第一个候选。
    """
    points = list(points)
    actions = list(actions)
    tol = {p["id"]: p["tolerance"] for p in points}
    initial = {p["id"]: p["initial"] for p in points}
    shifts = observed_shifts(points, measurements)
    measured = set(shifts)

    # 按辐条归组动作
    by_spoke = {}
    for a in actions:
        by_spoke.setdefault(a["spoke_id"], []).append(a)
    spoke_ids = sorted(by_spoke)

    # 动作按 id 固定顺序，保证增量求和与展示稳定
    action_order = sorted(actions, key=lambda a: a["id"])
    n = len(action_order)

    # 后缀上下界（按每个已测点分别计算，不能跨点求和），用于 DFS 剪枝
    suffix_lo = [{pid: 0.0 for pid in measured} for _ in range(n + 1)]
    suffix_hi = [{pid: 0.0 for pid in measured} for _ in range(n + 1)]
    for k in range(n - 1, -1, -1):
        a = action_order[k]
        for pid in measured:
            v = delta[a["id"]][pid]
            suffix_lo[k][pid] = suffix_lo[k + 1][pid] + min(0.0, v)
            suffix_hi[k][pid] = suffix_hi[k + 1][pid] + max(0.0, v)

    current_sum = {pid: 0.0 for pid in measured}
    chosen = []
    used_spokes = set()
    candidates = []
    state = {"leaves": 0, "truncated": False}

    def record(combo):
        predicted = {}
        fits = []
        for p in points:
            pid = p["id"]
            s = sum(delta[a["id"]][pid] for a in combo)
            predicted[pid] = initial[pid] + s
            if pid in measured and abs(s - shifts[pid]) <= tol[pid] + EPS:
                fits.append(pid)
        candidates.append({
            "actions": [a["id"] for a in combo],
            "spoke_ids": sorted({a["spoke_id"] for a in combo}),
            "predicted": predicted,
            "fits": fits,
        })

    def dfs(idx, picked):
        if state["leaves"] > leaf_cap:
            state["truncated"] = True
            return
        # 剪枝：每个已测点上，当前累计 + 后缀可达范围必须覆盖目标
        for pid in measured:
            cur = current_sum[pid]
            target = shifts[pid]
            if not (cur + suffix_lo[idx][pid] - tol[pid] - EPS <= target
                    <= cur + suffix_hi[idx][pid] + tol[pid] + EPS):
                return
        if idx == n:
            state["leaves"] += 1
            ok = True
            for pid in measured:
                if abs(current_sum[pid] - shifts[pid]) > tol[pid] + EPS:
                    ok = False
                    break
            if ok:
                record(list(chosen))
            return
        a = action_order[idx]
        # 不选该动作
        dfs(idx + 1, picked)
        # 选该动作（同辐条尚未选过，且总数 < 3）
        if picked < MAX_SPOKES_MOVED and a["spoke_id"] not in used_spokes:
            for pid in measured:
                current_sum[pid] += delta[a["id"]][pid]
            chosen.append(a)
            used_spokes.add(a["spoke_id"])
            dfs(idx + 1, picked + 1)
            used_spokes.discard(a["spoke_id"])
            chosen.pop()
            for pid in measured:
                current_sum[pid] -= delta[a["id"]][pid]

    dfs(0, 0)

    # 兜底：极端规模下 DFS 截断时，用 itertools 补足（理论上不应触发）
    if state["truncated"]:
        candidates = _fallback_explain(
            points, action_order, by_spoke, spoke_ids, delta, shifts, tol
        )

    return {
        "candidates": candidates,
        "leaf_evaluated": state["leaves"],
        "truncated": state["truncated"],
        "measured_points": sorted(measured),
        "unmeasured_points": [p["id"] for p in points if p["id"] not in measured],
    }


def _fallback_explain(points, action_order, by_spoke, spoke_ids,
                      delta, shifts, tol):
    """itertools 组合枚举，按辐条选 0..3 个，每辐条至多一个动作。"""
    candidates = []
    initial = {p["id"]: p["initial"] for p in points}
    pools = [by_spoke[s] for s in spoke_ids]

    def viable(combo):
        for pid, target in shifts.items():
            s = sum(delta[a["id"]][pid] for a in combo)
            if abs(s - target) > tol[pid] + EPS:
                return False
        return True

    def emit(combo):
        candidates.append({
            "actions": [a["id"] for a in combo],
            "spoke_ids": sorted({a["spoke_id"] for a in combo}),
            "predicted": {
                p["id"]: p["initial"]
                + sum(delta[a["id"]][p["id"]] for a in combo)
                for p in points
            },
            "fits": [pid for pid in shifts],
        })

    # 0 根
    if viable([]):
        emit([])
    for k in range(1, MAX_SPOKES_MOVED + 1):
        for pool_combo in combinations(range(len(pools)), k):
            def rec(i, acc):
                if i == k:
                    if viable(acc):
                        emit(acc)
                    return
                for a in pools[pool_combo[i]]:
                    rec(i + 1, acc + [a])
            rec(0, [])
    return candidates


def discriminating_point(points, actions, delta, result):
    """多解时找一个无论测到什么值都能排除至少一组候选的未测点。

    返回 point_id 或 None（None 表示找不到，提示师傅先测别的）。
    单解/无解时不需要判别，返回 None。
    """
    candidates = result["candidates"]
    if len(candidates) < 2:
        return None
    unmeasured = result["unmeasured_points"]
    pmap = {p["id"]: p for p in points}
    amap = {a["id"]: a for a in actions}

    for pid in unmeasured:
        p = pmap[pid]
        lows, highs = [], []
        for c in candidates:
            s = sum(delta[aid][pid] for aid in c["actions"])
            center = p["initial"] + s
            lows.append(center - p["tolerance"])
            highs.append(center + p["tolerance"])
        # 区间交集为空 ⇔ 任何读数都至少与一组冲突
        if max(lows) > min(highs) + EPS:
            return pid
    return None


def expected_reading(point, combo_delta_sum):
    return point["initial"] + combo_delta_sum
