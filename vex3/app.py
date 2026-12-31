"""VEX 3.0 Astromech Diagnostics Console — Flask web server.

Serves the responsive diagnostics HUD and JSON endpoints backed by
`VexConsoleEngine` (selectable `simulated` and `live` modes).

Security:
- All command-capable endpoints enforce browser-origin (CSRF) validation and
  loopback/token authorization via `vex3/auth.py`.
- All incoming command payloads are strictly validated before execution or
  state-bus enqueueing.
"""

from __future__ import annotations

import argparse
import atexit
import os
import re
import secrets
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from flask import Flask, jsonify, make_response, render_template, request

from vex3.auth import (
    authorize_command_request,
    authorize_owner_request,
    is_loopback_address,
)
from vex3.conversation import ConversationValidationError
from vex3.engine import VexConsoleEngine
from vex3.personality_profiles import (
    DEFAULT_BOSS_TTL_SECONDS,
    PROFILE_BOSS,
    ProfileAuthorizationError,
    ProfileValidationError,
)
from vex3.state_bus import CommandValidationError, DEFAULT_COMMAND_TTL_SECONDS

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")
_SAFE_SESSION_COOKIE_RE = re.compile(r"^[A-Za-z0-9_-]{16,80}$")
CONSOLE_SESSION_COOKIE = "vex_console_session"
BOSS_SESSION_COOKIE = "vex_boss_session"


def create_app(
    *,
    initial_mode: str | None = None,
    state_dir: str | Path | None = None,
    enable_ha: bool | None = None,
    engine: VexConsoleEngine | None = None,
    start_voice_ingress: bool = True,
) -> Flask:
    """Create and configure the VEX 3.2 Flask diagnostics application."""
    mode = (initial_mode or os.environ.get("VEX_MODE", "simulated")).strip().lower()
    if mode not in ("simulated", "live"):
        mode = "simulated"

    vex_engine = (
        engine
        if engine is not None
        else VexConsoleEngine(
            initial_mode=mode,
            state_dir=state_dir,
            enable_ha=enable_ha,
        )
    )

    if start_voice_ingress:
        # Opt-in only: stays disabled unless ~/.config/vex/voice_ingress.json enables it.
        # Fails closed without raising so localhost diagnostics console is never disrupted.
        vex_engine.voice_ingress.start()
        atexit.register(vex_engine.shutdown)

    flask_app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    flask_app.config["VEX_ENGINE"] = vex_engine

    def _guard_command():
        allowed, reason = authorize_command_request(
            request.remote_addr,
            request.headers,
            request_host=request.host,
        )
        if not allowed:
            return jsonify({"error": reason, "status": "FORBIDDEN"}), 403
        return None

    def _get_session_cookies() -> tuple[str | None, str | None]:
        boss_raw = request.cookies.get(BOSS_SESSION_COOKIE, "")
        boss_sid = boss_raw if _SAFE_SESSION_COOKIE_RE.match(boss_raw) else None
        cons_raw = request.cookies.get(CONSOLE_SESSION_COOKIE, "")
        cons_sid = cons_raw if _SAFE_SESSION_COOKIE_RE.match(cons_raw) else None
        return boss_sid, cons_sid

    def _active_session_id() -> tuple[str, bool]:
        boss_sid, cons_sid = _get_session_cookies()
        if boss_sid:
            return boss_sid, False
        if cons_sid:
            return cons_sid, False
        return secrets.token_urlsafe(24), True

    @flask_app.route("/")
    def index():
        sid, needs_cookie = _active_session_id()
        resp = make_response(render_template("index.html"))
        if needs_cookie:
            resp.set_cookie(
                CONSOLE_SESSION_COOKIE,
                sid,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        return resp

    @flask_app.route("/api/health")
    def health():
        snap = vex_engine.get_snapshot()
        return jsonify(
            {
                "status": "ok",
                "unit": "VEX",
                "version": "3.3",
                "mode": vex_engine.mode,
                "core_status": snap["core"]["status"],
                "home_assistant_status": snap["home_assistant"]["status"],
                "vocalizer_state": snap["vocalizer"]["state"],
                "voice_ingress_state": snap["voice_input"]["ingress"]["state"],
                "llm_state": snap["llm"]["display_state"],
                "profile_default": snap["interaction_profile"]["default_profile"],
            }
        )

    @flask_app.route("/api/telemetry")
    def telemetry():
        sid, needs_cookie = _active_session_id()
        resp = make_response(jsonify(vex_engine.get_snapshot(session_id=sid)))
        if needs_cookie:
            resp.set_cookie(
                CONSOLE_SESSION_COOKIE,
                sid,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        return resp

    @flask_app.route("/api/commands/<command_id>")
    def command_status(command_id: str):
        ack = vex_engine.get_command_ack(command_id)
        if ack is None:
            return jsonify({"command_id": command_id, "status": "PENDING"}), 404
        return jsonify(ack)

    @flask_app.route("/api/mode", methods=["POST"])
    def set_mode():
        denied = _guard_command()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        requested = payload.get("mode")
        if not isinstance(requested, str) or requested.lower() not in ("simulated", "live"):
            return jsonify({"error": "Invalid mode; expected 'simulated' or 'live'"}), 400
        return jsonify(vex_engine.set_telemetry_mode(requested))

    @flask_app.route("/api/command", methods=["POST"])
    def dispatch_command():
        denied = _guard_command()
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Request body must be a JSON object"}), 400
        action = body.get("action")
        payload = body.get("payload", {})
        ttl = body.get("ttl_seconds", DEFAULT_COMMAND_TTL_SECONDS)
        try:
            ttl_val = float(ttl)
        except (TypeError, ValueError):
            return jsonify({"error": "ttl_seconds must be numeric"}), 400
        try:
            status_code, resp = vex_engine.execute_command(action, payload, ttl_seconds=ttl_val)
        except CommandValidationError as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400
        return jsonify(resp), status_code

    @flask_app.route("/api/sim/control-mode", methods=["POST"])
    def sim_control_mode():
        denied = _guard_command()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        requested = payload.get("mode")
        if not isinstance(requested, str):
            # Toggle relative to current reported control mode
            current = vex_engine.get_snapshot()["control"].get("mode")
            requested = "MANUAL" if current == "AUTONOMOUS" else "AUTONOMOUS"
        try:
            status_code, resp = vex_engine.execute_command("set_control_mode", {"mode": requested})
        except CommandValidationError as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400
        return jsonify(resp), status_code

    @flask_app.route("/api/sim/restraining-bolt", methods=["POST"])
    def sim_restraining_bolt():
        denied = _guard_command()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        engaged = payload.get("engaged")
        try:
            status_code, resp = vex_engine.execute_command("toggle_bolt", {"engaged": engaged})
        except CommandValidationError as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400
        return jsonify(resp), status_code

    @flask_app.route("/api/sim/motion", methods=["POST"])
    def sim_motion():
        denied = _guard_command()
        if denied is not None:
            return denied
        status_code, resp = vex_engine.trigger_sim_motion()
        return jsonify(resp), status_code

    @flask_app.route("/api/sim/ping", methods=["POST"])
    def sim_ping():
        denied = _guard_command()
        if denied is not None:
            return denied
        status_code, resp = vex_engine.execute_command("ping", {})
        return jsonify(resp), status_code

    @flask_app.route("/api/sim/wake", methods=["POST"])
    def sim_wake():
        denied = _guard_command()
        if denied is not None:
            return denied
        status_code, resp = vex_engine.execute_command("wake", {})
        return jsonify(resp), status_code

    @flask_app.route("/api/sim/sarcasm", methods=["POST"])
    def sim_sarcasm():
        denied = _guard_command()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        cmd_payload = {}
        if "level" in payload and payload["level"] is not None:
            cmd_payload["level"] = payload["level"]
        else:
            cmd_payload["delta"] = payload.get("delta", 0)
        try:
            status_code, resp = vex_engine.execute_command("set_sarcasm", cmd_payload)
        except CommandValidationError as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400
        return jsonify(resp), status_code

    @flask_app.route("/api/conversation/ask", methods=["POST"])
    def conversation_ask():
        denied = _guard_command()
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Request body must be a JSON object", "status": "REJECTED"}), 400
        question = body.get("question")
        speak = body.get("speak", True)
        if not isinstance(speak, bool):
            return jsonify({"error": "speak must be a boolean", "status": "REJECTED"}), 400
        source = body.get("source", "console_text")
        if not isinstance(source, str):
            return jsonify({"error": "source must be a string", "status": "REJECTED"}), 400
        sid, needs_cookie = _active_session_id()
        try:
            status_code, resp_payload = vex_engine.ask_conversation(
                question,
                speak=speak,
                source=source,
                session_id=sid,
            )
        except ConversationValidationError as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400
        resp = make_response(jsonify(resp_payload), status_code)
        if needs_cookie:
            resp.set_cookie(
                CONSOLE_SESSION_COOKIE,
                sid,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        return resp

    @flask_app.route("/api/profile", methods=["POST"])
    def set_interaction_profile():
        denied = _guard_command()
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Request body must be a JSON object", "status": "REJECTED"}), 400
        requested = body.get("profile")
        if not isinstance(requested, str):
            return jsonify({"error": "profile must be a string", "status": "REJECTED"}), 400
        if requested.strip().upper() == PROFILE_BOSS:
            return (
                jsonify(
                    {
                        "error": "BOSS mode requires dedicated owner authentication via /api/profile/boss/activate",
                        "status": "OWNER_AUTH_REQUIRED",
                    }
                ),
                403,
            )
        sid, needs_cookie = _active_session_id()
        try:
            vex_engine.set_interaction_profile(requested, session_id=sid)
        except (ProfileValidationError, ProfileAuthorizationError) as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400
        resp = make_response(jsonify(vex_engine.get_snapshot(session_id=sid)), 200)
        if needs_cookie:
            resp.set_cookie(
                CONSOLE_SESSION_COOKIE,
                sid,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        # Clear any expired/former Boss cookie when switching to a family-safe profile
        if request.cookies.get(BOSS_SESSION_COOKIE):
            resp.set_cookie(BOSS_SESSION_COOKIE, "", max_age=0, httponly=True, samesite="Strict", path="/")
        return resp

    @flask_app.route("/api/profile/boss/activate", methods=["POST"])
    def activate_boss_profile():
        denied = _guard_command()
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Request body must be a JSON object", "status": "REJECTED"}), 400
        raw_token = body.get("owner_token")
        ok_owner, http_code, reason = authorize_owner_request(
            request.remote_addr,
            request.headers,
            request_host=request.host,
            body_token=raw_token if isinstance(raw_token, str) else None,
            rate_limiter=vex_engine.owner_auth_limiter,
        )
        if not ok_owner:
            return jsonify({"error": reason, "status": "FORBIDDEN" if http_code == 403 else "UNAUTHORIZED"}), http_code

        raw_minutes = body.get("duration_minutes")
        if raw_minutes is not None:
            if isinstance(raw_minutes, bool) or not isinstance(raw_minutes, (int, float)):
                return jsonify({"error": "duration_minutes must be numeric", "status": "REJECTED"}), 400
            ttl_seconds = float(raw_minutes) * 60.0
        else:
            ttl_seconds = DEFAULT_BOSS_TTL_SECONDS

        try:
            boss_sid, _ = vex_engine.activate_boss_lease(
                authorized_owner=True,
                ttl_seconds=ttl_seconds,
                source="console_text",
            )
        except (ProfileValidationError, ProfileAuthorizationError) as exc:
            return jsonify({"error": str(exc), "status": "REJECTED"}), 400

        resp = make_response(jsonify(vex_engine.get_snapshot(session_id=boss_sid)), 200)
        resp.set_cookie(
            BOSS_SESSION_COOKIE,
            boss_sid,
            max_age=int(ttl_seconds),
            httponly=True,
            samesite="Strict",
            path="/",
        )
        return resp

    @flask_app.route("/api/profile/boss/revoke", methods=["POST"])
    def revoke_boss_profile():
        denied = _guard_command()
        if denied is not None:
            return denied
        if not is_loopback_address(request.remote_addr):
            return jsonify({"error": "Boss lease revocation is restricted to localhost", "status": "FORBIDDEN"}), 403

        boss_sid, cons_sid = _get_session_cookies()
        body = request.get_json(silent=True) or {}
        raw_token = body.get("owner_token") if isinstance(body, dict) else None
        owner_ok = False
        if raw_token or request.headers.get("X-Vex-Owner-Token"):
            owner_ok, _, _ = authorize_owner_request(
                request.remote_addr,
                request.headers,
                request_host=request.host,
                body_token=raw_token if isinstance(raw_token, str) else None,
                rate_limiter=vex_engine.owner_auth_limiter,
            )

        try:
            vex_engine.revoke_boss_lease(session_id=boss_sid, authorized_owner=owner_ok)
        except ProfileAuthorizationError as exc:
            return jsonify({"error": str(exc), "status": "FORBIDDEN"}), 403

        next_sid = cons_sid or secrets.token_urlsafe(24)
        resp = make_response(jsonify(vex_engine.get_snapshot(session_id=next_sid)), 200)
        resp.set_cookie(BOSS_SESSION_COOKIE, "", max_age=0, httponly=True, samesite="Strict", path="/")
        if not cons_sid:
            resp.set_cookie(CONSOLE_SESSION_COOKIE, next_sid, httponly=True, samesite="Strict", path="/")
        return resp

    @flask_app.route("/api/vocalizer/status")
    def vocalizer_status():
        denied = _guard_command()
        if denied is not None:
            return denied
        return jsonify(vex_engine.get_vocalizer_status())

    @flask_app.route("/api/vocalizer/requests/<request_id>")
    def vocalizer_request_status(request_id: str):
        denied = _guard_command()
        if denied is not None:
            return denied
        if not _SAFE_REQUEST_ID_RE.match(request_id):
            return jsonify({"error": "Invalid request_id format", "status": "REJECTED"}), 400
        rec = vex_engine.get_vocalizer_request(request_id)
        if rec is None:
            return jsonify({"request_id": request_id, "status": "NOT_FOUND"}), 404
        return jsonify(rec)

    return flask_app


def _parse_args() -> argparse.Namespace:
    default_host = os.environ.get("VEX_HOST", "127.0.0.1")
    default_port = int(os.environ.get("VEX_PORT", "5000"))
    default_mode = os.environ.get("VEX_MODE", "simulated").strip().lower()
    if default_mode not in ("simulated", "live"):
        default_mode = "simulated"
    default_debug = os.environ.get("VEX_DEBUG", "false").lower() in ("1", "true", "yes")
    default_state_dir = os.environ.get("VEX_STATE_DIR") or None

    parser = argparse.ArgumentParser(description="VEX 3.0 Astromech Diagnostics Console")
    parser.add_argument("--host", default=default_host, help=f"Bind address (default: {default_host})")
    parser.add_argument("--port", type=int, default=default_port, help=f"Server port (default: {default_port})")
    parser.add_argument(
        "--mode",
        choices=["simulated", "live"],
        default=default_mode,
        help=f"Initial telemetry mode (default: {default_mode})",
    )
    parser.add_argument(
        "--state-dir",
        default=default_state_dir,
        help="Shared state bus directory (default: /run/vex or /tmp/vex)",
    )
    parser.add_argument("--debug", action="store_true", default=default_debug, help="Enable Flask debug mode")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    runtime_app = create_app(initial_mode=args.mode, state_dir=args.state_dir)
    runtime_app.run(host=args.host, port=args.port, debug=args.debug)
