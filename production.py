import re
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from admin import parse_date
from cart import MAX_QUANTITY
from catalog import admin_required, check_csrf, database
from fulfillment import PRIORITIES
from inventory import event, lock_product, lot_rows, parse_quantity


production_bp = Blueprint("production", __name__, url_prefix="/catalog/admin/production")


@production_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def queue_data(cursor):
    cursor.execute(
        "SELECT i.product_id, COALESCE(p.name,i.name) AS name, p.sku, p.image_url, i.quantity, "
        "o.id AS order_id, COALESCE(o.customer_name,c.name) AS customer_name, o.priority, "
        "o.estimated_delivery_date, COALESCE((SELECT MIN(e.created_at) FROM shop_order_status_events e "
        "WHERE e.order_id=o.id AND e.kind='ORDER' AND e.status IN ('IN_FULFILLMENT','READY_FOR_DELIVERY')), "
        "o.created_at) AS approved_at, "
        "COALESCE((SELECT SUM(a.quantity) FROM shop_order_allocations a "
        "JOIN shop_stock_lots s ON s.id=a.lot_id WHERE a.order_id=i.order_id "
        "AND s.product_id=i.product_id),0) AS allocated "
        "FROM shop_order_items i JOIN shop_orders o ON o.id=i.order_id "
        "JOIN shop_customers c ON c.id=o.customer_id LEFT JOIN catalog_products p ON p.id=i.product_id "
        "WHERE o.status IN ('IN_FULFILLMENT','READY_FOR_DELIVERY') ORDER BY i.product_id, o.id"
    )
    items = cursor.fetchall()
    cursor.execute(
        "SELECT l.product_id, l.quantity, "
        "COALESCE((SELECT SUM(a.quantity) FROM shop_order_allocations a WHERE a.lot_id=l.id),0) AS allocated "
        "FROM shop_stock_lots l"
    )
    lots = cursor.fetchall()
    today = datetime.now(timezone.utc).date()
    cursor.execute(
        "SELECT COALESCE(SUM(quantity),0) AS produced FROM shop_stock_events "
        "WHERE action='PRODUCTION' AND quantity>0 AND created_at >= %s AND created_at < %s",
        (today, today + timedelta(days=1)),
    )
    produced_today = int(cursor.fetchone()["produced"])
    grouped = {}
    rank = {"URGENT": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
    for item in items:
        allocated = int(item["allocated"])
        if allocated > item["quantity"]:
            abort(409, description="Order allocations exceed ordered quantity; reconcile inventory before production.")
        outstanding = item["quantity"] - allocated
        if not outstanding:
            continue
        if item["priority"] not in rank:
            abort(409, description="An order has an invalid priority; correct it before production.")
        product_id = item["product_id"]
        group = grouped.setdefault(product_id, {
            "id": product_id, "name": item["name"], "sku": item["sku"], "image_url": item["image_url"],
            "outstanding": 0, "available": 0, "orders": [], "earliest": None,
            "priority": item["priority"], "oldest": item["approved_at"],
        })
        group["outstanding"] += outstanding
        item["remaining"] = outstanding
        group["orders"].append(item)
        due = item["estimated_delivery_date"]
        if due and (not group["earliest"] or str(due) < str(group["earliest"])):
            group["earliest"] = due
        if rank[item["priority"]] < rank[group["priority"]]:
            group["priority"] = item["priority"]
        if item["approved_at"] and (not group["oldest"] or str(item["approved_at"]) < str(group["oldest"])):
            group["oldest"] = item["approved_at"]
    for lot in lots:
        if lot["product_id"] not in grouped:
            continue
        allocated = int(lot["allocated"])
        if allocated > lot["quantity"]:
            abort(409, description="Allocations exceed on-hand stock; reconcile inventory before production.")
        grouped[lot["product_id"]]["available"] += lot["quantity"] - allocated
    for group in grouped.values():
        group["required"] = max(0, group["outstanding"] - group["available"])
        group["coverage"] = round(min(group["available"], group["outstanding"]) * 100 / group["outstanding"], 1)
    groups = sorted(grouped.values(), key=lambda group: (
        rank[group["priority"]], str(group["earliest"] or "9999-12-31"),
        str(group["oldest"] or "9999-12-31"), group["name"].casefold(), group["id"],
    ))
    return groups, {
        "units": sum(group["required"] for group in groups),
        "products": sum(group["required"] > 0 for group in groups),
        "produced_today": produced_today,
    }


@production_bp.get("/")
@admin_required
def backlog():
    product_filter = request.args.get("product", "").strip()
    date_filter = request.args.get("delivery_date", "").strip()
    priority_filter = request.args.get("priority", "")
    view = request.args.get("view", "required")
    if view not in ("required", "all") or priority_filter not in ("", *PRIORITIES):
        abort(400, description="Invalid production filter.")
    try:
        deadline = parse_date(date_filter)
    except ValueError:
        abort(400, description="Invalid delivery date.")
    with database() as db:
        groups, totals = queue_data(db.cursor)
    groups = [
        group for group in groups
        if (view == "all" or group["required"] > 0)
        and (not priority_filter or group["priority"] == priority_filter)
        and (not deadline or (group["earliest"] and str(group["earliest"]) <= str(deadline)))
        and (product_filter.casefold() in group["name"].casefold()
             or product_filter.casefold() in (group["sku"] or "").casefold())
    ]
    return render_template(
        "production_backlog.html", groups=groups, totals=totals, priorities=PRIORITIES,
        product_filter=product_filter, date_filter=date_filter, priority_filter=priority_filter, view=view,
    )


@production_bp.post("/<int:product_id>/register")
@admin_required
def register(product_id):
    check_csrf()
    try:
        quantity = parse_quantity(request.form.get("quantity", ""), positive=True)
        notes = request.form.get("notes", "").strip()
        if len(notes.encode("utf-8")) > 65535:
            raise ValueError("Notes must be no more than 65535 bytes.")
        with database() as db:
            lock_product(db.cursor, product_id)
            lots = lot_rows(db.cursor, product_id)
            if any(lot["reserved"] > lot["quantity"] for lot in lots):
                raise ValueError("Inventory or allocation data needs reconciliation.")
            if sum(lot["quantity"] for lot in lots) + quantity > MAX_QUANTITY:
                raise ValueError("On-hand stock exceeds the supported quantity.")
            db.cursor.execute(
                "INSERT INTO shop_stock_lots (product_id, quantity, created_at) VALUES (%s,%s,UTC_TIMESTAMP())",
                (product_id, quantity),
            )
            event(db.cursor, product_id, db.cursor.lastrowid, "PRODUCTION", quantity,
                  note=notes or "Production registered")
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Production registered. Allocate stock to orders separately.", "success")
    return redirect(url_for("production.backlog"))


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
                    if not order or order["status"] not in ("PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY"):
                        raise ValueError("Selected orders must be active and contain the product.")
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
            notes = request.form.get("notes", "").strip()
            if defective > produced or len(notes.encode("utf-8")) > 65535:
                raise ValueError("Defective quantity cannot exceed produced quantity, and notes must fit.")
            if target == "COMPLETED" and not production_date:
                raise ValueError("Enter the production date before completing the batch.")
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
                accepted = produced - defective
                if target == "COMPLETED" and accepted:
                    lots = lot_rows(db.cursor, row["product_id"])
                    if any(lot["reserved"] > lot["quantity"] for lot in lots):
                        raise ValueError("Inventory or allocation data needs reconciliation.")
                    if sum(lot["quantity"] for lot in lots) + accepted > MAX_QUANTITY:
                        raise ValueError("On-hand stock exceeds the supported quantity.")
                db.cursor.execute(
                    "UPDATE shop_production_batches SET produced_quantity=%s, defective_quantity=%s, "
                    "production_date=%s, notes=%s, status=%s, version=version+1 WHERE id=%s",
                    (produced, defective, production_date, notes or None, target, batch_id),
                )
                if target == "COMPLETED" and accepted:
                    db.cursor.execute(
                        "INSERT INTO shop_stock_lots (product_id, quantity, expiration_date, batch_id, created_at) "
                        "VALUES (%s,%s,%s,%s,UTC_TIMESTAMP())",
                        (row["product_id"], accepted, row["expiration_date"], batch_id),
                    )
                    event(db.cursor, row["product_id"], db.cursor.lastrowid, "PRODUCTION", accepted,
                          batch_id=batch_id, note="Completed production batch")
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
            "SELECT o.id, o.customer_name, i.quantity, "
            "o.estimated_delivery_date, o.scheduled_delivery_date FROM shop_production_batch_orders b "
            "JOIN shop_orders o ON o.id=b.order_id "
            "JOIN shop_order_items i ON i.order_id=o.id AND i.product_id=%s "
            "WHERE b.batch_id=%s ORDER BY o.id", (row["product_id"], batch_id),
        )
        orders = db.cursor.fetchall()
    return render_template("production_batch.html", batch=row, orders=orders, printing=request.args.get("print") == "1")
