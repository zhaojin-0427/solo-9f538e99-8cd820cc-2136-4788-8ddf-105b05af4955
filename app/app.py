"""Flask 路由与页面。"""
from __future__ import annotations

import json
import os
from functools import wraps

from flask import (Flask, abort, flash, g, redirect, render_template,
                   request, session, url_for)

from . import db as store
from . import solver

DIRECTIONS = ("紧", "松")


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DATABASE"] = db_path or os.environ.get(
        "WHEEL_DB", os.path.join(os.getcwd(), "data", "wheel.db")
    )
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

    # ---------- DB 生命周期 ----------
    @app.before_request
    def open_db():
        g.db = store.get_db(app.config["DATABASE"])
        store.init_db(g.db)

    @app.teardown_request
    def close_db(exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---------- 工具 ----------
    def operator() -> str:
        return session.get("operator_name", "").strip()

    def require_operator():
        if not operator():
            flash("请先在页面顶部登记接班师傅姓名。", "warn")
            return False
        return True

    def parse_float(field, label):
        raw = request.form.get(field, "").strip()
        if raw == "":
            raise ValueError(f"{label}不能为空")
        try:
            return float(raw)
        except ValueError as exc:
            raise ValueError(f"{label}必须是数字") from exc

    def parse_int(field, label, lo=None, hi=None):
        raw = request.form.get(field, "").strip()
        try:
            v = int(raw)
        except ValueError as exc:
            raise ValueError(f"{label}必须是整数") from exc
        if lo is not None and v < lo:
            raise ValueError(f"{label}不能小于 {lo}")
        if hi is not None and v > hi:
            raise ValueError(f"{label}不能大于 {hi}")
        return v

    def current_state():
        points, actions, delta = store.get_delta_matrix(g.db)
        measurements = store.get_measurement_map(g.db)
        spokes = store.list_spokes(g.db)
        version = store.get_config_version(g.db)
        return points, actions, delta, measurements, spokes, version

    def solve_live():
        points, actions, delta, measurements, spokes, version = current_state()
        result = solver.explain(points, actions, delta, measurements)
        disc_id = solver.discriminating_point(
            points, actions, delta, result
        )
        return {
            "points": points, "actions": actions, "delta": delta,
            "measurements": measurements, "spokes": spokes,
            "version": version, "result": result, "disc_id": disc_id,
        }

    def action_label(a):
        return f"{a['spoke_name']}·{a['direction']}·{a['half_turns']}半圈"

    app.jinja_env.filters["alabel"] = lambda a: action_label(a)

    def snapshot_preview(snap):
        """把快照里的 action id 尽量翻译成当前名称（动作可能已删）。"""
        amap = {a["id"]: a for a in store.list_actions(g.db)}
        parts = []
        for aid in snap["actions"]:
            a = amap.get(aid)
            parts.append(action_label(a) if a else f"动作#{aid}(已删除)")
        return "；".join(parts) if parts else "没动过（空组合）"

    # ---------- 姓名 ----------
    @app.post("/operator")
    def set_operator():
        name = request.form.get("name", "").strip()
        if name:
            session["operator_name"] = name
            flash(f"已登记接班师傅：{name}", "ok")
        else:
            flash("姓名不能为空。", "warn")
        return redirect(url_for("index"))

    @app.post("/operator/clear")
    def clear_operator():
        session.pop("operator_name", None)
        return redirect(url_for("index"))

    # ---------- 主页：核对 ----------
    @app.route("/")
    def index():
        live = solve_live()
        handovers = store.list_handovers(g.db)
        for h in handovers:
            h["preview"] = snapshot_preview(h["snapshot_obj"])
        return render_template(
            "index.html",
            op=operator(),
            points=live["points"],
            actions=live["actions"],
            delta=live["delta"],
            measurements=live["measurements"],
            result=live["result"],
            disc_id=live["disc_id"],
            version=live["version"],
            handovers=handovers,
            config_stale=any(
                h["config_version"] != live["version"]
                and not h["withdrawn"] for h in handovers
            ),
        )

    # ---------- 测点 ----------
    @app.post("/points")
    def create_point():
        try:
            name = request.form.get("name", "").strip()
            if not name:
                raise ValueError("测点名称不能为空")
            initial = parse_float("initial", "初读数")
            tol = parse_float("tolerance", "允许绝对误差")
            if tol < 0:
                raise ValueError("允许绝对误差不能为负")
            store.create_point(g.db, name, initial, tol)
            flash(f"已新增测点 {name}，配置版本 +1，旧交接记录需重新核对。", "ok")
        except ValueError as e:
            flash(str(e), "warn")
        return redirect(url_for("config"))

    @app.post("/points/<int:pid>/update")
    def update_point(pid):
        try:
            name = request.form.get("name", "").strip()
            if not name:
                raise ValueError("测点名称不能为空")
            initial = parse_float("initial", "初读数")
            tol = parse_float("tolerance", "允许绝对误差")
            if tol < 0:
                raise ValueError("允许绝对误差不能为负")
            store.update_point(g.db, pid, name, initial, tol)
            flash("测点已更新，配置版本 +1。", "ok")
        except ValueError as e:
            flash(str(e), "warn")
        return redirect(url_for("config"))

    @app.post("/points/<int:pid>/delete")
    def delete_point(pid):
        store.delete_point(g.db, pid)
        flash("测点已删除，配置版本 +1。", "ok")
        return redirect(url_for("config"))

    # ---------- 辐条 ----------
    @app.post("/spokes")
    def create_spoke():
        name = request.form.get("name", "").strip()
        if not name:
            flash("辐条名称不能为空。", "warn")
        else:
            try:
                store.create_spoke(g.db, name)
                flash(f"已新增辐条 {name}。", "ok")
            except Exception as e:  # UNIQUE 等
                flash(str(e), "warn")
        return redirect(url_for("config"))

    @app.post("/spokes/<int:sid>/delete")
    def delete_spoke(sid):
        store.delete_spoke(g.db, sid)
        flash("辐条及其动作已删除，配置版本 +1。", "ok")
        return redirect(url_for("config"))

    # ---------- 动作 ----------
    @app.post("/actions")
    def create_action():
        try:
            spoke_id = parse_int("spoke_id", "辐条")
            direction = request.form.get("direction", "").strip()
            if direction not in DIRECTIONS:
                raise ValueError("方向必须是 紧/松")
            half = parse_int("half_turns", "半圈数", 1, 12)
            store.create_action(g.db, spoke_id, direction, half)
            flash("动作已新增，配置版本 +1。请到配置页填写各点预计增量。", "ok")
        except ValueError as e:
            flash(str(e), "warn")
        return redirect(url_for("config"))

    @app.post("/actions/<int:aid>/delete")
    def delete_action(aid):
        store.delete_action(g.db, aid)
        flash("动作已删除，配置版本 +1。", "ok")
        return redirect(url_for("config"))

    @app.post("/deltas")
    def update_deltas():
        action_id = parse_int("action_id", "动作")
        try:
            values = {}
            for p in store.list_points(g.db):
                field = f"delta_{p['id']}"
                if field in request.form:
                    values[p["id"]] = parse_float(
                        field, f"测点{p['name']}的增量"
                    )
            store.set_deltas_bulk(g.db, {action_id: values})
            flash(f"已保存 {len(values)} 个预计增量，配置版本 +1。", "ok")
        except ValueError as e:
            flash(str(e), "warn")
        return redirect(url_for("config"))

    @app.route("/config")
    def config():
        points, actions, delta, measurements, spokes, version = current_state()
        history = {
            p["id"]: store.measurement_history(g.db, p["id"]) for p in points
        }
        return render_template(
            "config.html",
            op=operator(), points=points, actions=actions,
            delta=delta, spokes=spokes, version=version, history=history,
            directions=DIRECTIONS,
        )

    # ---------- 复测 ----------
    @app.post("/measurements")
    def save_measurement():
        if not require_operator():
            return redirect(url_for("index"))
        try:
            pid = parse_int("point_id", "测点")
            value = parse_float("value", "复测值")
            old = store.get_measurement_map(g.db).get(pid)
            store.upsert_measurement(g.db, pid, value, operator())
            if old is None:
                flash("复测已入账（核对期间可继续补测/更正）。", "ok")
            else:
                flash(f"复测已更正：{old} → {value}，旧值保留在历史中。", "ok")
        except ValueError as e:
            flash(str(e), "warn")
        return redirect(url_for("index"))

    # ---------- 交接记录 ----------
    @app.post("/handovers")
    def create_handover():
        if not require_operator():
            return redirect(url_for("index"))
        live = solve_live()
        cands = live["result"]["candidates"]
        if len(cands) != 1:
            flash(
                f"当前有 {len(cands)} 组解释（要求恰好 1 组），"
                "不能记入交接。请继续核对。", "warn"
            )
            return redirect(url_for("index"))
        combo = cands[0]
        amap = {a["id"]: a for a in live["actions"]}
        snapshot = {
            "actions": combo["actions"],
            "labels": [action_label(amap[i]) for i in combo["actions"]],
            "predicted": combo["predicted"],
            "measurements": dict(live["measurements"]),
            "point_ids": [p["id"] for p in live["points"]],
            "config_version": live["version"],
        }
        note = request.form.get("note", "").strip()
        hid = store.create_handover(
            g.db, operator(), note, snapshot, live["version"]
        )
        flash(f"交接记录 #{hid} 已入账（入账时为唯一解释）。", "ok")
        return redirect(url_for("handover_detail", hid=hid))

    @app.route("/handovers/<int:hid>")
    def handover_detail(hid):
        h = store.get_handover(g.db, hid)
        if h is None:
            abort(404)
        points, actions, delta, measurements, spokes, version = current_state()
        snap = h["snapshot_obj"]
        amap = {a["id"]: a for a in actions}

        # 用当前模型重算快照组合的预测并核对
        check_rows = []
        still_unique = False
        live = solver.explain(points, actions, delta, measurements)
        live_keys = {tuple(sorted(c["actions"])) for c in live["candidates"]}
        snap_key = tuple(sorted(snap["actions"]))
        if not h["withdrawn"]:
            still_unique = (
                len(live["candidates"]) == 1 and snap_key in live_keys
            )

        # 逐点：快照预测 vs 当前复测
        for p in points:
            pid = p["id"]
            cur_sum = sum(
                delta.get(aid, {}).get(pid, 0.0)
                for aid in snap["actions"] if aid in amap
            )
            predicted_now = p["initial"] + cur_sum
            snap_pred = snap["predicted"].get(str(pid),
                                              snap["predicted"].get(pid))
            check_rows.append({
                "point": p,
                "snap_predicted": snap_pred,
                "predicted_now": predicted_now,
                "measurement": measurements.get(pid),
                "pred_changed": snap_pred is not None
                and abs(float(snap_pred) - predicted_now) > solver.EPS,
                "missing_action": any(aid not in amap
                                      for aid in snap["actions"]),
            })

        # 快照入账后复测是否变化
        snap_meas = {int(k): v for k, v in snap["measurements"].items()}
        meas_changed = any(
            measurements.get(pid) != val for pid, val in snap_meas.items()
        ) or any(pid not in snap_meas for pid in measurements)

        return render_template(
            "handover.html",
            op=operator(), h=h, snap=snap, rows=check_rows,
            config_version=version,
            config_changed=h["config_version"] != version,
            meas_changed=meas_changed,
            still_unique=still_unique,
            live_count=len(live["candidates"]),
            preview=snapshot_preview(snap),
        )

    @app.post("/handovers/<int:hid>/withdraw")
    def withdraw(hid):
        h = store.get_handover(g.db, hid)
        if h is None:
            abort(404)
        if h["withdrawn"]:
            flash("该记录已退回，无需重复操作。", "warn")
            return redirect(url_for("handover_detail", hid=hid))
        reason = request.form.get("reason", "").strip() or "师傅主动退回"
        store.withdraw_handover(g.db, hid, reason)
        # 退回不删任何复测数据
        flash(
            f"交接记录 #{hid} 已退回（原因：{reason}）；"
            "全部复测值保留，可继续补测后重新核对。", "ok"
        )
        return redirect(url_for("handover_detail", hid=hid))

    # ---------- 演示数据 ----------
    @app.cli.command("seed-demo")
    def seed_demo():
        """灌入一套可演示的小数据：4 测点、3 辐条、若干动作。"""
        c = store.get_db(app.config["DATABASE"])
        store.init_db(c)
        if store.list_points(c):
            print("数据库已有数据，跳过 seed。")
            return
        pts = [
            ("P1-左侧", 100.0, 0.1),
            ("P2-顶部", 100.0, 0.1),
            ("P3-右侧", 100.0, 0.1),
            ("P4-底部", 100.0, 0.15),
        ]
        pids = [store.create_point(c, n, i, t) for n, i, t in pts]
        sids = [store.create_spoke(c, n) for n in ("S1", "S2", "S3")]
        # S1 紧 2 半圈；S2 松 1 半圈
        a1 = store.create_action(c, sids[0], "紧", 2)
        a2 = store.create_action(c, sids[1], "松", 1)
        a3 = store.create_action(c, sids[2], "紧", 1)
        increments = {
            a1: {pids[0]: 0.6, pids[1]: 0.3, pids[2]: -0.2, pids[3]: 0.1},
            a2: {pids[0]: -0.1, pids[1]: 0.4, pids[2]: 0.5, pids[3]: 0.0},
            a3: {pids[0]: 0.2, pids[1]: -0.1, pids[2]: 0.3, pids[3]: 0.4},
        }
        for aid, m in increments.items():
            for pid, v in m.items():
                store.set_delta(c, aid, pid, v)
        c.commit()
        print(f"演示数据就绪：{len(pids)} 测点 / {len(sids)} 辐条 / 3 动作")

    @app.errorhandler(404)
    def not_found(_):
        return render_template("404.html"), 404

    return app
