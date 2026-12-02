"""Regression + concurrency tests for the 揭签/补发 interleaving fixes.

These tests exercise the real ASGI stack through ``TestClient`` (sync endpoints
run in a thread pool), including:

* two operators confirming the SAME old tag concurrently -> exactly one
  release success, every other confirmation gets the already-revealed 409;
* an ``/issue`` handling before a reveal explicitly lists the pending tags
  that block each forced replenishment (``pending`` + structured ``blocked``);
* an ``/issue`` handling after a reveal replenishes every free, uniquely proven
  pair in that same call;
* repeated issue-vs-reveal interleavings: no 5xx, each response is internally
  consistent with one handling, and the batch reconciles to the correct final
  state with new issued tags still occupying piece/slot.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import get_db, init_db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "interleave.db"
    # Keep the lifespan-created engine (app.state.SessionLocal) on the temp
    # volume too, so a test run never touches the repository's relabel.db.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False, "timeout": 30}
    )
    init_db(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

    def _get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _get_db
    app.state.engine = engine
    app.state.SessionLocal = SessionLocal
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    engine.dispose()


def _tags_by_temp(client: TestClient, bid: int) -> dict[str, dict]:
    detail = client.get(f"/batches/{bid}").json()
    return {t["temp_no"]: t for t in detail["tags"]}


def _crossed_batch(client: TestClient) -> tuple[int, dict[str, dict]]:
    """POST /demo/interleaving -> two pending old tags in crossed occupancy."""
    r = client.post("/demo/interleaving")
    assert r.status_code == 201, r.text
    body = r.json()
    bid = body["batch"]["id"]
    tags = {t["temp_no"]: t for t in body["tags"]}
    assert set(tags) == {"X0", "X1"}
    assert all(t["status"] == "pending" for t in tags.values())
    # Old pairings from the first recording: X0->Q0, X1->Q1.
    assert tags["X0"]["slot_no"] == "Q0"
    assert tags["X1"]["slot_no"] == "Q1"
    return bid, tags


# --------------------------------------------------------------------------- #
# Bug 2: same old tag confirmed by two (many) people
# --------------------------------------------------------------------------- #


def test_concurrent_double_reveal_exactly_one_success(client: TestClient) -> None:
    bid, tags = _crossed_batch(client)
    target = tags["X0"]["id"]
    other = tags["X1"]["id"]
    n_callers = 16
    barrier = threading.Barrier(n_callers)
    results: list[tuple[int, dict]] = []
    results_lock = threading.Lock()

    def confirm(_: int) -> None:
        barrier.wait()
        r = client.post(f"/tags/{target}/reveal", json={"confirm": True})
        payload = r.json()
        with results_lock:
            results.append((r.status_code, payload))

    with ThreadPoolExecutor(max_workers=n_callers) as pool:
        list(pool.map(confirm, range(n_callers)))

    successes = [p for code, p in results if code == 200]
    conflicts = [(code, p) for code, p in results if code != 200]
    assert len(successes) == 1, results
    assert successes[0]["tag"]["status"] == "revealed"
    assert successes[0]["released_piece_id"] == tags["X0"]["piece_id"]
    assert successes[0]["released_slot_id"] == tags["X0"]["slot_id"]
    assert len(conflicts) == n_callers - 1
    for code, payload in conflicts:
        assert code == 409
        assert payload["detail"] == "该签已揭掉，裁片与片位已释放。"

    # The other pending tag is untouched and still reserves its sides.
    after = _tags_by_temp(client, bid)
    assert after["X0"]["status"] == "revealed"
    assert after["X1"]["status"] == "pending"
    assert after["X1"]["id"] == other

    # A later sequential confirmation follows the same already-revealed path.
    r = client.post(f"/tags/{target}/reveal", json={"confirm": True})
    assert r.status_code == 409
    assert r.json()["detail"] == "该签已揭掉，裁片与片位已释放。"


def test_double_reveal_without_confirm_still_rejected(client: TestClient) -> None:
    bid, tags = _crossed_batch(client)
    r = client.post(f"/tags/{tags['X0']['id']}/reveal", json={"confirm": False})
    assert r.status_code == 400
    after = _tags_by_temp(client, bid)
    assert after["X0"]["status"] == "pending"


# --------------------------------------------------------------------------- #
# Bug 1: issue judgement and response are one handling; blockers are listed
# --------------------------------------------------------------------------- #


def test_issue_before_reveal_lists_blocking_pending_tags(client: TestClient) -> None:
    bid, tags = _crossed_batch(client)
    r = client.post(f"/batches/{bid}/issue")
    assert r.status_code == 200, r.text
    iss = r.json()

    assert iss["matchable"] is True
    assert iss["newly_issued"] == []  # both forced pairs are still occupied
    pending_ids = {t["id"] for t in iss["pending"]}
    assert pending_ids == {tags["X0"]["id"], tags["X1"]["id"]}

    # Two forced pairs (X0->Q1, X1->Q0), each blocked by the crossed pending
    # tags; the structured report names the exact blocking tag rows.
    assert iss["blocked_count"] == 2
    assert len(iss["blocked"]) == 2
    intended = {(b["temp_no"], b["slot_no"]): b for b in iss["blocked"]}
    assert set(intended) == {("X0", "Q1"), ("X1", "Q0")}
    for block in iss["blocked"]:
        assert block["reason"] == "both_occupied"
        blocker_ids = {t["id"] for t in block["blocking_tags"]}
        assert blocker_ids == {tags["X0"]["id"], tags["X1"]["id"]}
        # Every named blocker is in the same response's 待揭列表.
        assert blocker_ids <= pending_ids
    assert "待揭" in iss["message"] or "占用" in iss["message"]

    # Nothing was issued in the database either.
    detail = client.get(f"/batches/{bid}").json()
    assert {t["status"] for t in detail["tags"]} == {"pending"}


def test_issue_after_one_reveal_still_waits_for_remaining_blocker(
    client: TestClient,
) -> None:
    bid, tags = _crossed_batch(client)
    # Reveal the old X0->Q0 tag: frees X0 and Q0, but the remaining X1->Q1
    # pending tag still occupies X1 and Q1, i.e. both sides of the crossed
    # new matching.
    r = client.post(f"/tags/{tags['X0']['id']}/reveal", json={"confirm": True})
    assert r.status_code == 200, r.text

    iss = client.post(f"/batches/{bid}/issue").json()
    assert iss["newly_issued"] == []
    assert {t["id"] for t in iss["pending"]} == {tags["X1"]["id"]}
    assert iss["blocked_count"] == 2
    for block in iss["blocked"]:
        assert {t["id"] for t in block["blocking_tags"]} == {tags["X1"]["id"]}


def test_issue_after_all_revealed_replenishes_free_pairs_same_call(
    client: TestClient,
) -> None:
    bid, tags = _crossed_batch(client)
    for key in ("X0", "X1"):
        r = client.post(f"/tags/{tags[key]['id']}/reveal", json={"confirm": True})
        assert r.status_code == 200, r.text

    # The handling AFTER the reveals must issue every still-forced pair whose
    # piece and slot are both empty — in this very call.
    iss = client.post(f"/batches/{bid}/issue")
    assert iss.status_code == 200, iss.text
    payload = iss.json()
    assert payload["pending"] == []
    new_pairs = {(t["temp_no"], t["slot_no"]) for t in payload["newly_issued"]}
    assert new_pairs == {("X0", "Q1"), ("X1", "Q0")}
    assert all(t["status"] == "issued" for t in payload["newly_issued"])

    # New tags keep occupying their piece/slot: a repeat issue creates nothing.
    again = client.post(f"/batches/{bid}/issue").json()
    assert again["newly_issued"] == []
    assert {(t["temp_no"], t["slot_no"]) for t in again["issued"]} == {
        ("X0", "Q1"),
        ("X1", "Q0"),
    }

    detail = client.get(f"/batches/{bid}").json()
    by_key = _tags_by_temp(client, bid)
    # X0/X1 now each have an old revealed tag plus a fresh issued tag.
    x0_tags = [t for t in detail["tags"] if t["temp_no"] == "X0"]
    x1_tags = [t for t in detail["tags"] if t["temp_no"] == "X1"]
    assert {(t["status"], t["slot_no"]) for t in x0_tags} == {
        ("revealed", "Q0"),
        ("issued", "Q1"),
    }
    assert {(t["status"], t["slot_no"]) for t in x1_tags} == {
        ("revealed", "Q1"),
        ("issued", "Q0"),
    }
    active = [t for t in detail["tags"] if t["status"] in ("issued", "pending")]
    assert len({t["piece_id"] for t in active}) == len(active)
    assert len({t["slot_id"] for t in active}) == len(active)
    assert by_key  # keep helper used


def test_demo_batches_are_listed_in_openapi(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/demo/interleaving" in paths
    assert "/demo/batches" in paths
    assert client.get("/docs").status_code == 200


# --------------------------------------------------------------------------- #
# Interleaved issue vs reveal stress (the exact operational scenario)
# --------------------------------------------------------------------------- #


def test_repeated_issue_reveal_interleavings_stay_consistent(
    client: TestClient,
) -> None:
    """Race ``issue`` against revealing the T-01 old tag on the demo batch.

    The demo batch after restoring T-02's measurement has two pending tags
    (T-01->P-A, T-02->P-B) while the evidence again forces exactly those
    pairings.  Depending on lock ordering the raced issue either reports both
    blockers (reveal still pending at its decision) or issues the freed T-01
    tag in the same call (reveal committed first).  Both outcomes must be
    internally consistent and the batch must reconcile to the correct state.
    """
    rounds = 12
    for round_no in range(rounds):
        created = client.post("/demo/batches")
        assert created.status_code == 201, created.text
        body = created.json()
        bid = body["batch"]["id"]
        t02 = next(t for t in body["tags"] if t["temp_no"] == "T-02")
        # Make T-01/T-02 interchangeable -> both original tags demote pending.
        r = client.patch(
            f"/batches/{bid}/pieces/{t02['piece_id']}", json={"length_b": 101}
        )
        assert r.status_code == 200, r.text
        # Restore the unique evidence: forced pairings are again T-01->P-A,
        # T-02->P-B, but the two old tags remain pending and reserving.
        r = client.patch(
            f"/batches/{bid}/pieces/{t02['piece_id']}", json={"length_b": 102}
        )
        assert r.status_code == 200, r.text
        tags = _tags_by_temp(client, bid)
        old_t01 = tags["T-01"]
        old_t02 = tags["T-02"]
        assert old_t01["status"] == "pending" and old_t02["status"] == "pending"

        barrier = threading.Barrier(2)
        outcomes: dict[str, tuple[int, dict]] = {}

        def run_issue() -> None:
            barrier.wait()
            resp = client.post(f"/batches/{bid}/issue")
            outcomes["issue"] = (resp.status_code, resp.json())

        def run_reveal_t01() -> None:
            barrier.wait()
            resp = client.post(
                f"/tags/{old_t01['id']}/reveal", json={"confirm": True}
            )
            outcomes["reveal"] = (resp.status_code, resp.json())

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda fn: fn(), [run_issue, run_reveal_t01]))

        assert outcomes["issue"][0] == 200, outcomes["issue"]
        # The single reveal call in this round always wins its own tag.
        assert outcomes["reveal"][0] == 200, outcomes["reveal"]
        iss = outcomes["issue"][1]

        # --- The issue response must be one coherent handling ------------- #
        pending_ids = {t["id"] for t in iss["pending"]}
        issued_ids = {t["id"] for t in iss["issued"]}
        newly_ids = {t["id"] for t in iss["newly_issued"]}
        assert newly_ids <= issued_ids
        assert newly_ids.isdisjoint(pending_ids)
        for block in iss["blocked"]:
            for blocker in block["blocking_tags"]:
                assert blocker["id"] in pending_ids
        assert iss["blocked_count"] == len(iss["blocked"])
        # If the raced pass already saw T-01's reveal, it may have issued the
        # fresh T-01 tag; otherwise T-01's old tag must be among its blockers.
        t01_new = [t for t in iss["newly_issued"] if t["temp_no"] == "T-01"]
        t01_blocked = [
            b for b in iss["blocked"] if b["temp_no"] == "T-01"
        ]
        assert bool(t01_new) != bool(t01_blocked), iss
        # T-02's old pending tag is never revealed in this race, so it must
        # still block T-02 in the raced response.
        assert any(
            bt["id"] == old_t02["id"]
            for b in iss["blocked"]
            for bt in b["blocking_tags"]
        )

        # --- Reconcile the batch to the stable end state ------------------ #
        detail = client.get(f"/batches/{bid}").json()
        t02_now = next(t for t in detail["tags"] if t["id"] == old_t02["id"])
        if t02_now["status"] == "pending":
            rr = client.post(
                f"/tags/{old_t02['id']}/reveal", json={"confirm": True}
            )
            assert rr.status_code == 200, rr.text
        t01_now = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                       if t["id"] == old_t01["id"])
        assert t01_now["status"] == "revealed"

        drain = client.post(f"/batches/{bid}/issue").json()
        stable = client.post(f"/batches/{bid}/issue").json()
        assert stable["newly_issued"] == []

        final = client.get(f"/batches/{bid}").json()
        active = [t for t in final["tags"] if t["status"] in ("issued", "pending")]
        assert len({t["piece_id"] for t in active}) == len(active)
        assert len({t["slot_id"] for t in active}) == len(active)
        live_pairs = {(t["temp_no"], t["slot_no"]) for t in active}
        assert ("T-01", "P-A") in live_pairs
        assert ("T-02", "P-B") in live_pairs
        assert ("T-03", "P-C") in live_pairs
        assert ("T-04", "P-D") in live_pairs
        # Every old tag of the two demoted pairs is revealed; no pending left.
        assert final["batch"]["pending_count"] == 0
        assert final["batch"]["issued_count"] == 4
