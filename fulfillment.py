import re
from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from admin import SOURCES, parse_date
from cart import MAX_QUANTITY, record_status
from catalog import admin_required, check_csrf, database


fulfillment_bp = Blueprint("fulfillment", __name__, url_prefix="/catalog/admin/fulfillment")
STATES = (
    "UNFULFILLED", "PENDING_PRODUCTION", "IN_PRODUCTION", "READY_TO_PREPARE",
    "READY_FOR_DELIVERY", "SCHEDULED", "FULFILLED",
)
TRANSITIONS = {
    "UNFULFILLED": ("PENDING_PRODUCTION", "IN_PRODUCTION", "READY_TO_PREPARE", "READY_FOR_DELIVERY"),
    "PENDING_PRODUCTION": ("UNFULFILLED", "IN_PRODUCTION", "READY_TO_PREPARE"),
    "IN_PRODUCTION": ("PENDING_PRODUCTION", "READY_TO_PREPARE"),
    "READY_TO_PREPARE": ("UNFULFILLED", "PENDING_PRODUCTION", "IN_PRODUCTION", "READY_FOR_DELIVERY"),
    "READY_FOR_DELIVERY": ("READY_TO_PREPARE", "SCHEDULED", "FULFILLED"),
    "SCHEDULED": ("READY_FOR_DELIVERY", "FULFILLED"),
}
PRIORITIES = ("LOW", "NORMAL", "HIGH", "URGENT")
PAYMENTS = ("UNPAID", "PARTIALLY_PAID", "PAID", "REFUNDED")
METHODS = ("PICKUP", "PERSONAL_DELIVERY", "OTHER")
SORTS = {
    "order": "o.id", "customer": "c.name", "source": "o.source",
    "status": "o.fulfillment_status", "created": "o.created_at",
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
    where = ["o.status='CONFIRMED'"]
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
        ("source", SOURCES, "o.source"), ("status", STATES[:-1], "o.fulfillment_status"),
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
        "SELECT o.id, o.customer_name, o.customer_phone, o.source, o.fulfillment_status, o.priority, "
        "o.created_at, o.estimated_delivery_date, o.scheduled_delivery_date, c.name AS account_name, "
        "COALESCE((SELECT SUM(i.quantity-i.prepared_quantity) FROM shop_order_items i WHERE i.order_id=o.id),0) "
        "AS outstanding FROM shop_orders o JOIN shop_customers c ON c.id=o.customer_id WHERE "
        + " AND ".join(where) + " ORDER BY " + SORTS[sort] + " " + direction.upper() + ", o.id DESC"
    )
    with database() as db:
        db.cursor.execute(query, tuple(values))
        orders = list(db.cursor.fetchall())
        db.cursor.execute(
            "SELECT o.fulfillment_status, o.estimated_delivery_date, o.scheduled_delivery_date, "
            "COALESCE((SELECT SUM(i.quantity-i.prepared_quantity) FROM shop_order_items i WHERE i.order_id=o.id),0) "
            "AS outstanding FROM shop_orders o WHERE o.status='CONFIRMED'"
        )
        all_active = db.cursor.fetchall()
    today = datetime.utcnow().date()
    metrics = {
        "active": len(all_active),
        "pending": sum(row["fulfillment_status"] == "PENDING_PRODUCTION" for row in all_active),
        "production": sum(row["fulfillment_status"] == "IN_PRODUCTION" for row in all_active),
        "ready": sum(row["fulfillment_status"] == "READY_FOR_DELIVERY" for row in all_active),
        "scheduled": sum(row["fulfillment_status"] == "SCHEDULED" for row in all_active),
        "overdue": sum(
            bool(row["scheduled_delivery_date"] or row["estimated_delivery_date"]) and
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
        "SELECT id, status, fulfillment_status, payment_status, scheduled_delivery_date "
        "FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,),
    )
    order = cursor.fetchone()
    if not order:
        abort(404)
    return order


@fulfillment_bp.post("/<int:order_id>/status")
@admin_required
def change_status(order_id):
    check_csrf()
    expected = request.form.get("expected_status", "")
    target = request.form.get("status", "")
    if target not in TRANSITIONS.get(expected, ()):
        abort(400, description="Invalid fulfillment transition.")
    try:
        actual = parse_date(request.form.get("actual_delivery_date", "").strip())
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        order = locked_order(db.cursor, order_id)
        if order["status"] != "CONFIRMED" or order["fulfillment_status"] != expected:
            flash("The order changed. Review it before updating fulfillment.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if target in ("READY_FOR_DELIVERY", "SCHEDULED", "FULFILLED"):
            db.cursor.execute(
                "SELECT COUNT(*) AS items, COALESCE(SUM(quantity-prepared_quantity),0) AS outstanding "
                "FROM shop_order_items WHERE order_id=%s", (order_id,),
            )
            progress = db.cursor.fetchone()
            if not progress["items"] or progress["outstanding"]:
                flash("All items must be fully prepared before the order is ready.", "error")
                return redirect(url_for("admin.order", order_id=order_id))
        if target == "SCHEDULED" and not order["scheduled_delivery_date"]:
            flash("Set a confirmed delivery date before scheduling.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if target == "FULFILLED" and not actual:
            flash("Enter the actual delivery date before completing the order.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if target == "FULFILLED":
            from inventory import release_order
            try:
                release_order(db.cursor, order_id, consume=True)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin.order", order_id=order_id))
        db.cursor.execute(
            "UPDATE shop_orders SET fulfillment_status=%s, actual_delivery_date=%s WHERE id=%s",
            (target, actual if target == "FULFILLED" else None, order_id),
        )
        record_status(db.cursor, order_id, expected, target, "ADMIN", kind="FULFILLMENT")
        if target == "FULFILLED":
            db.cursor.execute("UPDATE shop_orders SET status='COMPLETED' WHERE id=%s", (order_id,))
            record_status(db.cursor, order_id, "CONFIRMED", "COMPLETED", "ADMIN")
        db.connection.commit()
    flash("Fulfillment updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.post("/<int:order_id>/items/<int:product_id>")
@admin_required
def update_item(order_id, product_id):
    check_csrf()
    raw = request.form.get("prepared_quantity", "")
    expected = request.form.get("expected_quantity", "")
    if (not re.fullmatch(r"[0-9]{1,10}", raw) or int(raw) > MAX_QUANTITY or
            not re.fullmatch(r"[0-9]{1,10}", expected) or int(expected) > MAX_QUANTITY):
        flash("Enter a valid prepared quantity.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        order = locked_order(db.cursor, order_id)
        db.cursor.execute(
            "SELECT quantity, prepared_quantity FROM shop_order_items "
            "WHERE order_id=%s AND product_id=%s FOR UPDATE", (order_id, product_id),
        )
        item = db.cursor.fetchone()
        if not item:
            abort(404)
        if order["status"] != "CONFIRMED" or item["prepared_quantity"] != int(expected):
            flash("The order or item changed. Review it before updating.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if int(raw) > item["quantity"]:
            flash("Prepared quantity cannot exceed the ordered quantity.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if order["fulfillment_status"] in ("READY_FOR_DELIVERY", "SCHEDULED") and int(raw) < item["quantity"]:
            flash("Move the order back to preparation before reducing prepared quantities.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        db.cursor.execute(
            "UPDATE shop_order_items SET prepared_quantity=%s WHERE order_id=%s AND product_id=%s",
            (int(raw), order_id, product_id),
        )
        db.connection.commit()
    flash("Item progress updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@fulfillment_bp.post("/<int:order_id>/priority")
@admin_required
def set_priority(order_id):
    check_csrf()
    priority = request.form.get("priority", "")
    if priority not in PRIORITIES:
        abort(400, description="Invalid priority.")
    with database() as db:
        order = locked_order(db.cursor, order_id)
        if order["status"] != "CONFIRMED":
            abort(409, description="Only active confirmed orders have fulfillment priority.")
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
        if order["status"] != "CONFIRMED":
            abort(409, description="Delivery details can only be changed on confirmed orders.")
        if order["fulfillment_status"] == "SCHEDULED" and not scheduled:
            flash("A scheduled order must have a delivery date.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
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
            "SELECT order_id, name, quantity, prepared_quantity, unit_price FROM shop_order_items "
            "WHERE order_id IN (" + placeholders + ") ORDER BY order_id, product_id", tuple(ids),
        )
        items = db.cursor.fetchall()
    return render_template("fulfillment_print.html", orders=orders, items=items)
