# 戏服裁片补签 API

可拆裁片洗掉标签后，按两处缝边长度与纸样片位重新配对并发签。

## 领域规则

| 规则 | 实现 |
| --- | --- |
| 至多 40 个裁片 + 等量片位 | `BatchCreate` 校验 `1..40` 且数量相等 |
| 两处缝边长度，整毫米 | `length_a` / `length_b`，`strict=True` 拒绝小数 |
| 全批共用容差 | 批次级 `tolerance_mm`，两处差值均 ≤ 容差（含边界）才可配对 |
| 整批一片一位 | 必须存在**完全匹配**；否则停发 |
| 只给“每种配法都同片位”的裁片发签 | 求所有完全匹配中的强制配对（SCC 判定，多项式时间） |
| 复测可更正裁片尺寸 | `PATCH /batches/{id}/pieces/{piece_id}` |
| 复测后无法唯一证实 → 待揭 | 已发签但不再被强制 → `pending` |
| 配不齐时停发，已发签全列待揭 | 无完全匹配 → 全部 `issued` 降为 `pending` |
| 待揭仍占用裁片和片位 | 发签跳过被 `issued/pending` 占用的片位 |
| 确认揭掉才释放 | `POST /tags/{id}/reveal` 必须 `confirm: true` |
| 同一张旧签只一笔释放成功 | 揭签为条件更新 `WHERE status='pending'` 并校验 rowcount，进程内办理锁串行化；并发第二笔返回 409“该签已揭掉” |
| 补发判断与回包同一次办理 | 一次 `/issue` 只取一次 active 签快照，计划、`newly_issued/issued/pending/blocked` 全部由该次计划生成，不再事后重查 |
| 揭签前被占用的补发 | 强制配对被待揭签挡住时不发新签；挡住的签同时出现在 `pending` 与新增的 `blocked[].blocking_tags` 中 |
| 揭签后空出的配对当次补发 | 揭签提交后再 `/issue`，归属仍唯一证实且裁片/片位均空的强制配对，当次即发新签；新签继续占用 |
| SQLite 存尺寸与签状态 | `batches/pieces/slots/tags` 四表，签状态 `issued/pending/revealed` |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`，数据卷 `/data` |

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

本地不带 Docker：

```bash
python3 -m pip install -r requirements-dev.txt
PYTHONPATH=. uvicorn app.main:app --reload
```

## `/docs` 演示顺序

### 标准示例批次（`POST /demo/batches`）

1. `POST /demo/batches` — 生成 4 裁片 / 4 片位的示例批次（容差 1 mm）。
   录入即按入账尺寸发签；示例批次恰好只有一种整批配法，4 片全部发签。
2. `GET /batches/{batch_id}/analysis` — 查看强制配对与存疑裁片。
3. `PATCH /batches/{batch_id}/pieces/{piece_id}`，body `{"length_b": 101}`
   （对 `T-02` 操作）— 复测后 `T-01`/`T-02` 在 `P-A`/`P-B` 间可互换，
   两签变 `pending`，`T-03`/`T-04` 保持 `issued`。
4. 从第 3 步响应里取一个 `newly_pending` 的 `id`，
   `POST /tags/{tag_id}/reveal`，body `{"confirm": true}` — 揭签并释放裁片与片位。
   两人同时确认同一张旧签时，只有一笔返回 200 并报告释放，其余返回
   409 `该签已揭掉，裁片与片位已释放。`（可在 Swagger 里快速连点/并发调用验证）。
5. 再次 `PATCH` 把 `T-02` 的 `length_b` 改回 `102`，再 `POST /batches/{batch_id}/issue` —
   被释放的裁片重新拿到新签。

### 揭签 / 补发交错专题（`POST /demo/interleaving`）

该端点直接构造“两张待揭签交叉占用”的状态：先按 `X0(100,100)->Q0`、
`X1(200,200)->Q1` 发签，再把尺寸互换复测，唯一配法变为
`X0->Q1`、`X1->Q0`，两张旧签降为 `pending` 且仍占用原裁片/片位。

1. `POST /demo/interleaving` — 取响应里两张 `pending` 签的 `id`（`X0->Q0`、`X1->Q1`）。
2. `POST /batches/{id}/issue`（**揭签前办理**）— `newly_issued` 为空；
   `pending` 列出两张待揭签；`blocked` 给出两个被挡住的强制配对
   （`X0->Q1`、`X1->Q0`，`reason="both_occupied"`），每条
   `blocking_tags` 精确指向挡住它的旧签。
3. `POST /tags/{旧签id}/reveal` 确认揭掉一张或两张旧签；对同一签重复/并发确认
   只会有一笔成功。
4. `POST /batches/{id}/issue`（**揭签后办理**）— 归属仍唯一证实、裁片与片位
   都空着的配对当次补发：两张旧签都揭掉后，本次响应 `newly_issued` 即包含
   `X0->Q1`、`X1->Q0` 两张新 `issued` 签；只揭一张时，剩余待揭签仍挡住两个配对，
   继续在 `pending`/`blocked` 中列出。
5. `GET /batches/{id}` — 查签：旧签为 `revealed` 审计行，新签为 `issued`，
   同一裁片/片位至多一张未揭签（部分唯一索引保证）。

`IssueResult` 字段：`newly_issued`（本次新签）、`issued`（办理后全部已发签）、
`pending`（本次办理后的待揭列表）、`blocked` / `blocked_count`
（被待揭签挡住的强制配对及阻断签）、`matchable`、`message`。
所有列表均来自同一次办理的同一份快照。

接口一览：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/demo/batches` | 生成标准 4+4 演示批次（录入即发签） |
| POST | `/demo/interleaving` | 生成揭签/补发交错（交叉占用）演示批次 |
| POST | `/batches` | 录入裁片与片位（录入即发签） |
| GET | `/batches` / `/batches/{id}` | 批次列表 / 详情（含全部签，查签） |
| GET | `/batches/{id}/analysis` | 整批配法分析 |
| POST | `/batches/{id}/issue` | 按入账尺寸发签（可重复调用补签；返回 blocked 明细） |
| PATCH | `/batches/{id}/pieces/{piece_id}` | 复测更正尺寸 |
| POST | `/tags/{tag_id}/reveal` | 确认揭签并释放（同签仅一笔成功） |

## 测试

```bash
python3 -m pytest -q       # pytest.ini 已设置 pythonpath，无需额外环境变量
```

`tests/test_api.py` 覆盖：录入校验（40 上限、数量相等、临时号唯一、拒绝小数）、
强制配对与暴力枚举对拍、停发、复测降级/保持、揭签确认与重复揭签、
揭签释放后补发、待揭签占用不被重复发签、演示批次全流程、OpenAPI `/docs` 可用性。

`tests/test_interleaving_fix.py` 覆盖本次修复：

- 16 个线程带屏障同时确认同一张待揭签：恰好 1 笔 200，其余全部 409
  且沿用“该签已揭掉”提示；
- 揭签前 `/issue`：`newly_issued` 为空，`pending` 与 `blocked.blocking_tags`
  精确列出挡住每个强制配对的待揭签；
- 只揭一张时剩余待揭签继续阻断；两张都揭后当次 `/issue` 立即补发交叉配对；
- 12 轮 `/issue` 与 `/reveal` 带屏障交错：无 5xx，响应内部一致
  （blocker 必在 pending、新签不在 pending），收尾后 4 个正确配对各有一张
  `issued` 签、无 `pending`、部分唯一索引不变量成立。

实测（本机无 Docker 守护进程，改用与镜像相同的
`DATABASE_URL=sqlite:////tmp/... uvicorn app.main:app --host 127.0.0.1 --port ...`
启动，SQLite 卷机制不变）：

- 原基线代码复现：2 人并发确认同签可得 2 笔 200；10 轮 × 4 并发风暴中
  9 轮出现多笔释放成功（最多 4/4）。
- 修复后：15 轮 × 8 并发同签确认，每轮恰好 1 笔 200、7 笔 409；
  另 32 并发一次：1×200 / 31×409。
- 20 轮揭签/补发交错（每轮屏障并发）零异常、零 5xx，最终配对与占用全部正确。
- `pytest -q`：27 passed（原 20 + 新增 7），新模块连跑 5 次无波动。

## 本次修复（揭签与补发交错）

1. **补发判断与回包对应同一次办理**：`_issue_pass` 现在只取一次 active 签
   快照，先在同一批对象上完成降级，再由 `_plan_forced_pairs` 基于该快照生成
   计划；`newly_issued / issued / pending / blocked` 全部由该计划序列化，
   不再在决策后重查数据库。新增进程内 `threading.RLock`
   （`services.handling_lock`）把 `create / issue / remeasure / reveal`
   的“读-判-写-提交”临界区串行化，使交错请求等价于某种全序；`issue` 遇到
   约束冲突会回滚并重跑一次整趟。
2. **挡住补发的待揭签必须列出**：`IssueResult` 新增 `blocked`
   （`BlockedPairOut`：目标裁片/片位、`reason` 为
   `piece_occupied / slot_occupied / both_occupied`、`blocking_tags`
   精确指向阻断签）与 `blocked_count`；阻断签同时仍在 `pending` 待揭列表中。
   揭签前办理 → 不发新签但逐条列出阻断签；揭签后办理 → 空闲且唯一证实的
   配对当次补发。
3. **同一张旧签只允许一笔释放成功**：`reveal_tag` 改为
   `UPDATE tags SET status='revealed' ... WHERE id=? AND status='pending'`
   并检查 `rowcount == 1`，配合办理锁与 SQLite `busy_timeout=30s`；
   未抢到的确认重读当前状态，返回既有 409 文案“该签已揭掉，裁片与片位已释放。”
   （与事后重复揭签同路）。已补发的新签仍受两张部分唯一索引保护，继续占用
   裁片和片位。
4. 新增 `POST /demo/interleaving` 与 `/docs` 说明，便于一键演示交错场景。
   原 API 路径、请求/响应既有字段与 Docker Compose / SQLite 卷配置均保持不变
   （仅向 `IssueResult` 追加可选字段）。

## 设计要点

- **强制配对判定**：先求一个完全匹配，再在“裁片→片位（非匹配边）/
  片位→裁片（匹配边）”的有向图上求强连通分量；某裁片能换到别的片位当且仅当
  该片位与它在同一 SCC（可构成交替环）。同片位只剩一个可选即强制发签。
  相比枚举全部配法，40 片规模下稳定。
- **复测只更正、不自动改派**：`PATCH` 仅更正入账尺寸并把失去证明的签降为
  `pending`，绝不把签悄悄改指别处；补发由再次调用 `POST .../issue` 完成。
- **待揭签的占用**：`issued`/`pending` 签对应的裁片与片位在发签时都会被跳过；
  `revealed` 才释放。数据库用部分唯一索引保证同一裁片/片位最多一个未揭签。
- **交错一致性**：单容器单 uvicorn 进程下，进程内办理锁保证一次办理的快照与
  回包一致；揭签的条件更新是跨会话/跨进程的兜底，SQLite 写锁与 busy timeout
  避免即时 `SQLITE_BUSY`。

## 待补项

- 未做鉴权与多用户控制；当前办理锁是**进程内**锁，compose 的单 uvicorn worker
  （Dockerfile CMD 未加 `--workers`）下足够；若将来水平扩多进程/多容器，
  应以 SQLite 事务 `BEGIN IMMEDIATE` 或外部锁（如 Redis/Postgres）替代/补强，
  揭签条件更新与部分唯一索引仍会兜底正确性。
- 本沙箱无 Docker/Compose 守护进程且无 sudo，未实际执行
  `docker compose up --build`；已用与镜像相同的 uvicorn 启动命令和
  `DATABASE_URL` 机制完成等价实测，compose YAML 已通过解析校验。
- `analysis` 返回的是未加响应模型的字典，便于演示；生产可换成 Pydantic 模型。
- 容差与尺寸上限（10,000 mm）为约定值，需按实际戏服规格调整。
- 未提供删除/作废批次接口。
