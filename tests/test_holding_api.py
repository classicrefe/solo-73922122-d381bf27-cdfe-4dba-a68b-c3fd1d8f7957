"""保温签单 HTTP 测试：录入、合格段、签字、补记停电、复签、回滚与并发。"""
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

SPEC = {"temp_min": 1180, "temp_max": 1220, "min_hold_seconds": 60}


async def confirm_one_firing(c):
    """造一件作品 + 一个炉次并确认，返回 (firing_id, revision)。"""
    rev = 0
    r = await c.post("/api/pieces", json={**PIECE, "expected_revision": rev})
    rev = r.json()["revision"]
    r = await c.post("/api/firings", json={**FIRING, "expected_revision": rev})
    rev = r.json()["revision"]
    r = await c.post("/api/plans", json={"expected_revision": rev})
    plan_id = r.json()["plan_id"]
    rev = r.json()["revision"]
    r = await c.post(
        f"/api/plans/{plan_id}/confirm", json={"expected_revision": rev}
    )
    assert r.status_code == 200, r.text
    rev = r.json()["revision"]
    firing_id = (await c.get("/api/state")).json()["locked_firings"][0]["id"]
    return firing_id, rev


# 1200 度平台：每 10 秒一条，覆盖 0..120 秒。
PLATFORM_READINGS = [{"t_sec": t, "temp_c": 1200} for t in range(0, 121, 10)]


async def test_full_holding_flow_sign_and_view_after_refresh(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)

    # 未确认的炉次不能录保温（这里炉次已确认，先校验 404/409 路径）。
    missing = await c.get("/api/firings/999/holding")
    assert missing.status_code == 404

    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    assert r.status_code == 200, r.text
    rev = r.json()["revision"]

    r = await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": PLATFORM_READINGS, "expected_revision": rev},
    )
    assert r.status_code == 200, r.text
    rev = r.json()["revision"]
    holding = r.json()["holding"]
    assert len(holding["readings"]) == 13
    # 0..120 连续达标，合并为一个 [0, 121) 段，长 121 秒。
    assert holding["segments"] == [
        {"start_sec": 0, "end_sec": 121, "duration_sec": 121}
    ]

    # 选段签字：提交时服务端按最新数据全段复核。
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 10, "end_sec": 90, "expected_revision": rev},
    )
    assert r.status_code == 200, r.text
    rev = r.json()["revision"]
    signoff_id = r.json()["signoff_id"]
    latest = r.json()["holding"]["latest_signoff"]
    assert latest["id"] == signoff_id
    assert latest["status"] == "signed"
    assert (latest["start_sec"], latest["end_sec"]) == (10, 90)

    # 刷新（重新拉 state）：已确认炉次旁仍显示最近签字及状态。
    state = (await c.get("/api/state")).json()
    summary = state["holding"][str(firing_id)]
    assert summary["latest_signoff"]["status"] == "signed"
    assert summary["latest_signoff"]["start_sec"] == 10
    assert summary["reading_count"] == 13

    detail = (await c.get(f"/api/firings/{firing_id}/holding")).json()
    assert detail["latest_signoff"]["id"] == signoff_id


async def test_signing_unqualified_segment_is_rejected(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": PLATFORM_READINGS, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]

    # 时长不足最短 60 秒。
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 0, "end_sec": 30, "expected_revision": rev},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "segment_not_qualified"

    # 越过测温覆盖范围（121 秒之后是缺测）。
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 0, "end_sec": 200, "expected_revision": rev},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "segment_not_qualified"


async def test_backfilled_outage_moves_signed_to_resign_required(client):
    """自测重点：交班补记漏记停电 → 原签时段转待复签，原时段保留。"""
    c = client
    firing_id, rev = await confirm_one_firing(c)
    await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": PLATFORM_READINGS, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 0, "end_sec": 90, "expected_revision": rev},
    )
    assert r.status_code == 200
    rev = r.json()["revision"]
    original_id = r.json()["signoff_id"]

    # 交班发现 [30, 45) 的停电漏记了，补录。
    r = await c.put(
        f"/api/firings/{firing_id}/holding/outages",
        json={
            "outages": [{"start_sec": 30, "end_sec": 45}],
            "expected_revision": rev,
        },
    )
    assert r.status_code == 200, r.text
    holding = r.json()["holding"]
    latest = holding["latest_signoff"]
    assert latest["id"] == original_id          # 原记录还在
    assert latest["status"] == "resign_required"
    assert (latest["start_sec"], latest["end_sec"]) == (0, 90)  # 原时段保留
    # 停电 [30, 45) 把平台切开：前段只剩 30 秒（不足最短 60 秒，被滤掉），
    # 后段 [45, 121) 长 76 秒仍合格。
    starts_ends = [(s["start_sec"], s["end_sec"]) for s in holding["segments"]]
    assert starts_ends == [(45, 121)]

    # 把最短秒数降到 20，即可看到停电（含起点不含终点）切出的两段。
    rev2 = r.json()["revision"]
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={
            **SPEC,
            "min_hold_seconds": 20,
            "expected_revision": rev2,
        },
    )
    assert r.status_code == 200
    assert [(s["start_sec"], s["end_sec"]) for s in r.json()["holding"]["segments"]] == [
        (0, 30),
        (45, 121),
    ]
    # 恢复工艺要求，继续复签流程。
    rev2 = r.json()["revision"]
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev2},
    )
    assert r.status_code == 200

    # 即便恢复达标/另有合格段，待复签也不会自动消失。
    state = (await c.get("/api/state")).json()
    assert state["holding"][str(firing_id)]["latest_signoff"]["status"] == \
        "resign_required"

    # 必须重新签字：签一段当前合格的时段，旧单归档，新单为已签字。
    rev = r.json()["revision"]
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 45, "end_sec": 110, "expected_revision": rev},
    )
    assert r.status_code == 200, r.text
    holding = r.json()["holding"]
    assert holding["latest_signoff"]["status"] == "signed"
    assert holding["latest_signoff"]["id"] != original_id
    history = holding["signoffs"]
    old = next(s for s in history if s["id"] == original_id)
    assert old["status"] == "superseded"
    assert (old["start_sec"], old["end_sec"]) == (0, 90)


async def test_spec_change_also_triggers_resign_required(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": PLATFORM_READINGS, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 0, "end_sec": 90, "expected_revision": rev},
    )
    rev = r.json()["revision"]

    # 收紧温度上限到 1190：1200 度平台全部超标，原签时段不再达标。
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={
            "temp_min": 1180,
            "temp_max": 1190,
            "min_hold_seconds": 60,
            "expected_revision": rev,
        },
    )
    assert r.status_code == 200
    latest = r.json()["holding"]["latest_signoff"]
    assert latest["status"] == "resign_required"
    assert r.json()["holding"]["segments"] == []

    # 放宽回来后也不会自动恢复，仍须重新签字。
    rev = r.json()["revision"]
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    assert r.status_code == 200
    assert r.json()["holding"]["latest_signoff"]["status"] == "resign_required"
    assert r.json()["holding"]["segments"], "恢复后应有合格段"


async def test_failed_correction_rolls_back_keeping_records(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": PLATFORM_READINGS, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]

    # 时刻重复：整笔拒绝，旧记录照旧。
    r = await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={
            "readings": [
                {"t_sec": 0, "temp_c": 1200},
                {"t_sec": 0, "temp_c": 1210},
            ],
            "expected_revision": rev,
        },
    )
    assert r.status_code == 422
    detail = (await c.get(f"/api/firings/{firing_id}/holding")).json()
    assert len(detail["readings"]) == 13  # 旧 13 条原样保留

    # 停电重叠：拒绝。
    r = await c.put(
        f"/api/firings/{firing_id}/holding/outages",
        json={
            "outages": [
                {"start_sec": 10, "end_sec": 20},
                {"start_sec": 15, "end_sec": 25},
            ],
            "expected_revision": rev,
        },
    )
    assert r.status_code == 422

    # 温度下限高于上限：拒绝。
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={
            "temp_min": 1300,
            "temp_max": 1200,
            "min_hold_seconds": 60,
            "expected_revision": rev,
        },
    )
    assert r.status_code == 422

    # 版本过期：整笔回滚，资料未变。
    stale = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev - 1},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "revision_conflict"


async def test_reading_cap_enforced(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = r.json()["revision"]
    too_many = [{"t_sec": i, "temp_c": 1200} for i in range(201)]
    r = await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": too_many, "expected_revision": rev},
    )
    assert r.status_code == 422


async def test_holding_requires_confirmed_firing(client):
    c = client
    # 只录炉次不确认。
    r = await c.post("/api/firings", json={**FIRING, "expected_revision": 0})
    assert r.status_code == 200
    rev = r.json()["revision"]
    firing_id = (await c.get("/api/state")).json()["firings"][0]["id"]
    r = await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "firing_not_confirmed"


async def test_sign_without_spec_rejected(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 0, "end_sec": 90, "expected_revision": rev},
    )
    assert r.status_code == 400
    assert r.json()["code"] == "holding_spec_missing"


async def test_concurrent_signs_only_one_active(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": PLATFORM_READINGS, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]

    results = await asyncio.gather(
        c.post(
            f"/api/firings/{firing_id}/holding/sign",
            json={"start_sec": 0, "end_sec": 70, "expected_revision": rev},
        ),
        c.post(
            f"/api/firings/{firing_id}/holding/sign",
            json={"start_sec": 10, "end_sec": 80, "expected_revision": rev},
        ),
    )
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409], [r.text for r in results]

    detail = (await c.get(f"/api/firings/{firing_id}/holding")).json()
    active = [s for s in detail["signoffs"] if s["active"]]
    assert len(active) == 1
    assert active[0]["status"] == "signed"


async def test_gap_over_60s_blocks_signature_across_gap(client):
    c = client
    firing_id, rev = await confirm_one_firing(c)
    await c.put(
        f"/api/firings/{firing_id}/holding/spec",
        json={**SPEC, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    # 两条达标读数相隔 61 秒：中间缺测，不能签跨越二者的时段。
    readings = [{"t_sec": 0, "temp_c": 1200}, {"t_sec": 61, "temp_c": 1200}]
    await c.put(
        f"/api/firings/{firing_id}/holding/readings",
        json={"readings": readings, "expected_revision": rev},
    )
    rev = (await c.get("/api/state")).json()["revision"]
    r = await c.post(
        f"/api/firings/{firing_id}/holding/sign",
        json={"start_sec": 0, "end_sec": 62, "expected_revision": rev},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "segment_not_qualified"
