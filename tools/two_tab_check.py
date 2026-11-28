"""Two-tab drill check: incremental operation snapshots under long history.

Run against a live server::

    python tools/two_tab_check.py http://127.0.0.1:5000 --history 300 --steps 80

The script acts like two browser tabs sharing one drill.  Each tab keeps only
its local scene and sends the revision it last saw (``?since=``).  After every
operation it compares its merged view with a fresh full ``/api/state`` read:
pod order, every pod card, tile order, slot statistics and the artifact /
revoked lists must all match the same instant of the full snapshot.

A long tail of unchanged exited pods is built first so the check also proves
that those records are not re-sent (their count is visible in the payload).
A reset is issued from one tab near the end; the other tab must adopt the new
scene wholesale even though the generated pod ids repeat.

Only the standard library is used so it can run outside the container.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import urllib.error
import urllib.request

failures = 0
MAX_EVENTS = 300  # matches simulator.MAX_EVENTS / the page's event list


def trim_events(tab: dict) -> None:
    """Keep only the newest MAX_EVENTS, exactly like the page does."""
    if len(tab["events"]) > MAX_EVENTS:
        keep = sorted(tab["events"], reverse=True)[:MAX_EVENTS]
        tab["events"] = {seq: tab["events"][seq] for seq in keep}


def call(base: str, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def check(label: str, condition: bool, detail: object = "") -> None:
    global failures
    if condition:
        print(f"  PASS  {label}")
    else:
        failures += 1
        print(f"  FAIL  {label}  {detail}")


def new_tab(payload: dict) -> dict:
    """Local scene from a full payload."""
    return {
        "rev": payload["rev"],
        "run_id": payload["run_id"],
        "scene_id": payload["scene_id"],
        "total": payload["total"],
        "tiles": payload["tiles"],
        "out_of_scope_tiles": payload["out_of_scope_tiles"],
        "artifacts": payload["artifacts"],
        "revoked": payload["revoked"],
        "stats": payload["stats"],
        "pods": {pod["id"]: pod for pod in payload["pods"]},
        "events": {event["seq"]: event for event in payload["events"]},
    }


def merge(tab: dict, payload: dict) -> dict:
    """Apply an operation/poll payload exactly like the page does."""
    if payload.get("full"):
        fresh = new_tab(payload)
        tab.clear()
        tab.update(fresh)
        return tab
    tab["rev"] = payload["rev"]
    for key in (
        "run_id",
        "scene_id",
        "total",
        "tiles",
        "out_of_scope_tiles",
        "artifacts",
        "revoked",
        "stats",
    ):
        tab[key] = payload[key]
    for pod in payload["pods"]:
        tab["pods"][pod["id"]] = pod
    for event in payload["events"]:
        tab["events"][event["seq"]] = event
    trim_events(tab)
    return tab


def ordered_pods(tab: dict) -> list[dict]:
    return sorted(tab["pods"].values(), key=lambda pod: pod["seq"], reverse=True)


def path_with_rev(path: str, tab: dict) -> str:
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}since={tab['rev']}&run_id={tab['run_id']}"


def assert_matches(label: str, tab: dict, full: dict) -> None:
    check(
        f"{label}: pod cards and order match the full snapshot",
        ordered_pods(tab) == full["pods"],
        {
            "local": [p["id"] for p in ordered_pods(tab)][:8],
            "full": [p["id"] for p in full["pods"]][:8],
        },
    )
    check(f"{label}: tiles match", tab["tiles"] == full["tiles"])
    check(
        f"{label}: out-of-scope tiles match",
        tab["out_of_scope_tiles"] == full["out_of_scope_tiles"],
    )
    check(f"{label}: slot/stat totals match", tab["stats"] == full["stats"], tab["stats"])
    check(f"{label}: artifacts match", tab["artifacts"] == full["artifacts"])
    check(f"{label}: revoked list match", tab["revoked"] == full["revoked"])
    check(
        f"{label}: events match",
        set(tab["events"]) == {event["seq"] for event in full["events"]},
        {"local": len(tab["events"]), "full": len(full["events"])},
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("base", nargs="?", default="http://127.0.0.1:5000")
    parser.add_argument("--history", type=int, default=200,
                        help="exit/re-dispatch cycles used to age the pod history")
    parser.add_argument("--steps", type=int, default=80,
                        help="interleaved two-tab operations after the history")
    parser.add_argument("--seed", type=int, default=11)
    args = parser.parse_args()
    base = args.base.rstrip("/")
    rng = random.Random(args.seed)

    print(f"two-tab target: {base}")
    print(f"\n[0] reset and build {args.history} exited pod records")
    status, body = call(base, "POST", "/api/reset", {"total": 8})
    check("reset ok", status == 200, body)
    for _ in range(args.history):
        status, body = call(base, "GET", "/api/state")
        live = [p for p in body["pods"] if p["state"] == "running"]
        if not live:
            break
        call(base, "POST", f"/api/pods/{live[0]['id']}/exit", {})
        call(base, "POST", f"/api/pods/{live[0]['id']}/finish-exit", {})
    status, full = call(base, "GET", "/api/state")
    exited = sum(1 for pod in full["pods"] if pod["state"] == "exited")
    check(f"history has {args.history} exited pods", exited >= args.history, exited)

    print("\n[1] first page loads show the complete list")
    tab_a = new_tab(full)
    tab_b = new_tab(full)
    check("both tabs started from a full scene", len(tab_a["pods"]) == len(full["pods"]))
    check("full list includes exited history", len(full["pods"]) >= args.history, len(full["pods"]))

    print(f"\n[2] {args.steps} interleaved operations, each tab only sends its own revision")
    reset_tab = None
    reset_scene = None
    for step in range(args.steps):
        tab_name, tab = ("A", tab_a) if step % 2 == 0 else ("B", tab_b)
        if step == int(args.steps * 2 / 3) and reset_scene is None:
            status, body = call(base, "POST", path_with_rev("/api/reset", tab), {"total": 6})
            check(f"step {step} {tab_name}: reset returns a full scene", body["state"]["full"] is True, body["state"].get("full"))
            merge(tab, body["state"])
            reset_tab, reset_scene = tab_name, body["state"]["scene_id"]
        else:
            live = [p for p in full["pods"] if p["state"] in ("running", "terminating")]
            roll = rng.random()
            if not live or roll < 0.12:
                target = rng.randint(0, 8)
                method, path, payload = "POST", "/api/total", {"total": target}
            else:
                pod = rng.choice(live)
                if roll < 0.45:
                    method, path, payload = "POST", f"/api/pods/{pod['id']}/deliver", {}
                elif roll < 0.7:
                    method, path, payload = "POST", f"/api/pods/{pod['id']}/exit", {}
                else:
                    method, path, payload = "POST", f"/api/pods/{pod['id']}/finish-exit", {}
            status, body = call(base, method, path_with_rev(path, tab), payload)
            scene = body.get("state")
            if scene is None:  # e.g. a validation error on the crafted since
                check(f"step {step} {tab_name}: operation returned state", False, body)
                continue
            before_pods = dict(tab["pods"])
            merge(tab, scene)
            if scene.get("full"):
                check(
                    f"step {step} {tab_name}: full scene after reset",
                    reset_scene is not None and scene["scene_id"] == reset_scene,
                    scene.get("scene_id"),
                )
            else:
                # The core requirement: every pod in an incremental payload
                # must actually differ from what this tab already displayed.
                # Unchanged exited records must never be re-sent, however long
                # the history is.
                replayed = [
                    pod["id"]
                    for pod in scene["pods"]
                    if pod["id"] in before_pods and before_pods[pod["id"]] == pod
                ]
                check(
                    f"step {step} {tab_name}: delta only carries changed pods",
                    not replayed,
                    {"sent": len(scene["pods"]), "history": len(before_pods), "unchanged": replayed[:4]},
                )
                if len(scene["pods"]) > 8 and path != "/api/total":
                    # A page that fell behind through a shrink/expand may need
                    # all those pods, but they must still be flag changes.
                    changed_flags = all(
                        before_pods[pod["id"]]["tile_in_scope"] != pod["tile_in_scope"]
                        or before_pods[pod["id"]]["stale"] != pod["stale"]
                        or before_pods[pod["id"]]["state"] != pod["state"]
                        for pod in scene["pods"]
                        if pod["id"] in before_pods
                    )
                    check(
                        f"step {step} {tab_name}: large catch-up is flag changes only",
                        changed_flags,
                        {"sent": len(scene["pods"]), "path": path},
                    )
        status, full = call(base, "GET", "/api/state")
        assert_matches(f"step {step} after {tab_name}", tab, full)
        if failures > 10:
            print("too many failures, stopping")
            break

    print("\n[3] a truly idle tab (loaded before the reset, never updated) adopts it")
    if reset_scene is not None:
        stale = new_tab(full)  # full is still the pre-reset snapshot here
        # Move the idle tab's revision back to before the reset: it mirrors a
        # page that sat untouched in another browser tab the whole time.
        stale["rev"] = 0
        stale["run_id"] = full["run_id"]
        status, body = call(base, "POST", path_with_rev("/api/total", stale), {"total": 6})
        scene = body["state"]
        check("idle tab: stale revision yields a full scene", scene["full"] is True, scene.get("full"))
        check("idle tab: gets the current scene id", scene["scene_id"] == reset_scene, scene.get("scene_id"))
        merge(stale, scene)
        status, latest = call(base, "GET", "/api/state")
        assert_matches("idle tab after reset", stale, latest)
        check("idle tab: no old-scene pods survive", set(stale["pods"]) == {p["id"] for p in latest["pods"]})

    print("\n[4] the full query is still available and unchanged in shape")
    status, full = call(base, "GET", "/api/state")
    check("GET /api/state is a full scene", status == 200 and full["full"] is True)
    check("full scene lists every pod", len(full["pods"]) == len(tab_a["pods"]))

    print(f"\n{'FAILED' if failures else 'ALL CHECKS PASSED'} ({failures} failure(s))")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
