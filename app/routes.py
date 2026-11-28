"""HTTP 路由：服务端渲染演练页 + JSON API。"""
from __future__ import annotations

from pathlib import Path

from flask import (
    Blueprint, Flask, flash, jsonify, redirect, render_template, request, url_for,
)

from . import engine
from .db import connect
from .engine import NotFoundError, ValidationError

bp = Blueprint("web", __name__)


def db_path() -> str:
    from flask import current_app
    return current_app.config["DB_PATH"]


def _snapshot_or_404(code: str) -> dict:
    conn = connect(db_path())
    try:
        return engine.build_snapshot(conn, code)
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 页面
# --------------------------------------------------------------------------- #
@bp.route("/")
def home():
    conn = connect(db_path())
    try:
        scenarios = engine.list_scenarios(conn)
    finally:
        conn.close()
    return render_template("home.html", scenarios=scenarios)


@bp.route("/scenario/<code>")
def overview(code: str):
    snap = _snapshot_or_404(code)
    return render_template("overview.html", s=snap, active_nav="overview")


@bp.route("/scenario/<code>/blocks")
def blocks_page(code: str):
    snap = _snapshot_or_404(code)
    reward_blocks = [b for b in snap["blocks"] if b["reward_sats"] > 0]
    return render_template("blocks.html", s=snap, reward_blocks=reward_blocks,
                           active_nav="blocks")


@bp.route("/scenario/<code>/balances")
def balances_page(code: str):
    snap = _snapshot_or_404(code)
    return render_template("balances.html", s=snap, active_nav="balances")


@bp.route("/scenario/<code>/payments")
def payments_page(code: str):
    snap = _snapshot_or_404(code)
    return render_template("payments.html", s=snap, active_nav="payments")


@bp.route("/scenario/<code>/journal")
def journal_page(code: str):
    snap = _snapshot_or_404(code)
    return render_template("journal.html", s=snap, active_nav="journal")


@bp.route("/scenario/<code>/ops")
def ops_page(code: str):
    snap = _snapshot_or_404(code)
    return render_template("ops.html", s=snap, active_nav="ops")


# --------------------------------------------------------------------------- #
# 表单写操作（PRG）
# --------------------------------------------------------------------------- #
def _safe_next(code: str, fallback_endpoint: str = "overview") -> str:
    nxt = request.form.get("next") or request.args.get("next") or ""
    if nxt.startswith("/") and not nxt.startswith("//"):
        return nxt
    return url_for(f"web.{fallback_endpoint}", code=code)


@bp.post("/ui/scenario/<code>/tip")
def ui_select_tip(code: str):
    try:
        result = engine.cmd_select_tip(
            db_path(), code,
            label=request.form.get("label") or None,
            block_id=request.form.get("block_id") or None,
        )
        flash(result["message"], "ok")
    except (ValidationError, NotFoundError) as e:
        flash(str(e), "err")
    return redirect(_safe_next(code))


@bp.post("/ui/scenario/<code>/settings")
def ui_settings(code: str):
    try:
        result = engine.cmd_update_settings(
            db_path(), code,
            k=request.form.get("k"), n=request.form.get("n"),
        )
        flash(result["message"], "ok")
    except (ValidationError, NotFoundError) as e:
        flash(str(e), "err")
    return redirect(_safe_next(code))


@bp.post("/ui/scenario/<code>/pay")
def ui_pay(code: str):
    try:
        result = engine.cmd_pay_miner(db_path(), code, request.form.get("miner_no"))
        flash(result["message"], "warn" if result.get("rejected") else "ok")
    except (ValidationError, NotFoundError) as e:
        flash(str(e), "err")
    return redirect(_safe_next(code, "payments_page"))


@bp.post("/ui/scenario/<code>/pay-all")
def ui_pay_all(code: str):
    try:
        result = engine.cmd_pay_all(db_path(), code)
        flash(result["message"], "warn" if result.get("rejected") else "ok")
    except (ValidationError, NotFoundError) as e:
        flash(str(e), "err")
    return redirect(_safe_next(code, "balances_page"))


@bp.post("/ui/scenario/<code>/reset")
def ui_reset(code: str):
    try:
        result = engine.cmd_reset(db_path(), code)
        flash(result["message"] + "，初始分成已入账", "ok")
    except (ValidationError, NotFoundError) as e:
        flash(str(e), "err")
    return redirect(_safe_next(code))


@bp.post("/ui/scenario/<code>/receipts")
def ui_submit_receipts(code: str):
    try:
        result = engine.cmd_submit_receipts(
            db_path(), code,
            block_id=request.form.get("block_id") or None,
            block_label=request.form.get("block_label") or None,
            text=request.form.get("receipts_text", ""),
        )
        flash(result["message"], "warn" if result.get("rejected") else "ok")
    except (ValidationError, NotFoundError) as e:
        flash(str(e), "err")
    block_id = request.form.get("block_id")
    target = url_for("web.blocks_page", code=code)
    if block_id:
        target += f"#block-{block_id}"
    nxt = request.form.get("next") or ""
    if nxt.startswith("/") and not nxt.startswith("//"):
        target = nxt
    return redirect(target)


# --------------------------------------------------------------------------- #
# JSON API
# --------------------------------------------------------------------------- #
@bp.get("/api/health")
def health():
    return jsonify(ok=True)


@bp.get("/api/scenarios")
def api_scenarios():
    conn = connect(db_path())
    try:
        return jsonify(scenarios=engine.list_scenarios(conn))
    finally:
        conn.close()


@bp.get("/api/scenario/<code>")
def api_snapshot(code: str):
    conn = connect(db_path())
    try:
        return jsonify(engine.build_snapshot(conn, code))
    except NotFoundError as e:
        return jsonify(error=str(e)), 404
    finally:
        conn.close()


def _json_command(code: str, fn):
    try:
        result = fn()
    except NotFoundError as e:
        return jsonify(ok=False, error=str(e)), 404
    except ValidationError as e:
        return jsonify(ok=False, rejected=True, error=str(e)), 400
    if result.get("rejected"):
        return jsonify(ok=False, **result), 409
    return jsonify(ok=True, **result)


@bp.post("/api/scenario/<code>/tip")
def api_tip(code: str):
    data = request.get_json(silent=True) or {}
    return _json_command(code, lambda: engine.cmd_select_tip(
        db_path(), code, label=data.get("label"), block_id=data.get("block_id")))


@bp.post("/api/scenario/<code>/settings")
def api_settings(code: str):
    data = request.get_json(silent=True) or {}
    return _json_command(code, lambda: engine.cmd_update_settings(
        db_path(), code, k=data.get("k"), n=data.get("n")))


@bp.post("/api/scenario/<code>/pay")
def api_pay(code: str):
    data = request.get_json(silent=True) or {}
    miner_no = data.get("miner_no", request.form.get("miner_no"))
    return _json_command(code, lambda: engine.cmd_pay_miner(db_path(), code, miner_no))


@bp.post("/api/scenario/<code>/pay-all")
def api_pay_all(code: str):
    return _json_command(code, lambda: engine.cmd_pay_all(db_path(), code))


@bp.post("/api/scenario/<code>/receipts")
def api_receipts(code: str):
    data = request.get_json(silent=True) or {}
    text = data.get("text", request.form.get("receipts_text", ""))
    return _json_command(code, lambda: engine.cmd_submit_receipts(
        db_path(), code,
        block_id=data.get("block_id"),
        block_label=data.get("block_label") or data.get("label"),
        text=text,
    ))


@bp.post("/api/scenario/<code>/reset")
def api_reset(code: str):
    return _json_command(code, lambda: engine.cmd_reset(db_path(), code))


# --------------------------------------------------------------------------- #
# 错误页 / 模板过滤器
# --------------------------------------------------------------------------- #
def create_app(db_path_str: str | Path | None = None) -> Flask:
    import os
    app = Flask(__name__)
    if db_path_str is None:
        db_path_str = os.environ.get("SETTLE_DB")
    if db_path_str is None:
        root = Path(__file__).resolve().parent.parent
        db_path_str = root / "data" / "settlement.db"
    app.config["DB_PATH"] = str(db_path_str)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "settlement-drill-dev-key")

    engine.init_db(app.config["DB_PATH"])
    app.register_blueprint(bp)

    @app.context_processor
    def inject_scenarios():
        try:
            conn = connect(app.config["DB_PATH"])
            try:
                return {"nav_scenarios": engine.list_scenarios(conn)}
            finally:
                conn.close()
        except Exception:
            return {"nav_scenarios": []}

    @app.template_filter("sats")
    def fmt_sats(value):
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return value

    @app.template_filter("ssats")
    def fmt_signed_sats(value):
        try:
            v = int(value)
            return ("+" if v > 0 else "") + f"{v:,}"
        except (TypeError, ValueError):
            return value

    app.jinja_env.globals["KIND_LABELS"] = {
        "reward": "分成入账",
        "clawback": "扣回/调整",
        "payment": "付款",
    }

    @app.errorhandler(engine.NotFoundError)
    def domain_not_found(e):
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error=str(e)), 404
        return render_template("error.html", message=str(e) or "场景不存在"), 404

    @app.errorhandler(404)
    def not_found(e):
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="not found"), 404
        return render_template("error.html", message="页面或场景不存在"), 404

    @app.errorhandler(500)
    def server_error(e):  # pragma: no cover
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="internal error"), 500
        return render_template("error.html", message="服务器内部错误"), 500

    return app
