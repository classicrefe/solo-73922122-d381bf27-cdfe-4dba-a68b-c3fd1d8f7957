"""Real-thread concurrency: serialize, no partial writes, no lost locks."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "race.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(path)
    return path


def _seed(conn):
    conn.execute("INSERT INTO pieces(seq, name, kiln_slots, weight_g, curve, glaze_group, due_date)"
                 " VALUES (1,'P',1,100,'C','G','2026-12-10')")
    conn.execute("INSERT INTO firings(seq, unload_date, lower_slots, lower_load_g, upper_slots, upper_load_g)"
                 " VALUES (1,'2026-12-05',2,1000,2,1000)")
    conn.execute("UPDATE meta SET value='1' WHERE key='revision'")


def test_concurrent_writers_serialize_and_never_lose_updates(tmp_db):
    conn = db.connect(tmp_db)
    _seed(conn)
    conn.close()

    def bump_many(worker):
        for _ in range(15):
            c = db.connect(tmp_db)
            with db.write_transaction(c):
                db.bump_revision(c)
            c.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(bump_many, range(8)))

    c = db.connect(tmp_db)
    assert db.get_revision(c) == 1 + 8 * 15
    c.close()


def test_concurrent_confirms_lock_exactly_one_time(tmp_db):
    """Simulates two HTTP confirm transactions hitting the same row set.

    The invariant: after racing confirms, every scheduled piece is locked
    with lock count 1, and the plan is confirmed exactly once.  A losing
    confirm must roll back fully (no partial locks).
    """
    conn = db.connect(tmp_db)
    _seed(conn)
    conn.execute(
        "INSERT INTO pieces(seq, name, kiln_slots, weight_g, curve, glaze_group, due_date)"
        " VALUES (2,'Q',1,100,'C','G','2026-12-10')"
    )
    conn.execute("INSERT INTO plans(source_revision, status, payload) VALUES (1,'draft','{}')")
    conn.close()

    winner_holder = {"count": 0}
    failures = {"count": 0}
    lock_guard = threading.Lock()

    def attempt_confirm():
        c = db.connect(tmp_db)
        try:
            with db.write_transaction(c):
                rev = db.get_revision(c)
                plan = c.execute(
                    "SELECT * FROM plans WHERE id=1").fetchone()
                if plan is None or plan["status"] != "draft" or plan["source_revision"] != rev:
                    raise RuntimeError("stale")
                for pid in (1, 2):
                    c.execute(
                        "UPDATE pieces SET locked=1, locked_plan_id=1 WHERE id=? AND locked=0",
                        (pid,),
                    )
                c.execute(
                    "UPDATE plans SET status='confirmed' WHERE id=1 AND status='draft'"
                )
                db.bump_revision(c)
        except RuntimeError:
            with lock_guard:
                failures["count"] += 1
        else:
            with lock_guard:
                winner_holder["count"] += 1
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: attempt_confirm(), range(6)))

    # Only one survivor; the rest roll back.
    assert winner_holder["count"] == 1
    assert failures["count"] == 5

    c = db.connect(tmp_db)
    locked = c.execute("SELECT COUNT(*) AS n FROM pieces WHERE locked=1").fetchone()["n"]
    assert locked == 2
    status = c.execute("SELECT status FROM plans WHERE id=1").fetchone()["status"]
    assert status == "confirmed"
    assert db.get_revision(c) == 2
    c.close()


def test_exception_mid_transaction_rolls_back_locks(tmp_db):
    conn = db.connect(tmp_db)
    _seed(conn)
    conn.close()

    c = db.connect(tmp_db)
    with pytest.raises(sqlite3.IntegrityError):
        with db.write_transaction(c):
            c.execute("UPDATE pieces SET locked=1 WHERE id=1")
            # Force a failure after the lock write.
            c.execute("INSERT INTO pieces(seq, name, kiln_slots, weight_g, curve, glaze_group, due_date)"
                      " VALUES (1,'dup',1,100,'C','G','2026-12-10')")
    c.close()

    c = db.connect(tmp_db)
    locked = c.execute("SELECT locked FROM pieces WHERE id=1").fetchone()["locked"]
    assert locked == 0  # the earlier UPDATE never committed
    c.close()


def test_concurrent_holding_corrections_serialize(tmp_db):
    """保温记录的并发更正：写事务串行化，不丢更新，失败整笔回滚。

    两个线程同时整表替换同一炉次的测温记录，各自提交不同条数；
    最终库里只能是其中一份完整数据，绝不可能混成两份。
    """
    conn = db.connect(tmp_db)
    _seed(conn)
    # 炉次 1 随草案确认锁定。
    conn.execute("INSERT INTO plans(source_revision, status, payload) VALUES (1,'draft','{}')")
    conn.execute("UPDATE pieces SET locked=1, locked_plan_id=1 WHERE id=1")
    conn.execute("UPDATE firings SET locked=1, locked_plan_id=1 WHERE id=1")
    conn.execute("UPDATE plans SET status='confirmed' WHERE id=1")
    conn.execute(
        "INSERT INTO holding_specs(firing_id, temp_min, temp_max, min_hold_seconds)"
        " VALUES (1, 1180, 1220, 60)"
    )
    conn.execute(
        "INSERT INTO holding_signoffs(firing_id, start_sec, end_sec, status, active)"
        " VALUES (1, 0, 90, 'signed', 1)"
    )
    conn.close()

    barrier = threading.Barrier(2)

    def replace_readings(count):
        c = db.connect(tmp_db)
        barrier.wait()
        with db.write_transaction(c):
            c.execute("DELETE FROM holding_readings WHERE firing_id=1")
            c.executemany(
                "INSERT INTO holding_readings(firing_id, t_sec, temp_c) VALUES (1, ?, ?)",
                [(t, 1200) for t in range(count)],
            )
            db.bump_revision(c)
        c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(replace_readings, (5, 7)))

    c = db.connect(tmp_db)
    count = c.execute(
        "SELECT COUNT(*) AS n FROM holding_readings WHERE firing_id=1"
    ).fetchone()["n"]
    assert count in (5, 7)  # 完整的一份，而不是 5+7 的混合
    times = [
        r["t_sec"]
        for r in c.execute(
            "SELECT t_sec FROM holding_readings WHERE firing_id=1 ORDER BY t_sec"
        ).fetchall()
    ]
    assert times == list(range(count))
    # 原签单仍在；是否待复签取决于覆盖范围，但记录本身不会因竞争丢失。
    signoff = c.execute(
        "SELECT * FROM holding_signoffs WHERE firing_id=1"
    ).fetchone()
    assert signoff is not None
    assert (signoff["start_sec"], signoff["end_sec"]) == (0, 90)
    c.close()
