from core.errors import DomainError


def card(conn, item, *, lock=False):
    query = "SELECT * FROM lining_cards WHERE id=%s"
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query, (item,)).fetchone()
    if row is None:
        raise DomainError(404, "Thread allocation card not found")
    return row


def detail(conn, item):
    row = card(conn, item)
    row["portions"] = conn.execute(
        "SELECT color,fraction,grams FROM color_portions WHERE card_id=%s ORDER BY color", (item,),
    ).fetchall()
    row["issue"] = conn.execute("SELECT * FROM lining_issues WHERE card_id=%s", (item,)).fetchone()
    row["debited"] = conn.execute("SELECT * FROM issued_colors WHERE card_id=%s ORDER BY color", (item,)).fetchall()
    row["reserve_plan"] = conn.execute(
        "SELECT p.code, p.status, p.trigger, p.joint_probability, p.target_probability, "
        "p.feasible, p.created_at "
        "FROM reserve_plan_batches b JOIN reserve_consolidations p ON p.id = b.plan_id "
        "WHERE b.card_id=%s ORDER BY p.id DESC LIMIT 1",
        (item,),
    ).fetchone()
    row["completion_receipt"] = conn.execute(
        "SELECT receipt_code, status, plan_code, released, created_at, applied_at, error "
        "FROM completion_receipts WHERE card_id=%s ORDER BY created_at DESC LIMIT 1",
        (item,),
    ).fetchone()
    return row
