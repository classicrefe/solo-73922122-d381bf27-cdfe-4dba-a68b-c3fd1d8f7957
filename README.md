# 陶瓷工作室 · 装窑排单

用 FastAPI + SQLite 的装窑网页：录入待烧作品和可用炉次，自动生成分层排单，
确认后把排上的作品和用到的炉次一并锁定。

## 启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库文件持久化在 compose 卷 `kiln-data` 的 `/data/kiln.db`。

## 本地运行（无 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest pytest-asyncio httpx
PYTHONPATH=. uvicorn app.main:app --port 8000
```

## 功能与规则

* 待烧作品最多 **8 件**：名称、窑位数、重量（克）、烧成曲线、釉料组、交期。
* 可用炉次最多 **3 个**：出炉日期、下层窑位数/载重上限、上层窑位数/载重上限。
* 每件作品只放 **一层**，且出炉日期不晚于交期。
* 同一炉只用 **一种曲线** 和 **一种釉料组**。
* 目标按字典序：**先尽量多排作品，再尽量少用炉次**；未排作品连同原因列出。
* 「生成排单」可反复点击做重排，始终基于当前录入的作品与炉次重新计算。
* 改动任一作品或炉次，旧草案立即作废（改回原值也作废），必须重新生成。
* 「确认当前草案」只接受与当前资料版本一致的最新草案；确认后把草案里排上的作品、
  用到的炉次标记为锁定，它们从待排池中移除，不再参与后续排单。

## 并发与一致性

所有写操作（录入/修改/删除作品与炉次、生成草案、确认草案）都在
`BEGIN IMMEDIATE` 事务中执行，并携带客户端看到的资料版本号 `expected_revision`：

| 场景 | 结果 |
| --- | --- |
| 两个浏览器同时改资料 | 后到者版本号过期 → `409 revision_conflict`，整笔回滚 |
| 两个浏览器同时确认同一草案 | 只有一个成功，其余 `409`；锁定不会重复、不会残缺 |
| 确认与改资料同时发生 | 要么确认成功且改动被拒，要么改动成功且确认变为 `stale_draft` |
| 确认途中有任何目标缺失 / 出错 | 事务整体回滚，不留部分锁 |

确认流程在同一事务里：先校验草案是「当前」草案，再逐件校验作品与炉次仍在待排池，
然后统一写入锁定标记，最后改草案状态并递增版本。

## 测试

```bash
PYTHONPATH=. python3 -m pytest -q
```

测试覆盖：分层排单目标与约束（`tests/test_planner.py`）、草案生命周期/版本冲突/
确认锁定（`tests/test_api.py`）、真实多线程写竞争与事务回滚（`tests/test_concurrency.py`）。

## 数据模型

* `pieces` — 作品（`locked`、`locked_plan_id` 表示已随确认草案锁定）
* `firings` — 炉次（同上有锁定字段）
* `plans` — 草案/已确认排单（`status` ∈ draft/stale/superseded/confirmed，`source_revision` 对应资料版本，`payload` 是排单 JSON）
* `meta` — `revision` 资料版本号

## 未做 / 余项

* 已确认的排单目前只能查看，没有撤销/回滚操作（这是刻意的锁定语义）。
* 前端只做基础版本冲突提示，不自动合并两个浏览器的改动。
* 未做用户鉴权与多工作室隔离。
* 本环境没有 Docker 守护进程，compose 文件已写好但未实际 `docker compose up` 验证；
  应用本身已在本地 uvicorn 下完成端到端与并发实测。
