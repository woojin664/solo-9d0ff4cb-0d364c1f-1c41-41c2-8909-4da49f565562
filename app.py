"""Flask front end for the local Kubernetes Indexed Job drill page."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from simulator import (
    ActionResult,
    NotFoundError,
    Simulator,
    SimulatorError,
    ValidationError,
)


def _env_total() -> int:
    raw = os.environ.get("DRILL_TOTAL", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return 6
    return value if 0 <= value <= 100 else 6


app = Flask(__name__)
app.json.ensure_ascii = False

simulator = Simulator(total=_env_total())


def _payload() -> dict:
    data = request.get_json(silent=True)
    if data is None and request.form:
        data = request.form.to_dict()
    return data if isinstance(data, dict) else {}


def _coerce_total(raw) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValidationError("切片总数必须是整数。")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        if not raw.is_integer():
            raise ValidationError("切片总数必须是整数。")
        return int(raw)
    text = str(raw).strip()
    try:
        return int(text)
    except ValueError as exc:
        raise ValidationError(f"切片总数必须是整数，收到的是 {raw!r}。") from exc


def _required(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"缺少参数 {key}。")
    return value.strip()


def _client_rev(payload: dict | None = None) -> int | None:
    """Revision the caller already has; ``None`` means "send a full scene".

    Write responses default to a full scene (old behaviour, so existing
    clients keep working).  A page that already holds a scene sends
    ``?since=<rev>``, an ``X-Drill-Rev`` header, or a ``"since"`` field in the
    JSON body to receive only the pods and events that changed since that
    revision.  The value is validated before any mutation happens.
    """
    raw = request.args.get("since")
    if raw is None:
        raw = request.headers.get("X-Drill-Rev")
    if raw is None and payload is not None:
        raw = payload.get("since")
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValidationError("since 必须是整数。")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValidationError(f"since 必须是整数，收到的是 {raw!r}。")
    if value < 0:
        raise ValidationError("since 不能是负数。")
    return value


def _client_run(payload: dict | None = None) -> str | None:
    """Run marker the caller saw with its last revision (optional)."""
    raw = request.args.get("run_id")
    if raw is None:
        raw = request.headers.get("X-Drill-Run")
    if raw is None and payload is not None:
        raw = payload.get("run_id")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValidationError("run_id 必须是字符串。")
    return raw


def _respond(action: ActionResult, since: int | None = None, run_id: str | None = None):
    status = 200 if action.ok else 409
    return jsonify(
        {
            "ok": action.ok,
            "kind": action.kind,
            "message": action.message,
            "state": simulator.delta(since, run_id),
        }
    ), status


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def state():
    """Full snapshot.  Pass ``?since=<rev>`` for only what changed since then."""
    return jsonify(simulator.delta(_client_rev(), _client_run()))


@app.post("/api/reset")
def reset():
    data = _payload()
    since = _client_rev(data)
    run_id = _client_run(data)
    total = _coerce_total(data.get("total"))
    return _respond(simulator.reset(total), since, run_id)


@app.post("/api/total")
def set_total():
    data = _payload()
    since = _client_rev(data)
    run_id = _client_run(data)
    total = _coerce_total(data.get("total"))
    if total is None:
        raise ValidationError("请填写新的切片总数。")
    return _respond(simulator.set_total(total), since, run_id)


@app.post("/api/pods/<path:pod_id>/deliver")
def deliver(pod_id: str):
    data = _payload()
    since = _client_rev(data)
    run_id = _client_run(data)
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ValidationError("成果文件名必须是字符串。")
    return _respond(simulator.deliver(pod_id, name), since, run_id)


@app.post("/api/pods/<path:pod_id>/exit")
def request_exit(pod_id: str):
    data = _payload()
    since = _client_rev(data)
    run_id = _client_run(data)
    return _respond(simulator.request_exit(pod_id), since, run_id)


@app.post("/api/pods/<path:pod_id>/finish-exit")
def finish_exit(pod_id: str):
    data = _payload()
    since = _client_rev(data)
    run_id = _client_run(data)
    return _respond(simulator.finish_exit(pod_id), since, run_id)


@app.errorhandler(ValidationError)
def handle_validation(exc: ValidationError):
    return jsonify(
        {"ok": False, "kind": "error", "message": str(exc), **_error_state()}
    ), 400


@app.errorhandler(NotFoundError)
def handle_not_found(exc: NotFoundError):
    return jsonify(
        {"ok": False, "kind": "error", "message": str(exc), **_error_state()}
    ), 404


@app.errorhandler(SimulatorError)
def handle_simulator_error(exc: SimulatorError):
    return jsonify(
        {"ok": False, "kind": "error", "message": str(exc), **_error_state()}
    ), 400


def _error_state() -> dict:
    """Attach the caller's delta to an error so its page can still catch up.

    ``since``/``run_id`` may themselves be the invalid input, in which case
    there is no safe scene to send and the key is omitted.
    """
    try:
        return {"state": simulator.delta(_client_rev(), _client_run())}
    except ValidationError:
        return {}


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
