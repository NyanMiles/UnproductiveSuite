import re
from datetime import datetime

import click
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from cart import MAX_QUANTITY
from catalog import admin_required, check_csrf, database


inventory_bp = Blueprint("inventory", __name__, url_prefix="/catalog/admin/stock")


@click.command("init-inventory")
def init_inventory():
    """Create the stock ledger and import existing manually entered stock once."""
    with database() as db:
        for statement in (
            """CREATE TABLE IF NOT EXISTS shop_stock_migrations (
                name VARCHAR(64) NOT NULL PRIMARY KEY
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_stock_archived_products (
                product_id INT UNSIGNED NOT NULL PRIMARY KEY, name VARCHAR(150) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_production_batches (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                product_id INT UNSIGNED NOT NULL, product_name VARCHAR(150) NOT NULL,
                planned_quantity INT UNSIGNED NOT NULL, produced_quantity INT UNSIGNED NOT NULL DEFAULT 0,
                defective_quantity INT UNSIGNED NOT NULL DEFAULT 0,
                version INT UNSIGNED NOT NULL DEFAULT 0,
                production_date DATE NULL, expiration_date DATE NULL,
                status VARCHAR(16) NOT NULL, notes TEXT NULL, created_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_production_batch_orders (
                batch_id BIGINT UNSIGNED NOT NULL, order_id BIGINT UNSIGNED NOT NULL,
                PRIMARY KEY (batch_id, order_id),
                FOREIGN KEY (batch_id) REFERENCES shop_production_batches(id),
                FOREIGN KEY (order_id) REFERENCES shop_orders(id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_production_priorities (
                product_id INT UNSIGNED NOT NULL PRIMARY KEY, priority VARCHAR(16) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_stock_lots (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                product_id INT UNSIGNED NOT NULL, quantity INT UNSIGNED NOT NULL,
                expiration_date DATE NULL, batch_id BIGINT UNSIGNED NULL UNIQUE,
                created_at DATETIME NOT NULL, INDEX (product_id, id),
                FOREIGN KEY (batch_id) REFERENCES shop_production_batches(id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_stock_reservations (
                order_id BIGINT UNSIGNED NOT NULL, lot_id BIGINT UNSIGNED NOT NULL,
                quantity INT UNSIGNED NOT NULL, allocated INT UNSIGNED NOT NULL DEFAULT 0,
                PRIMARY KEY (order_id, lot_id), FOREIGN KEY (order_id) REFERENCES shop_orders(id),
                FOREIGN KEY (lot_id) REFERENCES shop_stock_lots(id), INDEX (lot_id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
            """CREATE TABLE IF NOT EXISTS shop_stock_events (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                product_id INT UNSIGNED NOT NULL, lot_id BIGINT UNSIGNED NULL,
                order_id BIGINT UNSIGNED NULL, batch_id BIGINT UNSIGNED NULL,
                action VARCHAR(24) NOT NULL, quantity BIGINT NOT NULL,
                note TEXT NULL, created_at DATETIME NOT NULL, INDEX (product_id, id)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4""",
        ):
            db.cursor.execute(statement)
        db.cursor.execute("SELECT name FROM shop_stock_migrations WHERE name=%s FOR UPDATE", ("opening-stock",))
        if not db.cursor.fetchone():
            db.cursor.execute("SELECT product_id, quantity FROM shop_inventory ORDER BY product_id")
            for row in db.cursor.fetchall():
                db.cursor.execute(
                    "INSERT INTO shop_stock_lots (product_id, quantity, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
                    (row["product_id"], row["quantity"]),
                )
                event(db.cursor, row["product_id"], db.cursor.lastrowid, "OPENING", row["quantity"])
            db.cursor.execute(
                "SELECT i.product_id, MIN(i.name) AS name FROM shop_order_items i "
                "LEFT JOIN catalog_products p ON p.id=i.product_id WHERE p.id IS NULL GROUP BY i.product_id"
            )
            for row in db.cursor.fetchall():
                db.cursor.execute(
                    "INSERT INTO shop_stock_archived_products (product_id, name) VALUES (%s,%s)",
                    (row["product_id"], row["name"]),
                )
            db.cursor.execute("INSERT INTO shop_stock_migrations (name) VALUES (%s)", ("opening-stock",))
        db.connection.commit()
    click.echo("Inventory ledger is ready.")


def event(cursor, product_id, lot_id, action, quantity, order_id=None, batch_id=None, note=None):
    cursor.execute(
        "INSERT INTO shop_stock_events (product_id, lot_id, order_id, batch_id, action, quantity, note, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP())",
        (product_id, lot_id, order_id, batch_id, action, quantity, note),
    )


def parse_quantity(raw, positive=False):
    if not re.fullmatch(r"[0-9]{1,10}", raw):
        raise ValueError("Enter a valid whole-number quantity.")
    value = int(raw)
    if value > MAX_QUANTITY or (positive and not value):
        raise ValueError(f"Quantity must be {'between 1 and' if positive else 'at most'} {MAX_QUANTITY}.")
    return value


def lock_product(cursor, product_id):
    cursor.execute("SELECT id, name FROM catalog_products WHERE id=%s FOR UPDATE", (product_id,))
    product = cursor.fetchone()
    if not product:
        cursor.execute(
            "SELECT product_id AS id, name FROM shop_stock_archived_products WHERE product_id=%s FOR UPDATE",
            (product_id,),
        )
        product = cursor.fetchone()
        if not product:
            abort(404)
    return product


def lot_rows(cursor, product_id):
    cursor.execute(
        "SELECT l.id, l.product_id, l.quantity, l.expiration_date, l.batch_id, "
        "COALESCE((SELECT SUM(r.quantity) FROM shop_stock_reservations r WHERE r.lot_id=l.id),0) AS reserved "
        "FROM shop_stock_lots l WHERE l.product_id=%s ORDER BY l.id FOR UPDATE", (product_id,),
    )
    return list(cursor.fetchall())


def expired(lot):
    return bool(lot["expiration_date"] and str(lot["expiration_date"]) < datetime.utcnow().date().isoformat())


def release_order(cursor, order_id, consume=False):
    cursor.execute(
        "SELECT r.lot_id, r.quantity, r.allocated, l.product_id, l.expiration_date "
        "FROM shop_stock_reservations r JOIN shop_stock_lots l ON l.id=r.lot_id "
        "WHERE r.order_id=%s ORDER BY l.product_id, l.id FOR UPDATE", (order_id,),
    )
    reservations = list(cursor.fetchall())
    if consume and any(row["allocated"] and expired(row) for row in reservations):
        raise ValueError("Allocated stock has expired. Release or replace it before completing the order.")
    for row in reservations:
        if consume and row["allocated"]:
            cursor.execute(
                "UPDATE shop_stock_lots SET quantity=quantity-%s WHERE id=%s AND quantity >= %s",
                (row["allocated"], row["lot_id"], row["allocated"]),
            )
            if cursor.rowcount != 1:
                raise ValueError("Stock changed. Review the order before completing it.")
            event(cursor, row["product_id"], row["lot_id"], "CONSUME", -row["allocated"], order_id)
        remaining = row["quantity"] - (row["allocated"] if consume else 0)
        if remaining:
            event(cursor, row["product_id"], row["lot_id"], "RELEASE", remaining, order_id)
    cursor.execute("DELETE FROM shop_stock_reservations WHERE order_id=%s", (order_id,))


def consume_allocated(cursor, order_id):
    cursor.execute(
        "SELECT r.lot_id, r.quantity, r.allocated, l.product_id, l.expiration_date "
        "FROM shop_stock_reservations r JOIN shop_stock_lots l ON l.id=r.lot_id "
        "WHERE r.order_id=%s ORDER BY l.product_id, l.id FOR UPDATE", (order_id,),
    )
    reservations = list(cursor.fetchall())
    if any(row["allocated"] and expired(row) for row in reservations):
        raise ValueError("Allocated stock has expired. Release or replace it before delivery.")
    for row in reservations:
        if not row["allocated"]:
            continue
        cursor.execute(
            "UPDATE shop_stock_lots SET quantity=quantity-%s WHERE id=%s AND quantity >= %s",
            (row["allocated"], row["lot_id"], row["allocated"]),
        )
        if cursor.rowcount != 1:
            raise ValueError("Stock changed. Review the order before delivery.")
        event(cursor, row["product_id"], row["lot_id"], "CONSUME", -row["allocated"], order_id)
        remaining = row["quantity"] - row["allocated"]
        if remaining:
            cursor.execute(
                "UPDATE shop_stock_reservations SET quantity=%s, allocated=0 WHERE order_id=%s AND lot_id=%s",
                (remaining, order_id, row["lot_id"]),
            )
        else:
            cursor.execute(
                "DELETE FROM shop_stock_reservations WHERE order_id=%s AND lot_id=%s",
                (order_id, row["lot_id"]),
            )


@inventory_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@inventory_bp.get("/")
@admin_required
def index():
    raw_page = request.args.get("page", "1")
    if (not re.fullmatch(r"[1-9][0-9]{0,17}", raw_page) or
            (int(raw_page) - 1) * 100 > 9223372036854775807):
        abort(400, description="Invalid page.")
    page = int(raw_page)
    with database() as db:
        db.cursor.execute("SELECT id, name, image_url, available FROM catalog_products ORDER BY name, id")
        products = list(db.cursor.fetchall())
        db.cursor.execute(
            "SELECT a.product_id AS id, a.name, NULL AS image_url, 0 AS available FROM shop_stock_archived_products a "
            "LEFT JOIN catalog_products p ON p.id=a.product_id WHERE p.id IS NULL ORDER BY a.name, a.product_id"
        )
        products.extend(db.cursor.fetchall())
        for product in products:
            lots = lot_rows(db.cursor, product["id"])
            product["total"] = sum(lot["quantity"] for lot in lots)
            product["reserved"] = sum(lot["reserved"] for lot in lots)
            product["available_stock"] = sum(lot["quantity"] - lot["reserved"] for lot in lots if not expired(lot))
            product["expired_stock"] = sum(lot["quantity"] for lot in lots if expired(lot))
        db.cursor.execute(
            "SELECT e.*, COALESCE(p.name,a.name) AS name FROM shop_stock_events e "
            "LEFT JOIN catalog_products p ON p.id=e.product_id "
            "LEFT JOIN shop_stock_archived_products a ON a.product_id=e.product_id "
            "ORDER BY e.id DESC LIMIT %s OFFSET %s", (101, (page - 1) * 100),
        )
        events = list(db.cursor.fetchall())
        db.cursor.execute(
            "SELECT l.*, COALESCE(p.name,a.name) AS name FROM shop_stock_lots l "
            "LEFT JOIN catalog_products p ON p.id=l.product_id "
            "LEFT JOIN shop_stock_archived_products a ON a.product_id=l.product_id "
            "WHERE l.quantity>0 ORDER BY l.product_id, l.expiration_date, l.id"
        )
        lots = db.cursor.fetchall()
    return render_template("admin_inventory.html", products=products, events=events[:100], lots=lots,
                           page=page, has_next=len(events) > 100)


@inventory_bp.post("/<int:product_id>/adjust")
@admin_required
def adjust(product_id):
    check_csrf()
    try:
        quantity = parse_quantity(request.form.get("quantity", ""), positive=True)
        action = request.form.get("action", "")
        note = request.form.get("note", "").strip()
        if action not in ("ADD", "ADJUST", "DAMAGED", "EXPIRED", "WASTE") or not note or len(note.encode("utf-8")) > 65535:
            raise ValueError("Choose an adjustment type and enter a reason.")
        with database() as db:
            lock_product(db.cursor, product_id)
            if action == "ADD":
                db.cursor.execute(
                    "INSERT INTO shop_stock_lots (product_id, quantity, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
                    (product_id, quantity),
                )
                event(db.cursor, product_id, db.cursor.lastrowid, "ADJUST_ADD", quantity, note=note)
            else:
                lots = lot_rows(db.cursor, product_id)
                if action == "EXPIRED":
                    lots = [lot for lot in lots if expired(lot)]
                lots.sort(key=lambda lot: (not expired(lot), str(lot["expiration_date"] or "9999-12-31"), lot["id"]))
                if sum(lot["quantity"] - lot["reserved"] for lot in lots) < quantity:
                    raise ValueError("Not enough unreserved stock for this adjustment.")
                remaining = quantity
                for lot in lots:
                    amount = min(remaining, lot["quantity"] - lot["reserved"])
                    if amount:
                        db.cursor.execute("UPDATE shop_stock_lots SET quantity=quantity-%s WHERE id=%s", (amount, lot["id"]))
                        event(db.cursor, product_id, lot["id"], action, -amount, note=note)
                        remaining -= amount
                    if not remaining:
                        break
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Inventory adjustment recorded.", "success")
    return redirect(url_for("inventory.index"))


@inventory_bp.post("/orders/<int:order_id>/products/<int:product_id>")
@admin_required
def reserve(order_id, product_id):
    check_csrf()
    try:
        desired = parse_quantity(request.form.get("reserved", ""))
        allocated = parse_quantity(request.form.get("allocated", ""))
        expected = parse_quantity(request.form.get("expected_reserved", ""))
        expected_allocated = parse_quantity(request.form.get("expected_allocated", ""))
        if allocated > desired:
            raise ValueError("Allocated quantity cannot exceed the reservation.")
        with database() as db:
            db.cursor.execute("SELECT status FROM shop_orders WHERE id=%s FOR UPDATE", (order_id,))
            order = db.cursor.fetchone()
            if not order:
                abort(404)
            if order["status"] not in ("NEW", "PREPARING", "FULFILLED", "DELIVERED"):
                raise ValueError("Only active orders may reserve stock.")
            if order["status"] == "DELIVERED" and allocated:
                raise ValueError("Delivered stock has already been consumed; only unallocated reservations can change.")
            lock_product(db.cursor, product_id)
            db.cursor.execute("SELECT quantity FROM shop_order_items WHERE order_id=%s AND product_id=%s", (order_id, product_id))
            item = db.cursor.fetchone()
            if not item:
                abort(404)
            consumed = 0
            if order["status"] == "DELIVERED":
                db.cursor.execute(
                    "SELECT COALESCE(-SUM(quantity),0) AS consumed FROM shop_stock_events "
                    "WHERE order_id=%s AND product_id=%s AND action='CONSUME'", (order_id, product_id),
                )
                consumed = db.cursor.fetchone()["consumed"]
            if desired > item["quantity"] - consumed:
                raise ValueError("Reservations cannot exceed the ordered quantity.")
            lots = lot_rows(db.cursor, product_id)
            db.cursor.execute(
                "SELECT r.lot_id, r.quantity, r.allocated FROM shop_stock_reservations r "
                "JOIN shop_stock_lots l ON l.id=r.lot_id WHERE r.order_id=%s AND l.product_id=%s "
                "ORDER BY l.id FOR UPDATE", (order_id, product_id),
            )
            current = {row["lot_id"]: row for row in db.cursor.fetchall()}
            if sum(row["quantity"] for row in current.values()) != expected or sum(row["allocated"] for row in current.values()) != expected_allocated:
                raise ValueError("Reservation changed. Review it before updating.")
            eligible = [lot for lot in lots if not expired(lot)]
            eligible.sort(key=lambda lot: (str(lot["expiration_date"] or "9999-12-31"), lot["id"]))
            capacity = sum(lot["quantity"] - lot["reserved"] + current.get(lot["id"], {}).get("quantity", 0) for lot in eligible)
            if desired > capacity:
                raise ValueError("Not enough unexpired, unreserved stock.")
            for lot_id, row in current.items():
                event(db.cursor, product_id, lot_id, "RELEASE", row["quantity"], order_id)
            db.cursor.execute(
                "DELETE FROM shop_stock_reservations WHERE order_id=%s AND lot_id IN "
                "(SELECT id FROM shop_stock_lots WHERE product_id=%s)", (order_id, product_id),
            )
            remaining, remaining_allocated = desired, allocated
            for lot in eligible:
                amount = min(remaining, lot["quantity"] - lot["reserved"] + current.get(lot["id"], {}).get("quantity", 0))
                if amount:
                    assigned = min(amount, remaining_allocated)
                    db.cursor.execute(
                        "INSERT INTO shop_stock_reservations (order_id, lot_id, quantity, allocated) VALUES (%s,%s,%s,%s)",
                        (order_id, lot["id"], amount, assigned),
                    )
                    event(db.cursor, product_id, lot["id"], "RESERVE", amount, order_id)
                    if assigned:
                        event(db.cursor, product_id, lot["id"], "ALLOCATE", assigned, order_id)
                    remaining -= amount
                    remaining_allocated -= assigned
                if not remaining:
                    break
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Reservation updated.", "success")
    return redirect(url_for("admin.order", order_id=order_id))
