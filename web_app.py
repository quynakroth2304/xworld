import atexit
import hmac
import math
import os
from typing import Any, Dict

from flask import Flask, Response, current_app, jsonify, render_template, request

from game import CURRENCY_UNITS, GameBot, ROOM_NAMES


def _read_float(name: str, default: str, *, minimum: float | None = None) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or (minimum is not None and value < minimum):
        raise RuntimeError(f"{name} has an invalid value.")
    return value


def _make_bot() -> GameBot:
    user_id = os.environ.get("ESCAPE_USER_ID", "").strip()
    secret_key = os.environ.get("ESCAPE_SECRET_KEY", "").strip()
    if not user_id or not secret_key:
        raise RuntimeError("Set ESCAPE_USER_ID and ESCAPE_SECRET_KEY in the service environment.")
    try:
        parsed_user_id = int(user_id)
    except ValueError as exc:
        raise RuntimeError("ESCAPE_USER_ID must be an integer.") from exc
    if parsed_user_id <= 0:
        raise RuntimeError("ESCAPE_USER_ID must be positive.")

    bet_amount = _read_float("BET_AMOUNT", "2", minimum=0.0001)
    asset_type = os.environ.get("ASSET_TYPE", "BUILD").strip().upper()
    if asset_type not in CURRENCY_UNITS:
        raise RuntimeError("ASSET_TYPE must be BUILD, USDT, or XWORLD.")

    ai_to_follow = os.environ.get("AI_TO_FOLLOW", "1").strip()
    if ai_to_follow not in {"1", "2", "3", "5"}:
        raise RuntimeError("AI_TO_FOLLOW must be 1, 2, 3, or 5.")

    return GameBot(
        parsed_user_id,
        secret_key,
        bet_amount,
        asset_type=asset_type,
        ai_to_follow=ai_to_follow,
        stop_loss=_read_float("STOP_LOSS", "0", minimum=0),
        capital_preservation_threshold=_read_float(
            "CAPITAL_PRESERVATION_THRESHOLD", "0.2"
        ),
    )


def _public_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    audit = snapshot.get("audit") or {}
    account = snapshot.get("account") or {}
    ws = snapshot.get("ws") or {}
    round_state = snapshot.get("round") or {}

    return {
        "bot_alive": bool(snapshot.get("bot_alive")),
        "ws": {
            "connected": bool(ws.get("connected")),
            "state": ws.get("state"),
            "rtt_ms": ws.get("rtt_ms"),
            "last_stat_age_s": ws.get("last_stat_age_s"),
            "tick_count": ws.get("tick_count"),
            "countdown": ws.get("effective_countdown"),
            "total_players": ws.get("total_players"),
            "total_bet": ws.get("total_bet"),
        },
        "round": {
            "issue_id": round_state.get("issue_id"),
            "elapsed": round_state.get("elapsed"),
            "prediction_locked": round_state.get("prediction_locked"),
            "killed_room": ROOM_NAMES.get(round_state.get("killed_room")),
        },
        "account": {
            "currency": account.get("currency"),
            "current_balance": account.get("current_balance"),
            "total_profit": account.get("total_profit"),
            "win_streak": account.get("win_streak"),
            "lose_streak": account.get("lose_streak"),
            "auto_bet_paused": account.get("auto_bet_paused"),
        },
        "audit": {
            "decision": audit.get("decision"),
            "betting_status": audit.get("betting_status"),
            "risk_score": audit.get("behavioral_risk_score"),
            "risk_level": audit.get("risk_level"),
            "thesis": audit.get("behavioral_thesis"),
            "recommended_ai": audit.get("recommended_ai_to_follow"),
            "target_room": ROOM_NAMES.get(audit.get("override_room_id")),
            "stake_multiplier": audit.get("stake_multiplier"),
            "scan_action": audit.get("scan_action"),
            "red_flags": audit.get("red_flags") or [],
        },
        "metrics": snapshot.get("metrics") or {},
        "rooms": snapshot.get("rooms") or [],
        "ai_branches": snapshot.get("ai_branches") or [],
        "bets": [
            {
                "issue": bet.get("issue"),
                "room": ROOM_NAMES.get(bet.get("room"), "N/A"),
                "amount": bet.get("amount"),
                "result": bet.get("result"),
                "time": bet.get("time"),
                "algo": bet.get("algo"),
                "placed": bool(bet.get("placed")),
            }
            for bet in snapshot.get("bet_history", [])
        ],
    }


def create_app(*, bot: Any = None, start_bot: bool = True) -> Flask:
    dashboard_user = os.environ.get("DASHBOARD_USER", "viewer").strip()
    dashboard_password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not dashboard_user or len(dashboard_password) < 16:
        raise RuntimeError(
            "Set DASHBOARD_USER and a DASHBOARD_PASSWORD of at least 16 characters."
        )

    if bot is None:
        bot = _make_bot()
    if start_bot:
        bot.start()
        atexit.register(bot.stop)

    app = Flask(__name__)
    app.config["GAME_BOT"] = bot
    app.config["DASHBOARD_USER"] = dashboard_user
    app.config["DASHBOARD_PASSWORD"] = dashboard_password

    @app.before_request
    def require_dashboard_auth() -> Response | None:
        if request.endpoint == "health":
            return None
        auth = request.authorization
        username = auth.username if auth else ""
        password = auth.password if auth else ""
        valid_user = hmac.compare_digest(
            (username or "").encode("utf-8"),
            current_app.config["DASHBOARD_USER"].encode("utf-8"),
        )
        valid_password = hmac.compare_digest(
            (password or "").encode("utf-8"),
            current_app.config["DASHBOARD_PASSWORD"].encode("utf-8"),
        )
        if not (valid_user and valid_password):
            return Response(
                "Authentication required",
                401,
                {"WWW-Authenticate": 'Basic realm="Escape Master dashboard"'},
            )
        return None

    @app.get("/healthz")
    def health():
        return jsonify(status="ok")

    @app.get("/")
    def dashboard():
        return render_template("dashboard.html")

    @app.get("/api/state")
    def state():
        bot_instance = current_app.config["GAME_BOT"]
        return jsonify(_public_snapshot(bot_instance.get_ui_snapshot()))

    return app


app = create_app(
    start_bot=os.environ.get("START_BOT", "true").strip().lower()
    in {"1", "true", "yes"},
)
