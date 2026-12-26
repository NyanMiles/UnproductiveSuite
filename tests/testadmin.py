import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from flask import template_rendered
from flask_app import app
from testcart import SQLiteCursor
from werkzeug.security import check_password_hash


class AdminCursor(SQLiteCursor):
    def execute(self, query, values=()):
        if query.startswith("INSERT INTO shop_inventory"):
            query = query.split(" ON DUPLICATE KEY")[0] + (
                " ON CONFLICT(product_id) DO UPDATE SET quantity=excluded.quantity"
            )
        elif query.startswith("INSERT INTO shop_production_priorities"):
            query = query.split(" ON DUPLICATE KEY")[0] + (
                " ON CONFLICT(product_id) DO UPDATE SET priority=excluded.priority"
            )
        elif query.startswith("INSERT INTO shop_order_allocations") and " ON DUPLICATE KEY" in query:
            query = query.split(" ON DUPLICATE KEY")[0] + (
                " ON CONFLICT(order_id, lot_id) DO UPDATE SET quantity=quantity+excluded.quantity"
            )
        super().execute(query, values)


class AdminTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SECRET_KEY="test-secret", CATALOG_ADMIN_PASSWORD="password", CATALOG_CURRENCY="MXN")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "admin.db")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript("""
                CREATE TABLE catalog_products (
                    id INTEGER PRIMARY KEY, name TEXT, category TEXT, description TEXT, price TEXT,
                    image_url TEXT, available INTEGER, sku TEXT
                );
                CREATE TABLE shop_customers (
                    id INTEGER PRIMARY KEY, name TEXT, phone TEXT UNIQUE, login_enabled INTEGER,
                    pin_hash TEXT, created_at TEXT, updated_at TEXT
                );
                CREATE TABLE shop_customer_access_events (customer_id INTEGER, action TEXT, created_at TEXT);
                CREATE TABLE shop_carts (customer_id INTEGER PRIMARY KEY, revision TEXT NOT NULL);
                CREATE TABLE shop_cart_items (
                    customer_id INTEGER, product_id INTEGER, quantity INTEGER,
                    PRIMARY KEY (customer_id, product_id)
                );
                CREATE TABLE shop_inventory (product_id INTEGER PRIMARY KEY, quantity INTEGER);
                CREATE TABLE shop_stock_migrations (name TEXT PRIMARY KEY);
                CREATE TABLE shop_stock_archived_products (product_id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE shop_production_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER, product_name TEXT,
                    planned_quantity INTEGER, produced_quantity INTEGER DEFAULT 0, defective_quantity INTEGER DEFAULT 0,
                    version INTEGER DEFAULT 0,
                    production_date TEXT, expiration_date TEXT, status TEXT, notes TEXT, created_at TEXT
                );
                CREATE TABLE shop_production_batch_orders (batch_id INTEGER, order_id INTEGER, PRIMARY KEY(batch_id, order_id));
                CREATE TABLE shop_production_priorities (product_id INTEGER PRIMARY KEY, priority TEXT);
                CREATE TABLE shop_stock_lots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER, quantity INTEGER,
                    expiration_date TEXT, batch_id INTEGER UNIQUE, created_at TEXT
                );
                CREATE TABLE shop_stock_reservations (
                    order_id INTEGER, lot_id INTEGER, quantity INTEGER, allocated INTEGER,
                    PRIMARY KEY(order_id, lot_id)
                );
                CREATE TABLE shop_order_allocations (
                    order_id INTEGER, lot_id INTEGER, quantity INTEGER,
                    PRIMARY KEY(order_id, lot_id)
                );
                CREATE TABLE shop_stock_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER, lot_id INTEGER, order_id INTEGER,
                    batch_id INTEGER, action TEXT, quantity INTEGER, note TEXT, administrator TEXT, created_at TEXT
                );
                CREATE TABLE shop_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER, checkout_revision TEXT UNIQUE,
                    currency TEXT, total TEXT, customer_name TEXT, customer_phone TEXT, comments TEXT,
                    status TEXT, source TEXT, customer_visible INTEGER DEFAULT 1,
                    draft_version INTEGER DEFAULT 0, estimated_delivery_date TEXT, scheduled_delivery_date TEXT,
                    actual_delivery_date TEXT, delivery_method TEXT, delivery_notes TEXT,
                    fulfillment_status TEXT DEFAULT 'UNFULFILLED', payment_status TEXT DEFAULT 'UNPAID',
                    priority TEXT DEFAULT 'NORMAL', created_by TEXT DEFAULT 'WEBSITE', created_at TEXT
                );
                CREATE TABLE shop_order_items (
                    order_id INTEGER, product_id INTEGER, name TEXT, quantity INTEGER, unit_price TEXT,
                    prepared_quantity INTEGER DEFAULT 0,
                    PRIMARY KEY (order_id, product_id)
                );
                CREATE TABLE shop_order_status_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER, previous_status TEXT,
                    status TEXT, reason TEXT, actor TEXT, kind TEXT DEFAULT 'ORDER', created_at TEXT
                );
                CREATE TABLE shop_order_internal_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER, note TEXT, created_at TEXT
                );
                INSERT INTO catalog_products VALUES (7, 'Print', 'Art', '', '12.50', '', 1, NULL);
                INSERT INTO catalog_products VALUES (8, 'Pin', 'Art', '', '3.25', '', 1, NULL);
                INSERT INTO shop_customers (id, name, phone, login_enabled) VALUES (1, 'Pat', '+525512345678', 1);
            """)

        @contextmanager
        def fake_database():
            connection = sqlite3.connect(self.path, timeout=10)
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            db = type("Database", (), {})()
            db.connection = connection
            db.cursor = AdminCursor(connection)
            try:
                yield db
            finally:
                connection.close()

        for module in ("admin", "cart", "catalog", "customers", "fulfillment", "inventory", "production"):
            patcher = patch(f"{module}.database", fake_database)
            patcher.start()
            self.addCleanup(patcher.stop)
        auth = patch(
            "customers.get_session_customer",
            side_effect=lambda token: {"id": 1, "name": "Pat", "phone": "+525512345678"} if token == "1" else None,
        )
        auth.start()
        self.addCleanup(auth.stop)
        self.client = self.make_client()

    def make_client(self, is_admin=True):
        client = app.test_client()
        client.set_cookie("customer_session", "1")
        with client.session_transaction() as state:
            state["csrf_token"] = "test-token"
            if is_admin:
                state["catalog_admin"] = True
        return client

    def rows(self, query):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(query).fetchall()

    def execute(self, query):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(query)

    def form(self, url="/catalog/admin/orders/new", client=None):
        response = (client or self.client).get(url)
        self.assertEqual(response.status_code, 200)
        result = {}
        for name in ("creation_token", "reviewed_products"):
            match = re.search(rb'name="' + name.encode() + rb'" value="([^"]*)"', response.data)
            result[name] = match.group(1).decode()
        for product_id, value in re.findall(rb'name="price_(\d+)"[^>]*value="([^"]*)"', response.data):
            result[f"price_{product_id.decode()}"] = value.decode()
        version = re.search(rb'name="draft_version" value="([^"]*)"', response.data)
        if version:
            result["draft_version"] = version.group(1).decode()
        return result

    def post(self, url, client=None, **data):
        return (client or self.client).post(url, data={"csrf_token": "test-token", **data})

    def create(self, action="PENDING_REVIEW", qty="2", comments=""):
        data = self.form()
        data.update(customer_id="1", qty_7=qty, qty_8="0", comments=comments, action=action)
        return self.post("/catalog/admin/orders/new", **data), data

    def test_all_admin_endpoints_require_admin_not_customer_authentication(self):
        client = self.make_client(is_admin=False)
        for path in (
            "/catalog/admin", "/catalog/admin/dashboard", "/catalog/admin/orders",
            "/catalog/admin/orders?view=pending", "/catalog/admin/orders?view=drafts",
            "/catalog/admin/orders?view=production", "/catalog/admin/orders?view=fulfillment",
            "/catalog/admin/orders?view=history", "/catalog/admin/orders/new",
            "/catalog/admin/orders/1", "/catalog/admin/orders/1/edit", "/catalog/admin/inventory",
            "/catalog/admin/customers", "/catalog/admin/customers/1", "/catalog/admin/new",
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertIn("/catalog/admin/login", response.location)
        for path in (
            "/catalog/admin/orders/new", "/catalog/admin/orders/1/edit",
            "/catalog/admin/orders/1/status", "/catalog/admin/orders/1/notes",
            "/catalog/admin/orders/1/delivery-date", "/catalog/admin/orders/1/items/7/price",
            "/catalog/admin/orders/1/delete",
            "/catalog/admin/fulfillment/1/fulfill-without-stock",
            "/catalog/admin/inventory/7",
            "/catalog/admin/customers", "/catalog/admin/7/delete",
        ):
            self.assertEqual(client.post(path).status_code, 302, path)
        dashboard = self.client.get("/catalog/admin/dashboard")
        self.assertEqual(dashboard.headers["Cache-Control"], "no-store")
        for label in (b"Dashboard", b"Products", b"All Orders", b"Pending Review", b"Draft Orders",
                      b"Create Order", b"Order workflow", b"Production Queue", b"Inventory",
                      b"Customers", b"Order History"):
            self.assertIn(label, dashboard.data)

    def test_inventory_schema_initialization(self):
        db = MagicMock()

        @contextmanager
        def fake_database():
            yield db

        with patch("admin.database", fake_database):
            result = app.test_cli_runner().invoke(args=["init-admin"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("CREATE TABLE IF NOT EXISTS shop_inventory", db.cursor.execute.call_args.args[0])
        self.assertIn("ON DELETE CASCADE", db.cursor.execute.call_args.args[0])
        db.connection.commit.assert_called_once()

    def test_mutations_require_csrf(self):
        for path in ("/catalog/admin/orders/new", "/catalog/admin/orders/1/edit",
                     "/catalog/admin/orders/1/status", "/catalog/admin/orders/1/notes",
                     "/catalog/admin/orders/1/delivery-date", "/catalog/admin/orders/1/items/7/price",
                     "/catalog/admin/orders/1/delete",
                     "/catalog/admin/fulfillment/1/fulfill-without-stock",
                     "/catalog/admin/inventory/7",
                     "/catalog/admin/fulfillment/1/status", "/catalog/admin/fulfillment/1/items/7",
                     "/catalog/admin/fulfillment/1/priority", "/catalog/admin/fulfillment/1/payment",
                     "/catalog/admin/fulfillment/1/delivery"):
            self.assertEqual(self.client.post(path).status_code, 400, path)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT * FROM shop_inventory"), [])

    def test_order_detail_price_edit_updates_only_order_and_customer_totals(self):
        data = self.form()
        data.update(customer_id="1", qty_7="2", qty_8="2", action="PENDING_REVIEW")
        self.post("/catalog/admin/orders/new", **data)
        page = self.client.get("/catalog/admin/orders/1")
        cards = re.findall(rb'<div class="fulfillment-item-heading">(.*?)<strong class="fulfillment-complete"',
                           page.data, re.DOTALL)
        self.assertEqual(len(cards), 2)
        for product_id, card in zip((7, 8), cards):
            self.assertIn(f'/catalog/admin/orders/1/items/{product_id}/price'.encode(), card)
        self.post("/catalog/admin/orders/1/items/7/price", unit_price="4.25", expected_price="12.50")
        self.assertEqual(self.rows("SELECT product_id, unit_price FROM shop_order_items ORDER BY product_id"),
                         [(7, "4.25"), (8, "3.25")])
        self.assertEqual(self.rows("SELECT total FROM shop_orders"), [("15.00",)])
        self.assertEqual(self.rows("SELECT price FROM catalog_products WHERE id=7"), [("12.50",)])
        self.assertIn(b"MXN $15.00", self.make_client(is_admin=False).get("/catalog/orders/1").data)
        self.assertIn(b"MXN $15.00", self.client.get("/catalog/admin/orders/1").data)

    def test_order_price_edit_rejects_invalid_stale_and_missing_items(self):
        self.create()
        path = "/catalog/admin/orders/1/items/7/price"
        for value in ("-1", "1.001", "NaN", "100000000.00", ""):
            response = self.post(path, unit_price=value, expected_price="12.50")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.rows("SELECT total FROM shop_orders"), [("25.00",)])
        self.post(path, unit_price="0", expected_price="12.50")
        response = self.post(path, unit_price="5", expected_price="12.50")
        self.assertIn(b"changed", self.client.get(response.location).data)
        self.assertEqual(self.rows("SELECT total FROM shop_orders"), [("0.00",)])
        self.assertEqual(self.post("/catalog/admin/orders/1/items/8/price",
                                   unit_price="1", expected_price="3.25").status_code, 404)
        self.assertEqual(self.post("/catalog/admin/orders/99/items/7/price",
                                   unit_price="1", expected_price="12.50").status_code, 404)

    def test_price_edit_invalidates_open_draft_form(self):
        self.create(action="DRAFT")
        self.assertIn(b'/catalog/admin/orders/1/items/7/price', self.client.get("/catalog/admin/orders/1").data)
        draft = self.form("/catalog/admin/orders/1/edit")
        self.post("/catalog/admin/orders/1/items/7/price", unit_price="7.00", expected_price="12.50")
        draft.update(customer_id="1", qty_7="2", qty_8="0", action="DRAFT")
        self.assertEqual(self.post("/catalog/admin/orders/1/edit", **draft).status_code, 409)
        self.assertEqual(self.rows("SELECT total, draft_version FROM shop_orders"), [("14.00", 1)])

    def test_delete_active_order_releases_stock_and_removes_order_dependencies(self):
        self.create(qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="3", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/items/7/allocation", delta="1", expected_quantity="0")
        self.post("/catalog/admin/orders/1/notes", note="Private note")
        self.post("/catalog/admin/production/batches", product_id="7", planned_quantity="2", order_id="1")
        self.execute("INSERT INTO shop_stock_reservations VALUES (1, 1, 1, 0)")
        page = self.client.get("/catalog/admin/orders/1")
        self.assertIn(b'/catalog/admin/orders/1/delete', page.data)
        response = self.post("/catalog/admin/orders/1/delete", expected_status="IN_FULFILLMENT", confirmation="DELETE")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/catalog/admin/orders/1").status_code, 404)
        self.assertEqual(self.make_client(is_admin=False).get("/catalog/orders/1").status_code, 404)
        for table in ("shop_orders", "shop_order_items", "shop_order_status_events",
                      "shop_order_internal_notes", "shop_order_allocations", "shop_stock_reservations",
                      "shop_production_batch_orders"):
            self.assertEqual(self.rows(f"SELECT * FROM {table}"), [], table)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(3,)])
        self.assertEqual(self.rows("SELECT action, order_id FROM shop_stock_events ORDER BY id DESC LIMIT 1"),
                         [("RELEASE", 1)])
        movement_page = self.client.get("/catalog/admin/stock/7/movements")
        self.assertIn(b"ORD-00000001", movement_page.data)
        self.assertNotIn(b'href="/catalog/admin/orders/1"', movement_page.data)

    def test_delete_delivered_order_restores_consumed_stock_and_keeps_ledger(self):
        self.create(qty="3")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="First")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Second")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/allocate-all")
        self.post("/catalog/admin/fulfillment/1/deliver", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots ORDER BY id"), [(0,), (0,)])
        response = self.post("/catalog/admin/orders/1/delete", expected_status="DELIVERED", confirmation="DELETE")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots ORDER BY id"), [(1,), (2,)])
        self.assertEqual(self.rows("SELECT action, quantity FROM shop_stock_events WHERE order_id=1 "
                                   "AND action IN ('CONSUME', 'RESTORE') ORDER BY id"),
                         [("CONSUME", -1), ("CONSUME", -2), ("RESTORE", 1), ("RESTORE", 2)])
        self.assertEqual(self.post("/catalog/admin/orders/1/delete",
                                   expected_status="DELIVERED", confirmation="DELETE").status_code, 404)

    def test_delete_rejects_stale_unconfirmed_and_incomplete_delivery(self):
        self.create(qty="1")
        self.post("/catalog/admin/orders/1/delete", expected_status="PENDING_REVIEW", confirmation="")
        self.post("/catalog/admin/orders/1/delete", expected_status="DRAFT", confirmation="DELETE")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("PENDING_REVIEW",)])
        self.execute("UPDATE shop_orders SET status='DELIVERED'")
        response = self.post("/catalog/admin/orders/1/delete", expected_status="DELIVERED", confirmation="DELETE")
        self.assertIn(b"delivery history", self.client.get(response.location).data.lower())
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertEqual(self.rows("SELECT * FROM shop_stock_lots"), [])

    def test_delete_delivery_rolls_back_if_ledger_write_fails(self):
        self.create(qty="1")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/allocate-all")
        self.post("/catalog/admin/fulfillment/1/deliver", actual_delivery_date="2027-01-01")
        self.execute("""CREATE TRIGGER fail_restore BEFORE INSERT ON shop_stock_events
                        WHEN NEW.action='RESTORE' BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/orders/1/delete", expected_status="DELIVERED", confirmation="DELETE")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(0,)])

    def test_delete_delivered_order_rejects_stock_overflow(self):
        self.create(qty="1")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/allocate-all")
        self.post("/catalog/admin/fulfillment/1/deliver", actual_delivery_date="2027-01-01")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="4294967295", note="Replenished")
        response = self.post("/catalog/admin/orders/1/delete", expected_status="DELIVERED", confirmation="DELETE")
        self.assertIn(b"exceed", self.client.get(response.location).data)
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_lots"), [(4294967295,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shop_stock_events WHERE action='RESTORE'"), [(0,)])

    def test_delete_draft_and_cancelled_orders(self):
        self.create(action="DRAFT")
        self.create()
        self.post("/catalog/admin/orders/2/status", expected_status="PENDING_REVIEW",
                  status="CANCELLED", reason="No longer needed")
        for order_id, status in ((1, "DRAFT"), (2, "CANCELLED")):
            response = self.post(f"/catalog/admin/orders/{order_id}/delete",
                                 expected_status=status, confirmation="DELETE")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.client.get(f"/catalog/admin/orders/{order_id}").status_code, 404)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])

    def test_draft_edit_submit_and_customer_draft_privacy(self):
        response, _ = self.create(action="DRAFT", comments="Initial")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT status, source, total FROM shop_orders"), [("DRAFT", "OTHER", "25.00")])
        self.assertEqual(self.make_client(is_admin=False).get("/catalog/orders/1").status_code, 404)
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/orders?view=drafts").data)
        data = self.form("/catalog/admin/orders/1/edit")
        data.update(customer_id="1", qty_7="1", qty_8="2", comments="Updated", action="PENDING_REVIEW")
        response = self.post("/catalog/admin/orders/1/edit", **data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows(
            "SELECT customer_name, customer_phone, comments, status, source, total FROM shop_orders"
        ), [("Pat", "+525512345678", "Updated", "PENDING_REVIEW", "OTHER", "19.00")])
        self.assertEqual(self.rows("SELECT name, quantity, unit_price FROM shop_order_items ORDER BY product_id"),
                         [("Print", 1, "12.50"), ("Pin", 2, "3.25")])
        self.assertEqual(self.client.get("/catalog/admin/orders/1/edit").status_code, 409)
        self.assertEqual(self.make_client(is_admin=False).get("/catalog/orders/1").status_code, 200)
        self.assertEqual(self.rows(
            "SELECT previous_status, status, actor FROM shop_order_status_events ORDER BY id"
        ), [(None, "DRAFT", "ADMIN"), ("DRAFT", "PENDING_REVIEW", "ADMIN")])

    def test_status_queues_and_transitions(self):
        self.create()
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/orders?view=pending").data)
        self.assertNotIn(b"ORD-00000001", self.client.get("/catalog/admin/production/").data)
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/fulfillment/").data)
        self.assertEqual(self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW",
                                   status="READY_FOR_DELIVERY").status_code, 400)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/production/").data)
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("IN_FULFILLMENT",)])
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY", status="DELIVERED", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertIn(b"Pat", self.client.get("/catalog/admin/orders?view=history").data)
        self.assertEqual(self.rows(
            "SELECT previous_status, status, actor FROM shop_order_status_events ORDER BY id"
        ), [(None, "PENDING_REVIEW", "ADMIN"), ("PENDING_REVIEW", "IN_FULFILLMENT", "ADMIN"), ("IN_FULFILLMENT", "READY_FOR_DELIVERY", "ADMIN"),
            ("READY_FOR_DELIVERY", "DELIVERED", "ADMIN")])

    def test_website_order_is_new_and_available_for_preparation(self):
        client = self.make_client(is_admin=False)
        self.post("/catalog/cart/add/7", client=client, quantity="2")
        page = client.get("/catalog/checkout")
        token = re.search(rb'name="checkout_token" value="([^"]+)"', page.data).group(1).decode()
        self.post("/catalog/checkout", client=client, checkout_token=token, comments="Please call")
        self.assertEqual(self.rows("SELECT status, source FROM shop_orders"), [("PENDING_REVIEW", "WEBSITE")])
        self.assertEqual(self.rows("SELECT previous_status, status, actor FROM shop_order_status_events"),
                         [(None, "PENDING_REVIEW", "WEBSITE")])
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/orders?view=pending").data)
        detail = self.client.get("/catalog/admin/orders/1")
        for expected in (b"Pat", b"+525512345678", b"Print", b"12.50", b"25.00", b"Please call", b"In Fulfillment"):
            self.assertIn(expected, detail.data)
        self.assertNotIn(b"Fulfillment status", detail.data)
        self.assertNotIn(b"Order review and status", detail.data)
        self.post("/catalog/admin/orders/1/items/7/price", unit_price="6.50", expected_price="12.50")
        self.assertEqual(self.rows("SELECT total, status, payment_status FROM shop_orders"),
                         [("13.00", "PENDING_REVIEW", "UNPAID")])
        self.assertIn(b"MXN $13.00", client.get("/catalog/orders/1").data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/fulfillment/").data)
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("IN_FULFILLMENT",)])

    def test_customer_and_manual_orders_complete_production_and_delivery_workflow(self):
        customer = self.make_client(is_admin=False)
        self.post("/catalog/cart/add/7", client=customer, quantity="3")
        checkout = customer.get("/catalog/checkout")
        token = re.search(rb'name="checkout_token" value="([^"]+)"', checkout.data).group(1).decode()
        self.post("/catalog/checkout", client=customer, checkout_token=token)
        self.create(qty="3")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.assertEqual(self.rows("SELECT status, source FROM shop_orders ORDER BY id"),
                         [("PENDING_REVIEW", "WEBSITE"), ("PENDING_REVIEW", "OTHER")])
        self.assertNotIn(b'data-product-id="7"', self.client.get("/catalog/admin/production/").data)
        for order_id in (1, 2):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
            allocation = self.post(f"/catalog/admin/fulfillment/{order_id}/items/7/allocation",
                                   delta="1", expected_quantity="0")
            self.assertEqual(allocation.status_code, 200)
        queue = self.client.get("/catalog/admin/production/").data
        self.assertIn(b"Pending Demand <strong>4</strong>", queue)
        self.assertIn(b"Available Stock <strong>0</strong>", queue)
        self.assertIn(b"To Produce <strong>4</strong>", queue)
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_lots"), [(2,)])
        self.post("/catalog/admin/production/7/register", quantity="2", notes="First prints")
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_lots"), [(4,)])
        self.assertIn(b"To Produce <strong>2</strong>", self.client.get("/catalog/admin/production/").data)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/allocate-all").get_json()["status"],
                         "READY_FOR_DELIVERY")
        self.post("/catalog/admin/production/7/register", quantity="2", notes="Remaining prints")
        self.assertEqual(self.post("/catalog/admin/fulfillment/2/allocate-all").get_json()["status"],
                         "READY_FOR_DELIVERY")
        self.assertIn(b"<span>Ready for Delivery</span><strong>2</strong>",
                      self.client.get("/catalog/admin/dashboard").data)
        for order_id in (1, 1, 2):
            delivered = self.post(f"/catalog/admin/fulfillment/{order_id}/deliver",
                                  actual_delivery_date="2027-01-01")
            self.assertEqual(delivered.status_code, 200)
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_lots"), [(0,)])
        self.assertEqual(self.rows("SELECT order_id, SUM(quantity) FROM shop_stock_events "
                                   "WHERE action='CONSUME' GROUP BY order_id ORDER BY order_id"),
                         [(1, -3), (2, -3)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shop_order_allocations"), [(0,)])
        dashboard = self.client.get("/catalog/admin/dashboard").data
        self.assertIn(b"<span>Ready for Delivery</span><strong>0</strong>", dashboard)
        self.assertIn(b"<span>Units to Produce</span><strong>0</strong>", dashboard)
        self.assertIn(b"delivered", customer.get("/catalog/orders/1").data.lower())

    def test_order_can_be_fulfilled_without_production(self):
        self.create()
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/fulfillment/").data)
        self.assertIn(b"<span>1 active order</span>",
                      self.client.get("/catalog/admin/dashboard").data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                  status="DELIVERED", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])

    def test_operations_dashboard_tracks_orders_stock_production_and_delivery(self):
        today = datetime.now(timezone.utc).date()
        for quantity in ("2", "3", "2", "1", "1", "4"):
            self.create(qty=quantity)
        self.create(action="DRAFT", qty="8")
        for order_id in (2, 3, 4, 5, 6):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/6/status", expected_status="IN_FULFILLMENT",
                  status="CANCELLED", reason="Cancelled")
        self.execute(f"UPDATE shop_orders SET priority='URGENT', estimated_delivery_date='{today + timedelta(days=2)}' WHERE id=2")
        self.execute(f"UPDATE shop_orders SET priority='HIGH', estimated_delivery_date='{today - timedelta(days=1)}' WHERE id=3")
        self.execute(f"UPDATE shop_orders SET priority='LOW', estimated_delivery_date='{today + timedelta(days=10)}' WHERE id=4")
        self.execute(f"UPDATE shop_orders SET estimated_delivery_date='{today - timedelta(days=5)}', "
                     f"scheduled_delivery_date='{today + timedelta(days=3)}' WHERE id=5")

        def dashboard():
            captured = []

            def receive(sender, template, context, **extra):
                if template.name == "admin_dashboard.html":
                    captured.append(context)

            with template_rendered.connected_to(receive, app):
                response = self.client.get("/catalog/admin/dashboard")
            self.assertEqual(response.status_code, 200)
            return captured[0], response.data

        context, _ = dashboard()
        self.assertEqual(context["production"]["units"], 7)
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="5", note="Opening")
        for order_id in (4, 5, 2):
            self.post(f"/catalog/admin/fulfillment/{order_id}/items/7/allocation",
                      delta="1", expected_quantity="0")
        context, html = dashboard()
        self.assertEqual(context["counts"], {"PENDING_REVIEW": 1, "IN_FULFILLMENT": 2, "READY_FOR_DELIVERY": 2})
        self.assertEqual([order["id"] for order in context["active"]], [2, 3, 5, 1, 4])
        self.assertEqual([order["id"] for order in context["deliveries"]], [3, 2, 5, 4])
        self.assertEqual([order["id"] for order in context["alerts"]["overdue"]], [3])
        self.assertEqual([order["id"] for order in context["alerts"]["upcoming"]], [2])
        self.assertEqual([order["id"] for order in context["alerts"]["unscheduled"]], [4])
        self.assertEqual({order["id"] for order in context["alerts"]["allocatable"]}, {2, 3})
        self.assertEqual(context["production"]["units"], 2)
        self.assertEqual((context["shortages"][0]["required"], len(context["shortages"][0]["orders"])), (2, 2))
        order_two = next(order for order in context["active"] if order["id"] == 2)
        self.assertEqual((order_two["allocated"], order_two["ordered"], order_two["progress"]), (1, 3, 33.3))
        for expected in (
            b'href="/catalog/admin/orders?view=pending"',
            b'href="/catalog/admin/fulfillment/?view=list&amp;status=IN_FULFILLMENT"',
            b'href="/catalog/admin/fulfillment/?view=list&amp;status=READY_FOR_DELIVERY"',
            b'href="/catalog/admin/production/?view=required"', b'href="/catalog/admin/stock/"',
            b'href="/catalog/admin/orders/new"', b'href="/catalog/admin/orders/2"',
            b"2 to produce", b"2 affected orders", b"1 / 3 allocated", b"33.3%",
        ):
            self.assertIn(expected, html)
        self.assertNotIn(b"ORD-00000006", html)
        self.assertNotIn(b"ORD-00000007", html)

        self.post("/catalog/admin/production/7/register", quantity="2", notes="")
        context, _ = dashboard()
        self.assertEqual(context["production"]["units"], 0)
        self.assertEqual(context["shortages"], [])
        self.post("/catalog/admin/fulfillment/2/allocate-all")
        self.post("/catalog/admin/fulfillment/3/allocate-all")
        context, _ = dashboard()
        self.assertEqual(context["counts"]["READY_FOR_DELIVERY"], 4)
        self.assertEqual(context["alerts"]["allocatable"], [])
        self.post("/catalog/admin/fulfillment/2/deliver", actual_delivery_date=today.isoformat())
        self.post("/catalog/admin/orders/3/status", expected_status="READY_FOR_DELIVERY",
                  status="CANCELLED", reason="Cancelled")
        context, html = dashboard()
        self.assertEqual(context["counts"], {"PENDING_REVIEW": 1, "IN_FULFILLMENT": 0, "READY_FOR_DELIVERY": 2})
        self.assertNotIn(b"ORD-00000002", html)
        self.assertNotIn(b"ORD-00000003", html)

    def test_confirmed_order_can_be_cancelled_with_recorded_reason(self):
        self.create()
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT",
                  status="CANCELLED", reason="Customer requested cancellation")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("CANCELLED",)])
        self.assertEqual(self.rows(
            "SELECT previous_status, status, reason FROM shop_order_status_events ORDER BY id DESC LIMIT 1"
        ), [("IN_FULFILLMENT", "CANCELLED", "Customer requested cancellation")])
        self.assertNotIn(b"ORD-00000001", self.client.get("/catalog/admin/fulfillment/").data)
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/orders?view=history").data)

    def test_competing_review_actions_record_only_the_winning_transition(self):
        self.create()
        clients = [self.make_client(), self.make_client()]
        decisions = (("IN_FULFILLMENT", ""), ("CANCELLED", "Cannot supply"))
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda pair: self.post("/catalog/admin/orders/1/status", client=pair[0],
                                       expected_status="PENDING_REVIEW", status=pair[1][0], reason=pair[1][1]),
                zip(clients, decisions),
            ))
        self.assertEqual([response.status_code for response in responses], [302, 302])
        history = self.rows("SELECT previous_status, status FROM shop_order_status_events ORDER BY id")
        self.assertEqual(len(history), 2)
        self.assertEqual(history[1][0], "PENDING_REVIEW")
        self.assertIn(history[1][1], ("IN_FULFILLMENT", "CANCELLED"))
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [(history[1][1],)])

    def test_cancellation_requires_reason_and_removes_demand(self):
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="8", note="Opening stock")
        self.create(comments="Customer comment")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="CANCELLED", reason="  ")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("PENDING_REVIEW",)])
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="CANCELLED", reason="Cannot supply")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("CANCELLED",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(8,)])
        self.assertNotIn(b"ORD-00000001", self.client.get("/catalog/admin/production/").data)
        self.assertNotIn(b"ORD-00000001", self.client.get("/catalog/admin/fulfillment/").data)
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/orders?view=history").data)
        detail = self.client.get("/catalog/admin/orders/1")
        self.assertIn(b"Cannot supply", detail.data)
        self.assertIn(b"Customer comment", detail.data)
        customer = self.make_client(is_admin=False).get("/catalog/orders/1")
        self.assertNotIn(b"Cannot supply", customer.data)
        self.assertEqual(self.rows(
            "SELECT previous_status, status, reason FROM shop_order_status_events ORDER BY id"
        ), [(None, "PENDING_REVIEW", None), ("PENDING_REVIEW", "CANCELLED", "Cannot supply")])
        self.assertEqual(self.post("/catalog/admin/orders/1/status", expected_status="CANCELLED",
                                   status="IN_FULFILLMENT").status_code, 400)

    def test_internal_notes_are_private_and_validated(self):
        self.create(comments="Customer comment")
        self.post("/catalog/admin/orders/1/notes", note="  ")
        self.post("/catalog/admin/orders/1/notes", note="\u00e9" * 32768)
        self.assertEqual(self.rows("SELECT note FROM shop_order_internal_notes"), [])
        self.post("/catalog/admin/orders/1/notes", note="<script>Private</script>")
        self.post("/catalog/admin/orders/1/notes", note="Second note")
        detail = self.client.get("/catalog/admin/orders/1")
        self.assertIn(b"&lt;script&gt;Private&lt;/script&gt;", detail.data)
        self.assertIn(b"Second note", detail.data)
        customer = self.make_client(is_admin=False).get("/catalog/orders/1")
        self.assertNotIn(b"Private", customer.data)
        self.assertNotIn(b"Second note", customer.data)
        self.assertEqual(self.post("/catalog/admin/orders/999/notes", note="Hello").status_code, 404)

    def test_delivery_estimate_can_be_set_validated_and_cleared(self):
        self.create()
        self.post("/catalog/admin/orders/1/delivery-date", estimated_delivery_date="2027-02-28")
        self.assertEqual(self.rows("SELECT estimated_delivery_date FROM shop_orders"), [("2027-02-28",)])
        for invalid in ("2027-02-29", "20270228", "0001-01-01", "not-a-date"):
            self.post("/catalog/admin/orders/1/delivery-date", estimated_delivery_date=invalid)
            self.assertEqual(self.rows("SELECT estimated_delivery_date FROM shop_orders"), [("2027-02-28",)])
        self.assertIn(b"2027-02-28", self.client.get("/catalog/admin/orders/1").data)
        self.post("/catalog/admin/orders/1/delivery-date", estimated_delivery_date="")
        self.assertEqual(self.rows("SELECT estimated_delivery_date FROM shop_orders"), [(None,)])
        self.assertEqual(self.post("/catalog/admin/orders/999/delivery-date",
                                   estimated_delivery_date="2027-02-28").status_code, 404)

    def test_history_failure_rolls_back_status_change(self):
        self.create()
        self.execute("""
            CREATE TRIGGER fail_history BEFORE INSERT ON shop_order_status_events
            BEGIN SELECT RAISE(ABORT, 'history failure'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("PENDING_REVIEW",)])
        self.assertEqual(self.rows("SELECT status FROM shop_order_status_events"), [("PENDING_REVIEW",)])

    def test_drafts_can_be_empty_but_submitted_orders_cannot(self):
        response, _ = self.create(action="DRAFT", qty="0")
        self.assertEqual(response.status_code, 302)
        data = self.form("/catalog/admin/orders/1/edit")
        data.update(customer_id="1", qty_7="0", qty_8="0", action="PENDING_REVIEW")
        response = self.post("/catalog/admin/orders/1/edit", **data)
        self.assertIn(b"Add at least one product", response.data)
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DRAFT",)])
        self.post("/catalog/admin/orders/1/status", expected_status="DRAFT", status="CANCELLED", reason="Not needed")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("CANCELLED",)])
        self.assertEqual(self.make_client(is_admin=False).get("/catalog/orders/1").status_code, 404)

    def test_stale_draft_edit_does_not_overwrite_newer_changes(self):
        self.create(action="DRAFT")
        first = self.form("/catalog/admin/orders/1/edit")
        stale = dict(first)
        first.update(customer_id="1", qty_7="3", qty_8="0", comments="New", action="DRAFT")
        stale.update(customer_id="1", qty_7="1", qty_8="0", comments="Old", action="PENDING_REVIEW")
        self.assertEqual(self.post("/catalog/admin/orders/1/edit", **first).status_code, 302)
        response = self.post("/catalog/admin/orders/1/edit", **stale)
        self.assertEqual(response.status_code, 409)
        self.assertIn(b"draft was changed", response.data)
        self.assertEqual(self.rows("SELECT comments, status, total FROM shop_orders"), [("New", "DRAFT", "37.50")])

    def test_order_prices_are_rechecked_and_repeat_submission_is_idempotent(self):
        data = self.form()
        data.update(customer_id="1", qty_7="1", qty_8="0", comments="Call", action="PENDING_REVIEW")
        self.execute("UPDATE catalog_products SET price='13.00' WHERE id=7")
        response = self.post("/catalog/admin/orders/new", **data)
        self.assertIn(b"prices changed", response.data)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        data["reviewed_products"] = re.search(rb'name="reviewed_products" value="([^"]+)"', response.data).group(1).decode()
        response = self.post("/catalog/admin/orders/new", **data)
        again = self.post("/catalog/admin/orders/new", **data)
        self.assertEqual(response.location, again.location)
        self.assertEqual(self.rows("SELECT total, comments, status, source FROM shop_orders"),
                         [("12.50", "Call", "PENDING_REVIEW", "OTHER")])

    def test_invalid_or_unavailable_items_and_currency_changes_are_rejected(self):
        data = self.form()
        data.update(customer_id="1", qty_7="1.5", qty_8="0", action="PENDING_REVIEW")
        self.assertIn(b"whole-number quantity", self.post("/catalog/admin/orders/new", **data).data)
        data["qty_7"] = "1"
        self.execute("UPDATE catalog_products SET available=0 WHERE id=7")
        self.assertIn(b"no longer available", self.post("/catalog/admin/orders/new", **data).data)
        self.execute("UPDATE catalog_products SET available=1 WHERE id=7")
        app.config["CATALOG_CURRENCY"] = "USD"
        self.assertIn(b"Currency changed", self.post("/catalog/admin/orders/new", **data).data)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])

    def test_order_lists_paginate_without_omitting_records(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executemany(
                "INSERT INTO shop_orders (customer_id, checkout_revision, currency, total, status, source, created_at) "
                "VALUES (1, ?, 'MXN', '1.00', 'PENDING_REVIEW', 'WEBSITE', '2026-01-01')",
                [(f"order-{number}",) for number in range(51)],
            )
        first = self.client.get("/catalog/admin/orders")
        second = self.client.get("/catalog/admin/orders?page=2")
        self.assertIn(b"ORD-00000051", first.data)
        self.assertNotIn(b"ORD-00000001", first.data)
        self.assertIn(b"ORD-00000001", second.data)
        self.assertIn(b"Next", first.data)
        self.assertIn(b"Previous", second.data)
        self.assertEqual(self.client.get("/catalog/admin/orders?page=0").status_code, 400)
        self.assertEqual(self.client.get("/catalog/admin/orders?view=unknown").status_code, 404)

    def test_simultaneous_submission_creates_one_admin_order(self):
        data = self.form()
        data.update(customer_id="1", qty_7="1", qty_8="0", action="PENDING_REVIEW")
        clients = [self.make_client(), self.make_client()]
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda client: self.post("/catalog/admin/orders/new", client=client, **data), clients,
            ))
        self.assertEqual(responses[0].location, responses[1].location)
        self.assertEqual(len(self.rows("SELECT id FROM shop_orders")), 1)

    def test_inventory_is_private_validated_and_not_changed_by_orders(self):
        inventory = self.client.get("/catalog/admin/stock/")
        self.assertIn(b"On Hand", inventory.data)
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="17", note="Opening")
        for invalid in ("-1", "1.5", "4294967296", ""):
            self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity=invalid, note="Invalid")
        self.post("/catalog/admin/stock/7/adjust", action="REMOVE", quantity="18", note="Too much")
        self.assertEqual(self.client.post("/catalog/admin/stock/7/adjust", data={"quantity": "9"}).status_code, 400)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(17,)])
        self.create()
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                  status="DELIVERED", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(15,)])
        public = self.make_client(is_admin=False).get("/catalog/")
        self.assertNotIn(b"Stock:", public.data)
        self.assertNotIn(b">17<", public.data)

    def test_manual_order_creates_customer_overrides_prices_and_confirms(self):
        data = self.form()
        data.update(
            customer_mode="new", new_name="Alex", new_phone="5512349999", new_pin="1234",
            qty_7="30", price_7="4.25", qty_8="2", price_8="3.25", action="PENDING_REVIEW",
            source="WHATSAPP", estimated_delivery_date="2027-03-01", scheduled_delivery_date="2027-03-04",
            comments="Please call", internal_note="Private note",
        )
        response = self.post("/catalog/admin/orders/new", **data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows(
            "SELECT customer_name, customer_phone, total, status, source, created_by, "
            "estimated_delivery_date, scheduled_delivery_date, fulfillment_status, payment_status FROM shop_orders"
        ), [("Alex", "+525512349999", "134.00", "PENDING_REVIEW", "WHATSAPP", "ADMIN",
             "2027-03-01", "2027-03-04", "UNFULFILLED", "UNPAID")])
        pin_hash, enabled = self.rows("SELECT pin_hash, login_enabled FROM shop_customers WHERE name='Alex'")[0]
        self.assertTrue(enabled)
        self.assertTrue(check_password_hash(pin_hash, "1234"))
        self.assertEqual(self.rows("SELECT note FROM shop_order_internal_notes"), [("Private note",)])
        self.assertEqual(self.post("/catalog/admin/orders/new", **data).location, response.location)
        self.assertEqual(len(self.rows("SELECT id FROM shop_customers WHERE name='Alex'")), 1)
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/fulfillment/").data)

    def test_manual_customer_without_phone_or_pin_and_customer_search(self):
        data = self.form()
        data.update(customer_mode="new", new_name="New Customer", qty_7="0", qty_8="0",
                    action="DRAFT", source="PHONE")
        self.assertEqual(self.post("/catalog/admin/orders/new", **data).status_code, 302)
        self.assertEqual(self.rows("SELECT phone, pin_hash, login_enabled FROM shop_customers WHERE name='New Customer'"),
                         [(None, None, 0)])
        self.assertIn(b"New Customer", self.client.get("/catalog/admin/orders/new?customer_q=Customer").data)
        self.assertIn(b"Pat", self.client.get("/catalog/admin/orders/new?customer_q=5512345678").data)
        self.assertNotIn(b"New Customer", self.client.get("/catalog/admin/orders/new?customer_q=5512345678").data)

    def test_invalid_manual_order_does_not_create_customer(self):
        data = self.form()
        data.update(customer_mode="new", new_name="Alex", new_phone="5512349999", new_pin="1234",
                    qty_7="1", qty_8="0", price_7="-1", action="PENDING_REVIEW")
        self.post("/catalog/admin/orders/new", **data)
        self.assertEqual(self.rows("SELECT id FROM shop_customers WHERE name='Alex'"), [])
        data["price_7"] = "1.00"
        self.execute("UPDATE catalog_products SET available=0 WHERE id=7")
        self.post("/catalog/admin/orders/new", **data)
        self.assertEqual(self.rows("SELECT id FROM shop_customers WHERE name='Alex'"), [])
        self.assertEqual(self.rows("SELECT id FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT * FROM shop_customer_access_events"), [])

    def test_multi_product_allocation_and_delivery(self):
        data = self.form()
        data.update(customer_id="1", qty_7="2", qty_8="1", action="PENDING_REVIEW", source="PHONE")
        self.post("/catalog/admin/orders/new", **data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("IN_FULFILLMENT",)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.post("/catalog/admin/stock/8/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("READY_FOR_DELIVERY",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations ORDER BY lot_id"), [(2,), (1,)])
        self.post("/catalog/admin/fulfillment/1/delivery", scheduled_delivery_date="2027-04-03",
                  estimated_delivery_date="2027-04-01", delivery_method="PICKUP", delivery_notes="Bring receipt")
        self.post("/catalog/admin/fulfillment/1/delivery", scheduled_delivery_date="2027-04-04",
                  delivery_method="PICKUP")
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY", status="DELIVERED")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("READY_FOR_DELIVERY",)])
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                  status="DELIVERED", actual_delivery_date="2027-04-04")
        self.assertEqual(self.rows(
            "SELECT status, payment_status, scheduled_delivery_date, actual_delivery_date "
            "FROM shop_orders"
        ), [("DELIVERED", "UNPAID", "2027-04-04", "2027-04-04")])
        self.assertIn(b'href="/catalog/admin/orders/1"', self.client.get("/catalog/admin/fulfillment/").data)
        self.assertEqual(self.rows(
            "SELECT kind, previous_status, status FROM shop_order_status_events ORDER BY id DESC LIMIT 2"
        ), [("ORDER", "READY_FOR_DELIVERY", "DELIVERED"),
            ("ORDER", "IN_FULFILLMENT", "READY_FOR_DELIVERY")])

    def test_interactive_fulfillment_partial_bulk_release_and_delivery(self):
        data = self.form()
        data.update(customer_id="1", qty_7="2", qty_8="1", action="PENDING_REVIEW")
        self.post("/catalog/admin/orders/new", **data)
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/stock/8/adjust", action="ADD", quantity="1", note="Opening")
        legacy = self.client.get("/catalog/admin/fulfillment/1")
        self.assertEqual((legacy.status_code, legacy.location), (302, "/catalog/admin/orders/1"))
        page = self.client.get("/catalog/admin/orders/1")
        self.assertEqual(page.status_code, 200)
        for text in (b"Pat", b"+525512345678", b"Fulfillment progress", b"Allocate All Available Stock",
                     b"Mark as Delivered", b"Additional production is required", b"Payment", b"Order history",
                     b"Internal notes", b"12.50"):
            self.assertIn(text, page.data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        response = self.post("/catalog/admin/fulfillment/1/allocate-all")
        self.assertEqual(response.status_code, 200)
        state = response.get_json()
        self.assertEqual((state["status"], state["ordered"], state["allocated"], state["remaining"]),
                         ("IN_FULFILLMENT", 3, 2, 1))
        item_url = "/catalog/admin/fulfillment/1/items/7/allocation"
        self.assertEqual(self.post(item_url, delta="1", expected_quantity="0").status_code, 409)
        self.assertEqual(self.post(item_url, delta="1", expected_quantity="1").status_code, 409)
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Produced")
        response = self.post(item_url, delta="1", expected_quantity="1")
        self.assertEqual((response.status_code, response.get_json()["status"]), (200, "READY_FOR_DELIVERY"))
        self.assertEqual(response.get_json()["progress"], 100)
        self.assertEqual(self.post(item_url, delta="1", expected_quantity="2").status_code, 409)
        response = self.post(item_url, delta="-1", expected_quantity="2")
        self.assertEqual((response.status_code, response.get_json()["status"]), (200, "IN_FULFILLMENT"))
        self.assertEqual(response.get_json()["items"][0]["available"], 1)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/deliver",
                                   actual_delivery_date="2027-01-01").status_code, 409)
        self.post(item_url, delta="1", expected_quantity="1")
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/deliver").status_code, 409)
        delivered = self.post("/catalog/admin/fulfillment/1/deliver", actual_delivery_date="2027-01-01")
        self.assertEqual((delivered.status_code, delivered.get_json()["status"],
                          delivered.get_json()["allocated"]), (200, "DELIVERED", 3))
        self.assertFalse(delivered.get_json()["historical_incomplete"])
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/deliver").status_code, 200)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots ORDER BY id"), [(0,), (0,), (0,)])
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_events WHERE action='CONSUME'"), [(-3,)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.assertEqual(self.post(item_url, delta="-1", expected_quantity="0").status_code, 409)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/allocate-all").status_code, 409)
        delivered_page = self.client.get("/catalog/admin/orders/1")
        self.assertEqual(delivered_page.status_code, 200)
        self.assertIn(b"Delivered orders are read-only", delivered_page.data)

    def test_fulfillment_competing_orders_and_permissions(self):
        self.create(qty="1")
        self.create(qty="1")
        for order_id in (1, 2):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")

        def allocate(order_id):
            return self.post(f"/catalog/admin/fulfillment/{order_id}/items/7/allocation",
                             client=self.make_client(), delta="1", expected_quantity="0").status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(allocate, (1, 2)))
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_order_allocations"), [(1,)])
        customer = self.make_client(is_admin=False)
        self.assertEqual(customer.get("/catalog/admin/fulfillment/1").status_code, 302)
        self.assertEqual(customer.post("/catalog/admin/fulfillment/1/allocate-all").status_code, 302)
        for path in ("/catalog/admin/fulfillment/1/items/7/allocation", "/catalog/admin/fulfillment/1/allocate-all",
                     "/catalog/admin/fulfillment/1/deliver", "/catalog/admin/fulfillment/1/details"):
            self.assertEqual(self.client.post(path).status_code, 400)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/items/999/allocation",
                                   delta="1", expected_quantity="0").status_code, 404)

    def test_fulfillment_delivery_failure_rolls_back_and_history_is_honest(self):
        self.create(qty="1")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/allocate-all")
        self.execute("""
            CREATE TRIGGER fail_delivery BEFORE INSERT ON shop_stock_events
            WHEN NEW.action='CONSUME' BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/fulfillment/1/deliver", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status, actual_delivery_date FROM shop_orders"), [("READY_FOR_DELIVERY", None)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(1,)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(1,)])
        self.execute("DELETE FROM shop_order_allocations")
        self.execute("UPDATE shop_orders SET status='DELIVERED'")
        state = self.client.get("/catalog/admin/fulfillment/1/state").get_json()
        self.assertTrue(state["historical_incomplete"])
        self.assertEqual(state["allocated"], 0)
        self.assertIn(b"Delivery history is incomplete", self.client.get("/catalog/admin/orders/1").data)

    def test_retroactive_fulfillment_does_not_consume_stock_and_can_be_deleted(self):
        self.create(qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="3", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/items/7/allocation", delta="1", expected_quantity="0")
        page = self.client.get("/catalog/admin/orders/1")
        self.assertIn(b'fulfill-without-stock', page.data)
        url = "/catalog/admin/fulfillment/1/fulfill-without-stock"
        response = self.post(url, expected_status="IN_FULFILLMENT",
                             actual_delivery_date="2026-02-01", confirm_no_stock="yes")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT status, actual_delivery_date, payment_status FROM shop_orders"),
                         [("DELIVERED", "2026-02-01", "UNPAID")])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(3,)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shop_stock_events WHERE action='CONSUME'"), [(0,)])
        self.assertEqual(self.rows("SELECT kind, status FROM shop_order_status_events ORDER BY id DESC LIMIT 1"),
                         [("NO_STOCK", "DELIVERED")])
        state = self.client.get("/catalog/admin/fulfillment/1/state").get_json()
        self.assertTrue(state["delivered_without_stock"])
        self.assertFalse(state["historical_incomplete"])
        self.assertEqual((state["allocated"], state["remaining"], state["progress"]), (0, 0, 100))
        page = self.client.get("/catalog/admin/orders/1")
        self.assertIn(b"without deducting inventory", page.data)
        self.assertIn(b"DELIVERED", self.make_client(is_admin=False).get("/catalog/orders/1").data.upper())
        self.post("/catalog/admin/orders/1/delete", expected_status="DELIVERED", confirmation="DELETE")
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(3,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shop_stock_events WHERE action='RESTORE'"), [(0,)])

    def test_retroactive_fulfillment_checks_confirmation_status_and_date(self):
        self.create(qty="1")
        url = "/catalog/admin/fulfillment/1/fulfill-without-stock"
        for expected, date, confirm in (
            ("PENDING_REVIEW", "", "yes"), ("PENDING_REVIEW", "2026-02-30", "yes"),
            ("PENDING_REVIEW", "2026-02-01", ""), ("IN_FULFILLMENT", "2026-02-01", "yes"),
        ):
            self.post(url, expected_status=expected, actual_delivery_date=date, confirm_no_stock=confirm)
            self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("PENDING_REVIEW",)])
        self.post(url, expected_status="PENDING_REVIEW", actual_delivery_date="2026-02-01", confirm_no_stock="yes")
        self.post(url, expected_status="PENDING_REVIEW", actual_delivery_date="2026-02-01", confirm_no_stock="yes")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shop_order_status_events WHERE kind='NO_STOCK'"), [(1,)])

    def test_retroactive_fulfillment_rolls_back_if_history_fails(self):
        self.create(qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/items/7/allocation", delta="1", expected_quantity="0")
        self.execute("""CREATE TRIGGER fail_no_stock_history BEFORE INSERT ON shop_order_status_events
                        WHEN NEW.kind='NO_STOCK' BEGIN SELECT RAISE(ABORT, 'history unavailable'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/fulfillment/1/fulfill-without-stock", expected_status="IN_FULFILLMENT",
                      actual_delivery_date="2026-02-01", confirm_no_stock="yes")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("IN_FULFILLMENT",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(1,)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(2,)])

    def test_retroactive_fulfillment_ready_or_cancelled_order(self):
        self.create(qty="1")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/1/allocate-all")
        url = "/catalog/admin/fulfillment/1/fulfill-without-stock"
        self.post(url, expected_status="READY_FOR_DELIVERY", actual_delivery_date="2026-02-01",
                  confirm_no_stock="yes")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(1,)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.create()
        self.post("/catalog/admin/orders/2/status", expected_status="PENDING_REVIEW", status="CANCELLED",
                  reason="Cancelled")
        self.post("/catalog/admin/fulfillment/2/fulfill-without-stock", expected_status="CANCELLED",
                  actual_delivery_date="2026-02-01", confirm_no_stock="yes")
        self.assertEqual(self.rows("SELECT status FROM shop_orders WHERE id=2"), [("CANCELLED",)])

    def test_retroactive_fulfillment_with_conflicting_consumption_cannot_delete(self):
        self.create(qty="1")
        self.post("/catalog/admin/fulfillment/1/fulfill-without-stock", expected_status="PENDING_REVIEW",
                  actual_delivery_date="2026-02-01", confirm_no_stock="yes")
        self.execute("INSERT INTO shop_stock_events (order_id, product_id, action, quantity) "
                     "VALUES (1, 7, 'CONSUME', -1)")
        state = self.client.get("/catalog/admin/fulfillment/1/state").get_json()
        self.assertTrue(state["historical_incomplete"])
        response = self.post("/catalog/admin/orders/1/delete", expected_status="DELIVERED", confirmation="DELETE")
        self.assertIn(b"inconsistent", self.client.get(response.location).data)
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])

    def test_bulk_allocation_rolls_back_on_ledger_failure_and_detects_inconsistent_stock(self):
        data = self.form()
        data.update(customer_id="1", qty_7="1", qty_8="1", action="PENDING_REVIEW")
        self.post("/catalog/admin/orders/new", **data)
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/stock/8/adjust", action="ADD", quantity="1", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.execute("""
            CREATE TRIGGER fail_second_allocation BEFORE INSERT ON shop_stock_events
            WHEN NEW.action='ALLOCATE' AND NEW.product_id=8
            BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/fulfillment/1/allocate-all")
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("IN_FULFILLMENT",)])
        self.execute("DROP TRIGGER fail_second_allocation")
        self.execute("INSERT INTO shop_order_allocations VALUES (1, 1, 2)")
        state = self.client.get("/catalog/admin/fulfillment/1/state").get_json()
        self.assertTrue(state["reconciliation_required"])
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/items/8/allocation",
                                   delta="1", expected_quantity="0").status_code, 409)
        self.assertIn(b"needs reconciliation", self.client.get("/catalog/admin/orders/1").data)

    def test_pending_order_requires_approval_to_allocate_but_can_release_stock(self):
        self.create(qty="3")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="3", note="Opening")
        url = "/catalog/admin/fulfillment/1/items/7/allocation"
        self.assertEqual(self.post(url, delta="1", expected_quantity="0").status_code, 409)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/allocate-all").status_code, 409)
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("PENDING_REVIEW",)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.assertIn(b"Approve this order before allocating stock", self.client.get("/catalog/admin/orders/1").data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.assertEqual(self.post(url, delta="1", expected_quantity="0").status_code, 200)
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="PENDING_REVIEW")
        released = self.post(url, delta="-1", expected_quantity="1")
        self.assertEqual((released.status_code, released.get_json()["status"]), (200, "PENDING_REVIEW"))
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])

    def test_approval_of_fully_allocated_legacy_order_becomes_ready(self):
        self.create(qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.execute("INSERT INTO shop_order_allocations VALUES (1,1,2)")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("READY_FOR_DELIVERY",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(2,)])

    def test_batch_and_adjustment_reject_inconsistent_or_overflowing_inventory(self):
        self.create(qty="1")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="4294967294", note="Opening")
        self.post("/catalog/admin/production/batches", product_id="7", planned_quantity="2", order_id="1")
        response = self.post("/catalog/admin/production/batches/1", expected_status="PLANNED", expected_version="0",
                             status="COMPLETED", produced_quantity="2", defective_quantity="0",
                             production_date="2027-01-01", client=self.client)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT status FROM shop_production_batches"), [("PLANNED",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(4294967294,)])
        self.execute("UPDATE shop_stock_lots SET quantity=1 WHERE id=1")
        self.execute("INSERT INTO shop_order_allocations VALUES (1,1,2)")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="3", note="Invalid lot")
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(1,)])
        self.assertEqual(self.rows("SELECT action FROM shop_stock_events"), [("ADD",)])

    def test_fulfillment_details_and_cancelled_order_are_read_only(self):
        self.create(qty="1")
        self.post("/catalog/admin/fulfillment/1/details", priority="URGENT",
                  estimated_delivery_date="2027-03-01", note="Call before delivery")
        self.assertEqual(self.rows("SELECT priority, estimated_delivery_date FROM shop_orders"),
                         [("URGENT", "2027-03-01")])
        self.assertIn(b"Call before delivery", self.client.get("/catalog/admin/orders/1").data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW",
                  status="CANCELLED", reason="Customer request")
        self.assertIn(b"Cancelled orders are read-only", self.client.get("/catalog/admin/orders/1").data)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/allocate-all").status_code, 409)
        self.assertEqual(self.post("/catalog/admin/fulfillment/1/deliver", actual_delivery_date="2027-01-01").status_code, 409)
        self.post("/catalog/admin/fulfillment/1/details", priority="LOW", estimated_delivery_date="")
        self.assertEqual(self.rows("SELECT priority FROM shop_orders"), [("URGENT",)])

    def test_completion_and_payment_history_failures_roll_back(self):
        self.create()
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.execute("""
            CREATE TRIGGER fail_history BEFORE INSERT ON shop_order_status_events
            BEGIN SELECT RAISE(ABORT, 'history unavailable'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                      status="DELIVERED", actual_delivery_date="2027-01-01")
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/fulfillment/1/payment", expected_payment_status="UNPAID", payment_status="PAID")
        self.assertEqual(self.rows("SELECT status, payment_status, actual_delivery_date FROM shop_orders"),
                         [("READY_FOR_DELIVERY", "UNPAID", None)])

    def test_fulfillment_filters_print_payment_and_authorization(self):
        data = self.form()
        data.update(customer_id="1", qty_7="1", qty_8="0", action="PENDING_REVIEW", source="WHATSAPP",
                    estimated_delivery_date="2001-02-01", scheduled_delivery_date="2028-02-01")
        self.post("/catalog/admin/orders/new", **data)
        self.post("/catalog/admin/fulfillment/1/priority", priority="URGENT")
        self.post("/catalog/admin/fulfillment/1/payment", expected_payment_status="UNPAID", payment_status="PAID")
        self.assertEqual(self.rows("SELECT payment_status, priority FROM shop_orders"), [("PAID", "URGENT")])
        self.assertEqual(self.rows("SELECT kind, status FROM shop_order_status_events ORDER BY id DESC LIMIT 1"),
                         [("PAYMENT", "PAID")])
        created = self.rows("SELECT created_at FROM shop_orders")[0][0][:10]
        for filter_query in (
            "number=ORD-00000001", "customer=Pat", "source=WHATSAPP", "status=PENDING_REVIEW",
            "created=" + created, "estimated=2001-02-01", "scheduled=2028-02-01",
            "priority=URGENT", "product=Print",
        ):
            result = self.client.get("/catalog/admin/fulfillment/?view=list&" + filter_query)
            self.assertIn(b'href="/catalog/admin/orders/1"', result.data, filter_query)
        for sort in ("order", "customer", "source", "status", "created", "estimated", "scheduled", "priority", "product"):
            self.assertEqual(self.client.get("/catalog/admin/fulfillment/?sort=" + sort).status_code, 200)
        self.create()
        scheduled = self.client.get("/catalog/admin/fulfillment/?view=list&scheduled_only=1&sort=scheduled&direction=asc")
        self.assertIn(b'href="/catalog/admin/orders/1"', scheduled.data)
        self.assertNotIn(b'href="/catalog/admin/orders/2"', scheduled.data)
        printed = self.client.get("/catalog/admin/fulfillment/print?order_id=1&order_id=2")
        self.assertIn(b"ORD-00000001", printed.data)
        self.assertIn(b"ORD-00000002", printed.data)
        customer = self.make_client(is_admin=False)
        for url in ("/catalog/admin/fulfillment/", "/catalog/admin/fulfillment/print?order_id=1"):
            self.assertEqual(customer.get(url).status_code, 302)
        self.assertEqual(customer.post("/catalog/admin/fulfillment/1/payment").status_code, 302)

    def test_inventory_migration_imports_opening_stock_once(self):
        self.execute("INSERT INTO shop_inventory (product_id, quantity) VALUES (7, 9)")
        self.execute(
            "INSERT INTO shop_orders (id, customer_id, checkout_revision, currency, total, status, source) "
            "VALUES (9, 1, 'old', 'MXN', '1.00', 'IN_FULFILLMENT', 'WEBSITE')"
        )
        self.execute("INSERT INTO shop_order_items (order_id, product_id, name, quantity, unit_price) "
                     "VALUES (9, 99, 'Deleted print', 1, '1.00')")
        from inventory import init_inventory

        with patch("inventory.database") as mocked_database:
            @contextmanager
            def migration_database():
                connection = sqlite3.connect(self.path)
                connection.row_factory = sqlite3.Row
                db = type("Database", (), {})()
                db.connection = connection

                class MigrationCursor(AdminCursor):
                    def execute(self, query, values=()):
                        if query == "SHOW COLUMNS FROM shop_stock_events":
                            self.cursor.execute("PRAGMA table_info(shop_stock_events)")
                            self.schema = True
                        elif not query.strip().startswith("CREATE TABLE IF NOT EXISTS"):
                            self.schema = False
                            super().execute(query, values)

                    def fetchall(self):
                        if getattr(self, "schema", False):
                            return [{"Field": row[1]} for row in self.cursor.fetchall()]
                        return super().fetchall()

                db.cursor = MigrationCursor(connection)
                try:
                    yield db
                finally:
                    connection.close()

            mocked_database.side_effect = migration_database
            for _ in range(2):
                result = app.test_cli_runner().invoke(init_inventory)
                self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.rows("SELECT product_id, quantity FROM shop_stock_lots"), [(7, 9)])
        self.assertEqual(self.rows("SELECT action, quantity FROM shop_stock_events"), [("OPENING", 9)])
        self.assertEqual(self.rows("SELECT product_id, name FROM shop_stock_archived_products"), [(99, "Deleted print")])
        self.assertIn(b"Deleted print", self.client.get("/catalog/admin/production/").data)
        self.post("/catalog/admin/production/batches", product_id="99", planned_quantity="1", order_id="9")
        self.assertEqual(self.rows("SELECT product_name FROM shop_production_batches"), [("Deleted print",)])

    def test_backlog_counts_demand_and_completed_batch_once(self):
        self.create(action="PENDING_REVIEW", qty="10")
        self.create(action="PENDING_REVIEW", qty="5")
        self.create(action="DRAFT", qty="20")
        for order_id in (1, 2):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="8", note="Opening")
        backlog = self.client.get("/catalog/admin/production/?product=Print")
        for expected in (b"Pending Demand <strong>15</strong>", b"Available Stock <strong>8</strong>",
                         b"To Produce <strong>7</strong>", b"Affected Orders <strong>2</strong>",
                         b'Existing batch workflow', b'action="/catalog/admin/production/batches"'):
            self.assertIn(expected, backlog.data)
        self.assertNotIn(b"ORD-00000003", backlog.data)
        response = self.client.post("/catalog/admin/production/batches", data={
            "csrf_token": "test-token", "product_id": "7", "planned_quantity": "4", "order_id": ["1", "2"],
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT batch_id, order_id FROM shop_production_batch_orders ORDER BY order_id"),
                         [(1, 1), (1, 2)])
        self.assertIn(b"To Produce <strong>7</strong>",
                      self.client.get("/catalog/admin/production/").data)
        data = {"expected_status": "PLANNED", "expected_version": "0", "status": "COMPLETED", "produced_quantity": "6",
                "defective_quantity": "2", "production_date": "2027-01-01", "expiration_date": "2099-01-01"}
        self.post("/catalog/admin/production/batches/1", **data)
        self.post("/catalog/admin/production/batches/1", **data)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots ORDER BY id"), [(8,), (4,)])
        self.assertEqual(self.rows("SELECT action, quantity FROM shop_stock_events WHERE action='PRODUCTION'"),
                         [("PRODUCTION", 4)])
        self.assertIn(b"To Produce <strong>3</strong>",
                      self.client.get("/catalog/admin/production/").data)
        self.assertIn(b"ORD-00000002", self.client.get("/catalog/admin/production/batches/1?print=1").data)

    def test_production_queue_consolidates_approved_demand_and_filters_groups(self):
        from production import database, queue_data

        self.create(qty="4")
        self.create(qty="3")
        self.create(qty="50")
        self.create(qty="20")
        data = self.form()
        data.update(customer_id="1", qty_7="0", qty_8="2", action="PENDING_REVIEW")
        self.post("/catalog/admin/orders/new", **data)
        self.create(qty="40")
        self.execute("UPDATE shop_orders SET status='DELIVERED' WHERE id=6")
        for order_id in (1, 2, 4, 5):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/4/status", expected_status="IN_FULFILLMENT",
                  status="CANCELLED", reason="Cancelled")
        self.execute("UPDATE shop_orders SET priority='HIGH', estimated_delivery_date='2027-02-01' WHERE id=1")
        self.execute("UPDATE shop_orders SET estimated_delivery_date='2027-01-20' WHERE id=2")
        self.execute("UPDATE shop_orders SET priority='URGENT', estimated_delivery_date='2027-03-01' WHERE id=5")
        self.execute("UPDATE catalog_products SET sku='PRINT-001', image_url='https://example.test/print.png' WHERE id=7")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="5", note="Opening")
        self.post("/catalog/admin/fulfillment/1/items/7/allocation", delta="1", expected_quantity="0")
        self.post("/catalog/admin/orders/3/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/fulfillment/3/items/7/allocation", delta="1", expected_quantity="0")
        self.post("/catalog/admin/orders/3/status", expected_status="IN_FULFILLMENT", status="PENDING_REVIEW")
        with database() as db:
            groups, totals = queue_data(db.cursor)
        self.assertEqual([group["id"] for group in groups], [8, 7])
        group = groups[1]
        self.assertEqual((group["outstanding"], group["available"], group["required"], group["coverage"]),
                         (6, 3, 3, 50.0))
        self.assertEqual((group["priority"], str(group["earliest"])), ("HIGH", "2027-01-20"))
        self.assertEqual([(order["order_id"], order["remaining"]) for order in group["orders"]], [(1, 3), (2, 3)])
        self.assertEqual((totals["units"], totals["products"]), (5, 2))
        page = self.client.get("/catalog/admin/production/").data
        for expected in (b"PRINT-001", b"print.png", b'href="/catalog/admin/orders/1"',
                         b"ORD-00000002", b"Pat", b"2027-01-20", b"High priority"):
            self.assertIn(expected, page)
        for excluded in (b"ORD-00000003", b"ORD-00000004", b"ORD-00000006"):
            self.assertNotIn(excluded, page)
        filtered = self.client.get("/catalog/admin/production/?priority=HIGH&delivery_date=2027-01-25").data
        self.assertIn(b'data-product-id="7"', filtered)
        self.assertNotIn(b'data-product-id="8"', filtered)
        self.assertIn(b"ORD-00000001", filtered)
        self.assertIn(b"ORD-00000002", filtered)
        self.assertEqual(self.client.get("/catalog/admin/production/?priority=INVALID").status_code, 400)
        self.assertEqual(self.client.get("/catalog/admin/production/?view=unknown").status_code, 400)

        self.execute("UPDATE shop_orders SET priority='HIGH', estimated_delivery_date='2027-01-20' WHERE id=5")
        self.execute("UPDATE shop_order_status_events SET created_at='2025-01-01' "
                     "WHERE order_id=1 AND status='IN_FULFILLMENT'")
        self.execute("UPDATE shop_order_status_events SET created_at='2026-01-01' "
                     "WHERE order_id=5 AND status='IN_FULFILLMENT'")
        with database() as db:
            groups, _ = queue_data(db.cursor)
        self.assertEqual([group["id"] for group in groups], [7, 8])

    def test_register_partial_and_excess_production_updates_inventory_and_dashboard(self):
        from production import database, queue_data

        self.create(qty="2")
        self.create(qty="2")
        for order_id in (1, 2):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/fulfillment/1/items/7/allocation", delta="1", expected_quantity="0")
        self.post("/catalog/admin/production/7/register", quantity="1", notes="First print")
        with database() as db:
            groups, totals = queue_data(db.cursor)
        self.assertEqual((groups[0]["outstanding"], groups[0]["available"], groups[0]["required"]), (3, 2, 1))
        self.assertEqual(totals["produced_today"], 1)
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(1,)])
        self.post("/catalog/admin/production/7/register", quantity="5", notes="")
        self.execute("INSERT INTO shop_stock_events (product_id, action, quantity, created_at) "
                     "VALUES (7,'PRODUCTION',99,'2000-01-01 00:00:00')")
        with database() as db:
            groups, totals = queue_data(db.cursor)
        self.assertEqual((groups[0]["outstanding"], groups[0]["available"], groups[0]["required"]), (3, 7, 0))
        self.assertEqual(totals, {"units": 0, "products": 0, "produced_today": 6})
        self.assertEqual(self.rows("SELECT quantity, note FROM shop_stock_events "
                                   "WHERE action='PRODUCTION' AND created_at>'2001-01-01' ORDER BY id"),
                         [(1, "First print"), (5, "Production registered")])
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(1,)])
        self.assertNotIn(b'data-product-id="7"', self.client.get("/catalog/admin/production/").data)
        self.assertIn(b'data-product-id="7"', self.client.get("/catalog/admin/production/?view=all").data)
        dashboard = self.client.get("/catalog/admin/dashboard").data
        self.assertIn(b"<span>Units to Produce</span><strong>0</strong>", dashboard)
        self.assertIn(b"No production shortages.", dashboard)
        for invalid in ("0", "-1", "1.5", "4294967296", "4294967295"):
            self.post("/catalog/admin/production/7/register", quantity=invalid)
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_lots"), [(8,)])

    def test_register_production_rolls_back_if_movement_fails(self):
        self.create(qty="2")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.execute("""
            CREATE TRIGGER fail_production_event BEFORE INSERT ON shop_stock_events
            WHEN NEW.action='PRODUCTION' BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/production/7/register", quantity="2")
        self.assertEqual(self.rows("SELECT * FROM shop_stock_lots"), [])
        self.assertEqual(self.rows("SELECT * FROM shop_stock_events"), [])

    def test_allocations_prevent_overselling_and_cancel_releases(self):
        self.create(action="PENDING_REVIEW", qty="5")
        self.create(action="PENDING_REVIEW", qty="5")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="6", note="Opening")
        for order_id in (1, 2):
            self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="PENDING_REVIEW",
                      status="IN_FULFILLMENT")
        clients = [self.make_client(), self.make_client()]
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda pair: self.post(f"/catalog/admin/orders/{pair[0]}/status", client=pair[1],
                                       expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY"),
                zip((1, 2), clients),
            ))
        self.assertEqual([response.status_code for response in responses], [302, 302])
        allocations = self.rows("SELECT order_id, quantity FROM shop_order_allocations")
        self.assertEqual(len(allocations), 1)
        self.assertEqual(allocations[0][1], 5)
        order_id = allocations[0][0]
        self.post(f"/catalog/admin/orders/{order_id}/status", expected_status="READY_FOR_DELIVERY",
                  status="CANCELLED", reason="Cancelled")
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(6,)])

    def test_batch_stale_edit_cannot_overwrite_recorded_production(self):
        self.create(action="PENDING_REVIEW", qty="2")
        self.post("/catalog/admin/production/batches", product_id="7", planned_quantity="2", order_id="1")
        self.post("/catalog/admin/production/batches/1", expected_status="PLANNED", expected_version="0",
                  status="PLANNED", produced_quantity="2", defective_quantity="0", production_date="2027-01-01")
        self.post("/catalog/admin/production/batches/1", expected_status="PLANNED", expected_version="0",
                  status="COMPLETED", produced_quantity="1", defective_quantity="0", production_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status, produced_quantity, version FROM shop_production_batches"),
                         [("PLANNED", 2, 1)])
        self.assertEqual(self.rows("SELECT * FROM shop_stock_lots"), [])
        self.post("/catalog/admin/production/batches/1", expected_status="PLANNED", expected_version="1",
                  status="COMPLETED", produced_quantity="2", defective_quantity="0", production_date="2027-01-01")
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(2,)])

    def test_delivery_consumes_allocated_once_regardless_of_legacy_expiration(self):
        self.create(action="PENDING_REVIEW", qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="4", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.execute("UPDATE shop_stock_lots SET expiration_date='2000-01-01'")
        for _ in range(2):
            self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                      status="DELIVERED", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("DELIVERED",)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(2,)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])
        self.assertEqual(self.rows("SELECT action, quantity FROM shop_stock_events WHERE action='CONSUME'"),
                         [("CONSUME", -2)])
        self.assertEqual(self.post("/catalog/admin/orders/1/status", expected_status="DELIVERED",
                                   status="READY_FOR_DELIVERY").status_code, 400)
        self.assertEqual(self.rows("SELECT status, payment_status FROM shop_orders"), [("DELIVERED", "UNPAID")])

    def test_product_images_appear_on_order_and_inventory_rows(self):
        self.execute("UPDATE catalog_products SET image_url='https://example.test/print.png' WHERE id=7")
        self.create()
        for path in ("/catalog/admin/orders/new", "/catalog/admin/orders/1", "/catalog/admin/stock/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn(b'<img class="admin-thumbnail" src="https://example.test/print.png"', response.data)

    def test_status_corrections_are_allowed_before_delivery(self):
        self.create()
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="PENDING_REVIEW")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(2,)])
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY", status="IN_FULFILLMENT")
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("IN_FULFILLMENT",)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])

    def test_inventory_and_batch_failures_roll_back_atomically(self):
        self.create(action="PENDING_REVIEW", qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.post("/catalog/admin/production/batches", product_id="7", planned_quantity="1", order_id="1")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.execute("""
            CREATE TRIGGER fail_stock_event BEFORE INSERT ON shop_stock_events
            BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                      status="DELIVERED", actual_delivery_date="2027-01-01")
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/production/batches/1", expected_status="PLANNED", status="COMPLETED",
                      expected_version="0", produced_quantity="1", defective_quantity="0", production_date="2027-01-01")
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Restock")
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(2,)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(2,)])
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("READY_FOR_DELIVERY",)])
        self.assertEqual(self.rows("SELECT status FROM shop_production_batches"), [("PLANNED",)])

    def test_inventory_filters_adjustments_and_movement_details(self):
        self.execute("UPDATE catalog_products SET sku='PRINT-001' WHERE id=7")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="7", note="Restock")
        self.create(qty="5")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.assertIn(b"Print", self.client.get("/catalog/admin/stock/?q=print-001").data)
        self.assertNotIn(b'data-name="Pin"', self.client.get("/catalog/admin/stock/?filter=low").data)
        self.assertIn(b'data-name="Pin"', self.client.get("/catalog/admin/stock/?filter=out").data)
        self.post("/catalog/admin/stock/7/adjust", action="ADJUST", quantity="4", note="Count")
        self.post("/catalog/admin/stock/7/adjust", action="REMOVE", quantity="3", note="Too many")
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(7,)])
        self.post("/catalog/admin/stock/7/adjust", action="ADJUST", quantity="6", note="Count")
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(6,)])
        movements = self.client.get("/catalog/admin/stock/7/movements").data
        for expected in (b"Restock", b"Count", b"Shared administrator", b"ORD-00000001"):
            self.assertIn(expected, movements)
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/stock/7/allocations").data)
        self.assertEqual(self.rows("SELECT quantity FROM shop_order_allocations"), [(5,)])

    def test_inventory_statuses_and_reason_free_adjustments(self):
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="7")
        self.create(qty="5")
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="READY_FOR_DELIVERY")
        self.post("/catalog/admin/stock/7/adjust", action="ADJUST", quantity="4")
        self.assertEqual(self.rows("SELECT SUM(quantity) FROM shop_stock_lots WHERE product_id=7"), [(7,)])
        self.post("/catalog/admin/stock/7/adjust", action="ADJUST", quantity="5")
        self.assertEqual(self.rows("SELECT action, quantity FROM shop_stock_events WHERE action='ADJUST'"), [("ADJUST", -2)])
        page = self.client.get("/catalog/admin/stock/").data
        self.assertIn(b"Fully Allocated", page)
        self.assertIn(b"Out of Stock", page)
        self.assertNotIn(b"Remove Stock", page)
        self.assertNotIn(b">Reason", page)
        filtered = self.client.get("/catalog/admin/stock/?filter=allocated").data
        self.assertIn(b'data-name="Print"', filtered)
        self.assertNotIn(b'data-name="Pin"', filtered)
        filtered = self.client.get("/catalog/admin/stock/?filter=out").data
        self.assertIn(b'data-name="Pin"', filtered)
        self.assertNotIn(b'data-name="Print"', filtered)
        allocation = self.client.get("/catalog/admin/stock/7/allocations").data
        self.assertIn(b"Pat", allocation)
        self.assertIn(b"ORD-00000001", allocation)
        self.assertIn(b"Not scheduled", allocation)
        captured = []
        def capture(sender, template, context, **extra):
            captured.append(context)
        with template_rendered.connected_to(capture, app):
            self.client.get("/catalog/admin/stock/7/movements")
        events = captured[-1]["events"]
        adjustment = next(event for event in events if event["action"] == "ADJUST")
        self.assertEqual((adjustment["previous_stock"], adjustment["resulting_stock"]), (7, 5))

    def test_bulk_add_is_validated_atomic_and_records_movements(self):
        from werkzeug.datastructures import MultiDict
        url = "/catalog/admin/stock/bulk-add"
        def submit(rows):
            return self.client.post(url, data=MultiDict([("csrf_token", "test-token")] + rows), follow_redirects=True)
        response = submit([("product_id", "7"), ("quantity", "2"), ("product_id", "8"), ("quantity", "3"),
                           ("product_id", "7"), ("quantity", "4")])
        self.assertIn(b"Inventory stock added", response.data)
        self.assertEqual(self.rows("SELECT product_id, SUM(quantity) FROM shop_stock_lots GROUP BY product_id ORDER BY product_id"),
                         [(7, 6), (8, 3)])
        self.assertEqual(self.rows("SELECT product_id, action, quantity FROM shop_stock_events ORDER BY product_id"),
                         [(7, "ADD", 6), (8, "ADD", 3)])
        response = submit([("product_id", "7"), ("quantity", "1"), ("product_id", "8"), ("quantity", "4294967295")])
        self.assertIn(b"exceeds the supported quantity", response.data)
        self.assertEqual(self.rows("SELECT product_id, SUM(quantity) FROM shop_stock_lots GROUP BY product_id ORDER BY product_id"),
                         [(7, 6), (8, 3)])
        self.assertEqual(len(self.rows("SELECT id FROM shop_stock_events")), 2)
        response = submit([("product_id", "7"), ("quantity", "0")])
        self.assertIn(b"Quantity must be", response.data)
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual(self.make_client(is_admin=False).post(url).status_code, 302)

    def test_legacy_fulfillment_report_and_migration_preserve_data(self):
        self.create(qty="3")
        self.create(qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="6", note="Opening")
        self.execute("UPDATE shop_orders SET status='FULFILLED' WHERE id=1")
        self.execute("UPDATE shop_orders SET status='CLOSED' WHERE id=2")
        self.execute("UPDATE shop_order_items SET prepared_quantity=2 WHERE order_id=1")
        self.execute("INSERT INTO shop_stock_reservations VALUES (1,1,2,1)")
        self.execute("INSERT INTO shop_stock_reservations VALUES (2,1,1,0)")
        report = app.test_cli_runner().invoke(args=["migrate-fulfillment"])
        self.assertEqual(report.exit_code, 0, report.output)
        self.assertIn("prepared=2 ordered=3", report.output)
        self.assertIn("reserved=2 allocated=1", report.output)
        self.assertIn("Ready order needs reconciliation", report.output)
        self.assertEqual(self.rows("SELECT status FROM shop_orders ORDER BY id"), [("FULFILLED",), ("CLOSED",)])
        result = app.test_cli_runner().invoke(args=["migrate-fulfillment", "--apply"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.rows("SELECT status FROM shop_orders ORDER BY id"), [("READY_FOR_DELIVERY",), ("DELIVERED",)])
        self.assertEqual(self.rows("SELECT order_id, quantity FROM shop_order_allocations"), [(1, 2)])
        self.assertIn(b"Ready status needs reconciliation", self.client.get("/catalog/admin/dashboard").data)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(6,)])
        self.assertEqual(len(self.rows("SELECT * FROM shop_stock_reservations")), 2)
        self.assertEqual(self.rows("SELECT prepared_quantity FROM shop_order_items WHERE order_id=1"), [(2,)])
        self.post("/catalog/admin/orders/1/status", expected_status="READY_FOR_DELIVERY",
                  status="DELIVERED", actual_delivery_date="2027-01-01")
        self.assertEqual(self.rows("SELECT status FROM shop_orders WHERE id=1"), [("READY_FOR_DELIVERY",)])
        self.assertEqual(app.test_cli_runner().invoke(args=["migrate-fulfillment", "--apply"]).exit_code, 0)
        self.assertEqual(self.rows("SELECT quantity FROM shop_stock_lots"), [(6,)])

    def test_migration_rejects_inconsistent_legacy_reservations(self):
        self.create(qty="2")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Opening")
        self.execute("UPDATE shop_orders SET status='PREPARING' WHERE id=1")
        self.execute("INSERT INTO shop_stock_reservations VALUES (1,1,3,1)")
        result = app.test_cli_runner().invoke(args=["migrate-fulfillment", "--apply"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("Inconsistent legacy reservation", result.output)
        self.assertEqual(self.rows("SELECT status FROM shop_orders"), [("PREPARING",)])
        self.assertEqual(self.rows("SELECT * FROM shop_order_allocations"), [])

    def test_inventory_movement_history_survives_product_deletion(self):
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="2", note="Restock")
        self.post("/catalog/admin/stock/7/adjust", action="REMOVE", quantity="2", note="Write off")
        self.post("/catalog/admin/7/delete")
        self.assertEqual(self.rows("SELECT id FROM catalog_products WHERE id=7"), [])
        self.assertIn(b"Print", self.client.get("/catalog/admin/stock/").data)
        self.assertIn(b"Write off", self.client.get("/catalog/admin/stock/7/movements").data)

    def test_delivery_filter_priority_and_protected_product_deletion(self):
        data = self.form()
        data.update(customer_id="1", qty_7="2", qty_8="0", action="PENDING_REVIEW",
                    estimated_delivery_date="2027-02-01", scheduled_delivery_date="2027-03-01")
        self.post("/catalog/admin/orders/new", **data)
        self.post("/catalog/admin/orders/1/status", expected_status="PENDING_REVIEW", status="IN_FULFILLMENT")
        self.post("/catalog/admin/production/7/priority", priority="URGENT")
        self.assertIn(b"ORD-00000001", self.client.get("/catalog/admin/production/?delivery_date=2027-02-01").data)
        self.assertNotIn(b"ORD-00000001", self.client.get("/catalog/admin/production/?delivery_date=2027-01-01").data)
        self.assertEqual(self.rows("SELECT priority FROM shop_production_priorities"), [("URGENT",)])
        self.post("/catalog/admin/7/delete")
        self.assertEqual(self.rows("SELECT id FROM catalog_products WHERE id=7"), [(7,)])
        self.post("/catalog/admin/orders/1/status", expected_status="IN_FULFILLMENT", status="CANCELLED", reason="No longer needed")
        self.post("/catalog/admin/stock/7/adjust", action="ADD", quantity="1", note="Stock")
        self.post("/catalog/admin/7/delete")
        self.assertEqual(self.rows("SELECT id FROM catalog_products WHERE id=7"), [(7,)])

    def test_production_and_inventory_require_admin_and_csrf(self):
        customer = self.make_client(is_admin=False)
        for path in ("/catalog/admin/stock/", "/catalog/admin/production/", "/catalog/admin/production/batches",
                     "/catalog/admin/production/batches/1?print=1"):
            self.assertEqual(customer.get(path).status_code, 302)
        for path in ("/catalog/admin/stock/7/adjust", "/catalog/admin/stock/orders/1/products/7",
                     "/catalog/admin/production/7/register",
                     "/catalog/admin/production/7/priority", "/catalog/admin/production/batches",
                     "/catalog/admin/production/batches/1"):
            self.assertEqual(customer.post(path).status_code, 302)
            self.assertEqual(self.client.post(path).status_code, 400)


if __name__ == "__main__":
    unittest.main()
