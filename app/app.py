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

    def safe_redirect(target, fallback="index"):
        """只允许站内相对路径跳转，防开放重定向。"""
        if target and target.startswith("/") and not target.startswith("//"):
            return redirect(target)
        return redirect(url_for(fallback))

    def calibration_label(row):
        """calibration 行（含 LEFT JOIN 的动作字段）转名称。"""
        if row["action_missing"]:
            return f"动作#{row['action_id']}(已删除)"
        return (f"{row['spoke_name']}·{row['direction']}·"
                f"{row['half_turns']}半圈")

    def calibration_view(cal):
        """组装标定页/核对页共用的试拧判定与增量对照数据。"""
        points, actions, delta, measurements, spokes, version = current_state()
        action = next((a for a in actions if a["id"] == cal["action_id"]), None)
        trial = solver.trial_results(points, cal["readings"])
        stale = cal["config_version"] != version
        old_deltas = (
            dict(delta.get(cal["action_id"], {})) if action is not None else {}
        )
        # 新增点（试拧之后才建的测点）在旧矩阵里没有行，按 0 处理并提示
        return {
            "points": points, "actions": actions, "delta": delta,
            "measurements": measurements, "version": version,
            "action": action, "trial": trial, "stale": stale,
            "old_deltas": old_deltas,
            "adopt_meas": json.loads(cal["adopt_meas"]) if cal["adopt_meas"] else None,
        }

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
        return safe_redirect(request.form.get("next"), "index")

    # ---------- 试拧标定 ----------
    @app.route("/calibrations")
    def calibrations():
        points, actions, delta, measurements, spokes, version = current_state()
        cals = store.list_calibrations(g.db)
        drafts = []
        for c in cals:
            d = dict(c)
            d["label"] = calibration_label(c)
            d["stale"] = c["config_version"] != version and c["status"] == "draft"
            drafts.append(d)
        return render_template(
            "calibrations.html",
            op=operator(), points=points, actions=actions,
            spokes=spokes, version=version, cals=drafts,
        )

    @app.post("/calibrations")
    def create_calibration():
        if not require_operator():
            return redirect(url_for("calibrations"))
        try:
            action_id = parse_int("action_id", "动作")
            action = next((a for a in store.list_actions(g.db)
                           if a["id"] == action_id), None)
            if action is None:
                raise ValueError("请选择一个已有辐条动作")
            existing = store.open_draft(g.db, action_id)
            if existing is not None:
                flash("该动作已有进行中的试拧标定，请继续完成或退回后再新建。",
                      "warn")
                return redirect(url_for("calibration_detail",
                                        cid=existing["id"]))
            cid = store.create_calibration(
                g.db, action_id, operator(),
                store.get_config_version(g.db),
            )
            flash(
                f"试拧标定 #{cid} 已开始（动作：{action_label(action)}）。"
                "逐点记录拧前、拧后、拧回原位读数；试拧读数不计入复测。",
                "ok",
            )
            return redirect(url_for("calibration_detail", cid=cid))
        except ValueError as e:
            flash(str(e), "warn")
            return redirect(url_for("calibrations"))

    @app.route("/calibrations/<int:cid>")
    def calibration_detail(cid):
        cal = store.get_calibration(g.db, cid)
        if cal is None:
            abort(404)
        view = calibration_view(cal)
        return render_template(
            "calibration_detail.html",
            op=operator(), cal=cal, label=calibration_label(cal),
            **view,
        )

    @app.post("/calibrations/<int:cid>/readings")
    def save_calibration_reading(cid):
        if not require_operator():
            return redirect(url_for("calibrations"))
        cal = store.get_calibration(g.db, cid)
        if cal is None:
            abort(404)
        if cal["status"] != "draft":
            flash("该标定已入账或已退回，读数只读。", "warn")
            return redirect(url_for("calibration_detail", cid=cid))
        try:
            pid = parse_int("point_id", "测点")
            # 三个读数允许部分为空（师傅逐点补录），但填了就必须是数字
            vals = {}
            for field, label in (("before", "拧前读数"),
                                 ("after", "拧后读数"),
                                 ("restored", "拧回读数")):
                raw = request.form.get(field, "").strip()
                if raw == "":
                    vals[field] = None
                    continue
                try:
                    vals[field] = float(raw)
                except ValueError as exc:
                    raise ValueError(f"{label}必须是数字") from exc
            store.update_calibration_reading(
                g.db, cid, pid, vals["before"], vals["after"], vals["restored"]
            )
            flash(f"测点 #{pid} 的试拧读数已保存（不计入复测）。", "ok")
        except ValueError as e:
            flash(str(e), "warn")
        return redirect(url_for("calibration_detail", cid=cid))

    @app.post("/calibrations/<int:cid>/adopt")
    def adopt_calibration(cid):
        if not require_operator():
            return redirect(url_for("calibrations"))
        cal = store.get_calibration(g.db, cid)
        if cal is None:
            abort(404)
        if cal["status"] != "draft":
            flash("只有进行中的草稿标定可以入账。", "warn")
            return redirect(url_for("calibration_detail", cid=cid))
        view = calibration_view(cal)
        if view["stale"]:
            flash("试拧期间测点或动作配置有变，本次试拧已过期，请重新试拧。",
                  "err")
            return redirect(url_for("calibration_detail", cid=cid))
        if not view["trial"]["adoptable"]:
            flash("读数未齐全或存在复位超差点，不能采用标定；请补录或重新试拧。",
                  "err")
            return redirect(url_for("calibration_detail", cid=cid))
        new_deltas = view["trial"]["trial_deltas"]
        version = store.adopt_calibration(
            g.db, cid, new_deltas, view["old_deltas"],
            dict(view["measurements"]), view["version"],
        )
        flash(
            f"标定 #{cid} 已入账：该动作在 {len(new_deltas)} 个测点的预计增量"
            "已按（拧后−拧前）整体替换，配置版本 +1；试拧读数仍不计入复测。",
            "ok",
        )
        return redirect(url_for("calibration_check", cid=cid))

    @app.post("/calibrations/<int:cid>/withdraw")
    def withdraw_calibration(cid):
        if not require_operator():
            return redirect(url_for("calibrations"))
        cal = store.get_calibration(g.db, cid)
        if cal is None:
            abort(404)
        if cal["status"] == "withdrawn":
            flash("该标定已退回，无需重复操作。", "warn")
            return redirect(url_for("calibration_detail", cid=cid))
        reason = request.form.get("reason", "").strip() or "师傅主动退回"
        store.withdraw_calibration(g.db, cid, reason)
        # 退回标定：生效中的增量与已存复测全部保留
        flash(
            f"标定 #{cid} 已退回（原因：{reason}）；"
            "当前生效中的预计增量和全部复测值均保留不变。", "ok"
        )
        return redirect(url_for("calibration_detail", cid=cid))

    @app.route("/calibrations/<int:cid>/check")
    def calibration_check(cid):
        cal = store.get_calibration(g.db, cid)
        if cal is None:
            abort(404)
        view = calibration_view(cal)
        points, actions = view["points"], view["actions"]
        action = view["action"]
        measurements = view["measurements"]
        delta = view["delta"]

        compare = None
        if action is not None:
            # 新矩阵取该标定留痕的最新 new_delta（再确认后也不变），
            # 旧矩阵取留痕中的 old_delta 重建，保证对照始终基于入账那一批。
            hist = cal["delta_history"]
            point_ids = [p["id"] for p in points]
            new_deltas = {pid: 0.0 for pid in point_ids}
            old_deltas = {pid: None for pid in point_ids}
            for h in hist:
                if h["point_id"] in new_deltas:
                    new_deltas[h["point_id"]] = h["new_delta"]
                    old_deltas[h["point_id"]] = h["old_delta"]
            base_delta = {aid: dict(per) for aid, per in delta.items()}
            # 用留痕旧值还原入账前矩阵（新增点无留痕，按当前值/0）
            if cal["action_id"] in base_delta:
                for pid in point_ids:
                    if old_deltas[pid] is not None:
                        base_delta[cal["action_id"]][pid] = old_deltas[pid]
            compare = solver.compare_delta_variants(
                points, actions, base_delta, cal["action_id"],
                new_deltas, measurements,
            )
            # 逐点新旧增量 + 试拧差值对照
            trial = view["trial"]
            rows = []
            for p in points:
                pid = p["id"]
                rows.append({
                    "point": p,
                    "old_delta": old_deltas.get(pid),
                    "new_delta": new_deltas.get(pid),
                    "trial_delta": trial["trial_deltas"].get(pid),
                })
        else:
            rows = []

        # adopt_meas 的键来自 JSON（字符串），统一转 int 后比较
        adopt_meas = {int(k): v for k, v in (view["adopt_meas"] or {}).items()}
        meas_changed = (
            any(measurements.get(pid) != val for pid, val in adopt_meas.items())
            or any(pid not in adopt_meas for pid in measurements)
        )

        return render_template(
            "calibration_check.html",
            op=operator(), cal=cal, label=calibration_label(cal),
            compare=compare, rows=rows, meas_changed=meas_changed,
            adopt_meas=adopt_meas, measurements=measurements,
            points=points, version=view["version"],
        )

    @app.post("/calibrations/<int:cid>/reconfirm")
    def reconfirm_calibration(cid):
        """新复测先入账后：按最新读数重算对照，并保留试拧读数请师傅再确认。"""
        if not require_operator():
            return redirect(url_for("calibrations"))
        cal = store.get_calibration(g.db, cid)
        if cal is None:
            abort(404)
        if cal["status"] != "adopted":
            flash("只有已入账的标定可以再确认。", "warn")
            return redirect(url_for("calibration_detail", cid=cid))
        view = calibration_view(cal)
        # 增量以留痕中的最新 new_delta 为准（试拧读数本身没变）
        hist = cal["delta_history"]
        new_deltas, old_deltas = {}, {}
        for h in hist:
            new_deltas[h["point_id"]] = h["new_delta"]
            old_deltas[h["point_id"]] = h["old_delta"]
        store.reconfirm_calibration(
            g.db, cid, new_deltas, old_deltas, dict(view["measurements"])
        )
        flash("已按最新复测重算对照并记录本次确认；试拧读数原样保留，增量未改动。",
              "ok")
        return redirect(url_for("calibration_check", cid=cid))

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
