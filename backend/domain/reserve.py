"""跨批三色备线合算（领线单）。

业务规则（对应需求）：

* 仍在绣的批次（lining_cards.state='issued'）沿用开单时的 Dirichlet-多项式
  混合拟合（按 pick_histories 指纹缓存同一组 centers/weights），用图样色块作为
  新计数更新后验，独立预测“再绣一只”时 rose/indigo/ecru 三色各自的用量分布。
* 新批（state='estimated'，开单拟合已完成）同样计入合算集合。
* 扣线后的实时库存先满足各颜色的固定备用下限（thread_bins.backup_floor），
  再为三色独立的额外一只需求配置最轻的一组整数克备用，使
  P(三色同时够用) >= target_probability（默认 0.95）。
* 每次合算成功都写入不可变快照 reserve_consolidations（领线单），查询接口按
  单号/批次号/袋号都能对回“当时合算的批次和各色预留克数”。
* 完工回执（completion_receipts.receipt_code 幂等）把该批移出集合并重算；
  重算失败时只把回执标记 failed，原 active 合算单保持不动；同一回执重试只
  回放首次应用结果，不重复释放。
"""

from __future__ import annotations

import json
import logging
from hashlib import sha256
from math import sqrt

import numpy as np
from psycopg.types.json import Jsonb
from scipy.special import logsumexp
from scipy.stats import norm

from core.errors import DomainError
from domain import card_store, mixture, palettes

log = logging.getLogger(__name__)

COLORS = palettes.COLORS  # ("rose", "indigo", "ecru")
TARGET_PROBABILITY = 0.95
ADVISORY_LOCK_ID = 884302
METHOD = (
    "opening Dirichlet-multinomial mixture fit; independent per-color "
    "one-more-pocket predictive quantiles; integer safety bundle optimized "
    "for joint coverage >= 0.95"
)

# 同一 API 进程内按历史指纹缓存开单拟合结果（EM 确定性，历史只由种子写入）
_FIT_CACHE: dict[str, tuple[np.ndarray, np.ndarray]] = {}


# --------------------------------------------------------------------------- #
# 开单拟合（沿用，不重新定义模型）
# --------------------------------------------------------------------------- #

def history_digest(history) -> str:
    return sha256(json.dumps(history, sort_keys=True).encode()).hexdigest()


def opening_fit(conn):
    """返回 (history, digest, centers, weights)，与 intake.estimate 同一拟合。"""
    history = palettes.archived_picks(conn)
    if len(history) < 24:
        raise DomainError(409, "Insufficient paired color samples for reserve recomputation")
    digest = history_digest(history)
    cached = _FIT_CACHE.get(digest)
    if cached is None:
        matrix = np.asarray(
            [[line[color] for color in COLORS] for line in history], dtype=float,
        )
        cached = mixture.fit(matrix)
        _FIT_CACHE[digest] = cached
    centers, weights = cached
    return history, digest, centers, weights


def predict_one_piece(centers, weights, motif_row, patches, fractions) -> dict:
    """独立预测一个胸袋（返工补绣一只）的三色用量。

    均值锚定开单时落库的 color_portions.fraction（开单拟合结果）；
    方差来自开单混合的 Dirichlet 后验 + 图样块数的 Beta-二项/Dirichlet-
    多项式预测方差，并对两支家族做全方差混合。
    """
    colors = COLORS
    counts = np.asarray(
        [sum(row["blocks"] for row in patches if row["color"] == color) for color in colors],
        dtype=float,
    )
    total_blocks = float(counts.sum())
    grams_per_block = float(motif_row["thread_grams_per_block"])

    evidence = (
        np.asarray(
            [mixture.log_weights(counts[None, :], centers[j])[0] for j in range(len(centers))],
        )
        + np.log(weights)
    )
    families = np.exp(evidence - logsumexp(evidence))

    means_dm = np.zeros(3)
    second_moment = np.zeros(3)
    for j in range(len(centers)):
        alpha = centers[j] + counts
        alpha_total = float(alpha.sum())
        posterior_mean = alpha / alpha_total
        for ci in range(3):
            p = float(posterior_mean[ci])
            # Beta-二项（Dirichlet-多项式的边缘）计数方差
            var_count = (
                total_blocks * p * (1.0 - p)
                * (total_blocks + alpha_total) / (1.0 + alpha_total)
            )
            mu_grams = total_blocks * grams_per_block * p
            var_grams = (grams_per_block ** 2) * var_count
            means_dm[ci] += families[j] * mu_grams
            second_moment[ci] += families[j] * (var_grams + mu_grams * mu_grams)

    stds = np.sqrt(np.maximum(second_moment - means_dm ** 2, 0.0))

    # 以开单落库比例为准（与领线单上的各色克数同一套拟合）
    means = np.asarray(
        [total_blocks * grams_per_block * float(fractions[color]) for color in colors],
        dtype=float,
    )

    z_equal = norm.ppf(TARGET_PROBABILITY ** (1.0 / len(colors)))
    standalone = {
        color: max(0, int(np.ceil(means[ci] + z_equal * stds[ci])))
        for ci, color in enumerate(colors)
    }
    return {
        "mean": {color: float(means[ci]) for ci, color in enumerate(colors)},
        "std": {color: float(stds[ci]) for ci, color in enumerate(colors)},
        "standalone_safety": standalone,
        "family_posterior": [float(x) for x in families],
    }


def allocate_safety(mean_by_color, std_by_color, target: float = TARGET_PROBABILITY):
    """求最轻的一组整数克概率备用 S_c。

    三色独立：联合达标概率 = Π Φ((S_c - μ_c)/σ_c)。
    先取各颜色相同边际置信 q=target^(1/3) 的上取整分位（联合恰 >= target），
    再逐克贪心裁剪“边际对数概率损失最小”的颜色，直到再减 1 克就会跌破 target。
    """
    means = np.asarray([mean_by_color[c] for c in COLORS], dtype=float)
    stds = np.asarray([std_by_color[c] for c in COLORS], dtype=float)
    z = norm.ppf(target ** (1.0 / len(COLORS)))
    safety = [max(0, int(np.ceil(means[i] + z * stds[i]))) for i in range(len(COLORS))]

    def joint(values) -> float:
        probs = []
        for i, k in enumerate(values):
            if stds[i] <= 1e-12:
                probs.append(1.0 if k >= means[i] else 0.0)
            else:
                probs.append(float(norm.cdf((k - means[i]) / stds[i])))
        return float(np.prod(probs))

    while True:
        best = None  # (marginal log-prob loss, color index, trial vector)
        for i in range(len(COLORS)):
            if safety[i] <= 0:
                continue
            trial = safety.copy()
            trial[i] -= 1
            if joint(trial) + 1e-12 >= target:
                if stds[i] <= 1e-12:
                    loss = 0.0
                else:
                    p_now = float(norm.cdf((safety[i] - means[i]) / stds[i]))
                    p_next = float(norm.cdf((safety[i] - 1 - means[i]) / stds[i]))
                    loss = float(np.log(max(p_now, 1e-300)) - np.log(max(p_next, 1e-300)))
                if best is None or loss < best[0]:
                    best = (loss, i, trial)
        if best is None:
            break
        safety = best[2]

    # 浮点兜底：保证落库/上报的联合概率在同一套 CDF 下严格 >= target
    while joint(safety) < target:
        def log_gain(i):
            if stds[i] <= 1e-12:
                return 1.0 if safety[i] < means[i] else 0.0
            p0 = max(float(norm.cdf((safety[i] - means[i]) / stds[i])), 1e-300)
            p1 = max(float(norm.cdf((safety[i] + 1 - means[i]) / stds[i])), 1e-300)
            return float(np.log(p1) - np.log(p0))
        bump = max(range(len(COLORS)), key=log_gain)
        safety[bump] += 1

    marginals = {}
    for i, color in enumerate(COLORS):
        if stds[i] <= 1e-12:
            marginals[color] = 1.0 if safety[i] >= means[i] else 0.0
        else:
            marginals[color] = float(norm.cdf((safety[i] - means[i]) / stds[i]))
    return {color: int(safety[i]) for i, color in enumerate(COLORS)}, marginals, joint(safety)


# --------------------------------------------------------------------------- #
# 合算构建
# --------------------------------------------------------------------------- #

def gather_batches(conn, exclude_card_id: int | None = None):
    """收集当前应计入合算的批次：已开单拟合的新批 + 仍在绣（已发袋）批。"""
    _history, digest, centers, weights = opening_fit(conn)
    cards = conn.execute(
        "SELECT id, code, motif_code, pockets, state, model_digest "
        "FROM lining_cards "
        "WHERE state IN ('estimated', 'issued') "
        "  AND (%s::bigint IS NULL OR id <> %s) "
        "ORDER BY id",
        (exclude_card_id, exclude_card_id),
    ).fetchall()

    batches: list[dict] = []
    agg_mean = {color: 0.0 for color in COLORS}
    agg_var = {color: 0.0 for color in COLORS}

    for card in cards:
        motif = palettes.motif(conn, card["motif_code"])
        portion_rows = conn.execute(
            "SELECT color, fraction FROM color_portions WHERE card_id = %s",
            (card["id"],),
        ).fetchall()
        fractions = {row["color"]: float(row["fraction"]) for row in portion_rows}
        missing = [color for color in COLORS if color not in fractions]
        if missing:
            raise DomainError(
                409,
                f"Batch {card['code']} is missing opening fit for: {', '.join(missing)}",
            )
        prediction = predict_one_piece(
            centers, weights, motif, motif["patches"], fractions,
        )
        batches.append({
            "card_id": card["id"],
            "batch_code": card["code"],
            "motif_code": card["motif_code"],
            "phase": "embroidering" if card["state"] == "issued" else "new",
            "state": card["state"],
            "pockets": card["pockets"],
            "model_digest": card["model_digest"] or digest,
            "prediction": prediction,
        })
        for color in COLORS:
            agg_mean[color] += prediction["mean"][color]
            agg_var[color] += prediction["std"][color] ** 2

    return digest, batches, agg_mean, {c: sqrt(v) for c, v in agg_var.items()}


def build_plan(conn, *, trigger: str, exclude_card_id: int | None = None,
               target: float = TARGET_PROBABILITY) -> dict:
    """在已持有的事务/锁内构建一份合算结果（不落库）。"""
    # 与发袋/回执/重算共用同一把事务级咨询锁，保证“两批同时提交”串行合算
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK_ID,))

    bin_rows = conn.execute(
        "SELECT color, grams, backup_floor FROM thread_bins ORDER BY color FOR UPDATE",
    ).fetchall()
    stock = {row["color"]: int(row["grams"]) for row in bin_rows}
    floor = {row["color"]: int(row["backup_floor"]) for row in bin_rows}

    digest, batches, mean, std = gather_batches(conn, exclude_card_id)
    safety, marginals, joint = allocate_safety(mean, std, target)

    colors = []
    shortages = []
    for color in COLORS:
        reserved = floor[color] + safety[color]
        shortfall = max(0, reserved - stock[color])
        if shortfall:
            shortages.append({
                "color": color,
                "stock_grams": stock[color],
                "reserved_grams": reserved,
                "shortfall_grams": shortfall,
            })
        colors.append({
            "color": color,
            "stock_grams": stock[color],
            "fixed_floor": floor[color],
            "demand_mean_grams": mean[color],
            "demand_std_grams": std[color],
            "marginal_probability": marginals[color],
            "safety_grams": safety[color],
            "reserved_grams": reserved,
            "shortfall_grams": shortfall,
            "coverage_probability": marginals[color],
        })

    return {
        "trigger": trigger,
        "target_probability": target,
        "joint_probability": joint,
        "method": METHOD,
        "model_digest": digest,
        "feasible": not shortages,
        "shortages": shortages,
        "stock_snapshot": stock,
        "batches": batches,
        "colors": colors,
    }


# --------------------------------------------------------------------------- #
# 快照持久化与查询（领线单）
# --------------------------------------------------------------------------- #

def _assemble_plan(conn, row) -> dict | None:
    if row is None:
        return None
    plan = dict(row)
    plan["colors"] = conn.execute(
        "SELECT color, stock_grams, fixed_floor, demand_mean_grams, demand_std_grams, "
        "marginal_probability, safety_grams, reserved_grams, shortfall_grams, "
        "marginal_probability AS coverage_probability "
        "FROM reserve_plan_colors WHERE plan_id = %s ORDER BY color",
        (row["id"],),
    ).fetchall()
    plan["batches"] = conn.execute(
        "SELECT card_id, batch_code, motif_code, phase, pockets, model_digest, "
        "per_piece_mean, per_piece_std, standalone_safety "
        "FROM reserve_plan_batches WHERE plan_id = %s ORDER BY card_id",
        (row["id"],),
    ).fetchall()
    plan["reserved_grams_by_color"] = {c["color"]: c["reserved_grams"] for c in plan["colors"]}
    plan["safety_grams_by_color"] = {c["color"]: c["safety_grams"] for c in plan["colors"]}
    plan["fixed_backup_by_color"] = {c["color"]: c["fixed_floor"] for c in plan["colors"]}
    plan["included_batch_codes"] = [b["batch_code"] for b in plan["batches"]]
    return plan


def store_plan(conn, plan: dict, actor_id: int | None) -> dict:
    code_row = conn.execute(
        "SELECT 'RC-' || lpad(nextval('reserve_plan_code_seq')::text, 6, '0') AS code",
    ).fetchone()
    code = code_row["code"]
    inserted = conn.execute(
        "INSERT INTO reserve_consolidations ("
        "code, trigger, status, target_probability, joint_probability, method, "
        "model_digest, feasible, shortages, stock_snapshot, batch_snapshot, "
        "color_snapshot, created_by"
        ") VALUES (%s, %s, 'active', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING id",
        (
            code, plan["trigger"], plan["target_probability"], plan["joint_probability"],
            plan["method"], plan["model_digest"], plan["feasible"],
            Jsonb(plan["shortages"]), Jsonb(plan["stock_snapshot"]),
            Jsonb(plan["batches"]), Jsonb(plan["colors"]), actor_id,
        ),
    ).fetchone()
    plan_id = inserted["id"]
    conn.execute(
        "UPDATE reserve_consolidations SET status = 'superseded', superseded_at = now() "
        "WHERE status = 'active' AND id <> %s",
        (plan_id,),
    )
    for color in plan["colors"]:
        conn.execute(
            "INSERT INTO reserve_plan_colors ("
            "plan_id, color, stock_grams, fixed_floor, demand_mean_grams, demand_std_grams, "
            "marginal_probability, safety_grams, reserved_grams, shortfall_grams"
            ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                plan_id, color["color"], color["stock_grams"], color["fixed_floor"],
                color["demand_mean_grams"], color["demand_std_grams"],
                color["marginal_probability"], color["safety_grams"],
                color["reserved_grams"], color["shortfall_grams"],
            ),
        )
    for batch in plan["batches"]:
        prediction = batch["prediction"]
        conn.execute(
            "INSERT INTO reserve_plan_batches ("
            "plan_id, card_id, batch_code, motif_code, phase, pockets, model_digest, "
            "per_piece_mean, per_piece_std, standalone_safety"
            ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                plan_id, batch["card_id"], batch["batch_code"], batch["motif_code"],
                batch["phase"], batch["pockets"], batch["model_digest"],
                Jsonb(prediction["mean"]), Jsonb(prediction["std"]),
                Jsonb(prediction["standalone_safety"]),
            ),
        )
    row = conn.execute(
        "SELECT * FROM reserve_consolidations WHERE id = %s", (plan_id,),
    ).fetchone()
    return _assemble_plan(conn, row)


def recompute(conn, actor_id: int | None, target: float = TARGET_PROBABILITY) -> dict:
    plan = build_plan(conn, trigger="recompute", target=target)
    return store_plan(conn, plan, actor_id)


def current_plan(conn) -> dict | None:
    row = conn.execute(
        "SELECT * FROM reserve_consolidations WHERE status = 'active' ORDER BY id DESC LIMIT 1",
    ).fetchone()
    return _assemble_plan(conn, row)


def current_or_refresh(conn) -> dict:
    """返回当前合算单；若开单拟合/完工导致计入集合变化则顺手重算一张新快照。"""
    plan = current_plan(conn)
    eligible = conn.execute(
        "SELECT count(*) AS n, coalesce(max(id), 0) AS max_id "
        "FROM lining_cards WHERE state IN ('estimated', 'issued')",
    ).fetchone()
    batch_ids = [b["card_id"] for b in plan["batches"]] if plan else []
    stale = (
        plan is None
        or len(batch_ids) != int(eligible["n"])
        or (batch_ids and max(batch_ids) != int(eligible["max_id"]))
        or (not batch_ids and int(eligible["max_id"]) != 0)
    )
    if stale:
        return recompute(conn, None)
    return plan


def plan_by_code(conn, code: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM reserve_consolidations WHERE code = %s", (code,),
    ).fetchone()
    return _assemble_plan(conn, row)


def plan_for_card_id(conn, card_id: int) -> dict | None:
    row = conn.execute(
        "SELECT p.* FROM reserve_plan_batches b "
        "JOIN reserve_consolidations p ON p.id = b.plan_id "
        "WHERE b.card_id = %s ORDER BY p.id DESC LIMIT 1",
        (card_id,),
    ).fetchone()
    plan = _assemble_plan(conn, row)
    if plan is not None:
        plan["lookup_match"] = "card_id"
        plan["lookup_key"] = str(card_id)
    return plan


def lookup_requisition(conn, key: str) -> dict | None:
    """领线单查询：先按合算单号，再按批次号，最后按发袋号对回快照。"""
    plan = plan_by_code(conn, key)
    if plan is not None:
        plan["lookup_match"] = "plan_code"
        return plan
    batch_row = conn.execute(
        "SELECT p.id FROM reserve_plan_batches b "
        "JOIN reserve_consolidations p ON p.id = b.plan_id "
        "WHERE b.batch_code = %s ORDER BY p.id DESC LIMIT 1",
        (key,),
    ).fetchone()
    if batch_row is not None:
        plan = _assemble_plan(
            conn,
            conn.execute("SELECT * FROM reserve_consolidations WHERE id = %s",
                         (batch_row["id"],)).fetchone(),
        )
        plan["lookup_match"] = "batch_code"
        plan["lookup_key"] = key
        return plan
    issue_row = conn.execute(
        "SELECT c.id AS card_id FROM lining_issues i "
        "JOIN lining_cards c ON c.id = i.card_id WHERE i.bag_code = %s",
        (key,),
    ).fetchone()
    if issue_row is not None:
        linked = conn.execute(
            "SELECT p.id FROM reserve_plan_batches b "
            "JOIN reserve_consolidations p ON p.id = b.plan_id "
            "WHERE b.card_id = %s ORDER BY p.id DESC LIMIT 1",
            (issue_row["card_id"],),
        ).fetchone()
        if linked is not None:
            plan = _assemble_plan(
                conn,
                conn.execute("SELECT * FROM reserve_consolidations WHERE id = %s",
                             (linked["id"],)).fetchone(),
            )
            plan["lookup_match"] = "bag_code"
            plan["lookup_key"] = key
            return plan
    return None


def list_plans(conn, limit: int) -> list[dict]:
    return conn.execute(
        "SELECT p.id, p.code, p.trigger, p.status, p.target_probability, "
        "p.joint_probability, p.feasible, p.created_at, p.created_by, "
        "(SELECT count(*) FROM reserve_plan_batches b WHERE b.plan_id = p.id) AS batch_count "
        "FROM reserve_consolidations p ORDER BY p.id DESC LIMIT %s",
        (limit,),
    ).fetchall()


# --------------------------------------------------------------------------- #
# 完工回执（幂等）与批次移出
# --------------------------------------------------------------------------- #

def _receipt_dict(conn, row) -> dict:
    result = dict(row)
    if row["plan_code"]:
        result["plan"] = plan_by_code(conn, row["plan_code"])
    return result


def get_receipt(conn, receipt_code: str) -> dict:
    row = conn.execute(
        "SELECT * FROM completion_receipts WHERE receipt_code = %s", (receipt_code,),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Completion receipt not found")
    return _receipt_dict(conn, row)


def _replay_applied(conn, existing) -> dict:
    return {
        "receipt_code": existing["receipt_code"],
        "card_id": existing["card_id"],
        "status": "applied",
        "idempotent": True,
        "plan_code": existing["plan_code"],
        "released_grams": existing["released"],
        "applied_at": existing["applied_at"],
        "plan": plan_by_code(conn, existing["plan_code"]) if existing["plan_code"] else None,
    }


def _apply_completion(conn, receipt_row, actor_id: int) -> dict:
    """在保存点内移出批次并重算；失败回滚本次重算，原预留保持不动。"""
    code = receipt_row["receipt_code"]
    card_id = receipt_row["card_id"]

    # 并发下同一批的第二张回执在此串行：已完工的批直接冲突，不产生“重算失败”留痕
    card = card_store.card(conn, card_id, lock=True)
    if card["state"] == "completed":
        raise DomainError(409, "Batch already completed; replay the original receipt code")

    old_plan = current_plan(conn)
    old_reserved = {c["color"]: c["reserved_grams"] for c in old_plan["colors"]} if old_plan else {}

    try:
        with conn.transaction():  # 嵌套事务 => SAVEPOINT，失败只回滚重算
            plan = build_plan(conn, trigger="completion", exclude_card_id=card_id)
            stored = store_plan(conn, plan, actor_id)

            conn.execute(
                "UPDATE lining_cards SET state = 'completed' WHERE id = %s", (card_id,),
            )

            new_reserved = {c["color"]: c["reserved_grams"] for c in stored["colors"]}
            released = {
                color: int(max(0, old_reserved.get(color, 0) - new_reserved.get(color, 0)))
                for color in COLORS
            }
            conn.execute(
                "UPDATE completion_receipts SET status = 'applied', plan_code = %s, "
                "released = %s, error = NULL, applied_at = now() "
                "WHERE receipt_code = %s",
                (stored["code"], Jsonb(released), code),
            )
    except Exception as exc:  # 重算失败：保留原预留，回执留痕为 failed
        detail = exc.detail if isinstance(exc, DomainError) else "Recompute failed; previous reservation retained"
        log.exception("Completion receipt %s recompute failed", code)
        conn.execute(
            "UPDATE completion_receipts SET status = 'failed', error = %s "
            "WHERE receipt_code = %s",
            (str(detail)[:500], code),
        )
        retained = current_plan(conn)
        return {
            "receipt_code": code,
            "card_id": card_id,
            "status": "failed",
            "idempotent": False,
            "detail": detail,
            "retained_plan_code": retained["code"] if retained else None,
            "plan": retained,
        }

    fresh = conn.execute(
        "SELECT * FROM completion_receipts WHERE receipt_code = %s", (code,),
    ).fetchone()
    return {
        "receipt_code": code,
        "card_id": card_id,
        "batch_code": card["code"],
        "status": "applied",
        "idempotent": False,
        "plan_code": fresh["plan_code"],
        "released_grams": fresh["released"],
        "applied_at": fresh["applied_at"],
        "plan": plan_by_code(conn, fresh["plan_code"]),
    }


def submit_receipt(conn, body, actor_id: int) -> dict:
    if body.card_id is not None:
        card_id = body.card_id
    elif body.card_code:
        card_row = conn.execute(
            "SELECT id FROM lining_cards WHERE code = %s", (body.card_code,),
        ).fetchone()
        if card_row is None:
            raise DomainError(404, f"Batch {body.card_code} not found")
        card_id = card_row["id"]
    else:
        raise DomainError(422, "card_id or card_code is required")

    code = body.receipt_code
    existing = conn.execute(
        "SELECT * FROM completion_receipts WHERE receipt_code = %s", (code,),
    ).fetchone()
    if existing is not None:
        if existing["card_id"] != card_id:
            raise DomainError(409, "Receipt code was already used for another batch")
        if existing["status"] == "applied":
            return _replay_applied(conn, existing)
        # 同回执上次重算失败：允许用同一回执码重试，成功前不释放任何预留
        return _apply_completion(conn, existing, actor_id)

    inserted = conn.execute(
        "INSERT INTO completion_receipts (receipt_code, card_id, actor, note, status) "
        "VALUES (%s, %s, %s, %s, 'received') "
        "ON CONFLICT (receipt_code) DO NOTHING RETURNING receipt_code",
        (code, card_id, actor_id, body.note),
    ).fetchone()
    if inserted is None:  # 并发下同码回执已被别人插入
        existing = conn.execute(
            "SELECT * FROM completion_receipts WHERE receipt_code = %s", (code,),
        ).fetchone()
        if existing["status"] == "applied":
            return _replay_applied(conn, existing)
        return _apply_completion(conn, existing, actor_id)

    receipt_row = conn.execute(
        "SELECT * FROM completion_receipts WHERE receipt_code = %s", (code,),
    ).fetchone()
    return _apply_completion(conn, receipt_row, actor_id)
