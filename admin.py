import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import click
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from itsdangerous import BadSignature
from pymysql.err import IntegrityError
from werkzeug.security import generate_password_hash

from cart import MAX_QUANTITY, available_product, new_revision, order_total, record_status, serializer
from catalog import admin_required, check_csrf, database
from customer_data import normalize_phone, validate_name, validate_pin


admin_bp = Blueprint("admin", __name__, url_prefix="/catalog/admin")
TRANSITIONS = {
    "DRAFT": ("CANCELLED",),
    "PENDING_REVIEW": ("IN_FULFILLMENT", "CANCELLED"),
    "IN_FULFILLMENT": ("READY_FOR_DELIVERY", "PENDING_REVIEW", "CANCELLED"),
    "READY_FOR_DELIVERY": ("DELIVERED", "IN_FULFILLMENT", "CANCELLED"),
}
SOURCES = ("WEBSITE", "WHATSAPP", "IN_PERSON", "PHONE", "OTHER")


class DuplicateCustomer(ValueError):
    pass
ORDER_VIEWS = {
    "all": ("All Orders", ()),
    "pending": ("Pending Review", ("PENDING_REVIEW",)),
    "drafts": ("Draft Orders", ("DRAFT",)),
    "production": ("Production Queue", ("IN_FULFILLMENT", "READY_FOR_DELIVERY")),
    "fulfillment": ("Order workflow", ("PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY")),
    "history": ("Order History", ("DELIVERED", "CANCELLED")),
}


@click.command("init-admin")
def init_admin():
    """Create the private inventory table."""
    with database() as db:
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_inventory (
                product_id INT UNSIGNED NOT NULL PRIMARY KEY,
                quantity INT UNSIGNED NOT NULL,
                FOREIGN KEY (product_id) REFERENCES catalog_products(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.connection.commit()
    click.echo("Administration tables are ready.")


@admin_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@admin_bp.get("/dashboard")
@admin_required
def dashboard():
    from fulfillment import active_order_summaries
    from production import queue_data

    with database() as db:
        active = active_order_summaries(db.cursor)
        groups, production_totals = queue_data(db.cursor)
    today = datetime.now(timezone.utc).date()
    priority_rank = {"URGENT": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
    for order in active:
        if order["priority"] not in priority_rank:
            abort(409, description="An order has an invalid priority; correct it before viewing operations.")
        raw_date = order["scheduled_delivery_date"] or order["estimated_delivery_date"]
        order["delivery_date"] = parse_date(str(raw_date)) if raw_date else None
        order["date_kind"] = "Scheduled" if order["scheduled_delivery_date"] else "Expected"
        order["ready"] = (order["status"] == "READY_FOR_DELIVERY" and
                          order["ordered"] > 0 and order["remaining"] == 0)
    active.sort(key=lambda order: (
        priority_rank[order["priority"]],
        str(order["estimated_delivery_date"] or order["scheduled_delivery_date"] or "9999-12-31"),
        str(order["created_at"] or "9999-12-31"), order["id"],
    ))
    counts = {status: sum(order["status"] == status for order in active) for status in (
        "PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY",
    )}
    dated = sorted((order for order in active if order["delivery_date"]),
                   key=lambda order: (order["delivery_date"], str(order["created_at"] or ""), order["id"]))
    allocatable_ids = {item["order_id"] for group in groups if group["available"] > 0 for item in group["orders"]}
    alerts = {
        "overdue": [order for order in dated if order["delivery_date"] < today],
        "upcoming": [order for order in dated if today <= order["delivery_date"] <= today + timedelta(days=7)
                     and order["remaining"] > 0],
        "reconciliation": [order for order in active if order["status"] == "READY_FOR_DELIVERY" and not order["ready"]],
        "unscheduled": [order for order in active if order["ready"] and not order["scheduled_delivery_date"]],
        "allocatable": [order for order in active if order["id"] in allocatable_ids],
    }
    return render_template(
        "admin_dashboard.html", counts=counts, active=active, deliveries=dated, alerts=alerts,
        shortages=[group for group in groups if group["required"] > 0], production=production_totals, today=today,
    )


@admin_bp.get("/orders")
@admin_required
def orders():
    view = request.args.get("view", "all")
    if view not in ORDER_VIEWS:
        abort(404)
    if view == "fulfillment":
        return redirect(url_for("fulfillment.index"))
    if view == "production":
        return redirect(url_for("production.backlog"))
    raw_page = request.args.get("page", "1")
    if not re.fullmatch(r"[1-9][0-9]{0,17}", raw_page) or (int(raw_page) - 1) * 50 > 18446744073709551615:
        abort(400, description="Invalid page.")
    page = int(raw_page)
    title, statuses = ORDER_VIEWS[view]
    where = ""
    values = ()
    if statuses:
        where = " WHERE o.status IN (" + ", ".join(["%s"] * len(statuses)) + ")"
        values = statuses
    with database() as db:
        db.cursor.execute(
            "SELECT o.id, o.customer_name, o.customer_phone, o.status, o.source, o.total, o.currency, "
            "o.created_at, c.name AS account_name FROM shop_orders o "
            "JOIN shop_customers c ON c.id=o.customer_id" + where +
            " ORDER BY o.id DESC LIMIT %s OFFSET %s", values + (51, (page - 1) * 50),
        )
        rows = db.cursor.fetchall()
    return render_template(
        "admin_orders.html", orders=rows[:50], title=title, view=view, page=page, has_next=len(rows) > 50,
    )


@admin_bp.get("/orders/<int:order_id>")
@admin_required
def order(order_id):
    from fulfillment import ACTIVE_STATES, METHODS, PAYMENTS, PRIORITIES, fulfillment_state

    with database() as db:
        db.cursor.execute(
            "SELECT o.*, c.name AS account_name, c.phone AS account_phone FROM shop_orders o "
            "JOIN shop_customers c ON c.id=o.customer_id WHERE o.id=%s", (order_id,),
        )
        order = db.cursor.fetchone()
        if not order:
            abort(404)
        db.cursor.execute(
            "SELECT i.product_id, i.name, i.quantity, i.unit_price, p.image_url "
            "FROM shop_order_items i LEFT JOIN catalog_products p ON p.id=i.product_id "
            "WHERE i.order_id=%s ORDER BY i.product_id",
            (order_id,),
        )
        items = db.cursor.fetchall()
        state = None
        if order["status"] != "DRAFT":
            state, _ = fulfillment_state(db.cursor, order_id, order["status"])
        db.cursor.execute(
            "SELECT previous_status, status, reason, actor, kind, created_at "
            "FROM shop_order_status_events WHERE order_id=%s ORDER BY id", (order_id,),
        )
        history = db.cursor.fetchall()
        db.cursor.execute(
            "SELECT note, created_at FROM shop_order_internal_notes WHERE order_id=%s ORDER BY id", (order_id,),
        )
        notes = db.cursor.fetchall()
    return render_template(
        "admin_order.html", order=order, items=items, history=history, notes=notes,
        transitions=TRANSITIONS.get(order["status"], ()),
        priorities=PRIORITIES, payments=PAYMENTS, delivery_methods=METHODS,
        state=state, active_states=ACTIVE_STATES, transition_map=TRANSITIONS,
        item_prices={item["product_id"]: item["unit_price"] for item in items},
        today=datetime.now(timezone.utc).date().isoformat(),
    )


@admin_bp.post("/orders/<int:order_id>/status")
@admin_required
def change_status(order_id):
    check_csrf()
    expected = request.form.get("expected_status", "")
    target = request.form.get("status", "")
    if target not in TRANSITIONS.get(expected, ()):
        abort(400, description="Invalid order transition.")
    reason = request.form.get("reason", "").strip()
    if target in ("REJECTED", "CANCELLED") and not reason:
        flash("A reason is required to reject or cancel an order.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    if len(reason.encode("utf-8")) > 65535:
        flash("The reason must be no more than 65535 bytes.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        db.cursor.execute("SELECT status FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,))
        order = db.cursor.fetchone()
        if not order:
            abort(404)
        if order["status"] != expected:
            flash("The order changed. Review its current status before trying again.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if expected == "PENDING_REVIEW" and target == "IN_FULFILLMENT":
            from fulfillment import fulfillment_state
            state, _ = fulfillment_state(db.cursor, order_id, expected, lock_products=True)
            if state["reconciliation_required"]:
                flash("Inventory or allocation data needs reconciliation.", "error")
                return redirect(url_for("admin.order", order_id=order_id))
            if state["items"] and state["remaining"] == 0:
                target = "READY_FOR_DELIVERY"
        if target == "READY_FOR_DELIVERY":
            from inventory import allocate_order
            try:
                allocate_order(db.cursor, order_id)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin.order", order_id=order_id))
        if target == "DELIVERED":
            try:
                actual = parse_date(request.form.get("actual_delivery_date", "").strip())
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin.order", order_id=order_id))
            if not actual:
                flash("Enter the actual delivery date.", "error")
                return redirect(url_for("admin.order", order_id=order_id))
            from inventory import consume_allocated
            try:
                consume_allocated(db.cursor, order_id)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin.order", order_id=order_id))
            db.cursor.execute("UPDATE shop_orders SET actual_delivery_date=%s WHERE id=%s", (actual, order_id))
        if target == "CANCELLED" or (expected == "READY_FOR_DELIVERY" and target == "IN_FULFILLMENT"):
            from inventory import release_order
            release_order(db.cursor, order_id)
        db.cursor.execute("UPDATE shop_orders SET status=%s WHERE id=%s", (target, order_id))
        record_status(db.cursor, order_id, expected, target, "ADMIN", reason or None)
        db.connection.commit()
    flash("Order status updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@admin_bp.post("/orders/<int:order_id>/notes")
@admin_required
def add_note(order_id):
    check_csrf()
    note = request.form.get("note", "").strip()
    if not note or len(note.encode("utf-8")) > 65535:
        flash("Enter an internal note of at most 65535 bytes.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        db.cursor.execute("SELECT id FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,))
        if not db.cursor.fetchone():
            abort(404)
        db.cursor.execute(
            "INSERT INTO shop_order_internal_notes (order_id, note, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
            (order_id, note),
        )
        db.connection.commit()
    flash("Internal note added.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


@admin_bp.post("/orders/<int:order_id>/delete")
@admin_required
def delete_order(order_id):
    check_csrf()
    if request.form.get("confirmation", "") != "DELETE":
        flash("Type DELETE to confirm permanent deletion.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        db.cursor.execute("SELECT status FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,))
        order = db.cursor.fetchone()
        if not order:
            abort(404)
        if order["status"] != request.form.get("expected_status", ""):
            flash("The order changed. Review it before deleting.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        from inventory import release_order, restore_delivery
        try:
            if order["status"] == "DELIVERED":
                restore_delivery(db.cursor, order_id)
            release_order(db.cursor, order_id)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin.order", order_id=order_id))
        for table in ("shop_stock_reservations", "shop_production_batch_orders", "shop_order_internal_notes",
                      "shop_order_status_events", "shop_order_items"):
            db.cursor.execute(f"DELETE FROM {table} WHERE order_id=%s", (order_id,))
        db.cursor.execute("DELETE FROM shop_orders WHERE id=%s", (order_id,))
        db.connection.commit()
    flash("Order permanently deleted.", "success")
    return redirect(url_for("admin.orders"))


@admin_bp.post("/orders/<int:order_id>/delivery-date")
@admin_required
def set_delivery_date(order_id):
    check_csrf()
    raw = request.form.get("estimated_delivery_date", "").strip()
    try:
        if raw and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            raise ValueError
        estimated = date.fromisoformat(raw) if raw else None
        if estimated and estimated.year < 1000:
            raise ValueError
    except ValueError:
        flash("Enter a valid estimated delivery date.", "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        db.cursor.execute("SELECT id FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,))
        if not db.cursor.fetchone():
            abort(404)
        db.cursor.execute("UPDATE shop_orders SET estimated_delivery_date=%s WHERE id=%s", (estimated, order_id))
        db.connection.commit()
    flash("Estimated delivery date updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


def parse_quantities():
    quantities = {}
    for key in request.form:
        if not key.startswith("qty_"):
            continue
        match = re.fullmatch(r"qty_([1-9][0-9]{0,9})", key)
        values = request.form.getlist(key)
        if not match or len(values) != 1 or not re.fullmatch(r"[0-9]{1,10}", values[0]):
            raise ValueError("Enter a whole-number quantity for each product.")
        product_id, quantity = int(match.group(1)), int(values[0])
        if product_id > MAX_QUANTITY or quantity > MAX_QUANTITY:
            raise ValueError(f"Product IDs and quantities cannot exceed {MAX_QUANTITY}.")
        if quantity:
            quantities[product_id] = quantity
    return quantities


def form_data(order_id):
    with database() as db:
        draft = None
        saved_items = []
        if order_id is not None:
            db.cursor.execute("SELECT * FROM shop_orders WHERE id=%s", (order_id,))
            draft = db.cursor.fetchone()
            if not draft:
                abort(404)
            if draft["status"] != "DRAFT" or draft["created_by"] != "ADMIN":
                abort(409, description="Only administrator-created drafts can be edited.")
            db.cursor.execute(
                "SELECT product_id, name, quantity, unit_price FROM shop_order_items WHERE order_id=%s",
                (order_id,),
            )
            saved_items = db.cursor.fetchall()
        query = request.args.get("customer_q", "").strip()
        db.cursor.execute(
            "SELECT id, name, phone FROM shop_customers WHERE name LIKE %s OR phone LIKE %s ORDER BY name, id",
            ("%" + query + "%", "%" + query + "%"),
        )
        customers = db.cursor.fetchall()
        db.cursor.execute("SELECT id, name, price, image_url, available FROM catalog_products ORDER BY name, id")
        products = list(db.cursor.fetchall())
    signed_products = {
        str(product["id"]): [product["name"], str(product["price"]), bool(product["available"])]
        for product in products
    }
    known_ids = {product["id"] for product in products}
    for item in saved_items:
        if item["product_id"] not in known_ids:
            products.append({
                "id": item["product_id"], "name": item["name"],
                "price": item["unit_price"], "image_url": None, "available": False,
            })
    quantities = {item["product_id"]: item["quantity"] for item in saved_items}
    prices = {item["product_id"]: item["unit_price"] for item in saved_items}
    review = {"currency": current_app.config["CATALOG_CURRENCY"], "products": signed_products}
    return draft, customers, products, quantities, prices, serializer().dumps(review)


def parse_date(raw):
    if not raw:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        raise ValueError("Enter a valid delivery date.")
    try:
        value = date.fromisoformat(raw)
    except ValueError:
        raise ValueError("Enter a valid delivery date.") from None
    if value.year < 1000:
        raise ValueError("Enter a valid delivery date.")
    return value


def parse_price(raw):
    try:
        value = Decimal(raw)
        if not value.is_finite() or value < 0 or value > Decimal("99999999.99") or value.as_tuple().exponent < -2:
            raise InvalidOperation
    except InvalidOperation:
        raise ValueError("Enter unit prices from 0 to 99999999.99 with at most two decimal places.") from None
    return value.quantize(Decimal("0.01"))


@admin_bp.post("/orders/<int:order_id>/items/<int:product_id>/price")
@admin_required
def set_item_price(order_id, product_id):
    check_csrf()
    try:
        price = parse_price(request.form.get("unit_price", ""))
        expected_price = parse_price(request.form.get("expected_price", ""))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.order", order_id=order_id))
    with database() as db:
        db.cursor.execute("SELECT status, draft_version FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,))
        order = db.cursor.fetchone()
        if not order:
            abort(404)
        db.cursor.execute(
            "SELECT product_id, quantity, unit_price FROM shop_order_items WHERE order_id=%s",
            (order_id,),
        )
        items = db.cursor.fetchall()
        item = next((item for item in items if item["product_id"] == product_id), None)
        if item is None:
            abort(404)
        if item["unit_price"] != expected_price:
            flash("The product price changed. Review it before trying again.", "error")
            return redirect(url_for("admin.order", order_id=order_id))
        if order["status"] == "DRAFT" and order["draft_version"] >= 18446744073709551615:
            abort(409, description="This draft cannot be updated because its version limit was reached.")
        total = order_total([
            {"quantity": row["quantity"], "price": price if row["product_id"] == product_id else row["unit_price"]}
            for row in items
        ])
        db.cursor.execute(
            "UPDATE shop_order_items SET unit_price=%s WHERE order_id=%s AND product_id=%s",
            (price, order_id, product_id),
        )
        if order["status"] == "DRAFT":
            db.cursor.execute("UPDATE shop_orders SET total=%s, draft_version=draft_version+1 WHERE id=%s",
                              (total, order_id))
        else:
            db.cursor.execute("UPDATE shop_orders SET total=%s WHERE id=%s", (total, order_id))
        db.connection.commit()
    flash("Order product price updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))


def save_order(order_id, token, customer_data, quantities, comments, action, reviewed_products, draft_version, details):
    if action not in ("DRAFT", "PENDING_REVIEW"):
        raise ValueError("Choose whether to save a draft or create an order.")
    if action != "DRAFT" and not quantities:
        raise ValueError("Add at least one product before submitting the order.")
    if len(comments.encode("utf-8")) > 65535:
        raise ValueError("Comments must be no more than 65535 bytes.")
    with database() as db:
        if order_id is None:
            db.cursor.execute("SELECT id, created_by FROM shop_orders WHERE checkout_revision=%s", (token,))
            existing = db.cursor.fetchone()
            if existing:
                if existing["created_by"] != "ADMIN":
                    raise ValueError("Invalid order form. Open a new order form and try again.")
                return existing["id"]
        else:
            db.cursor.execute(
                "SELECT status, created_by, draft_version FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,),
            )
            draft = db.cursor.fetchone()
            if not draft:
                abort(404)
            if draft["status"] != "DRAFT" or draft["created_by"] != "ADMIN":
                raise ValueError("This draft has changed and can no longer be edited.")
            if draft["draft_version"] != draft_version:
                abort(409, description="This draft was changed. Reload it before making further changes.")
        if customer_data["mode"] == "new":
            name, phone, pin = customer_data["name"], customer_data["phone"], customer_data["pin"]
            pin_hash = generate_password_hash(pin, method="scrypt") if pin else None
            try:
                db.cursor.execute(
                    "INSERT INTO shop_customers (name, phone, pin_hash, login_enabled, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP())",
                    (name, phone, pin_hash, bool(phone and pin)),
                )
            except IntegrityError as exc:
                if not exc.args or exc.args[0] != 1062:
                    raise
                raise DuplicateCustomer("That phone number is already on a customer record.") from exc
            customer_id = db.cursor.lastrowid
            customer = {"name": name, "phone": phone}
            if phone and pin:
                db.cursor.execute(
                    "INSERT INTO shop_customer_access_events (customer_id, action, created_at) "
                    "VALUES (%s, 'enable', UTC_TIMESTAMP())", (customer_id,),
                )
        else:
            customer_id = customer_data["id"]
            db.cursor.execute("SELECT name, phone FROM shop_customers WHERE id=%s FOR UPDATE", (customer_id,))
            customer = db.cursor.fetchone()
            if not customer:
                raise ValueError("Choose an existing customer.")
        items = []
        for product_id, quantity in sorted(quantities.items()):
            product = available_product(db.cursor, product_id)
            expected = [product["name"], str(product["price"]), bool(product["available"])]
            if reviewed_products.get(str(product_id)) != expected:
                raise ValueError("Product details or prices changed. Review the order and submit it again.")
            product["price"] = details["prices"][product_id]
            items.append({"product_id": product_id, "quantity": quantity, **product})
        total = order_total(items)
        currency = current_app.config["CATALOG_CURRENCY"]
        if order_id is None:
            db.cursor.execute(
                "INSERT INTO shop_orders "
                "(customer_id, checkout_revision, currency, total, customer_name, customer_phone, "
                "comments, status, source, customer_visible, created_by, estimated_delivery_date, "
                "scheduled_delivery_date, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'ADMIN', %s, %s, UTC_TIMESTAMP())",
                (customer_id, token, currency, total, customer["name"], customer["phone"], comments or None,
                 action, details["source"], action != "DRAFT", details["estimated"], details["scheduled"]),
            )
            order_id = db.cursor.lastrowid
            record_status(db.cursor, order_id, None, action, "ADMIN")
        else:
            db.cursor.execute(
                "UPDATE shop_orders SET customer_id=%s, currency=%s, total=%s, customer_name=%s, "
                "customer_phone=%s, comments=%s, status=%s, customer_visible=%s, source=%s, "
                "estimated_delivery_date=%s, scheduled_delivery_date=%s, "
                "draft_version=draft_version+1 WHERE id=%s",
                (customer_id, currency, total, customer["name"], customer["phone"], comments or None,
                 action, action != "DRAFT", details["source"], details["estimated"], details["scheduled"], order_id),
            )
            db.cursor.execute("DELETE FROM shop_order_items WHERE order_id=%s", (order_id,))
            if action != "DRAFT":
                record_status(db.cursor, order_id, "DRAFT", action, "ADMIN")
        if details["note"]:
            db.cursor.execute(
                "INSERT INTO shop_order_internal_notes (order_id, note, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
                (order_id, details["note"]),
            )
        for item in items:
            db.cursor.execute(
                "INSERT INTO shop_order_items (order_id, product_id, name, quantity, unit_price) "
                "VALUES (%s, %s, %s, %s, %s)",
                (order_id, item["product_id"], item["name"], item["quantity"], item["price"]),
            )
        db.connection.commit()
    return order_id


@admin_bp.route("/orders/new", methods=["GET", "POST"])
@admin_bp.route("/orders/<int:order_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_order(order_id=None):
    if request.method == "POST":
        check_csrf()
        token = request.form.get("creation_token", "")
        try:
            if order_id is None and not re.fullmatch(r"[0-9a-f]{32}", token):
                raise ValueError("Invalid order form. Open a new order form and try again.")
            raw_version = request.form.get("draft_version", "")
            if order_id is not None and (
                not re.fullmatch(r"[0-9]{1,20}", raw_version) or int(raw_version) >= 18446744073709551615
            ):
                raise ValueError("Invalid draft version. Refresh and review the draft.")
            mode = request.form.get("customer_mode", "existing")
            if mode == "new":
                name = validate_name(request.form.get("new_name", ""))
                raw_phone = request.form.get("new_phone", "").strip()
                phone = normalize_phone(raw_phone) if raw_phone else None
                raw_pin = request.form.get("new_pin", "")
                pin = validate_pin(raw_pin) if raw_pin else None
                customer_data = {"mode": "new", "name": name, "phone": phone, "pin": pin}
            elif mode == "existing":
                raw_customer = request.form.get("customer_id", "")
                if not re.fullmatch(r"[1-9][0-9]{0,19}", raw_customer) or int(raw_customer) > 18446744073709551615:
                    raise ValueError("Choose an existing customer.")
                customer_data = {"mode": "existing", "id": int(raw_customer)}
            else:
                raise ValueError("Choose how to select a customer.")
            quantities = parse_quantities()
            source = request.form.get("source", "OTHER")
            if source not in SOURCES:
                raise ValueError("Choose a valid order source.")
            note = request.form.get("internal_note", "").strip()
            if len(note.encode("utf-8")) > 65535:
                raise ValueError("Internal notes must be no more than 65535 bytes.")
            details = {
                "source": source, "note": note,
                "estimated": parse_date(request.form.get("estimated_delivery_date", "").strip()),
                "scheduled": parse_date(request.form.get("scheduled_delivery_date", "").strip()),
                "prices": {product_id: parse_price(request.form.get(f"price_{product_id}", ""))
                           for product_id in quantities},
            }
            try:
                reviewed_products = serializer().loads(request.form.get("reviewed_products", ""))
            except BadSignature:
                raise ValueError("Invalid order form. Refresh and review the products.") from None
            if not isinstance(reviewed_products, dict) or not isinstance(reviewed_products.get("products"), dict):
                raise ValueError("Invalid order form. Refresh and review the products.")
            if reviewed_products.get("currency") != current_app.config["CATALOG_CURRENCY"]:
                raise ValueError("Currency changed. Review the order and submit it again.")
            order_id = save_order(
                order_id, token, customer_data, quantities, request.form.get("comments", "").strip(),
                request.form.get("action", ""), reviewed_products["products"],
                int(raw_version) if order_id is not None else None, details,
            )
        except DuplicateCustomer as exc:
            if order_id is None:
                with database() as db:
                    db.cursor.execute(
                        "SELECT id FROM shop_orders WHERE checkout_revision=%s AND created_by='ADMIN'", (token,),
                    )
                    existing = db.cursor.fetchone()
                if existing:
                    return redirect(url_for("admin.order", order_id=existing["id"]))
            flash(str(exc) + " Select the existing customer.", "error")
        except IntegrityError as exc:
            if order_id is not None or not exc.args or exc.args[0] != 1062:
                raise
            with database() as db:
                db.cursor.execute(
                    "SELECT id FROM shop_orders WHERE checkout_revision=%s AND created_by='ADMIN'", (token,),
                )
                existing = db.cursor.fetchone()
            if not existing:
                raise
            return redirect(url_for("admin.order", order_id=existing["id"]))
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash("Order saved.", "success")
            return redirect(url_for("admin.order", order_id=order_id))
    draft, customers, products, quantities, prices, reviewed_products = form_data(order_id)
    if request.method == "POST":
        quantities = {
            product["id"]: request.form.get(f"qty_{product['id']}", "0") for product in products
        }
        prices = {product["id"]: request.form.get(f"price_{product['id']}", str(product["price"])) for product in products}
    return render_template(
        "admin_order_edit.html", draft=draft, customers=customers, products=products,
        quantities=quantities, prices=prices, reviewed_products=reviewed_products, sources=SOURCES,
        creation_token=request.form.get("creation_token", "") if request.method == "POST" else new_revision(),
    )


@admin_bp.get("/inventory")
@admin_required
def inventory():
    return redirect(url_for("inventory.index"))


@admin_bp.post("/inventory/<int:product_id>")
@admin_required
def update_inventory(product_id):
    check_csrf()
    abort(409, description="Use inventory adjustments to change stock.")
