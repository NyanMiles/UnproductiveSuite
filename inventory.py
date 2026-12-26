import re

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
            """CREATE TABLE IF NOT EXISTS shop_order_allocations (
                order_id BIGINT UNSIGNED NOT NULL, lot_id BIGINT UNSIGNED NOT NULL,
                quantity INT UNSIGNED NOT NULL,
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
        db.cursor.execute("SHOW COLUMNS FROM shop_stock_events")
        if "administrator" not in {row["Field"] for row in db.cursor.fetchall()}:
            db.cursor.execute("ALTER TABLE shop_stock_events ADD COLUMN administrator VARCHAR(64) NULL")
        db.cursor.execute("SELECT name FROM shop_stock_migrations WHERE name=%s FOR UPDATE", ("opening-stock",))
        if not db.cursor.fetchone():
            db.cursor.execute("SELECT product_id, quantity FROM shop_inventory ORDER BY product_id")
            for row in db.cursor.fetchall():
                db.cursor.execute(
                    "INSERT INTO shop_stock_lots (product_id, quantity, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
                    (row["product_id"], row["quantity"]),
                )
                event(db.cursor, row["product_id"], db.cursor.lastrowid, "OPENING", row["quantity"],
                      note="Imported opening stock", administrator="System migration")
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


@click.command("migrate-fulfillment")
@click.option("--apply", "apply_changes", is_flag=True, help="Apply the migration after reviewing the report.")
def migrate_fulfillment(apply_changes):
    """Report legacy fulfillment data, optionally migrating it without deleting it."""
    with database() as db:
        db.cursor.execute("SELECT name FROM shop_stock_migrations WHERE name=%s", ("fulfillment-v3",))
        if db.cursor.fetchone():
            click.echo("Fulfillment migration already applied.")
            return
        db.cursor.execute(
            "SELECT o.id, o.status, i.product_id, i.quantity, i.prepared_quantity "
            "FROM shop_orders o JOIN shop_order_items i ON i.order_id=o.id "
            "WHERE i.prepared_quantity>0 ORDER BY o.id,i.product_id"
        )
        for row in db.cursor.fetchall():
            click.echo(f"Legacy prepared: order={row['id']} status={row['status']} product={row['product_id']} "
                       f"prepared={row['prepared_quantity']} ordered={row['quantity']}")
        db.cursor.execute(
            "SELECT r.order_id, r.lot_id, r.quantity, r.allocated, l.product_id, l.quantity AS on_hand, "
            "o.status, i.quantity AS ordered FROM shop_stock_reservations r "
            "JOIN shop_stock_lots l ON l.id=r.lot_id JOIN shop_orders o ON o.id=r.order_id "
            "LEFT JOIN shop_order_items i ON i.order_id=o.id AND i.product_id=l.product_id "
            "ORDER BY r.order_id,r.lot_id"
        )
        rows = list(db.cursor.fetchall())
        active = ("NEW", "PREPARING", "FULFILLED", "PENDING_REVIEW", "IN_FULFILLMENT", "READY_FOR_DELIVERY")
        by_lot, by_item, problems = {}, {}, []
        for row in rows:
            click.echo(f"Legacy reservation: order={row['order_id']} status={row['status']} "
                       f"product={row['product_id']} lot={row['lot_id']} reserved={row['quantity']} "
                       f"allocated={row['allocated']}")
            if row["status"] in active:
                key = (row["order_id"], row["product_id"])
                by_item[key] = by_item.get(key, 0) + row["quantity"]
                by_lot[row["lot_id"]] = by_lot.get(row["lot_id"], 0) + row["quantity"]
                if (row["ordered"] is None or row["allocated"] > row["quantity"] or
                        by_item[key] > row["ordered"] or by_lot[row["lot_id"]] > row["on_hand"]):
                    problems.append(f"order={row['order_id']} product={row['product_id']} lot={row['lot_id']}")
            else:
                click.echo("  Historical reservation will not be held in available inventory.")
        db.cursor.execute(
            "SELECT o.id, i.product_id, i.quantity FROM shop_orders o "
            "JOIN shop_order_items i ON i.order_id=o.id "
            "WHERE o.status IN ('FULFILLED','READY_FOR_DELIVERY') ORDER BY o.id,i.product_id"
        )
        for item in db.cursor.fetchall():
            held = by_item.get((item["id"], item["product_id"]), 0)
            if held != item["quantity"]:
                click.echo(f"Ready order needs reconciliation: order={item['id']} product={item['product_id']} "
                           f"ordered={item['quantity']} reserved={held}")
        if problems:
            for problem in problems:
                click.echo("Inconsistent legacy reservation: " + problem)
            raise click.ClickException("Inconsistent legacy reservation; reconcile it before migration.")
        click.echo("Active reservations will become allocations; historical reservations and prepared values are retained.")
        click.echo("Delivered and closed orders will not consume additional stock.")
        if not apply_changes:
            click.echo("Report only. Back up the database, stop writes, review this report, then run with --apply.")
            return
        for row in rows:
            if row["status"] in active and row["quantity"]:
                db.cursor.execute(
                    "INSERT INTO shop_order_allocations (order_id, lot_id, quantity) VALUES (%s,%s,%s)",
                    (row["order_id"], row["lot_id"], row["quantity"]),
                )
        mapping = {
            "NEW": "PENDING_REVIEW", "PREPARING": "IN_FULFILLMENT",
            "FULFILLED": "READY_FOR_DELIVERY", "CLOSED": "DELIVERED", "REJECTED": "CANCELLED",
        }
        for previous, target in mapping.items():
            db.cursor.execute("SELECT id FROM shop_orders WHERE status=%s ORDER BY id", (previous,))
            ids = [row["id"] for row in db.cursor.fetchall()]
            for order_id in ids:
                db.cursor.execute(
                    "INSERT INTO shop_order_status_events "
                    "(order_id,previous_status,status,reason,actor,kind,created_at) "
                    "VALUES (%s,%s,%s,%s,'MIGRATION','ORDER',UTC_TIMESTAMP())",
                    (order_id, previous, target, "Simplified fulfillment migration"),
                )
            db.cursor.execute("UPDATE shop_orders SET status=%s WHERE status=%s", (target, previous))
        db.cursor.execute("INSERT INTO shop_stock_migrations (name) VALUES (%s)", ("fulfillment-v3",))
        db.connection.commit()
    click.echo("Fulfillment migration applied. Review ready orders with incomplete allocations.")


def event(cursor, product_id, lot_id, action, quantity, order_id=None, batch_id=None, note=None,
          administrator="Shared administrator"):
    cursor.execute(
        "INSERT INTO shop_stock_events "
        "(product_id, lot_id, order_id, batch_id, action, quantity, note, administrator, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP())",
        (product_id, lot_id, order_id, batch_id, action, quantity, note, administrator),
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
        "SELECT l.id, l.product_id, l.quantity, l.expiration_date, l.batch_id "
        "FROM shop_stock_lots l WHERE l.product_id=%s ORDER BY l.id FOR UPDATE", (product_id,),
    )
    lots = list(cursor.fetchall())
    cursor.execute(
        "SELECT a.lot_id, a.quantity FROM shop_order_allocations a "
        "JOIN shop_stock_lots l ON l.id=a.lot_id WHERE l.product_id=%s ORDER BY a.lot_id FOR UPDATE",
        (product_id,),
    )
    allocated = {}
    for row in cursor.fetchall():
        allocated[row["lot_id"]] = allocated.get(row["lot_id"], 0) + row["quantity"]
    for lot in lots:
        lot["reserved"] = allocated.get(lot["id"], 0)
    return lots


def release_order(cursor, order_id):
    cursor.execute(
        "SELECT DISTINCT l.product_id FROM shop_order_allocations a "
        "JOIN shop_stock_lots l ON l.id=a.lot_id WHERE a.order_id=%s ORDER BY l.product_id", (order_id,),
    )
    for row in cursor.fetchall():
        lock_product(cursor, row["product_id"])
    cursor.execute(
        "SELECT r.lot_id, r.quantity, l.product_id "
        "FROM shop_order_allocations r JOIN shop_stock_lots l ON l.id=r.lot_id "
        "WHERE r.order_id=%s ORDER BY l.product_id, l.id FOR UPDATE", (order_id,),
    )
    for row in cursor.fetchall():
        event(cursor, row["product_id"], row["lot_id"], "RELEASE", 0, order_id,
              note=f"Released {row['quantity']} allocated units")
    cursor.execute("DELETE FROM shop_order_allocations WHERE order_id=%s", (order_id,))


def order_lot_allocations(cursor, order_id, product_id):
    cursor.execute(
        "SELECT a.lot_id, a.quantity FROM shop_order_allocations a "
        "JOIN shop_stock_lots l ON l.id=a.lot_id WHERE a.order_id=%s AND l.product_id=%s "
        "ORDER BY a.lot_id FOR UPDATE",
        (order_id, product_id),
    )
    return {row["lot_id"]: row["quantity"] for row in cursor.fetchall()}


def change_allocation(cursor, order_id, product_id, delta, lots, allocations):
    if any(lot["reserved"] > lot["quantity"] for lot in lots):
        raise ValueError("Inventory or allocation data needs reconciliation.")
    if delta > 0:
        if sum(lot["quantity"] - lot["reserved"] for lot in lots) < delta:
            raise ValueError("Insufficient available stock.")
        remaining = delta
        for lot in lots:
            amount = min(remaining, lot["quantity"] - lot["reserved"])
            if amount:
                cursor.execute(
                    "INSERT INTO shop_order_allocations (order_id, lot_id, quantity) VALUES (%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE quantity=quantity+VALUES(quantity)", (order_id, lot["id"], amount),
                )
                event(cursor, product_id, lot["id"], "ALLOCATE", 0, order_id, note=f"Allocated {amount} units")
                remaining -= amount
            if not remaining:
                break
    elif delta < 0:
        if sum(allocations.values()) < -delta:
            raise ValueError("Cannot release more units than are allocated.")
        remaining = -delta
        for lot_id in sorted(allocations, reverse=True):
            quantity = allocations[lot_id]
            amount = min(remaining, quantity)
            if amount == quantity:
                cursor.execute("DELETE FROM shop_order_allocations WHERE order_id=%s AND lot_id=%s",
                               (order_id, lot_id))
            else:
                cursor.execute("UPDATE shop_order_allocations SET quantity=quantity-%s WHERE order_id=%s AND lot_id=%s",
                               (amount, order_id, lot_id))
            event(cursor, product_id, lot_id, "RELEASE", 0, order_id, note=f"Released {amount} allocated units")
            remaining -= amount
            if not remaining:
                break


def allocate_order(cursor, order_id):
    cursor.execute("SELECT product_id, quantity FROM shop_order_items WHERE order_id=%s ORDER BY product_id", (order_id,))
    items = list(cursor.fetchall())
    if not items:
        raise ValueError("An order must contain products before it can be ready.")
    for item in items:
        lock_product(cursor, item["product_id"])
    for item in items:
        lots = lot_rows(cursor, item["product_id"])
        allocations = order_lot_allocations(cursor, order_id, item["product_id"])
        current = sum(allocations.values())
        remaining = item["quantity"] - current
        if remaining < 0 or sum(lot["quantity"] - lot["reserved"] for lot in lots) < remaining:
            raise ValueError("Insufficient available stock to allocate the complete order.")
        change_allocation(cursor, order_id, item["product_id"], remaining, lots, allocations)


def consume_allocated(cursor, order_id):
    cursor.execute("SELECT product_id, quantity FROM shop_order_items WHERE order_id=%s ORDER BY product_id", (order_id,))
    items = list(cursor.fetchall())
    for item in items:
        lock_product(cursor, item["product_id"])
    for item in items:
        if any(lot["reserved"] > lot["quantity"] for lot in lot_rows(cursor, item["product_id"])):
            raise ValueError("Inventory or allocation data needs reconciliation.")
    cursor.execute(
        "SELECT r.lot_id, r.quantity, l.product_id "
        "FROM shop_order_allocations r JOIN shop_stock_lots l ON l.id=r.lot_id "
        "WHERE r.order_id=%s ORDER BY l.product_id, l.id FOR UPDATE", (order_id,),
    )
    allocations = list(cursor.fetchall())
    totals = {}
    for row in allocations:
        totals[row["product_id"]] = totals.get(row["product_id"], 0) + row["quantity"]
    if (not items or set(totals) != {item["product_id"] for item in items} or
            any(totals.get(item["product_id"], 0) != item["quantity"] for item in items)):
        raise ValueError("Order is not fully allocated. Return it to fulfillment and mark it ready again.")
    for row in allocations:
        cursor.execute(
            "UPDATE shop_stock_lots SET quantity=quantity-%s WHERE id=%s AND quantity >= %s",
            (row["quantity"], row["lot_id"], row["quantity"]),
        )
        if cursor.rowcount != 1:
            raise ValueError("Stock changed. Review the order before delivery.")
        event(cursor, row["product_id"], row["lot_id"], "CONSUME", -row["quantity"], order_id,
              note="Order delivered")
    cursor.execute("DELETE FROM shop_order_allocations WHERE order_id=%s", (order_id,))


def delivered_without_stock(cursor, order_id):
    cursor.execute(
        "SELECT id FROM shop_order_status_events "
        "WHERE order_id=%s AND kind='NO_STOCK' AND status='DELIVERED' LIMIT 1", (order_id,),
    )
    return cursor.fetchone() is not None


def restore_delivery(cursor, order_id):
    cursor.execute("SELECT product_id, quantity FROM shop_order_items WHERE order_id=%s ORDER BY product_id", (order_id,))
    items = list(cursor.fetchall())
    cursor.execute(
        "SELECT product_id, lot_id, quantity FROM shop_stock_events "
        "WHERE order_id=%s AND action='CONSUME' ORDER BY product_id, lot_id", (order_id,),
    )
    movements = list(cursor.fetchall())
    if delivered_without_stock(cursor, order_id):
        if movements:
            raise ValueError("Delivery history is inconsistent; reconcile inventory before deleting this order.")
        return
    totals = {}
    for movement in movements:
        if movement["lot_id"] is None or movement["quantity"] >= 0:
            raise ValueError("Delivery history is incomplete or invalid; reconcile inventory before deleting this order.")
        product_id = movement["product_id"]
        totals[product_id] = totals.get(product_id, 0) - movement["quantity"]
    if not items or totals != {item["product_id"]: item["quantity"] for item in items}:
        raise ValueError("Delivery history is incomplete or invalid; reconcile inventory before deleting this order.")
    for item in items:
        lock_product(cursor, item["product_id"])
    for item in items:
        lots = lot_rows(cursor, item["product_id"])
        if any(lot["reserved"] > lot["quantity"] for lot in lots):
            raise ValueError("Inventory or allocation data needs reconciliation.")
        if sum(lot["quantity"] for lot in lots) + totals[item["product_id"]] > MAX_QUANTITY:
            raise ValueError("Restored stock would exceed the supported quantity.")
        lot_ids = {lot["id"] for lot in lots}
        if any(movement["lot_id"] not in lot_ids for movement in movements
               if movement["product_id"] == item["product_id"]):
            raise ValueError("Delivery history refers to missing stock lots; reconcile inventory before deleting this order.")
    for movement in movements:
        quantity = -movement["quantity"]
        cursor.execute("UPDATE shop_stock_lots SET quantity=quantity+%s WHERE id=%s", (quantity, movement["lot_id"]))
        event(cursor, movement["product_id"], movement["lot_id"], "RESTORE", quantity, order_id,
              note="Stock restored after order deletion")


@inventory_bp.after_request
def prevent_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@inventory_bp.get("/")
@admin_required
def index():
    search = request.args.get("q", "").strip()
    stock_filter = request.args.get("filter", "all")
    if stock_filter not in ("all", "low", "in", "allocated", "out"):
        abort(400, description="Invalid inventory filter.")
    with database() as db:
        db.cursor.execute("SELECT id, name, sku, image_url FROM catalog_products ORDER BY name, id")
        products = list(db.cursor.fetchall())
        db.cursor.execute(
            "SELECT a.product_id AS id, a.name, NULL AS sku, NULL AS image_url FROM shop_stock_archived_products a "
            "LEFT JOIN catalog_products p ON p.id=a.product_id WHERE p.id IS NULL ORDER BY a.name, a.product_id"
        )
        products.extend(db.cursor.fetchall())
        for product in products:
            lots = lot_rows(db.cursor, product["id"])
            if any(lot["reserved"] > lot["quantity"] for lot in lots):
                abort(409, description="Inventory or allocation data needs reconciliation.")
            product["on_hand"] = sum(lot["quantity"] for lot in lots)
            product["allocated"] = sum(lot["reserved"] for lot in lots)
            product["available_stock"] = product["on_hand"] - product["allocated"]
    totals = {key: sum(product[key] for product in products) for key in ("on_hand", "allocated", "available_stock")}
    totals["out_of_stock"] = sum(product["on_hand"] == 0 for product in products)
    all_products = list(products)
    products = [product for product in products
                if search.casefold() in product["name"].casefold() or
                search.casefold() in (product["sku"] or "").casefold()]
    if stock_filter == "low":
        products = [product for product in products if 0 < product["available_stock"] <= 5]
    elif stock_filter == "in":
        products = [product for product in products if product["available_stock"] > 0]
    elif stock_filter == "allocated":
        products = [product for product in products if product["on_hand"] > 0 and product["available_stock"] == 0]
    elif stock_filter == "out":
        products = [product for product in products if product["on_hand"] == 0]
    return render_template("admin_inventory.html", products=products, all_products=all_products, totals=totals,
                           search=search, stock_filter=stock_filter, max_quantity=MAX_QUANTITY)


@inventory_bp.post("/<int:product_id>/adjust")
@admin_required
def adjust(product_id):
    check_csrf()
    try:
        action = request.form.get("action", "")
        quantity = parse_quantity(request.form.get("quantity", ""), positive=action != "ADJUST")
        note = request.form.get("note", "").strip()
        if action not in ("ADD", "ADJUST", "REMOVE") or len(note.encode("utf-8")) > 65535:
            raise ValueError("Choose a valid adjustment type and note.")
        with database() as db:
            lock_product(db.cursor, product_id)
            lots = lot_rows(db.cursor, product_id)
            if any(lot["reserved"] > lot["quantity"] for lot in lots):
                raise ValueError("Inventory or allocation data needs reconciliation.")
            on_hand = sum(lot["quantity"] for lot in lots)
            delta = quantity if action == "ADD" else quantity - on_hand if action == "ADJUST" else -quantity
            if on_hand + delta > MAX_QUANTITY:
                raise ValueError("On-hand stock exceeds the supported quantity.")
            if delta > 0:
                db.cursor.execute(
                    "INSERT INTO shop_stock_lots (product_id, quantity, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
                    (product_id, delta),
                )
                event(db.cursor, product_id, db.cursor.lastrowid, action, delta, note=note)
            elif delta < 0:
                if sum(lot["quantity"] - lot["reserved"] for lot in lots) < -delta:
                    raise ValueError("Cannot remove allocated stock or reduce stock below zero.")
                remaining = -delta
                for lot in lots:
                    amount = min(remaining, lot["quantity"] - lot["reserved"])
                    if amount:
                        db.cursor.execute("UPDATE shop_stock_lots SET quantity=quantity-%s WHERE id=%s", (amount, lot["id"]))
                        event(db.cursor, product_id, lot["id"], action, -amount, note=note)
                        remaining -= amount
                    if not remaining:
                        break
            else:
                raise ValueError("The adjustment does not change stock.")
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Inventory adjustment recorded.", "success")
    return redirect(url_for("inventory.index"))


@inventory_bp.post("/bulk-add")
@admin_required
def bulk_add():
    check_csrf()
    try:
        product_ids = request.form.getlist("product_id")
        quantities = request.form.getlist("quantity")
        if not product_ids or len(product_ids) != len(quantities):
            raise ValueError("Choose a product and quantity for each row.")
        additions = {}
        for raw_id, raw_quantity in zip(product_ids, quantities):
            product_id = parse_quantity(raw_id, positive=True)
            quantity = parse_quantity(raw_quantity, positive=True)
            additions[product_id] = additions.get(product_id, 0) + quantity
            if additions[product_id] > MAX_QUANTITY:
                raise ValueError("On-hand stock exceeds the supported quantity.")
        with database() as db:
            for product_id in sorted(additions):
                lock_product(db.cursor, product_id)
            for product_id, quantity in sorted(additions.items()):
                lots = lot_rows(db.cursor, product_id)
                if any(lot["reserved"] > lot["quantity"] for lot in lots):
                    raise ValueError("Inventory or allocation data needs reconciliation.")
                if sum(lot["quantity"] for lot in lots) + quantity > MAX_QUANTITY:
                    raise ValueError("On-hand stock exceeds the supported quantity.")
                db.cursor.execute(
                    "INSERT INTO shop_stock_lots (product_id, quantity, created_at) VALUES (%s, %s, UTC_TIMESTAMP())",
                    (product_id, quantity),
                )
                event(db.cursor, product_id, db.cursor.lastrowid, "ADD", quantity)
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("Inventory stock added.", "success")
    return redirect(url_for("inventory.index"))


@inventory_bp.post("/orders/<int:order_id>/products/<int:product_id>")
@admin_required
def reserve(order_id, product_id):
    check_csrf()
    abort(410, description="Stock is allocated automatically when an order is ready for delivery.")


@inventory_bp.get("/<int:product_id>/movements")
@admin_required
def movements(product_id):
    with database() as db:
        product = lock_product(db.cursor, product_id)
        db.cursor.execute(
            "SELECT e.*, o.id AS existing_order_id FROM shop_stock_events e "
            "LEFT JOIN shop_orders o ON o.id=e.order_id WHERE e.product_id=%s ORDER BY e.id DESC",
            (product_id,),
        )
        events = list(db.cursor.fetchall())
        on_hand = sum(lot["quantity"] for lot in lot_rows(db.cursor, product_id))
        for movement in events:
            movement["resulting_stock"] = on_hand
            on_hand -= movement["quantity"]
            movement["previous_stock"] = on_hand
    return render_template("inventory_detail.html", product=product, events=events, allocations=None)


@inventory_bp.get("/<int:product_id>/allocations")
@admin_required
def allocations(product_id):
    with database() as db:
        product = lock_product(db.cursor, product_id)
        db.cursor.execute(
            "SELECT a.order_id, o.status, COALESCE(o.customer_name,c.name) AS customer_name, "
            "COALESCE(o.scheduled_delivery_date,o.estimated_delivery_date) AS delivery_date, "
            "SUM(a.quantity) AS quantity FROM shop_order_allocations a "
            "JOIN shop_stock_lots l ON l.id=a.lot_id JOIN shop_orders o ON o.id=a.order_id "
            "JOIN shop_customers c ON c.id=o.customer_id WHERE l.product_id=%s "
            "GROUP BY a.order_id,o.status,o.customer_name,c.name,o.scheduled_delivery_date,o.estimated_delivery_date "
            "ORDER BY a.order_id", (product_id,),
        )
        rows = db.cursor.fetchall()
    return render_template("inventory_detail.html", product=product, events=None, allocations=rows)
