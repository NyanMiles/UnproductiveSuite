import re
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from admin import parse_date
from catalog import admin_required, check_csrf, database
from fulfillment import PRIORITIES
from inventory import event, expired, lock_product, parse_quantity


production_bp = Blueprint("production", __name__, url_prefix="/catalog/admin/production")


@production_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@production_bp.get("/")
@admin_required
def backlog():
    product_filter = request.args.get("product", "").strip()
    date_filter = request.args.get("delivery_date", "").strip()
    try:
        deadline = parse_date(date_filter)
    except ValueError:
        abort(400, description="Invalid delivery date.")
    with database() as db:
        db.cursor.execute(
            "SELECT i.product_id, i.name, i.quantity, i.prepared_quantity, o.id AS order_id, "
            "o.customer_name, o.estimated_delivery_date, o.scheduled_delivery_date "
            "FROM shop_order_items i JOIN shop_orders o ON o.id=i.order_id WHERE o.status IN ('NEW','PREPARING') "
            "ORDER BY i.product_id, o.id"
        )
        items = db.cursor.fetchall()
        db.cursor.execute(
            "SELECT l.id, l.product_id, l.quantity, l.expiration_date, "
            "COALESCE((SELECT SUM(r.quantity) FROM shop_stock_reservations r WHERE r.lot_id=l.id),0) AS reserved "
            "FROM shop_stock_lots l"
        )
        lots = list(db.cursor.fetchall())
        db.cursor.execute(
            "SELECT r.order_id, l.product_id, l.expiration_date, r.quantity "
            "FROM shop_stock_reservations r JOIN shop_stock_lots l ON l.id=r.lot_id"
        )
        reservations = db.cursor.fetchall()
        db.cursor.execute("SELECT product_id, priority FROM shop_production_priorities")
        priorities = {row["product_id"]: row["priority"] for row in db.cursor.fetchall()}
    reserved_by_order = {}
    for row in reservations:
        if not expired(row):
            key = (row["order_id"], row["product_id"])
            reserved_by_order[key] = reserved_by_order.get(key, 0) + row["quantity"]
    grouped = {}
    for item in items:
        due = item["scheduled_delivery_date"] or item["estimated_delivery_date"]
        if product_filter.lower() not in item["name"].lower() or (deadline and (not due or str(due) > str(deadline))):
            continue
        product_id = item["product_id"]
        group = grouped.setdefault(product_id, {
            "id": product_id, "name": item["name"], "demand": 0, "prepared": 0, "outstanding": 0,
            "coverage": 0, "orders": [], "earliest": None, "priority": priorities.get(product_id, "NORMAL"),
        })
        outstanding = item["quantity"] - item["prepared_quantity"]
        group["demand"] += item["quantity"]
        group["prepared"] += item["prepared_quantity"]
        group["outstanding"] += outstanding
        group["coverage"] += min(outstanding, reserved_by_order.get((item["order_id"], product_id), 0))
        group["orders"].append(item)
        if due and (not group["earliest"] or str(due) < str(group["earliest"])):
            group["earliest"] = due
    for group in grouped.values():
        product_lots = [lot for lot in lots if lot["product_id"] == group["id"]]
        group["reserved"] = sum(lot["reserved"] for lot in product_lots)
        group["available"] = sum(lot["quantity"] - lot["reserved"] for lot in product_lots if not expired(lot))
        group["required"] = max(0, group["outstanding"] - group["coverage"] - group["available"])
    rank = {"URGENT": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
    groups = sorted(grouped.values(), key=lambda group: (rank[group["priority"]], group["name"].lower(), group["id"]))
    return render_template("production_backlog.html", groups=groups, priorities=PRIORITIES,
                           product_filter=product_filter, date_filter=date_filter)


@production_bp.post("/<int:product_id>/priority")
@admin_required
def priority(product_id):
    check_csrf()
    value = request.form.get("priority", "")
    if value not in PRIORITIES:
        abort(400)
    with database() as db:
        lock_product(db.cursor, product_id)
        db.cursor.execute(
            "INSERT INTO shop_production_priorities (product_id, priority) VALUES (%s,%s) "
            "ON DUPLICATE KEY UPDATE priority=VALUES(priority)", (product_id, value),
        )
        db.connection.commit()
    return redirect(url_for("production.backlog"))


@production_bp.route("/batches", methods=["GET", "POST"])
@admin_required
def batches():
    if request.method == "POST":
        check_csrf()
        try:
            raw_product = request.form.get("product_id", "")
            if not re.fullmatch(r"[1-9][0-9]{0,9}", raw_product):
                raise ValueError("Choose a valid product.")
            product_id = int(raw_product)
            planned = parse_quantity(request.form.get("planned_quantity", ""), positive=True)
            ids = request.form.getlist("order_id")
            if any(not re.fullmatch(r"[1-9][0-9]{0,19}", value) or int(value) > 18446744073709551615 for value in ids):
                raise ValueError("Choose valid orders.")
            order_ids = sorted({int(value) for value in ids})
            notes = request.form.get("notes", "").strip()
            if len(notes.encode("utf-8")) > 65535:
                raise ValueError("Notes are too long.")
            with database() as db:
                for order_id in order_ids:
                    db.cursor.execute(
                        "SELECT o.status FROM shop_orders o JOIN shop_order_items i ON i.order_id=o.id "
                        "WHERE o.id=%s AND i.product_id=%s FOR UPDATE", (order_id, product_id),
                    )
                    order = db.cursor.fetchone()
                    if not order or order["status"] not in ("NEW", "PREPARING"):
                        raise ValueError("Selected orders must be new or preparing and contain the product.")
                product = lock_product(db.cursor, product_id)
                db.cursor.execute(
                    "INSERT INTO shop_production_batches "
                    "(product_id, product_name, planned_quantity, status, notes, created_at) "
                    "VALUES (%s,%s,%s,'PLANNED',%s,UTC_TIMESTAMP())",
                    (product_id, product["name"], planned, notes or None),
                )
                batch_id = db.cursor.lastrowid
                for order_id in order_ids:
                    db.cursor.execute("INSERT INTO shop_production_batch_orders (batch_id,order_id) VALUES (%s,%s)",
                                      (batch_id, order_id))
                db.connection.commit()
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("production.backlog"))
        flash("Production batch created.", "success")
        return redirect(url_for("production.batch", batch_id=batch_id))
    with database() as db:
        db.cursor.execute("SELECT * FROM shop_production_batches ORDER BY id DESC")
        rows = db.cursor.fetchall()
    return render_template("production_batches.html", batches=rows)


@production_bp.route("/batches/<int:batch_id>", methods=["GET", "POST"])
@admin_required
def batch(batch_id):
    if request.method == "POST":
        check_csrf()
        try:
            expected = request.form.get("expected_status", "")
            target = request.form.get("status", "")
            version = parse_quantity(request.form.get("expected_version", ""))
            transitions = {"PLANNED": ("PLANNED", "IN_PROGRESS", "COMPLETED", "CANCELLED"),
                           "IN_PROGRESS": ("IN_PROGRESS", "COMPLETED", "CANCELLED")}
            if target not in transitions.get(expected, ()):
                raise ValueError("Invalid production status transition.")
            produced = parse_quantity(request.form.get("produced_quantity", ""))
            defective = parse_quantity(request.form.get("defective_quantity", ""))
            production_date = parse_date(request.form.get("production_date", "").strip())
            expiration_date = parse_date(request.form.get("expiration_date", "").strip())
            notes = request.form.get("notes", "").strip()
            if defective > produced or len(notes.encode("utf-8")) > 65535:
                raise ValueError("Defective quantity cannot exceed produced quantity, and notes must fit.")
            if target == "COMPLETED" and not production_date:
                raise ValueError("Enter the production date before completing the batch.")
            if expiration_date and production_date and expiration_date < production_date:
                raise ValueError("Expiration cannot precede production.")
            with database() as db:
                db.cursor.execute("SELECT * FROM shop_production_batches WHERE id=%s FOR UPDATE", (batch_id,))
                row = db.cursor.fetchone()
                if not row:
                    abort(404)
                if row["status"] != expected or row["version"] != version:
                    raise ValueError("Batch changed. Review it before updating.")
                if version == 4294967295:
                    raise ValueError("Batch version limit reached.")
                lock_product(db.cursor, row["product_id"])
                db.cursor.execute(
                    "UPDATE shop_production_batches SET produced_quantity=%s, defective_quantity=%s, "
                    "production_date=%s, expiration_date=%s, notes=%s, status=%s, version=version+1 WHERE id=%s",
                    (produced, defective, production_date, expiration_date, notes or None, target, batch_id),
                )
                accepted = produced - defective
                if target == "COMPLETED" and accepted:
                    db.cursor.execute(
                        "INSERT INTO shop_stock_lots (product_id, quantity, expiration_date, batch_id, created_at) "
                        "VALUES (%s,%s,%s,%s,UTC_TIMESTAMP())",
                        (row["product_id"], accepted, expiration_date, batch_id),
                    )
                    event(db.cursor, row["product_id"], db.cursor.lastrowid, "PRODUCTION", accepted, batch_id=batch_id)
                db.connection.commit()
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash("Production batch updated.", "success")
        return redirect(url_for("production.batch", batch_id=batch_id))
    with database() as db:
        db.cursor.execute("SELECT * FROM shop_production_batches WHERE id=%s", (batch_id,))
        row = db.cursor.fetchone()
        if not row:
            abort(404)
        db.cursor.execute(
            "SELECT o.id, o.customer_name, i.quantity, i.prepared_quantity, "
            "o.estimated_delivery_date, o.scheduled_delivery_date FROM shop_production_batch_orders b "
            "JOIN shop_orders o ON o.id=b.order_id "
            "JOIN shop_order_items i ON i.order_id=o.id AND i.product_id=%s "
            "WHERE b.batch_id=%s ORDER BY o.id", (row["product_id"], batch_id),
        )
        orders = db.cursor.fetchall()
    return render_template("production_batch.html", batch=row, orders=orders, printing=request.args.get("print") == "1")
