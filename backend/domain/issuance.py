from core.errors import DomainError
from domain import card_store, reserve


def issue(conn, item, bag, actor):
    card = card_store.card(conn, item, lock=True)
    if card["state"] != "estimated" or card["requester"] == actor:
        raise DomainError(409, "A prepared color plan requires a separate issuing account")

    # 全局合算锁先于库存行锁，保证与回执重算/并发发袋按同一顺序串行，避免死锁
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (reserve.ADVISORY_LOCK_ID,))

    # 固定按颜色排序加锁 thread_bins（与既有发袋一致的加锁顺序）
    bins = conn.execute(
        "SELECT color, grams AS before_grams, backup_floor "
        "FROM thread_bins ORDER BY color FOR UPDATE",
    ).fetchall()
    bin_by_color = {row["color"]: row for row in bins}

    lines = conn.execute(
        "SELECT p.color, p.grams AS debit "
        "FROM color_portions p WHERE p.card_id=%s ORDER BY p.color",
        (item,),
    ).fetchall()
    debit_by_color = {row["color"]: int(row["debit"]) for row in lines}

    # 第一道：既有固定备用下限检查（扣线后不得击穿 backup_floor）
    shortages = [
        row["color"]
        for row in lines
        if bin_by_color[row["color"]]["before_grams"] - int(row["debit"])
        < bin_by_color[row["color"]]["backup_floor"]
    ]
    if shortages:
        raise DomainError(409, "Issue would consume the backup thread of: " + ", ".join(shortages))

    # 第二道：跨批 95% 三色联合够用合算。新批（本卡）也计入集合；
    # 扣线后必须仍能同时留住“固定备用 + 最轻概率备用”，否则整袋停发、不写任何记录。
    plan = reserve.build_plan(conn, trigger="issue")
    gaps = []
    for color_row in plan["colors"]:
        color = color_row["color"]
        after_issue = int(bin_by_color[color]["before_grams"]) - debit_by_color[color]
        if after_issue < color_row["reserved_grams"]:
            gaps.append(
                f"{color}: after issue {after_issue}g < reserved "
                f"{color_row['reserved_grams']}g "
                f"(fixed {color_row['fixed_floor']} + safety {color_row['safety_grams']})",
            )
    if gaps:
        raise DomainError(
            409,
            "Whole bag stopped: aggregate three-color reserve cannot keep joint "
            "coverage >= 0.95 after deduction; " + "; ".join(gaps),
        )

    conn.execute(
        "INSERT INTO lining_issues(card_id,bag_code,issuer) VALUES (%s,%s,%s)",
        (item, bag, actor),
    )
    for line in lines:
        color = line["color"]
        debit = int(line["debit"])
        before = int(bin_by_color[color]["before_grams"])
        floor = int(bin_by_color[color]["backup_floor"])
        after = before - debit
        conn.execute("UPDATE thread_bins SET grams=%s WHERE color=%s", (after, color))
        conn.execute(
            "INSERT INTO issued_colors(card_id,color,debited_grams,before_grams,after_grams,held_backup) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (item, color, debit, before, after, floor),
        )
    conn.execute("UPDATE lining_cards SET state='issued' WHERE id=%s", (item,))

    # 这张领线单记录的是发袋当时的合算：本批已进入“仍在绣”集合，按在绣批留返工备用
    for batch in plan["batches"]:
        if batch["card_id"] == item:
            batch["phase"] = "embroidering"

    # 落一张“当时合算”的领线单快照，回给发袋凭证以便对账
    stored_plan = reserve.store_plan(conn, plan, actor)

    detail = card_store.detail(conn, item)
    detail["reserve_plan_code"] = stored_plan["code"]
    detail["reserve_plan"] = {
        "code": stored_plan["code"],
        "joint_probability": stored_plan["joint_probability"],
        "target_probability": stored_plan["target_probability"],
        "feasible": stored_plan["feasible"],
        "reserved_grams_by_color": stored_plan["reserved_grams_by_color"],
        "included_batch_codes": stored_plan["included_batch_codes"],
    }
    return detail
