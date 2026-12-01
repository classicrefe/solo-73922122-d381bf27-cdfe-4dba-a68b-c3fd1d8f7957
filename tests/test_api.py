"""HTTP-level tests: draft lifecycle, invalidation, confirmation, concurrency."""
import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app import db
from app.main import app


@pytest.fixture()
async def client(tmp_path, monkeypatch):
    path = str(tmp_path / "kiln.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


PIECE = {
    "name": "青瓷茶碗",
    "kiln_slots": 1,
    "weight_g": 300,
    "curve": "还原 9h",
    "glaze_group": "青釉组",
    "due_date": "2026-12-10",
}
FIRING = {
    "unload_date": "2026-12-05",
    "lower_slots": 2,
    "lower_load_g": 1000,
    "upper_slots": 2,
    "upper_load_g": 1000,
}


async def add_piece(c, revision, **overrides):
    body = {**PIECE, **overrides, "expected_revision": revision}
    r = await c.post("/api/pieces", json=body)
    assert r.status_code == 200, r.text
    return r.json()["revision"]


async def add_firing(c, revision, **overrides):
    body = {**FIRING, **overrides, "expected_revision": revision}
    r = await c.post("/api/firings", json=body)
    assert r.status_code == 200, r.text
    return r.json()["revision"]


async def make_draft(c, revision):
    r = await c.post("/api/plans", json={"expected_revision": revision})
    assert r.status_code == 200, r.text
    data = r.json()
    return data["plan_id"], data["revision"]


async def test_full_flow_plan_confirm_locks(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_piece(c, rev, name="青瓷盖罐", weight_g=500)
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)
    confirm = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert confirm.status_code == 200, confirm.text
    locked = confirm.json()
    assert len(locked["locked_pieces"]) == 2
    assert len(locked["locked_firings"]) == 1
    assert locked["revision"] > rev

    state = (await c.get("/api/state")).json()
    assert state["pieces"] == []
    assert state["firings"] == []
    assert len(state["locked_pieces"]) == 2
    assert len(state["locked_firings"]) == 1
    assert state["confirmed"][0]["id"] == plan_id



async def test_stale_draft_cannot_be_confirmed_after_edit(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)

    # Someone edits a piece before confirmation.
    rev2 = await add_firing(c, rev, unload_date="2026-12-07")

    r = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev2}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "stale_draft"

    state = (await c.get("/api/state")).json()
    assert state["draft"] is None
    assert state["locked_pieces"] == []



async def test_edit_back_to_original_still_invalidates(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)

    piece = (await c.get("/api/state")).json()["pieces"][0]
    # Change and restore the same value: two separate edits.
    revised = await c.put(
        f"/api/pieces/{piece['id']}",
        json={**PIECE, "weight_g": 999, "expected_revision": rev},
    )
    rev = revised.json()["revision"]
    restored = await c.put(
        f"/api/pieces/{piece['id']}",
        json={**PIECE, "weight_g": 300, "expected_revision": rev},
    )
    rev = restored.json()["revision"]

    r = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "stale_draft"
    state = (await c.get("/api/state")).json()
    assert state["draft"] is None

    # Replanning produces a fresh, confirmable draft using the same data.
    new_id, rev = await make_draft(c, rev)
    assert new_id != plan_id
    ok = await c.post(
        f"/api/plans/{new_id}/confirm", json={"expected_revision": rev}
    )
    assert ok.status_code == 200, ok.text



async def test_confirm_rejects_non_current_draft(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_firing(c, rev)
    first_id, rev = await make_draft(c, rev)
    second_id, rev = await make_draft(c, rev)

    old = await c.post(
        f"/api/plans/{first_id}/confirm", json={"expected_revision": rev}
    )
    assert old.status_code == 409
    assert old.json()["code"] == "stale_draft"

    ok = await c.post(
        f"/api/plans/{second_id}/confirm", json={"expected_revision": rev}
    )
    assert ok.status_code == 200



async def test_double_confirm_is_rejected(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)
    first = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert first.status_code == 200
    again = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert again.status_code == 409



async def test_stale_revision_edit_is_rejected(client):
    c = client
    rev = await add_piece(c, 0)  # rev now 1
    # Browser B still thinks revision is 0.
    stale = await c.post(
        "/api/pieces", json={**PIECE, "expected_revision": 0}
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "revision_conflict"
    state = (await c.get("/api/state")).json()
    assert len(state["pieces"]) == 1  # nothing partial applied



async def test_caps_enforced(client):
    c = client
    rev = 0
    for i in range(8):
        rev = await add_piece(c, rev, name=f"作品{i}")
    ninth = await c.post(
        "/api/pieces", json={**PIECE, "expected_revision": rev}
    )
    assert ninth.status_code == 400
    assert ninth.json()["code"] == "piece_limit"

    rev = (await c.get("/api/state")).json()["revision"]
    for i in range(3):
        rev = await add_firing(c, rev)
    fourth = await c.post(
        "/api/firings", json={**FIRING, "expected_revision": rev}
    )
    assert fourth.status_code == 400
    assert fourth.json()["code"] == "firing_limit"



async def test_deleting_frees_seq_and_invalidates_draft(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_piece(c, rev, name="第二件")
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)

    pieces = (await c.get("/api/state")).json()["pieces"]
    r = await c.delete(
        f"/api/pieces/{pieces[0]['id']}?expected_revision={rev}"
    )
    assert r.status_code == 200
    rev = r.json()["revision"]

    confirm = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert confirm.status_code == 409
    state = (await c.get("/api/state")).json()
    assert state["draft"] is None

    # Capacity is free again.
    rev = await add_piece(c, rev, name="补位")
    assert len((await c.get("/api/state")).json()["pieces"]) == 2



async def test_homogeneity_and_due_date_via_http(client):
    c = client
    rev = 0
    rev = await add_piece(c, rev, curve="氧化 8h", glaze_group="灰釉组")
    rev = await add_piece(
        c, rev, name="晚交期", due_date="2026-12-20",
        curve="氧化 8h", glaze_group="灰釉组",
    )
    rev = await add_firing(c, rev)  # unload 12-05
    plan_id, rev = await make_draft(c, rev)
    plan = (await c.get(f"/api/plans/{plan_id}")).json()
    # Both fit one firing: same curve/glaze, both due after unload.
    assert plan["summary"]["pieces_scheduled"] == 2
    fr = plan["firings"][0]
    all_pieces = fr["lower"]["pieces"] + fr["upper"]["pieces"]
    assert {p["curve"] for p in all_pieces} == {"氧化 8h"}
    assert {p["glaze_group"] for p in all_pieces} == {"灰釉组"}
    for p in plan["scheduled"]:
        assert p["unload_date"] <= p["due_date"]



async def test_concurrent_confirms_only_one_wins(client):
    """Two browsers confirm the same current draft simultaneously."""
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)

    results = await asyncio.gather(
        c.post(f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}),
        c.post(f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}),
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409], [r.text for r in results]

    state = (await c.get("/api/state")).json()
    # Locked exactly once: one piece, one firing, no duplicates.
    assert len(state["locked_pieces"]) == 1
    assert len(state["locked_firings"]) == 1
    assert len(state["confirmed"]) == 1



async def test_concurrent_edit_and_confirm_leave_no_partial_state(client):
    """An edit racing a confirmation: either the edit lands (confirm is stale)
    or the confirm lands (edit sees a new revision) — never a half-applied set."""
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_piece(c, rev, name="第二件")
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)

    results = await asyncio.gather(
        c.post(f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}),
        c.put(
            "/api/firings/1",
            json={**FIRING, "upper_slots": 1, "expected_revision": rev},
        ),
    )
    confirm_res, edit_res = results

    state = (await c.get("/api/state")).json()
    total_pieces = len(state["pieces"]) + len(state["locked_pieces"])
    total_firings = len(state["firings"]) + len(state["locked_firings"])
    assert total_pieces == 2
    assert total_firings == 1

    if confirm_res.status_code == 200:
        # Edit lost the race: it must have been rejected and not applied.
        assert edit_res.status_code == 409
        assert len(state["locked_pieces"]) == 2
        assert state["firings"] == []
        assert len(state["confirmed"]) == 1
    else:
        # Confirm lost the race to the edit.
        assert confirm_res.status_code == 409
        assert confirm_res.json()["code"] in {"stale_draft", "revision_conflict"}
        assert edit_res.status_code == 200
        assert state["locked_firings"] == []
        assert state["draft"] is None



async def test_confirm_rolls_back_entirely_on_missing_target(client):
    """If a piece scheduled in the draft vanishes, no lock is applied at all."""
    c = client
    rev = 0
    rev = await add_piece(c, rev)
    rev = await add_piece(c, rev, name="第二件")
    rev = await add_firing(c, rev)
    plan_id, rev = await make_draft(c, rev)

    # Delete one scheduled piece directly (bypassing revision bump): this
    # simulates external DB tampering the transaction must still catch.
    conn = db.connect(db.DB_PATH)
    conn.execute("DELETE FROM pieces WHERE id = 1")
    conn.close()

    r = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "stale_draft"
    state = (await c.get("/api/state")).json()
    assert state["locked_pieces"] == []
    assert state["locked_firings"] == []
    assert state["confirmed"] == []

