# 套色 · 社区刺绣胸袋图样色区备线

柿巷刺绣组着手做两组胸袋，之前按图样目测各色应取多少，三格近色占比经常抄反，染线补做期间也容易用光应急线。后端按图样色块和历史取色分型估计线量，保留各颜色的备用下限并记录真实领用变化。示例图样、克数和历史计数为合成演示。

```sh
cp .env.example .env
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:18488/health
docker compose exec -T backend python -m scripts.seed_demo
```

网关、API、数据库端口为 18488、19488、17988，接口契约在 `/openapi.json`。Nginx、FastAPI、worker、PostgreSQL 和 Redis 各有健康检查。JWT、端口、数据库密码及 seed 开关在 `.env`。

| 角色 | 演示密码 | 操作 |
|---|---|---|
| operator | `operator-hexin-demo` | 登记胸袋批和图样 |
| admin | `admin-hexin-demo` | 登记补线、审核并实扣发袋 |
| viewer | `viewer-hexin-demo` | 查图样、配额、库存和领袋凭证 |

## 模拟取线班

1. 09:00，读取 `POCKET-BLOOM` ，主色蔷薇 18 块、靛色 2 块、本白 4 块。
2. 09:10，登记 `BLOOM-BATCH-059` 的两只胸袋。worker 给出两类后验与各色克数。
3. 09:20，红线尚有 38 g，扣发会低于 25 g 备用，事务拒绝整袋。
4. 09:25，管理员登记补入 140 g，原计划仍可使用。
5. 09:30，独立管理员把三色一次发为 `BAG-BLOOM-59`。查收三色的扣减量与剩余备用。
6. 09:35，发放记录与新库存一并可查，未补足的颜色不会消耗。

模型用 96 条取色计数，通过 Dirichlet–多项式混合及 EM 拟合两支权重、各支浓度参数。每轮优化加权多项式边际似然，保留历史指纹。将图样色块作为新计数更新后验，求混合权重下的预测比例，再以图样块数、单位克数和胸袋数估计备线。发袋采用实时库存、固定加锁顺序和事务扣减。`/motifs/{code}`、`/threads`、`/lining-cards` 分别提供图样、补线、备线及签出。四组迁移记录全部实体。可用 `backend/requirements.txt`、`uvicorn main:app` 和 `python -m core.queue_worker` 本地开发。许可证见 `LICENSE`。

## 跨批备线合算（领线单）与完工回执

胸袋批领线后仍可能返工，固定 `backup_floor` 常常兜不住“再绣一只”的用量。迁移 `050_reserve_consolidation.sql` 在原开单拟合之上增加跨批合算层：

- **计入集合**：`state='estimated'`（开单拟合已完成的新批）与 `state='issued'`（已发袋、仍在绣）的批；每批沿用开单落库的 `color_portions.fraction` 与同一组 EM 拟合（按 96 条历史指纹缓存），用 Dirichlet–多项式后验独立预测“再绣一只”的 rose/indigo/ecru 三色用量均值与方差。
- **95% 联合够用**：三色独立，合算需求为各批之和（均值相加、方差相加）。先按相同边际置信 `q=0.95^(1/3)` 取各色上取整分位，再逐克贪心裁剪“边际对数概率损失最小”的颜色，得到满足 `Π P(用量≤预留) ≥ 0.95` 的**最轻整数克概率备用** `safety_grams`；每色总预留 `reserved_grams = backup_floor + safety_grams`。
- **整袋停发**：`POST /lining-cards/{id}/issue` 在原固定备用检查之后，再校验扣减本袋后三色库存仍分别 ≥ 合算预留；任一颜色不足即返回 `409 Whole bag stopped ...`，整笔事务回滚——不写发放记录、不扣库存、不产生半截袋。
- **并发一致**：发袋、重算、回执共用事务级咨询锁 `pg_advisory_xact_lock(884302)`，库存行按颜色固定顺序 `FOR UPDATE`；两个批同时提交/发袋时串行合算，结果与逐笔提交相同（一成一停或按库存全部通过/停止，绝不部分扣减）。
- **完工回执**：`POST /completion-receipts`（operator/admin）提交 `{receipt_code, card_id 或 card_code, note?}`；或 `POST /lining-cards/{id}/completion`。回执成功后该批置 `completed`、移出合算集合并生成新快照。`receipt_code` 为幂等键：同一回执重试只回放首次结果（同一 `plan_code` 与 `released_grams`），不重复释放；重算失败时回执记为 `failed`，原 `active` 合算单保持不动，可用同一回执码重试。
- **领线单对账**：每次合算（手动重算、发袋、回执）都生成不可变快照 `RC-000001…`（表 `reserve_consolidations` / `reserve_plan_colors` / `reserve_plan_batches`，含当时库存、固定备用、三色预测、预留克数、联合概率与批次清单）。查询接口 `GET /reserve-plans/{code}` 与别名 `GET /lining-requisitions/{code}` 的 `code` 既可以是合算单号，也可以是批次号（`BLOOM-BATCH-059`）或发袋号（`BAG-BLOOM-59`），总能对回“当时合算的批次和各色预留克数”；`GET /reserve-plans/current`（别名 `/lining-requisitions/current`）返回当前生效单并在计入集合变化时自动重算，`GET /reserve-plans` 列最近快照。

```sh
# 合算当前所有在算批次（也可 POST /reserve-plans/recompute 显式生成快照）
curl -fsS http://127.0.0.1:18488/reserve-plans/current -H "Authorization: Bearer $OP" | jq
# 完工回执（幂等；重复提交同一 receipt_code 返回 idempotent=true）
curl -fsS -X POST http://127.0.0.1:18488/completion-receipts \
  -H "Authorization: Bearer $OP" -H 'Content-Type: application/json' \
  -d '{"receipt_code":"RCPT-BLOOM-059-1","card_code":"BLOOM-BATCH-059"}' | jq
# 按批次/袋号对回当时的领线单快照
curl -fsS http://127.0.0.1:18488/lining-requisitions/BLOOM-BATCH-059 -H "Authorization: Bearer $VW" | jq '.code, .included_batch_codes, .reserved_grams_by_color'
```

`backend/scripts/` 下的种子与演示脚本不变；新增逻辑无额外依赖（仅用已有的 numpy/scipy/psycopg）。
