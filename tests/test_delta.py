"""Tests for incremental operation snapshots (``delta``/``since``).

Two simulated browser tabs share one simulator.  Each tab only sends the
revision it last saw; the server must return the pods whose rendered view
changed since then, including changes made by the other tab.  A full
``/api/state`` read must keep working.
"""

from __future__ import annotations

import random

import pytest

import app as app_module
from simulator import Simulator


@pytest.fixture()
def client(monkeypatch):
    fresh = Simulator(total=6)
    monkeypatch.setattr(app_module, "simulator", fresh)
    app_module.app.config.update(TESTING=True)
    with app_module.app.test_client() as test_client:
        yield test_client, fresh


def merge_delta(local: dict, payload: dict) -> dict:
    """Apply a server payload the same way the browser does."""
    if payload.get("full"):
        return {
            "rev": payload["rev"],
            "scene_id": payload["scene_id"],
            "total": payload["total"],
            "tiles": payload["tiles"],
            "out_of_scope_tiles": payload["out_of_scope_tiles"],
            "artifacts": payload["artifacts"],
            "revoked": payload["revoked"],
            "stats": payload["stats"],
            "pods": {p["id"]: p for p in payload["pods"]},
            "events": {e["seq"]: e for e in payload["events"]},
        }
    local["rev"] = payload["rev"]
    for key in (
        "total",
        "tiles",
        "out_of_scope_tiles",
        "artifacts",
        "revoked",
        "stats",
    ):
        local[key] = payload[key]
    for pod in payload["pods"]:
        local["pods"][pod["id"]] = pod
    for event in payload["events"]:
        local["events"][event["seq"]] = event
    return local


def served_pods(local: dict) -> list[dict]:
    return sorted(local["pods"].values(), key=lambda p: p["seq"], reverse=True)


def test_full_state_stays_full_and_same_revision_delta_is_empty(client):
    test_client, _ = client
    full = test_client.get("/api/state").get_json()
    assert full["full"] is True
    assert len(full["pods"]) == 2

    empty = test_client.get(f"/api/state?since={full['rev']}").get_json()
    assert empty["full"] is False
    assert empty["pods"] == []
    assert empty["events"] == []
    assert empty["tiles"] == full["tiles"]
    assert empty["stats"] == full["stats"]

    # The plain full query is still available and unchanged in shape.
    again = test_client.get("/api/state").get_json()
    assert again["full"] is True
    assert {p["id"] for p in again["pods"]} == {p["id"] for p in full["pods"]}


def test_delta_from_other_tab_is_completed_by_own_operation(client):
    test_client, sim = client
    tab_b = test_client.get("/api/state").get_json()
    pod0, pod1 = sim.pods[0], sim.pods[1]

    # Tab A delivers without a ``since`` (a plain full read).
    resp = test_client.post(f"/api/pods/{pod0.id}/deliver", json={})
    assert resp.status_code == 200

    # Tab B still believes the initial revision.  Its own delivery response
    # must carry both its own pod and the pod changed by tab A.
    resp = test_client.post(
        f"/api/pods/{pod1.id}/deliver?since={tab_b['rev']}", json={}
    )
    payload = resp.get_json()["state"]
    assert payload["full"] is False
    assert {p["id"] for p in payload["pods"]} == {pod0.id, pod1.id}
    assert [p["seq"] for p in payload["pods"]] == sorted(
        (p["seq"] for p in payload["pods"]), reverse=True
    )
    assert payload["stats"]["accepted"] == 2

    local = merge_delta(
        {
            "rev": tab_b["rev"],
            "pods": {p["id"]: p for p in tab_b["pods"]},
            "events": {e["seq"]: e for e in tab_b["events"]},
        },
        payload,
    )
    full = test_client.get("/api/state").get_json()
    assert local["pods"] == {p["id"]: p for p in full["pods"]}
    assert local["stats"] == full["stats"]

    # The same result is available from the polling endpoint.
    poll = test_client.get(f"/api/state?since={tab_b['rev']}").get_json()
    assert {p["id"] for p in poll["pods"]} == {pod0.id, pod1.id}


def test_shrink_and_expand_delta_updates_exited_pod_flags(client):
    test_client, sim = client
    pod0 = next(p for p in sim.pods if p.index == 0)
    test_client.post(f"/api/pods/{pod0.id}/deliver", json={})
    test_client.post(f"/api/pods/{pod0.id}/exit", json={})
    test_client.post(f"/api/pods/{pod0.id}/finish-exit", json={})
    assert pod0.state == "exited"
    base = test_client.get("/api/state").get_json()
    exited_before = next(p for p in base["pods"] if p["id"] == pod0.id)
    assert exited_before["tile_in_scope"] is True
    assert exited_before["stale"] is False

    shrink = test_client.post(
        f"/api/total?since={base['rev']}", json={"total": 0}
    ).get_json()["state"]
    assert shrink["full"] is False
    exited_shrunk = next(p for p in shrink["pods"] if p["id"] == pod0.id)
    assert exited_shrunk["tile_in_scope"] is False, "out-of-scope flag must reach exited pods"
    assert exited_shrunk["stale"] is False
    shrink_rev = shrink["rev"]

    expand = test_client.post(
        f"/api/total?since={shrink_rev}", json={"total": 2}
    ).get_json()["state"]
    assert expand["full"] is False
    exited_expanded = next(p for p in expand["pods"] if p["id"] == pod0.id)
    assert exited_expanded["tile_in_scope"] is True
    assert exited_expanded["stale"] is True, "old epoch flag must reach exited pods"
    assert exited_expanded["tile_epoch"] == 2


def test_reset_returns_full_new_scene_even_for_stale_revision(client):
    test_client, sim = client
    before = test_client.get("/api/state").get_json()
    old_ids = {p["id"] for p in before["pods"]}

    reset = test_client.post(
        f"/api/reset?since={before['rev']}", json={"total": 6}
    ).get_json()["state"]
    assert reset["full"] is True, "reset must replace the page scene wholesale"
    assert reset["scene_id"] != before["scene_id"]
    assert reset["rev"] >= before["rev"]
    # Same generated pod ids, different scene.
    assert {p["id"] for p in reset["pods"]} == old_ids
    assert reset["stats"]["accepted"] == 0
    reset_events = sorted(reset["events"], key=lambda e: e["seq"])
    assert reset_events[0]["seq"] == 1
    assert "演练重置" in reset_events[0]["message"]
    assert set(e["seq"] for e in reset_events) >= {1}

    # A page that last saw the old scene is forced onto the new full scene.
    stale = test_client.get(f"/api/state?since={before['rev']}").get_json()
    assert stale["full"] is True
    assert stale["scene_id"] == reset["scene_id"]

    # Fresh delta after the reset stays incremental.
    empty = test_client.get(f"/api/state?since={reset['rev']}").get_json()
    assert empty["full"] is False


def test_pod_detail_reads_do_not_grow_with_exited_history(monkeypatch):
    def build_history(cycles: int) -> tuple[Simulator, int]:
        sim = Simulator(total=cycles + 4)
        for _ in range(cycles):
            pod = next(p for p in sim.pods if p.state == "running")
            sim.deliver(pod.id)
            sim.request_exit(pod.id)
            sim.finish_exit(pod.id)
        assert sum(1 for p in sim.pods if p.state == "exited") == cycles
        return sim, sim.rev

    def count_pod_views(sim: Simulator, action) -> int:
        original = sim._pod_view
        calls = {"n": 0}

        def wrapped(pod):
            calls["n"] += 1
            return original(pod)

        monkeypatch.setattr(sim, "_pod_view", wrapped)
        try:
            action(sim)
        finally:
            monkeypatch.setattr(sim, "_pod_view", original)
        return calls["n"]

    def deliver_and_delta(sim: Simulator) -> None:
        before = sim.rev
        pod = next(p for p in sim.pods if p.state == "running")
        sim.deliver(pod.id)
        payload = sim.delta(before)
        assert payload["full"] is False
        assert len(payload["pods"]) == 1

    def exit_and_delta(sim: Simulator) -> None:
        before = sim.rev
        pod = next(p for p in sim.pods if p.state == "running")
        sim.request_exit(pod.id)
        before = sim.rev
        sim.finish_exit(pod.id)
        payload = sim.delta(before)
        assert payload["full"] is False
        # The exited pod plus the replacement dispatched into the slot.
        assert len(payload["pods"]) == 2

    small, _ = build_history(3)
    large, _ = build_history(60)
    small_deliver = count_pod_views(small, deliver_and_delta)
    large_deliver = count_pod_views(large, deliver_and_delta)
    small_exit = count_pod_views(small, exit_and_delta)
    large_exit = count_pod_views(large, exit_and_delta)

    assert small_deliver == large_deliver == 1
    assert small_exit == large_exit == 2
    # The explicit full read is allowed to walk the whole history.
    full_walk = count_pod_views(large, lambda sim: sim.snapshot())
    assert full_walk == len(large.pods)
    assert full_walk > 60, "the full read really does see the long history"


def test_two_tabs_interleave_and_match_full_snapshot(client):
    test_client, sim = client
    rng = random.Random(7)

    tab_a = merge_delta({}, test_client.get("/api/state").get_json())
    tab_b = merge_delta({}, test_client.get("/api/state").get_json())

    for step in range(60):
        tab = tab_a if step % 2 == 0 else tab_b
        live = [p for p in sim.pods if p.state in ("running", "terminating")]
        if not live or rng.random() < 0.15:
            target = rng.randint(0, 8)
            payload = test_client.post(
                f"/api/total?since={tab['rev']}", json={"total": target}
            ).get_json()["state"]
        else:
            pod = rng.choice(live)
            if pod.state == "running":
                action = "deliver" if rng.random() < 0.5 else "exit"
            else:
                action = "finish-exit"
            payload = test_client.post(
                f"/api/pods/{pod.id}/{action}?since={tab['rev']}", json={}
            ).get_json()["state"]
        merge_delta(tab, payload)

        full = test_client.get("/api/state").get_json()
        assert payload["rev"] == full["rev"]
        assert served_pods(tab) == full["pods"], f"step {step}: pod cards out of order"
        assert tab["tiles"] == full["tiles"], f"step {step}: tiles diverged"
        assert tab["out_of_scope_tiles"] == full["out_of_scope_tiles"]
        assert tab["stats"] == full["stats"], f"step {step}: slot stats diverged"
        assert tab["artifacts"] == full["artifacts"]
        assert tab["revoked"] == full["revoked"]
        assert set(tab["events"]) == {e["seq"] for e in full["events"]}

    # An idle tab that only polls with its old revision catches up in one go.
    idle = merge_delta({}, test_client.get("/api/state").get_json())
    idle_rev = idle["rev"]
    for _ in range(5):
        pod = next(p for p in sim.pods if p.state == "running")
        test_client.post(f"/api/pods/{pod.id}/exit", json={})
        test_client.post(f"/api/pods/{pod.id}/finish-exit", json={})
    poll = test_client.get(f"/api/state?since={idle_rev}").get_json()
    assert poll["full"] is False
    merge_delta(idle, poll)
    full = test_client.get("/api/state").get_json()
    assert served_pods(idle) == full["pods"]
    assert idle["stats"] == full["stats"]


def test_delta_falls_back_to_full_when_journal_cannot_cover(client, monkeypatch):
    import simulator as simulator_module

    test_client, sim = client
    test_client.post("/api/reset", json={"total": 20})
    base = test_client.get("/api/state").get_json()
    monkeypatch.setattr(simulator_module, "MAX_JOURNAL", 3)
    for _ in range(12):
        pod = next(p for p in sim.pods if p.state == "running")
        test_client.post(f"/api/pods/{pod.id}/deliver", json={})
        test_client.post(f"/api/pods/{pod.id}/exit", json={})
        test_client.post(f"/api/pods/{pod.id}/finish-exit", json={})

    payload = test_client.get(f"/api/state?since={base['rev']}").get_json()
    assert payload["full"] is True
    assert len(payload["pods"]) == len(sim.pods)


def test_invalid_since_is_rejected(client):
    test_client, _ = client
    assert test_client.get("/api/state?since=abc").status_code == 400
    assert test_client.get("/api/state?since=-1").status_code == 400


def test_since_accepts_header_as_well_as_query(client):
    test_client, sim = client
    full = test_client.get("/api/state").get_json()
    pod = next(p for p in sim.pods if p.state == "running")
    resp = test_client.post(
        f"/api/pods/{pod.id}/deliver",
        json={},
        headers={"X-Drill-Rev": str(full["rev"])},
    )
    payload = resp.get_json()["state"]
    assert payload["full"] is False
    assert [p["id"] for p in payload["pods"]] == [pod.id]


def test_since_in_json_body_is_supported(client):
    test_client, sim = client
    full = test_client.get("/api/state").get_json()
    pod = next(p for p in sim.pods if p.state == "running")
    resp = test_client.post(
        "/api/pods/%s/exit" % pod.id,
        json={"since": full["rev"]},
    )
    payload = resp.get_json()["state"]
    assert payload["full"] is False
    assert [p["id"] for p in payload["pods"]] == [pod.id]


def test_run_id_is_exposed_and_new_process_forces_full_scene():
    first = Simulator(total=3)
    second = Simulator(total=3)
    assert first.run_id != second.run_id
    assert first.snapshot()["run_id"] == first.run_id
    # Without the old run marker a colliding revision looks valid...
    assert second.delta(first.rev)["full"] is False
    # ...but a page that sends the run marker it saw is forced onto a full
    # scene by the new process.
    payload = second.delta(first.rev, first.run_id)
    assert payload["full"] is True
    assert payload["run_id"] == second.run_id


def test_long_history_operation_payload_stays_bounded(client):
    import json

    def build(cycles: int):
        sim = Simulator(total=8)
        for _ in range(cycles):
            pod = next(p for p in sim.pods if p.state == "running")
            sim.request_exit(pod.id)
            sim.finish_exit(pod.id)
        return sim

    def action_payload(sim: Simulator) -> dict:
        rev = sim.rev
        pod = next(p for p in sim.pods if p.state == "running")
        sim.deliver(pod.id)
        payload = sim.delta(rev, sim.run_id)
        assert payload["full"] is False
        assert len(payload["pods"]) == 1, "only the pod that changed is read/sent"
        return payload

    short = action_payload(build(3))
    long = action_payload(build(400))
    short_bytes = len(json.dumps(short))
    long_bytes = len(json.dumps(long))
    assert long_bytes <= short_bytes + 200, (
        "operation payload must not grow with unchanged exit history",
        short_bytes,
        long_bytes,
    )

    # The full query is the only place the whole history is returned.
    test_client, sim = client
    test_client.post("/api/reset", json={"total": 8})
    for _ in range(400):
        pod = next(p for p in sim.pods if p.state == "running")
        test_client.post(f"/api/pods/{pod.id}/exit", json={})
        test_client.post(f"/api/pods/{pod.id}/finish-exit", json={})
    full = test_client.get("/api/state").get_json()
    assert full["full"] is True
    assert len(full["pods"]) >= 400, "the full query keeps returning all pods"

    rev = full["rev"]
    pod = next(p for p in sim.pods if p.state == "running")
    resp = test_client.post(f"/api/pods/{pod.id}/deliver?since={rev}", json={})
    payload = resp.get_json()["state"]
    assert payload["full"] is False
    assert len(payload["pods"]) == 1
