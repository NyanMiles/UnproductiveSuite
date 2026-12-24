import re
import secrets
from decimal import Decimal, localcontext

import click
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from itsdangerous import BadSignature, URLSafeSerializer

from catalog import check_csrf, database
from customers import customer_required


cart_bp = Blueprint("cart", __name__, url_prefix="/catalog")
MAX_QUANTITY = 4294967295


@click.command("init-cart")
def init_cart():
    """Create the cart and unpaid order tables."""
    with database() as db:
        db.cursor.execute(
            "SELECT ENGINE FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", ("catalog_products",),
        )
        table = db.cursor.fetchone()
        if not table or table["ENGINE"].lower() != "innodb":
            raise click.ClickException("catalog_products must exist and use InnoDB.")
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_carts (
                customer_id BIGINT UNSIGNED NOT NULL PRIMARY KEY,
                revision CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES shop_customers(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_cart_items (
                customer_id BIGINT UNSIGNED NOT NULL,
                product_id INT UNSIGNED NOT NULL,
                quantity INT UNSIGNED NOT NULL,
                PRIMARY KEY (customer_id, product_id),
                FOREIGN KEY (customer_id) REFERENCES shop_carts(customer_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_orders (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                customer_id BIGINT UNSIGNED NOT NULL,
                checkout_revision CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                currency TEXT NOT NULL,
                total DECIMAL(32, 2) NOT NULL,
                customer_name VARCHAR(150) NULL,
                customer_phone VARCHAR(16) NULL,
                comments TEXT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW',
                source VARCHAR(32) NOT NULL DEFAULT 'WEBSITE',
                customer_visible BOOLEAN NOT NULL DEFAULT TRUE,
                draft_version BIGINT UNSIGNED NOT NULL DEFAULT 0,
                estimated_delivery_date DATE NULL,
                scheduled_delivery_date DATE NULL,
                actual_delivery_date DATE NULL,
                delivery_method VARCHAR(32) NULL,
                delivery_notes TEXT NULL,
                fulfillment_status VARCHAR(32) NOT NULL DEFAULT 'UNFULFILLED',
                payment_status VARCHAR(32) NOT NULL DEFAULT 'UNPAID',
                priority VARCHAR(16) NOT NULL DEFAULT 'NORMAL',
                created_by VARCHAR(16) NOT NULL DEFAULT 'WEBSITE',
                created_at DATETIME NOT NULL,
                UNIQUE KEY (checkout_revision),
                FOREIGN KEY (customer_id) REFERENCES shop_customers(id),
                INDEX (customer_id, id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("SHOW COLUMNS FROM shop_orders")
        columns = {column["Field"] for column in db.cursor.fetchall()}
        for name, definition in (
            ("customer_name", "VARCHAR(150) NULL"),
            ("customer_phone", "VARCHAR(16) NULL"),
            ("comments", "TEXT NULL"),
            ("status", "VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW'"),
            ("source", "VARCHAR(32) NOT NULL DEFAULT 'WEBSITE'"),
            ("customer_visible", "BOOLEAN NOT NULL DEFAULT TRUE"),
            ("draft_version", "BIGINT UNSIGNED NOT NULL DEFAULT 0"),
            ("estimated_delivery_date", "DATE NULL"),
            ("scheduled_delivery_date", "DATE NULL"),
            ("actual_delivery_date", "DATE NULL"),
            ("delivery_method", "VARCHAR(32) NULL"),
            ("delivery_notes", "TEXT NULL"),
            ("fulfillment_status", "VARCHAR(32) NOT NULL DEFAULT 'UNFULFILLED'"),
            ("payment_status", "VARCHAR(32) NOT NULL DEFAULT 'UNPAID'"),
            ("priority", "VARCHAR(16) NOT NULL DEFAULT 'NORMAL'"),
            ("created_by", "VARCHAR(16) NOT NULL DEFAULT 'WEBSITE'"),
        ):
            if name not in columns:
                db.cursor.execute(f"ALTER TABLE shop_orders ADD COLUMN {name} {definition}")
        db.cursor.execute("UPDATE shop_orders SET customer_visible=FALSE WHERE status='DRAFT'")
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_order_items (
                order_id BIGINT UNSIGNED NOT NULL,
                product_id INT UNSIGNED NOT NULL,
                name VARCHAR(150) NOT NULL,
                quantity INT UNSIGNED NOT NULL,
                unit_price DECIMAL(10, 2) NOT NULL,
                prepared_quantity INT UNSIGNED NOT NULL DEFAULT 0,
                PRIMARY KEY (order_id, product_id),
                FOREIGN KEY (order_id) REFERENCES shop_orders(id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("SHOW COLUMNS FROM shop_order_items")
        item_columns = {column["Field"] for column in db.cursor.fetchall()}
        if "prepared_quantity" not in item_columns:
            db.cursor.execute(
                "ALTER TABLE shop_order_items ADD COLUMN prepared_quantity INT UNSIGNED NOT NULL DEFAULT 0"
            )
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_order_status_events (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                order_id BIGINT UNSIGNED NOT NULL,
                previous_status VARCHAR(32) NULL,
                status VARCHAR(32) NOT NULL,
                kind VARCHAR(16) NOT NULL DEFAULT 'ORDER',
                reason TEXT NULL,
                actor VARCHAR(16) NOT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY (order_id) REFERENCES shop_orders(id),
                INDEX (order_id, id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("SHOW COLUMNS FROM shop_order_status_events")
        event_columns = {column["Field"] for column in db.cursor.fetchall()}
        if "kind" not in event_columns:
            db.cursor.execute(
                "ALTER TABLE shop_order_status_events ADD COLUMN kind VARCHAR(16) NOT NULL DEFAULT 'ORDER'"
            )
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_order_internal_notes (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                order_id BIGINT UNSIGNED NOT NULL,
                note TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY (order_id) REFERENCES shop_orders(id),
                INDEX (order_id, id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute(
            "UPDATE shop_order_items i JOIN shop_orders o ON o.id=i.order_id "
            "SET i.prepared_quantity=i.quantity WHERE o.status='FULFILLED'"
        )
        db.cursor.execute(
            "UPDATE shop_orders SET "
            "fulfillment_status=CASE status WHEN 'IN_PRODUCTION' THEN 'IN_PRODUCTION' "
            "WHEN 'READY_FOR_FULFILLMENT' THEN 'READY_TO_PREPARE' "
            "WHEN 'FULFILLED' THEN 'FULFILLED' ELSE fulfillment_status END, "
            "status=CASE WHEN status IN ('IN_PRODUCTION','READY_FOR_FULFILLMENT') THEN 'CONFIRMED' "
            "WHEN status='FULFILLED' THEN 'COMPLETED' ELSE status END "
            "WHERE status IN ('IN_PRODUCTION','READY_FOR_FULFILLMENT','FULFILLED')"
        )
        db.cursor.execute(
            "UPDATE shop_orders SET created_by='ADMIN', source='OTHER' WHERE source='ADMIN'"
        )
        db.connection.commit()
    click.echo("Cart and order tables are ready.")


def new_revision():
    return secrets.token_hex(16)


def record_status(cursor, order_id, previous_status, status, actor, reason=None, kind="ORDER"):
    cursor.execute(
        "INSERT INTO shop_order_status_events (order_id, previous_status, status, reason, actor, kind, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, UTC_TIMESTAMP())",
        (order_id, previous_status, status, reason, actor, kind),
    )


def lock_cart(cursor, customer_id):
    cursor.execute(
        "INSERT INTO shop_carts (customer_id, revision) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE customer_id=VALUES(customer_id)",
        (customer_id, new_revision()),
    )
    cursor.execute("SELECT revision FROM shop_carts WHERE customer_id=%s FOR UPDATE", (customer_id,))
    return cursor.fetchone()["revision"]


def change_revision(cursor, customer_id):
    cursor.execute(
        "UPDATE shop_carts SET revision=%s WHERE customer_id=%s", (new_revision(), customer_id),
    )


def read_items(cursor, customer_id):
    cursor.execute(
        "SELECT i.product_id, i.quantity, p.name, p.price, p.available "
        "FROM shop_cart_items i LEFT JOIN catalog_products p ON p.id=i.product_id "
        "WHERE i.customer_id=%s ORDER BY i.product_id", (customer_id,),
    )
    return cursor.fetchall()


def snapshot(revision, items, currency, customer):
    return {
        "revision": revision,
        "items": [
            [item["product_id"], item["name"], item["quantity"], str(item["price"])]
            for item in items
        ],
        "currency": currency,
        "customer": [customer["name"], customer["phone"]],
    }


def order_total(items):
    with localcontext() as context:
        context.prec = 40
        return sum((item["price"] * item["quantity"] for item in items), Decimal("0"))


def serializer():
    return URLSafeSerializer(current_app.secret_key, salt="cart-checkout")


def checkout_page(revision, items, currency, customer, comments=""):
    return render_template(
        "checkout.html", customer=customer, items=items, currency=currency,
        total=order_total(items), checkout_token=serializer().dumps(snapshot(revision, items, currency, customer)),
        comments=comments,
    )


def quantity_from_form():
    raw = request.form.get("quantity", "")
    if not re.fullmatch(r"[0-9]{1,10}", raw):
        raise ValueError("Enter a whole-number quantity greater than zero.")
    quantity = int(raw)
    if not 1 <= quantity <= MAX_QUANTITY:
        raise ValueError(f"Quantity must be between 1 and {MAX_QUANTITY}.")
    return quantity


def available_product(cursor, product_id):
    cursor.execute(
        "SELECT id, name, price, available FROM catalog_products WHERE id=%s FOR UPDATE", (product_id,),
    )
    product = cursor.fetchone()
    if not product or not product["available"]:
        raise ValueError("That product is no longer available.")
    return product


@cart_bp.before_request
def require_session_config():
    if not current_app.secret_key:
        abort(503, description="Customer accounts are not configured.")


@cart_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@cart_bp.get("/cart")
@customer_required
def index():
    with database() as db:
        lock_cart(db.cursor, g.customer["id"])
        items = read_items(db.cursor, g.customer["id"])
        db.connection.commit()
    for item in items:
        item["subtotal"] = item["price"] * item["quantity"] if item["price"] is not None else None
    valid = bool(items) and all(item["name"] is not None and item["available"] for item in items)
    total = order_total([item for item in items if item["price"] is not None])
    currency = current_app.config["CATALOG_CURRENCY"]
    return render_template("cart.html", items=items, total=total, currency=currency, can_checkout=valid)


@cart_bp.post("/cart/add/<int:product_id>")
@customer_required
def add(product_id):
    check_csrf()
    try:
        quantity = quantity_from_form()
        with database() as db:
            lock_cart(db.cursor, g.customer["id"])
            available_product(db.cursor, product_id)
            db.cursor.execute(
                "SELECT quantity FROM shop_cart_items WHERE customer_id=%s AND product_id=%s",
                (g.customer["id"], product_id),
            )
            item = db.cursor.fetchone()
            quantity += item["quantity"] if item else 0
            if quantity > MAX_QUANTITY:
                raise ValueError(f"Quantity cannot exceed {MAX_QUANTITY}.")
            db.cursor.execute(
                "INSERT INTO shop_cart_items (customer_id, product_id, quantity) VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE quantity=VALUES(quantity)", (g.customer["id"], product_id, quantity),
            )
            change_revision(db.cursor, g.customer["id"])
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Product added to your cart.", "success")
    return redirect(url_for("cart.index"))


@cart_bp.post("/cart/update/<int:product_id>")
@customer_required
def update(product_id):
    check_csrf()
    try:
        quantity = quantity_from_form()
        with database() as db:
            lock_cart(db.cursor, g.customer["id"])
            available_product(db.cursor, product_id)
            db.cursor.execute(
                "UPDATE shop_cart_items SET quantity=%s WHERE customer_id=%s AND product_id=%s",
                (quantity, g.customer["id"], product_id),
            )
            if not db.cursor.rowcount:
                # MySQL may report zero affected rows when the quantity is unchanged.
                db.cursor.execute(
                    "SELECT product_id FROM shop_cart_items WHERE customer_id=%s AND product_id=%s",
                    (g.customer["id"], product_id),
                )
                if not db.cursor.fetchone():
                    raise ValueError("That product is not in your cart.")
            change_revision(db.cursor, g.customer["id"])
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Cart updated.", "success")
    return redirect(url_for("cart.index"))


@cart_bp.post("/cart/remove/<int:product_id>")
@customer_required
def remove(product_id):
    check_csrf()
    with database() as db:
        lock_cart(db.cursor, g.customer["id"])
        db.cursor.execute(
            "DELETE FROM shop_cart_items WHERE customer_id=%s AND product_id=%s",
            (g.customer["id"], product_id),
        )
        if db.cursor.rowcount:
            change_revision(db.cursor, g.customer["id"])
        db.connection.commit()
    return redirect(url_for("cart.index"))


@cart_bp.post("/cart/clear")
@customer_required
def clear():
    check_csrf()
    with database() as db:
        lock_cart(db.cursor, g.customer["id"])
        db.cursor.execute("DELETE FROM shop_cart_items WHERE customer_id=%s", (g.customer["id"],))
        if db.cursor.rowcount:
            change_revision(db.cursor, g.customer["id"])
        db.connection.commit()
    flash("Cart cleared.", "success")
    return redirect(url_for("cart.index"))


@cart_bp.get("/checkout")
@customer_required
def review_checkout():
    with database() as db:
        revision = lock_cart(db.cursor, g.customer["id"])
        items = read_items(db.cursor, g.customer["id"])
        db.connection.commit()
    if not items or not all(item["name"] is not None and item["available"] for item in items):
        flash("Your cart is empty or contains unavailable products.", "error")
        return redirect(url_for("cart.index"))
    currency = current_app.config["CATALOG_CURRENCY"]
    return checkout_page(revision, items, currency, g.customer)


@cart_bp.post("/checkout")
@customer_required
def checkout():
    check_csrf()
    try:
        reviewed = serializer().loads(request.form.get("checkout_token", ""))
    except BadSignature:
        abort(400, description="Invalid checkout confirmation. Review your cart again.")
    if not isinstance(reviewed, dict) or not re.fullmatch(r"[0-9a-f]{32}", str(reviewed.get("revision", ""))):
        abort(400, description="Invalid checkout confirmation. Review your cart again.")
    customer_id = g.customer["id"]
    with database() as db:
        revision = lock_cart(db.cursor, customer_id)
        db.cursor.execute(
            "SELECT id FROM shop_orders WHERE customer_id=%s AND checkout_revision=%s",
            (customer_id, reviewed["revision"]),
        )
        order = db.cursor.fetchone()
        if order:
            db.connection.commit()
            return redirect(url_for("cart.order", order_id=order["id"]))
        items = read_items(db.cursor, customer_id)
        if not items or revision != reviewed["revision"]:
            flash("Your cart has changed. Please review it before checkout.", "error")
            return redirect(url_for("cart.index"))
        db.cursor.execute(
            "SELECT name, phone FROM shop_customers WHERE id=%s FOR UPDATE", (customer_id,),
        )
        customer = db.cursor.fetchone()
        if not customer:
            abort(404)
        try:
            for item in items:
                product = available_product(db.cursor, item["product_id"])
                item.update(name=product["name"], price=product["price"], available=product["available"])
        except ValueError:
            flash("A product is no longer available. Please review your cart.", "error")
            return redirect(url_for("cart.index"))
        currency = current_app.config["CATALOG_CURRENCY"]
        comments = request.form.get("comments", "").strip()
        if reviewed != snapshot(revision, items, currency, customer):
            flash("Contact information, product details, prices or currency have changed. "
                  "Please review your order before submitting it.", "error")
            return checkout_page(revision, items, currency, customer, comments), 409
        if len(comments.encode("utf-8")) > 65535:
            flash("Comments must be no more than 65535 bytes.", "error")
            return checkout_page(revision, items, currency, customer, comments), 400
        total = order_total(items)
        db.cursor.execute(
            "INSERT INTO shop_orders "
            "(customer_id, checkout_revision, currency, total, customer_name, customer_phone, "
            "comments, status, source, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 'PENDING_REVIEW', 'WEBSITE', UTC_TIMESTAMP())",
            (customer_id, revision, currency, total, customer["name"], customer["phone"], comments or None),
        )
        order_id = db.cursor.lastrowid
        record_status(db.cursor, order_id, None, "PENDING_REVIEW", "WEBSITE")
        for item in items:
            db.cursor.execute(
                "INSERT INTO shop_order_items (order_id, product_id, name, quantity, unit_price) "
                "VALUES (%s, %s, %s, %s, %s)",
                (order_id, item["product_id"], item["name"], item["quantity"], item["price"]),
            )
        db.cursor.execute("DELETE FROM shop_cart_items WHERE customer_id=%s", (customer_id,))
        change_revision(db.cursor, customer_id)
        db.connection.commit()
    return redirect(url_for("cart.order", order_id=order_id))


@cart_bp.get("/orders/<int:order_id>")
@customer_required
def order(order_id):
    with database() as db:
        db.cursor.execute(
            "SELECT id, currency, total, customer_name, customer_phone, comments, status, source, created_at "
            "FROM shop_orders WHERE id=%s AND customer_id=%s AND customer_visible=TRUE AND status<>'DRAFT'",
            (order_id, g.customer["id"]),
        )
        order = db.cursor.fetchone()
        if not order:
            abort(404)
        db.cursor.execute(
            "SELECT name, quantity, unit_price FROM shop_order_items WHERE order_id=%s ORDER BY product_id",
            (order_id,),
        )
        items = db.cursor.fetchall()
    return render_template("order.html", order=order, order_number=f"ORD-{order_id:08d}", items=items)
