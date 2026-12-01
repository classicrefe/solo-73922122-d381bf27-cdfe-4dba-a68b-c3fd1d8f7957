"""装窑排单 Web 应用：待烧作品/可用炉次的增删改、分层排单生成、确认锁定。"""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from . import db
from .holding import find_holding_segments, segment_qualifies
from .planner import Firing, Piece, build_plan

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

MAX_PIECES = 8
MAX_FIRINGS = 3
MAX_HOLDING_READINGS = 200
MAX_HOLDING_OUTAGES = 1000
# 时刻以开烧后整秒计，给一个远大于真实烧成时长的安全上限即可。
MAX_SEC = 1_000_000_000
MAX_TEMP_C = 100_000


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="陶瓷工作室装窑排单", lifespan=lifespan)


# --------------------------------------------------------------------------
# Request models / validation
# --------------------------------------------------------------------------
class PieceIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    kiln_slots: Annotated[int, Field(ge=1, le=64)]
    weight_g: Annotated[int, Field(ge=1, le=200_000)]
    curve: str = Field(min_length=1, max_length=40)
    glaze_group: str = Field(min_length=1, max_length=40)
    due_date: date

    @field_validator("name", "curve", "glaze_group")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value


class FiringIn(BaseModel):
    unload_date: date
    lower_slots: Annotated[int, Field(ge=0, le=64)]
    lower_load_g: Annotated[int, Field(ge=0, le=1_000_000)]
    upper_slots: Annotated[int, Field(ge=0, le=64)]
    upper_load_g: Annotated[int, Field(ge=0, le=1_000_000)]

class ExpectedRevision(BaseModel):
    expected_revision: Annotated[int, Field(ge=0)]


class Mutation(PieceIn, ExpectedRevision):
    pass


class FiringMutation(FiringIn, ExpectedRevision):
    pass


class ConfirmIn(BaseModel):
    expected_revision: Annotated[int, Field(ge=0)]


class HoldingSpecIn(BaseModel):
    temp_min: Annotated[int, Field(ge=-MAX_TEMP_C, le=MAX_TEMP_C)]
    temp_max: Annotated[int, Field(ge=-MAX_TEMP_C, le=MAX_TEMP_C)]
    min_hold_seconds: Annotated[int, Field(ge=1, le=MAX_SEC)]
    expected_revision: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _check_bounds(self):
        if self.temp_min > self.temp_max:
            raise ValueError("温度下限不能高于上限")
        return self


class ReadingIn(BaseModel):
    t_sec: Annotated[int, Field(ge=0, le=MAX_SEC)]
    temp_c: Annotated[int, Field(ge=-MAX_TEMP_C, le=MAX_TEMP_C)]


class HoldingReadingsIn(BaseModel):
    readings: list[ReadingIn] = Field(max_length=MAX_HOLDING_READINGS)
    expected_revision: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _check_unique_time(self):
        times = [r.t_sec for r in self.readings]
        if len(times) != len(set(times)):
            raise ValueError("测温记录的时刻不能重复")
        return self


class OutageIn(BaseModel):
    start_sec: Annotated[int, Field(ge=0, le=MAX_SEC)]
    end_sec: Annotated[int, Field(ge=0, le=MAX_SEC + 1)]

    @model_validator(mode="after")
    def _check_span(self):
        if self.end_sec <= self.start_sec:
            raise ValueError("停电区间必须含起点、不含终点，终点须严格晚于起点")
        return self


class HoldingOutagesIn(BaseModel):
    outages: list[OutageIn] = Field(max_length=MAX_HOLDING_OUTAGES)
    expected_revision: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _check_non_overlap(self):
        ordered = sorted(self.outages, key=lambda o: o.start_sec)
        for prev, cur in zip(ordered, ordered[1:]):
            # 首尾相接（prev.end == cur.start）允许：各自仍是含起点不含终点。
            if cur.start_sec < prev.end_sec:
                raise ValueError("停电区间不能相互重叠")
        return self


class SignoffIn(BaseModel):
    start_sec: Annotated[int, Field(ge=0, le=MAX_SEC)]
    end_sec: Annotated[int, Field(ge=1, le=MAX_SEC + 1)]
    expected_revision: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _check_span(self):
        if self.end_sec <= self.start_sec:
            raise ValueError("保温时段必须含起点、不含终点，终点须严格晚于起点")
        return self


# --------------------------------------------------------------------------
# Database plumbing
# --------------------------------------------------------------------------
def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


class ApiError(Exception):
    """Aborts a request; raised inside a write transaction to force ROLLBACK."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@app.exception_handler(ApiError)
async def api_error_handler(_request: Request, exc: ApiError):
    return JSONResponse(
        status_code=exc.status, content={"detail": exc.message, "code": exc.code}
    )


@app.exception_handler(sqlite3.OperationalError)
async def sqlite_busy_handler(_request: Request, exc: sqlite3.OperationalError):
    # A timed-out BEGIN IMMEDIATE rolled back; nothing partial was written.
    return JSONResponse(
        status_code=503,
        content={"detail": "数据库正忙，本次操作已完整回滚，请稍后重试", "code": "db_busy"},
    )


# --------------------------------------------------------------------------
# Serialization helpers
# --------------------------------------------------------------------------
def _piece_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "seq": row["seq"],
        "name": row["name"],
        "kiln_slots": row["kiln_slots"],
        "weight_g": row["weight_g"],
        "curve": row["curve"],
        "glaze_group": row["glaze_group"],
        "due_date": row["due_date"],
        "locked": bool(row["locked"]),
        "locked_plan_id": row["locked_plan_id"],
    }


def _firing_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "seq": row["seq"],
        "unload_date": row["unload_date"],
        "lower_slots": row["lower_slots"],
        "lower_load_g": row["lower_load_g"],
        "upper_slots": row["upper_slots"],
        "upper_load_g": row["upper_load_g"],
        "locked": bool(row["locked"]),
        "locked_plan_id": row["locked_plan_id"],
    }


def _holding_summary(conn: sqlite3.Connection, firing_id: int) -> dict[str, Any]:
    """已确认炉次旁的保温签单摘要（刷新后照常可见）。"""
    spec = conn.execute(
        "SELECT temp_min, temp_max, min_hold_seconds FROM holding_specs"
        " WHERE firing_id = ?",
        (firing_id,),
    ).fetchone()
    latest = conn.execute(
        "SELECT * FROM holding_signoffs WHERE firing_id = ? ORDER BY id DESC LIMIT 1",
        (firing_id,),
    ).fetchone()
    reading_count = conn.execute(
        "SELECT COUNT(*) AS c FROM holding_readings WHERE firing_id = ?",
        (firing_id,),
    ).fetchone()["c"]
    outage_count = conn.execute(
        "SELECT COUNT(*) AS c FROM holding_outages WHERE firing_id = ?",
        (firing_id,),
    ).fetchone()["c"]
    return {
        "has_spec": spec is not None,
        "spec": (
            {
                "temp_min": spec["temp_min"],
                "temp_max": spec["temp_max"],
                "min_hold_seconds": spec["min_hold_seconds"],
            }
            if spec
            else None
        ),
        "reading_count": reading_count,
        "outage_count": outage_count,
        "latest_signoff": _signoff_row(latest) if latest else None,
    }


def _plan_row(row: sqlite3.Row) -> dict[str, Any]:
    payload = json.loads(row["payload"])
    payload["id"] = row["id"]
    payload["status"] = row["status"]
    payload["source_revision"] = row["source_revision"]
    payload["created_at"] = row["created_at"]
    payload["confirmed_at"] = row["confirmed_at"]
    return payload


def _active_pieces(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM pieces WHERE locked = 0 ORDER BY seq, id"
    ).fetchall()


def _active_firings(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM firings WHERE locked = 0 ORDER BY seq, id"
    ).fetchall()


def _require_revision(conn: sqlite3.Connection, expected: int) -> None:
    current = db.get_revision(conn)
    if expected != current:
        raise ApiError(
            409,
            "revision_conflict",
            f"资料已被其他操作更新（当前版本 {current}，你的版本 {expected}）。"
            "本次修改未写入，请刷新后重试。",
        )


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT MAX(seq) AS m FROM {table}").fetchone()
    highest = row["m"] or 0
    for candidate in range(1, highest + 2):
        if not conn.execute(
            f"SELECT 1 FROM {table} WHERE seq = ?", (candidate,)
        ).fetchone():
            return candidate
    return highest + 1


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
@app.get("/api/state")
def state(conn: sqlite3.Connection = Depends(get_conn)):
    revision = db.get_revision(conn)
    pieces = _active_pieces(conn)
    firings = _active_firings(conn)
    locked_pieces = conn.execute(
        "SELECT * FROM pieces WHERE locked = 1 ORDER BY locked_plan_id, seq"
    ).fetchall()
    locked_firings = conn.execute(
        "SELECT * FROM firings WHERE locked = 1 ORDER BY locked_plan_id, seq"
    ).fetchall()
    holding = {
        row["id"]: _holding_summary(conn, row["id"]) for row in locked_firings
    }
    draft_row = conn.execute(
        "SELECT * FROM plans WHERE status = 'draft' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    confirmed = conn.execute(
        "SELECT * FROM plans WHERE status = 'confirmed' ORDER BY id DESC LIMIT 100"
    ).fetchall()
    return {
        "revision": revision,
        "limits": {
            "pieces": MAX_PIECES,
            "firings": MAX_FIRINGS,
            "holding_readings": MAX_HOLDING_READINGS,
        },
        "pieces": [_piece_row(r) for r in pieces],
        "firings": [_firing_row(r) for r in firings],
        "locked_pieces": [_piece_row(r) for r in locked_pieces],
        "locked_firings": [_firing_row(r) for r in locked_firings],
        "holding": holding,
        "draft": _plan_row(draft_row) if draft_row else None,
        "confirmed": [_plan_row(r) for r in confirmed],
    }


# --------------------------------------------------------------------------
# Piece CRUD
# --------------------------------------------------------------------------
@app.post("/api/pieces")
def create_piece(body: Mutation, conn: sqlite3.Connection = Depends(get_conn)):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        count = tx.execute("SELECT COUNT(*) AS c FROM pieces WHERE locked = 0").fetchone()["c"]
        if count >= MAX_PIECES:
            raise ApiError(400, "piece_limit", f"待烧作品最多 {MAX_PIECES} 件")
        seq = _next_seq(tx, "pieces")
        tx.execute(
            """INSERT INTO pieces(name, seq, kiln_slots, weight_g, curve, glaze_group, due_date)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                body.name,
                seq,
                body.kiln_slots,
                body.weight_g,
                body.curve,
                body.glaze_group,
                body.due_date.isoformat(),
            ),
        )
        db.invalidate_open_plans(tx)
        revision = db.bump_revision(tx)
    return {"revision": revision}


@app.put("/api/pieces/{piece_id}")
def update_piece(
    piece_id: int, body: Mutation, conn: sqlite3.Connection = Depends(get_conn)
):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        row = tx.execute("SELECT * FROM pieces WHERE id = ?", (piece_id,)).fetchone()
        if row is None:
            raise ApiError(404, "piece_missing", "作品不存在")
        if row["locked"]:
            raise ApiError(409, "piece_locked", "作品已随确认的排单锁定，不能修改")
        tx.execute(
            """UPDATE pieces SET name=?, kiln_slots=?, weight_g=?, curve=?,
                      glaze_group=?, due_date=?, updated_at=datetime('now')
               WHERE id = ?""",
            (
                body.name,
                body.kiln_slots,
                body.weight_g,
                body.curve,
                body.glaze_group,
                body.due_date.isoformat(),
                piece_id,
            ),
        )
        # Even editing back to the previous value invalidates the draft.
        db.invalidate_open_plans(tx)
        revision = db.bump_revision(tx)
    return {"revision": revision}


@app.delete("/api/pieces/{piece_id}")
def delete_piece(
    piece_id: int, expected_revision: int, conn: sqlite3.Connection = Depends(get_conn)
):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, expected_revision)
        row = tx.execute("SELECT * FROM pieces WHERE id = ?", (piece_id,)).fetchone()
        if row is None:
            raise ApiError(404, "piece_missing", "作品不存在")
        if row["locked"]:
            raise ApiError(409, "piece_locked", "作品已随确认的排单锁定，不能删除")
        tx.execute("DELETE FROM pieces WHERE id = ?", (piece_id,))
        db.invalidate_open_plans(tx)
        revision = db.bump_revision(tx)
    return {"revision": revision}


# --------------------------------------------------------------------------
# Firing CRUD
# --------------------------------------------------------------------------
def _check_layers(body: FiringIn) -> None:
    if body.lower_slots == 0 and body.upper_slots == 0:
        raise ApiError(400, "no_capacity", "两层窑位均为 0，炉次没有可装窑位")
    if body.lower_slots == 0 and body.lower_load_g > 0:
        raise ApiError(400, "layer_empty", "下层窑位为 0 却有载重上限")
    if body.upper_slots == 0 and body.upper_load_g > 0:
        raise ApiError(400, "layer_empty", "上层窑位为 0 却有载重上限")


@app.post("/api/firings")
def create_firing(body: FiringMutation, conn: sqlite3.Connection = Depends(get_conn)):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        _check_layers(body)
        count = tx.execute("SELECT COUNT(*) AS c FROM firings WHERE locked = 0").fetchone()["c"]
        if count >= MAX_FIRINGS:
            raise ApiError(400, "firing_limit", f"可用炉次最多 {MAX_FIRINGS} 个")
        seq = _next_seq(tx, "firings")
        tx.execute(
            """INSERT INTO firings(seq, unload_date, lower_slots, lower_load_g,
                                   upper_slots, upper_load_g)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                seq,
                body.unload_date.isoformat(),
                body.lower_slots,
                body.lower_load_g,
                body.upper_slots,
                body.upper_load_g,
            ),
        )
        db.invalidate_open_plans(tx)
        revision = db.bump_revision(tx)
    return {"revision": revision}


@app.put("/api/firings/{firing_id}")
def update_firing(
    firing_id: int, body: FiringMutation, conn: sqlite3.Connection = Depends(get_conn)
):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        row = tx.execute("SELECT * FROM firings WHERE id = ?", (firing_id,)).fetchone()
        if row is None:
            raise ApiError(404, "firing_missing", "炉次不存在")
        if row["locked"]:
            raise ApiError(409, "firing_locked", "炉次已随确认的排单锁定，不能修改")
        _check_layers(body)
        tx.execute(
            """UPDATE firings SET unload_date=?, lower_slots=?, lower_load_g=?,
                      upper_slots=?, upper_load_g=?, updated_at=datetime('now')
               WHERE id = ?""",
            (
                body.unload_date.isoformat(),
                body.lower_slots,
                body.lower_load_g,
                body.upper_slots,
                body.upper_load_g,
                firing_id,
            ),
        )
        db.invalidate_open_plans(tx)
        revision = db.bump_revision(tx)
    return {"revision": revision}


@app.delete("/api/firings/{firing_id}")
def delete_firing(
    firing_id: int, expected_revision: int, conn: sqlite3.Connection = Depends(get_conn)
):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, expected_revision)
        row = tx.execute("SELECT * FROM firings WHERE id = ?", (firing_id,)).fetchone()
        if row is None:
            raise ApiError(404, "firing_missing", "炉次不存在")
        if row["locked"]:
            raise ApiError(409, "firing_locked", "炉次已随确认的排单锁定，不能删除")
        tx.execute("DELETE FROM firings WHERE id = ?", (firing_id,))
        db.invalidate_open_plans(tx)
        revision = db.bump_revision(tx)
    return {"revision": revision}


# --------------------------------------------------------------------------
# Plans
# --------------------------------------------------------------------------
def _load_planner_inputs(conn: sqlite3.Connection):
    pieces = [
        Piece(
            id=r["id"],
            seq=r["seq"],
            name=r["name"],
            kiln_slots=r["kiln_slots"],
            weight_g=r["weight_g"],
            curve=r["curve"],
            glaze_group=r["glaze_group"],
            due_date=r["due_date"],
        )
        for r in _active_pieces(conn)
    ]
    firings = [
        Firing(
            id=r["id"],
            seq=r["seq"],
            unload_date=r["unload_date"],
            lower_slots=r["lower_slots"],
            lower_load_g=r["lower_load_g"],
            upper_slots=r["upper_slots"],
            upper_load_g=r["upper_load_g"],
        )
        for r in _active_firings(conn)
    ]
    return pieces, firings


@app.post("/api/plans")
def create_plan(
    body: ConfirmIn,
    from_draft_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Generate a fresh draft (a "replan" reuses the entered works/firings)."""
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        revision = db.get_revision(tx)
        pieces, firings = _load_planner_inputs(tx)
        if not pieces:
            raise ApiError(400, "no_pieces", "请先录入至少一件待烧作品")
        if not firings:
            raise ApiError(400, "no_firings", "请先录入至少一个可用炉次")
        if from_draft_id is not None:
            old = tx.execute("SELECT * FROM plans WHERE id = ?", (from_draft_id,)).fetchone()
            if old is None or old["status"] != "draft" or old["source_revision"] != revision:
                raise ApiError(
                    409,
                    "draft_not_current",
                    "要重排的草案已作废或不是当前草案，请刷新页面后直接重新生成",
                )
        result = build_plan(pieces, firings)
        tx.execute("UPDATE plans SET status = 'superseded' WHERE status = 'draft'")
        payload = json.dumps(result, ensure_ascii=False)
        cur = tx.execute(
            "INSERT INTO plans(source_revision, status, payload) VALUES (?, 'draft', ?)",
            (revision, payload),
        )
        plan_id = cur.lastrowid
        # The plan itself is not a data edit; revision stays the same so a
        # freshly generated draft is immediately confirmable.
    return {"plan_id": plan_id, "revision": revision, "plan": result}


@app.get("/api/plans/{plan_id}")
def get_plan(plan_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise ApiError(404, "plan_missing", "排单不存在")
    result = _plan_row(row)
    current = db.get_revision(conn)
    result["current"] = (
        row["status"] == "draft" and row["source_revision"] == current
    )
    return result


@app.post("/api/plans/{plan_id}/confirm")
def confirm_plan(
    plan_id: int, body: ConfirmIn, conn: sqlite3.Connection = Depends(get_conn)
):
    """Confirm only the current draft and lock scheduled works + used firings.

    Everything happens in one IMMEDIATE transaction: either the whole plan is
    confirmed and every lock is applied, or nothing at all is changed.
    """
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        revision = db.get_revision(tx)
        row = tx.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        if row is None:
            raise ApiError(404, "plan_missing", "排单不存在")
        if row["status"] == "confirmed":
            raise ApiError(409, "already_confirmed", "该排单已经确认")
        if row["status"] != "draft" or row["source_revision"] != revision:
            raise ApiError(
                409,
                "stale_draft",
                "草案对应的作品或炉次已改动，草案已作废，请先重排再确认",
            )
        payload = json.loads(row["payload"])
        piece_ids = [s["piece_id"] for s in payload["scheduled"]]
        firing_ids = [f["firing_id"] for f in payload["firings"]]

        for piece_id in piece_ids:
            piece = tx.execute(
                "SELECT * FROM pieces WHERE id = ? AND locked = 0", (piece_id,)
            ).fetchone()
            if piece is None:
                raise ApiError(
                    409, "stale_draft", "草案中的作品已不可用，请重排后再确认"
                )
        for firing_id in firing_ids:
            firing = tx.execute(
                "SELECT * FROM firings WHERE id = ? AND locked = 0", (firing_id,)
            ).fetchone()
            if firing is None:
                raise ApiError(
                    409, "stale_draft", "草案中的炉次已不可用，请重排后再确认"
                )

        for piece_id in piece_ids:
            tx.execute(
                "UPDATE pieces SET locked = 1, locked_plan_id = ? WHERE id = ?",
                (plan_id, piece_id),
            )
        for firing_id in firing_ids:
            tx.execute(
                "UPDATE firings SET locked = 1, locked_plan_id = ? WHERE id = ?",
                (plan_id, firing_id),
            )
        tx.execute(
            "UPDATE plans SET status = 'confirmed', confirmed_at = datetime('now') WHERE id = ?",
            (plan_id,),
        )
        # Locking removes works/firings from the active pool, and open drafts
        # must not survive a confirmed plan.
        tx.execute("UPDATE plans SET status = 'superseded' WHERE status = 'draft'")
        revision = db.bump_revision(tx)
    return {
        "revision": revision,
        "locked_pieces": piece_ids,
        "locked_firings": firing_ids,
    }


# --------------------------------------------------------------------------
# 保温签单（仅已确认/锁定炉次）
# --------------------------------------------------------------------------
SIGNOFF_STATUS_TEXT = {
    "signed": "已签字",
    "resign_required": "待复签",
    "superseded": "已被重签替代",
}


def _require_locked_firing(
    conn: sqlite3.Connection, firing_id: int
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM firings WHERE id = ?", (firing_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "firing_missing", "炉次不存在")
    if not row["locked"]:
        raise ApiError(
            409,
            "firing_not_confirmed",
            "炉次尚未确认锁定，不能登记保温签单；请先在排单中确认。",
        )
    return row


def _load_holding(conn: sqlite3.Connection, firing_id: int) -> dict[str, Any]:
    spec = conn.execute(
        "SELECT * FROM holding_specs WHERE firing_id = ?", (firing_id,)
    ).fetchone()
    readings = [
        {"t_sec": r["t_sec"], "temp_c": r["temp_c"]}
        for r in conn.execute(
            "SELECT t_sec, temp_c FROM holding_readings WHERE firing_id = ?"
            " ORDER BY t_sec",
            (firing_id,),
        ).fetchall()
    ]
    outages = [
        {"start_sec": r["start_sec"], "end_sec": r["end_sec"]}
        for r in conn.execute(
            "SELECT start_sec, end_sec FROM holding_outages WHERE firing_id = ?"
            " ORDER BY start_sec, id",
            (firing_id,),
        ).fetchall()
    ]
    signoffs = [
        _signoff_row(r)
        for r in conn.execute(
            "SELECT * FROM holding_signoffs WHERE firing_id = ? ORDER BY id DESC"
            " LIMIT 50",
            (firing_id,),
        ).fetchall()
    ]
    spec_view = None
    segments: list[dict[str, Any]] = []
    if spec is not None:
        spec_view = {
            "temp_min": spec["temp_min"],
            "temp_max": spec["temp_max"],
            "min_hold_seconds": spec["min_hold_seconds"],
            "updated_at": spec["updated_at"],
        }
        segments = find_holding_segments(
            readings,
            [(o["start_sec"], o["end_sec"]) for o in outages],
            spec["temp_min"],
            spec["temp_max"],
            spec["min_hold_seconds"],
        )
    return {
        "firing_id": firing_id,
        "spec": spec_view,
        "readings": readings,
        "outages": outages,
        "segments": segments,
        "signoffs": signoffs,
        "latest_signoff": signoffs[0] if signoffs else None,
        "limits": {"readings": MAX_HOLDING_READINGS},
    }


def _signoff_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "start_sec": row["start_sec"],
        "end_sec": row["end_sec"],
        "duration_sec": row["end_sec"] - row["start_sec"],
        "status": row["status"],
        "status_text": SIGNOFF_STATUS_TEXT.get(row["status"], row["status"]),
        "active": bool(row["active"]),
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _reevaluate_latest_signoff(
    conn: sqlite3.Connection, firing_id: int
) -> None:
    """资料或工艺改动后复核最新签单：原签时段不再全段达标即转待复签。

    只降级、从不自动恢复；原签时段原样保留。无工艺要求时无法判定达标，
    同样要求重新签字。
    """
    active_row = conn.execute(
        "SELECT * FROM holding_signoffs WHERE firing_id = ? AND active = 1",
        (firing_id,),
    ).fetchone()
    if active_row is None or active_row["status"] != "signed":
        return
    spec = conn.execute(
        "SELECT * FROM holding_specs WHERE firing_id = ?", (firing_id,)
    ).fetchone()
    still_ok = False
    if spec is not None:
        readings = [
            (r["t_sec"], r["temp_c"])
            for r in conn.execute(
                "SELECT t_sec, temp_c FROM holding_readings WHERE firing_id = ?",
                (firing_id,),
            ).fetchall()
        ]
        outages = [
            (r["start_sec"], r["end_sec"])
            for r in conn.execute(
                "SELECT start_sec, end_sec FROM holding_outages WHERE firing_id = ?",
                (firing_id,),
            ).fetchall()
        ]
        still_ok = segment_qualifies(
            active_row["start_sec"],
            active_row["end_sec"],
            readings,
            outages,
            spec["temp_min"],
            spec["temp_max"],
            spec["min_hold_seconds"],
        )
    if not still_ok:
        conn.execute(
            "UPDATE holding_signoffs SET status = 'resign_required', note = ?"
            " WHERE id = ?",
            ("资料或工艺改动后原签时段不再全段达标，须重新签字", active_row["id"]),
        )


@app.get("/api/firings/{firing_id}/holding")
def get_holding(firing_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    _require_locked_firing(conn, firing_id)
    return _load_holding(conn, firing_id)


@app.put("/api/firings/{firing_id}/holding/spec")
def put_holding_spec(
    firing_id: int, body: HoldingSpecIn, conn: sqlite3.Connection = Depends(get_conn)
):
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        _require_locked_firing(tx, firing_id)
        tx.execute(
            """INSERT INTO holding_specs(firing_id, temp_min, temp_max, min_hold_seconds)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(firing_id) DO UPDATE SET
                 temp_min = excluded.temp_min,
                 temp_max = excluded.temp_max,
                 min_hold_seconds = excluded.min_hold_seconds,
                 updated_at = datetime('now')""",
            (firing_id, body.temp_min, body.temp_max, body.min_hold_seconds),
        )
        _reevaluate_latest_signoff(tx, firing_id)
        revision = db.bump_revision(tx)
    return {"revision": revision, "holding": _load_holding_after_commit(firing_id)}


def _load_holding_after_commit(firing_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _load_holding(conn, firing_id)
    finally:
        conn.close()


@app.put("/api/firings/{firing_id}/holding/readings")
def put_holding_readings(
    firing_id: int,
    body: HoldingReadingsIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """整表替换测温记录（更正按写入顺序核对，失败整笔回滚，旧记录照旧）。"""
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        _require_locked_firing(tx, firing_id)
        tx.execute(
            "DELETE FROM holding_readings WHERE firing_id = ?", (firing_id,)
        )
        tx.executemany(
            "INSERT INTO holding_readings(firing_id, t_sec, temp_c) VALUES (?, ?, ?)",
            [(firing_id, r.t_sec, r.temp_c) for r in body.readings],
        )
        _reevaluate_latest_signoff(tx, firing_id)
        revision = db.bump_revision(tx)
    return {"revision": revision, "holding": _load_holding_after_commit(firing_id)}


@app.put("/api/firings/{firing_id}/holding/outages")
def put_holding_outages(
    firing_id: int,
    body: HoldingOutagesIn,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """整表替换停电区间，可用于交班时补记漏记的停电。"""
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        _require_locked_firing(tx, firing_id)
        tx.execute(
            "DELETE FROM holding_outages WHERE firing_id = ?", (firing_id,)
        )
        tx.executemany(
            "INSERT INTO holding_outages(firing_id, start_sec, end_sec)"
            " VALUES (?, ?, ?)",
            [(firing_id, o.start_sec, o.end_sec) for o in body.outages],
        )
        _reevaluate_latest_signoff(tx, firing_id)
        revision = db.bump_revision(tx)
    return {"revision": revision, "holding": _load_holding_after_commit(firing_id)}


@app.post("/api/firings/{firing_id}/holding/sign")
def sign_holding(
    firing_id: int, body: SignoffIn, conn: sqlite3.Connection = Depends(get_conn)
):
    """窑工对一段达标保温时段签字；提交时按最新资料全段复核。"""
    with db.write_transaction(conn) as tx:
        _require_revision(tx, body.expected_revision)
        _require_locked_firing(tx, firing_id)
        spec = tx.execute(
            "SELECT * FROM holding_specs WHERE firing_id = ?", (firing_id,)
        ).fetchone()
        if spec is None:
            raise ApiError(
                400, "holding_spec_missing", "请先录入保温工艺要求（温度上下限与最短秒数）"
            )
        readings = [
            (r["t_sec"], r["temp_c"])
            for r in tx.execute(
                "SELECT t_sec, temp_c FROM holding_readings WHERE firing_id = ?"
                " ORDER BY t_sec",
                (firing_id,),
            ).fetchall()
        ]
        outages = [
            (r["start_sec"], r["end_sec"])
            for r in tx.execute(
                "SELECT start_sec, end_sec FROM holding_outages WHERE firing_id = ?"
                " ORDER BY start_sec",
                (firing_id,),
            ).fetchall()
        ]
        if not segment_qualifies(
            body.start_sec,
            body.end_sec,
            readings,
            outages,
            spec["temp_min"],
            spec["temp_max"],
            spec["min_hold_seconds"],
        ):
            raise ApiError(
                409,
                "segment_not_qualified",
                "提交的时段当前并非全段达标（温度出界、缺测、停电或时长不足），"
                "请刷新后从最新合格段中选择。",
            )
        # 旧签单原样保留但退出 active；待复签的旧单也一并归档。
        tx.execute(
            "UPDATE holding_signoffs SET active = 0, status = 'superseded'"
            " WHERE firing_id = ? AND active = 1",
            (firing_id,),
        )
        cur = tx.execute(
            "INSERT INTO holding_signoffs(firing_id, start_sec, end_sec, status, active)"
            " VALUES (?, ?, ?, 'signed', 1)",
            (firing_id, body.start_sec, body.end_sec),
        )
        signoff_id = cur.lastrowid
        revision = db.bump_revision(tx)
    return {
        "revision": revision,
        "signoff_id": signoff_id,
        "holding": _load_holding_after_commit(firing_id),
    }


# --------------------------------------------------------------------------
# Static UI
# --------------------------------------------------------------------------
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")
