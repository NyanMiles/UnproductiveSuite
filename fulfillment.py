import re
from datetime import datetime

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from admin import SOURCES, parse_date
from cart import record_status
from catalog import admin_required, check_csrf, database
from inventory import (change_allocation, consume_allocated, delivered_without_stock, lock_product, lot_rows,
                       order_lot_allocations, parse_quantity, release_order)


fulfillment_bp = Blueprint("fulfillment", __name__, url_prefix="/catalog/admin/fulfillment")
STATES = ("PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY", "DELIVERED", "CANCELLED")
PRIORITIES = ("LOW", "NORMAL", "HIGH", "URGENT")
PAYMENTS = ("UNPAID", "PARTIALLY_PAID", "PAID", "REFUNDED")
METHODS = ("PICKUP", "PERSONAL_DELIVERY", "OTHER")
ACTIVE_STATES = ("PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY")
SORTS = {
    "order": "o.id", "customer": "c.name", "source": "o.source",
    "status": "o.status", "created": "o.created_at",
    "estimated": "o.estimated_delivery_date", "scheduled": "o.scheduled_delivery_date",
    "priority": "CASE o.priority WHEN 'URGENT' THEN 4 WHEN 'HIGH' THEN 3 WHEN 'NORMAL' THEN 2 ELSE 1 END",
    "product": "(SELECT MIN(i.name) FROM shop_order_items i WHERE i.order_id=o.id)",
}


@fulfillment_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@fulfillment_bp.get("/")
@admin_required
def index():
    view = request.args.get("view", "board")
    sort = request.args.get("sort", "order")
    direction = request.args.get("direction", "desc")
    if view not in ("board", "list") or sort not in SORTS or direction not in ("asc", "desc"):
        abort(400, description="Invalid fulfillment view or sort.")
    filters = {name: request.args.get(name, "").strip() for name in (
        "number", "customer", "source", "status", "created", "estimated", "scheduled", "priority", "product",
        "scheduled_only",
    )}
    where = ["o.status IN ('PENDING_REVIEW','IN_FULFILLMENT','READY_FOR_DELIVERY','DELIVERED')"]
    values = []
    if filters["scheduled_only"]:
        if filters["scheduled_only"] != "1":
            abort(400, description="Invalid scheduled delivery filter.")
        where.append("o.scheduled_delivery_date IS NOT NULL")
    if filters["number"]:
        match = re.fullmatch(r"(?:ORD-)?0*([1-9][0-9]{0,19})", filters["number"], re.IGNORECASE)
        if not match or int(match.group(1)) > 18446744073709551615:
            abort(400, description="Invalid order number.")
        where.append("o.id=%s")
        values.append(int(match.group(1)))
    if filters["customer"]:
        where.append("(c.name LIKE %s OR c.phone LIKE %s OR o.customer_name LIKE %s OR o.customer_phone LIKE %s)")
        values.extend(["%" + filters["customer"] + "%"] * 4)
    for key, allowed, column in (
        ("source", SOURCES, "o.source"), ("status", STATES[:-1], "o.status"),
        ("priority", PRIORITIES, "o.priority"),
    ):
        if filters[key]:
            if filters[key] not in allowed:
                abort(400, description=f"Invalid {key} filter.")
            where.append(column + "=%s")
            values.append(filters[key])
    for key, column in (
        ("created", "DATE(o.created_at)"), ("estimated", "o.estimated_delivery_date"),
        ("scheduled", "o.scheduled_delivery_date"),
    ):
        if filters[key]:
            try:
                parsed = parse_date(filters[key])
            except ValueError:
                abort(400, description=f"Invalid {key} date.")
            where.append(column + "=%s")
            values.append(parsed)
    if filters["product"]:
        where.append("EXISTS (SELECT 1 FROM shop_order_items f WHERE f.order_id=o.id AND f.name LIKE %s)")
        values.append("%" + filters["product"] + "%")
    query = (
        "SELECT o.id, o.customer_name, o.customer_phone, o.source, o.status, o.priority, "
        "o.created_at, o.estimated_delivery_date, o.scheduled_delivery_date, c.name AS account_name, "
        "CASE WHEN o.status='DELIVERED' THEN 0 ELSE "
        "COALESCE((SELECT SUM(i.quantity) FROM shop_order_items i WHERE i.order_id=o.id),0) - "
        "COALESCE((SELECT SUM(a.quantity) FROM shop_order_allocations a WHERE a.order_id=o.id),0) END "
        "AS outstanding FROM shop_orders o JOIN shop_customers c ON c.id=o.customer_id WHERE "
        + " AND ".join(where) + " ORDER BY " + SORTS[sort] + " " + direction.upper() + ", o.id DESC"
    )
    with database() as db:
        db.cursor.execute(query, tuple(values))
        orders = list(db.cursor.fetchall())
        db.cursor.execute(
            "SELECT o.status, o.estimated_delivery_date, o.scheduled_delivery_date, "
            "CASE WHEN o.status='DELIVERED' THEN 0 ELSE "
            "COALESCE((SELECT SUM(i.quantity) FROM shop_order_items i WHERE i.order_id=o.id),0) - "
            "COALESCE((SELECT SUM(a.quantity) FROM shop_order_allocations a WHERE a.order_id=o.id),0) END "
            "AS outstanding FROM shop_orders o "
            "WHERE o.status IN ('PENDING_REVIEW','IN_FULFILLMENT','READY_FOR_DELIVERY','DELIVERED')"
        )
        all_active = db.cursor.fetchall()
    today = datetime.utcnow().date()
    metrics = {
        "active": sum(row["status"] != "DELIVERED" for row in all_active),
        "pending": sum(row["status"] == "PENDING_REVIEW" for row in all_active),
        "production": sum(row["status"] == "IN_FULFILLMENT" for row in all_active),
        "ready": sum(row["status"] == "READY_FOR_DELIVERY" for row in all_active),
        "scheduled": sum(bool(row["scheduled_delivery_date"]) and row["status"] != "DELIVERED" for row in all_active),
        "overdue": sum(
            row["status"] != "DELIVERED" and bool(row["scheduled_delivery_date"] or row["estimated_delivery_date"]) and
            parse_date(str(row["scheduled_delivery_date"] or row["estimated_delivery_date"])) < today
            for row in all_active
        ),
        "outstanding": sum(row["outstanding"] for row in all_active),
    }
    return render_template(
        "fulfillment.html", orders=orders, metrics=metrics, states=STATES[:-1], priorities=PRIORITIES,
        sources=SOURCES, sorts=SORTS, filters=filters, view=view, sort=sort, direction=direction,
    )


def locked_order(cursor, order_id):
    cursor.execute(
        "SELECT id, status, payment_status, scheduled_delivery_date, actual_delivery_date "
        "FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,),
    )
    order = cursor.fetchone()
    if not order:
        abort(404)
    return order


def fulfillment_summary(items):
    ordered = sum(item["ordered"] for item in items)
    allocated = sum(item["allocated"] for item in items)
    return {
        "ordered": ordered, "allocated": allocated,
        "remaining": sum(max(0, item["ordered"] - item["allocated"]) for item in items),
        "progress": round(allocated * 100 / ordered, 1) if ordered else 0,
    }


def active_order_summaries(cursor):
    cursor.execute(
        "SELECT o.id, o.customer_name, c.name AS account_name, o.status, o.priority, o.created_at, "
        "o.estimated_delivery_date, o.scheduled_delivery_date, i.product_id, i.quantity, "
        "COALESCE((SELECT SUM(a.quantity) FROM shop_order_allocations a "
        "JOIN shop_stock_lots l ON l.id=a.lot_id "
        "WHERE a.order_id=o.id AND l.product_id=i.product_id),0) AS allocated "
        "FROM shop_orders o JOIN shop_customers c ON c.id=o.customer_id "
        "LEFT JOIN shop_order_items i ON i.order_id=o.id "
        "WHERE o.status IN ('PENDING_REVIEW','IN_FULFILLMENT','READY_FOR_DELIVERY') "
        "ORDER BY o.id, i.product_id"
    )
    orders = {}
    for row in cursor.fetchall():
        order = orders.setdefault(row["id"], {
            key: row[key] for key in ("id", "customer_name", "account_name", "status", "priority",
                                      "created_at", "estimated_delivery_date", "scheduled_delivery_date")
        })
        if "items" not in order:
            order["items"] = []
        if row["product_id"] is not None:
            order["items"].append({"ordered": row["quantity"], "allocated": int(row["allocated"])})
    for order in orders.values():
        order.update(fulfillment_summary(order.pop("items")))
    return list(orders.values())


def fulfillment_state(cursor, order_id, status, lock_products=False):
    cursor.execute(
        "SELECT i.product_id, i.name, i.quantity, p.sku, p.image_url "
        "FROM shop_order_items i LEFT JOIN catalog_products p ON p.id=i.product_id "
        "WHERE i.order_id=%s ORDER BY i.product_id", (order_id,),
    )
    items = list(cursor.fetchall())
    if lock_products:
        for item in items:
            lock_product(cursor, item["product_id"])
    delivered = {}
    no_stock_marker = False
    if status == "DELIVERED":
        cursor.execute(
            "SELECT product_id, -SUM(quantity) AS quantity FROM shop_stock_events "
            "WHERE order_id=%s AND action='CONSUME' GROUP BY product_id", (order_id,),
        )
        delivered = {row["product_id"]: int(row["quantity"]) for row in cursor.fetchall()}
        no_stock_marker = delivered_without_stock(cursor, order_id)
    no_stock = no_stock_marker and not delivered
    details = {}
    result = []
    reconciliation_required = False
    for item in items:
        product_id = item["product_id"]
        lots = lot_rows(cursor, product_id)
        allocations = order_lot_allocations(cursor, order_id, product_id)
        allocated = delivered.get(product_id, 0) if status == "DELIVERED" else sum(allocations.values())
        ordered = item["quantity"]
        available = sum(lot["quantity"] - lot["reserved"] for lot in lots)
        if status in ACTIVE_STATES and (
            allocated > ordered or any(lot["reserved"] > lot["quantity"] for lot in lots)
        ):
            reconciliation_required = True
        details[product_id] = (lots, allocations)
        remaining = 0 if no_stock else max(0, ordered - allocated)
        result.append({
            "product_id": product_id, "name": item["name"], "sku": item["sku"], "image_url": item["image_url"],
            "ordered": ordered, "allocated": allocated, "available": available,
            "remaining": remaining,
            "progress": 100 if no_stock else round(allocated * 100 / ordered, 1) if ordered else 0,
        })
    summary = fulfillment_summary(result)
    if no_stock and result:
        summary["progress"] = 100
        summary["remaining"] = 0
    return {
        "status": status, "items": result, **summary,
        "delivered_without_stock": no_stock,
        "historical_incomplete": status == "DELIVERED" and (
            (no_stock_marker and bool(delivered)) or
            (not no_stock and any(item["allocated"] != item["ordered"] for item in result))
        ),
        "reconciliation_required": reconciliation_required,
    }, details


@fulfillment_bp.get("/<int:order_id>")
@admin_required
def order(order_id):
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.get("/<int:order_id>/state")
@admin_required
def order_state(order_id):
    with database() as db:
        row = locked_order(db.cursor, order_id)
        state, _ = fulfillment_state(db.cursor, order_id, row["status"])
        state["actual_delivery_date"] = str(row["actual_delivery_date"]) if row["actual_delivery_date"] else None
    return jsonify(state)


@fulfillment_bp.post("/<int:order_id>/details")
@admin_required
def save_details(order_id):
    check_csrf()
    try:
        estimated = parse_date(request.form.get("estimated_delivery_date", "").strip())
        priority = request.form.get("priority", "")
        note = request.form.get("note", "").strip()
        if priority not in PRIORITIES or len(note.encode("utf-8")) > 65535:
            raise ValueError("Choose a valid priority and a note of at most 65535 bytes.")
        with database() as db:
            row = locked_order(db.cursor, order_id)
            if row["status"] not in ACTIVE_STATES:
                raise ValueError("Only active orders can be edited here.")
            db.cursor.execute(
                "UPDATE shop_orders SET estimated_delivery_date=%s, priority=%s WHERE id=%s",
                (estimated, priority, order_id),
            )
            if note:
                db.cursor.execute(
                    "INSERT INTO shop_order_internal_notes (order_id, note, created_at) "
                    "VALUES (%s, %s, UTC_TIMESTAMP())", (order_id, note),
                )
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Fulfillment details saved.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


def update_allocations(order_id, product_id=None):
    check_csrf()
    delta = None
    expected = None
    if product_id is not None:
        try:
            if request.form.get("delta") not in ("1", "-1"):
                raise ValueError("Choose one unit to allocate or release.")
            delta = int(request.form["delta"])
            expected = parse_quantity(request.form.get("expected_quantity", ""))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    try:
        with database() as db:
            row = locked_order(db.cursor, order_id)
            if row["status"] not in ACTIVE_STATES:
                raise ValueError("Fulfillment is read-only for this order.")
            if row["status"] == "PENDING_REVIEW" and delta != -1:
                raise ValueError("Approve this order before allocating stock.")
            state, details = fulfillment_state(db.cursor, order_id, row["status"], lock_products=True)
            if not state["items"]:
                raise ValueError("An order must contain items before it can be fulfilled.")
            if state["reconciliation_required"]:
                raise ValueError("Inventory or allocation data needs reconciliation.")
            selected = [item for item in state["items"] if product_id is None or item["product_id"] == product_id]
            if not selected:
                abort(404)
            for item in selected:
                lots, allocations = details[item["product_id"]]
                if delta is not None:
                    if item["allocated"] != expected:
                        raise ValueError("The allocation changed. Refresh and try again.")
                    if delta > 0 and item["allocated"] >= item["ordered"]:
                        raise ValueError("The item is already fully allocated.")
                    amount = delta
                else:
                    amount = min(item["remaining"], item["available"])
                change_allocation(db.cursor, order_id, item["product_id"], amount, lots, allocations)
            state, _ = fulfillment_state(db.cursor, order_id, row["status"])
            target = row["status"] if row["status"] == "PENDING_REVIEW" else (
                "READY_FOR_DELIVERY" if state["remaining"] == 0 else "IN_FULFILLMENT"
            )
            if target != row["status"]:
                db.cursor.execute("UPDATE shop_orders SET status=%s WHERE id=%s", (target, order_id))
                record_status(db.cursor, order_id, row["status"], target, "ADMIN")
                state["status"] = target
            db.connection.commit()
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(state)


@fulfillment_bp.post("/<int:order_id>/items/<int:product_id>/allocation")
@admin_required
def update_allocation(order_id, product_id):
    return update_allocations(order_id, product_id)


@fulfillment_bp.post("/<int:order_id>/allocate-all")
@admin_required
def allocate_all(order_id):
    return update_allocations(order_id)


@fulfillment_bp.post("/<int:order_id>/deliver")
@admin_required
def deliver(order_id):
    check_csrf()
    try:
        with database() as db:
            row = locked_order(db.cursor, order_id)
            if row["status"] == "DELIVERED":
                state, _ = fulfillment_state(db.cursor, order_id, row["status"])
                state["actual_delivery_date"] = str(row["actual_delivery_date"]) if row["actual_delivery_date"] else None
                return jsonify(state)
            if row["status"] != "READY_FOR_DELIVERY":
                raise ValueError("The order must be fully allocated before delivery.")
            actual = parse_date(request.form.get("actual_delivery_date", "").strip())
            if not actual:
                raise ValueError("Enter the actual delivery date.")
            consume_allocated(db.cursor, order_id)
            db.cursor.execute("UPDATE shop_orders SET status='DELIVERED', actual_delivery_date=%s WHERE id=%s",
                              (actual, order_id))
            record_status(db.cursor, order_id, row["status"], "DELIVERED", "ADMIN")
            state, _ = fulfillment_state(db.cursor, order_id, "DELIVERED")
            state["actual_delivery_date"] = actual.isoformat()
            db.connection.commit()
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(state)


@fulfillment_bp.post("/<int:order_id>/fulfill-without-stock")
@admin_required
def fulfill_without_stock(order_id):
    check_csrf()
    try:
        actual = parse_date(request.form.get("actual_delivery_date", "").strip())
        if not actual:
            raise ValueError("Enter the actual delivery date.")
        if request.form.get("confirm_no_stock") != "yes":
            raise ValueError("Confirm that this order was fulfilled without deducting inventory.")
        with database() as db:
            row = locked_order(db.cursor, order_id)
            if row["status"] not in ACTIVE_STATES or row["status"] != request.form.get("expected_status", ""):
                raise ValueError("The order changed or is no longer active. Review it before trying again.")
            db.cursor.execute("SELECT product_id FROM shop_order_items WHERE order_id=%s LIMIT 1", (order_id,))
            if not db.cursor.fetchone():
                raise ValueError("An order must contain items before it can be fulfilled.")
            db.cursor.execute(
                "SELECT id FROM shop_stock_events WHERE order_id=%s AND action='CONSUME' LIMIT 1", (order_id,),
            )
            if db.cursor.fetchone():
                raise ValueError("Delivery history is inconsistent; reconcile inventory before fulfilling this order.")
            release_order(db.cursor, order_id)
            db.cursor.execute("UPDATE shop_orders SET status='DELIVERED', actual_delivery_date=%s WHERE id=%s",
                              (actual, order_id))
            record_status(db.cursor, order_id, row["status"], "DELIVERED", "ADMIN",
                          "Fulfilled without deducting inventory", kind="NO_STOCK")
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Order fulfilled without deducting inventory.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.post("/<int:order_id>/status")
@admin_required
def change_status(order_id):
    check_csrf()
    abort(410, description="Use the order status controls instead.")


@fulfillment_bp.post("/<int:order_id>/items/<int:product_id>")
@admin_required
def update_item(order_id, product_id):
    check_csrf()
    abort(410, description="Prepared quantities are no longer edited independently.")


@fulfillment_bp.post("/<int:order_id>/priority")
@admin_required
def set_priority(order_id):
    check_csrf()
    priority = request.form.get("priority", "")
    if priority not in PRIORITIES:
        abort(400, description="Invalid priority.")
    with database() as db:
        order = locked_order(db.cursor, order_id)
        if order["status"] not in ("PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY", "DELIVERED"):
            abort(409, description="Only active orders have priority.")
        db.cursor.execute("UPDATE shop_orders SET priority=%s WHERE id=%s", (priority, order_id))
        db.connection.commit()
    flash("Priority updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.post("/<int:order_id>/payment")
@admin_required
def set_payment(order_id):
    check_csrf()
    target = request.form.get("payment_status", "")
    expected = request.form.get("expected_payment_status", "")
    if target not in PAYMENTS or expected not in PAYMENTS:
        abort(400, description="Invalid payment status.")
    with database() as db:
        order = locked_order(db.cursor, order_id)
        if order["payment_status"] != expected:
            flash("Payment status changed. Review it before updating.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if target != expected:
            db.cursor.execute("UPDATE shop_orders SET payment_status=%s WHERE id=%s", (target, order_id))
            record_status(db.cursor, order_id, expected, target, "ADMIN", kind="PAYMENT")
        db.connection.commit()
    flash("Payment status updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.post("/<int:order_id>/delivery")
@admin_required
def set_delivery(order_id):
    check_csrf()
    try:
        estimated = parse_date(request.form.get("estimated_delivery_date", "").strip())
        scheduled = parse_date(request.form.get("scheduled_delivery_date", "").strip())
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.order", order_id=order_id))
    method = request.form.get("delivery_method", "")
    notes = request.form.get("delivery_notes", "").strip()
    if method not in ("", *METHODS) or len(notes.encode("utf-8")) > 65535:
        flash("Enter a valid delivery method and notes of at most 65535 bytes.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        order = locked_order(db.cursor, order_id)
        if order["status"] not in ("PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY", "DELIVERED"):
            abort(409, description="Delivery details can only be changed on active orders.")
        db.cursor.execute(
            "UPDATE shop_orders SET estimated_delivery_date=%s, scheduled_delivery_date=%s, "
            "delivery_method=%s, delivery_notes=%s WHERE id=%s",
            (estimated, scheduled, method or None, notes or None, order_id),
        )
        db.connection.commit()
    flash("Delivery details updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.get("/print")
@admin_required
def print_orders():
    raw_ids = request.args.getlist("order_id")
    if not raw_ids or any(not re.fullmatch(r"[1-9][0-9]{0,19}", value) or int(value) > 18446744073709551615
                          for value in raw_ids):
        abort(400, description="Select valid orders to print.")
    ids = sorted({int(value) for value in raw_ids})
    placeholders = ", ".join(["%s"] * len(ids))
    with database() as db:
        db.cursor.execute(
            "SELECT o.*, c.name AS account_name FROM shop_orders o JOIN shop_customers c ON c.id=o.customer_id "
            "WHERE o.id IN (" + placeholders + ") ORDER BY o.id", tuple(ids),
        )
        orders = db.cursor.fetchall()
        if len(orders) != len(ids):
            abort(404)
        db.cursor.execute(
            "SELECT order_id, name, quantity, unit_price FROM shop_order_items "
            "WHERE order_id IN (" + placeholders + ") ORDER BY order_id, product_id", tuple(ids),
        )
        items = db.cursor.fetchall()
    return render_template("fulfillment_print.html", orders=orders, items=items)
