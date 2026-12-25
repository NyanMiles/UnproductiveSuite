import re
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from flask_app import app


class SQLiteCursor:
    def __init__(self, connection):
        self.cursor = connection.cursor()

    def execute(self, query, values=()):
        if query.startswith("INSERT INTO shop_carts"):
            query = query.split(" ON DUPLICATE KEY")[0].replace("INSERT INTO", "INSERT OR IGNORE INTO", 1)
        elif query.startswith("INSERT INTO shop_cart_items"):
            query = query.split(" ON DUPLICATE KEY")[0] + (
                " ON CONFLICT(customer_id, product_id) DO UPDATE SET quantity=excluded.quantity"
            )
        elif query.startswith("INSERT INTO shop_guest_carts"):
            query = query.split(" ON DUPLICATE KEY")[0] + (
                " ON CONFLICT(token_hash) DO UPDATE SET updated_at=excluded.updated_at"
            )
        elif query.startswith("INSERT INTO shop_guest_cart_items"):
            query = query.split(" ON DUPLICATE KEY")[0] + (
                " ON CONFLICT(token_hash, product_id) DO UPDATE SET quantity=excluded.quantity"
            )
        query = query.replace("%s", "?").replace(" FOR UPDATE", "").replace("UTC_TIMESTAMP()", "CURRENT_TIMESTAMP")
        self.cursor.execute(query, tuple(str(value) if isinstance(value, Decimal) else value for value in values))

    def _row(self, row):
        if row is None:
            return None
        result = dict(row)
        for key in ("price", "unit_price", "total"):
            if key in result and result[key] is not None:
                result[key] = Decimal(result[key])
        return result

    def fetchone(self):
        return self._row(self.cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self.cursor.fetchall()]

    @property
    def rowcount(self):
        return self.cursor.rowcount

    @property
    def lastrowid(self):
        return self.cursor.lastrowid


class CartTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SECRET_KEY="test-secret", CATALOG_CURRENCY="MXN")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "shop.db")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript("""
                CREATE TABLE catalog_products (id INTEGER PRIMARY KEY, name TEXT, price TEXT, available INTEGER);
                CREATE TABLE shop_customers (id INTEGER PRIMARY KEY, name TEXT, phone TEXT);
                CREATE TABLE shop_schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
                CREATE TABLE shop_carts (customer_id INTEGER PRIMARY KEY, revision TEXT NOT NULL);
                CREATE TABLE shop_cart_items (
                    customer_id INTEGER, product_id INTEGER, quantity INTEGER,
                    PRIMARY KEY (customer_id, product_id)
                );
                CREATE TABLE shop_guest_carts (token_hash TEXT PRIMARY KEY, updated_at TEXT NOT NULL);
                CREATE TABLE shop_guest_cart_items (
                    token_hash TEXT, product_id INTEGER, quantity INTEGER,
                    PRIMARY KEY (token_hash, product_id)
                );
                CREATE TABLE shop_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER,
                    checkout_revision TEXT UNIQUE, currency TEXT, total TEXT, customer_name TEXT,
                    customer_phone TEXT, comments TEXT, status TEXT, source TEXT,
                    customer_visible INTEGER DEFAULT 1, draft_version INTEGER DEFAULT 0,
                    estimated_delivery_date TEXT, scheduled_delivery_date TEXT, actual_delivery_date TEXT,
                    delivery_method TEXT, delivery_notes TEXT, fulfillment_status TEXT DEFAULT 'UNFULFILLED',
                    payment_status TEXT DEFAULT 'UNPAID', priority TEXT DEFAULT 'NORMAL',
                    created_by TEXT DEFAULT 'WEBSITE', created_at TEXT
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
                INSERT INTO catalog_products VALUES (7, 'Print', '12.50', 1);
                INSERT INTO catalog_products VALUES (8, 'Pin', '3.25', 1);
                INSERT INTO shop_customers VALUES (1, 'Pat', '+525512345678');
                INSERT INTO shop_customers VALUES (2, 'Jo', '+525576543210');
            """)

        @contextmanager
        def fake_database():
            connection = sqlite3.connect(self.path, timeout=10)
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            db = type("Database", (), {})()
            db.connection = connection
            db.cursor = SQLiteCursor(connection)
            try:
                yield db
            finally:
                connection.close()

        self.database_patch = patch("cart.database", fake_database)
        self.database_patch.start()
        self.addCleanup(self.database_patch.stop)
        def customer_for_token(token):
            if token not in ("1", "2"):
                return None
            with closing(sqlite3.connect(self.path)) as connection:
                connection.row_factory = sqlite3.Row
                return dict(connection.execute(
                    "SELECT id, name, phone FROM shop_customers WHERE id=?", (int(token),),
                ).fetchone())

        self.auth_patch = patch("customers.get_session_customer", side_effect=customer_for_token)
        self.auth_patch.start()
        self.addCleanup(self.auth_patch.stop)
        self.client = self.make_client()

    def make_client(self, customer="1"):
        client = app.test_client()
        client.set_cookie("customer_session", customer)
        with client.session_transaction() as state:
            state["csrf_token"] = "test-token"
        return client

    def post(self, url, client=None, **data):
        return (client or self.client).post(url, data={"csrf_token": "test-token", **data})

    def review(self, client=None):
        client = client or self.client
        response = client.get("/catalog/cart")
        checkout = client.get("/catalog/checkout") if b"Proceed to checkout" in response.data else None
        token = re.search(rb'name="checkout_token" value="([^"]+)"', checkout.data) if checkout else None
        return response, token.group(1).decode() if token else None

    def rows(self, query):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(query).fetchall()

    def execute(self, query):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(query)

    def test_cart_persists_across_clients_and_is_isolated(self):
        self.post("/catalog/cart/add/7", quantity="2")
        self.post("/catalog/cart/add/8", quantity="1")
        response, token = self.review(self.make_client())
        self.assertIn(b"Print", response.data)
        self.assertIn(b"Subtotal: $25.00", response.data)
        self.assertIn(b"Order total: MXN $28.25", response.data)
        self.assertIsNotNone(token)
        other = self.make_client("2")
        self.assertIn(b"Your cart is empty", self.review(other)[0].data)
        self.post("/catalog/cart/update/7", client=other, quantity="3")
        self.post("/catalog/cart/remove/7", client=other)
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items WHERE product_id=7"), [(2,)])
        self.post("/catalog/cart/update/7", quantity="3")
        self.post("/catalog/cart/remove/8")
        self.assertIn(b"Order total: MXN $37.50", self.review()[0].data)
        self.post("/catalog/cart/clear")
        self.assertIn(b"Your cart is empty", self.review()[0].data)

    def test_schema_initialization_requires_transactional_catalog(self):
        db = MagicMock()

        @contextmanager
        def fake_database():
            yield db

        with patch("cart.database", fake_database):
            db.cursor.fetchone.return_value = {"ENGINE": "MyISAM"}
            result = app.test_cli_runner().invoke(args=["init-cart"])
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("must exist and use InnoDB", result.output)
            db.connection.commit.assert_not_called()
            db.cursor.execute.reset_mock()
            db.cursor.fetchone.return_value = {"ENGINE": "InnoDB"}
            result = app.test_cli_runner().invoke(args=["init-cart"])
        self.assertEqual(result.exit_code, 0, result.output)
        queries = [call.args[0] for call in db.cursor.execute.call_args_list]
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS shop_orders" in query for query in queries))
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS shop_order_status_events" in query for query in queries))
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS shop_order_internal_notes" in query for query in queries))
        db.connection.commit.assert_called_once()

    def test_schema_migration_preserves_existing_orders_and_can_be_repeated(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript("""
                DROP TABLE shop_orders;
                CREATE TABLE shop_orders (
                    id INTEGER PRIMARY KEY, customer_id INTEGER, checkout_revision TEXT,
                    currency TEXT, total TEXT, created_at TEXT
                );
                INSERT INTO shop_orders VALUES (42, 1, 'old', 'MXN', '12.50', '2026-01-01');
                ALTER TABLE shop_orders ADD COLUMN comments TEXT NULL;
                UPDATE shop_orders SET comments='Already migrated' WHERE id=42;
                ALTER TABLE shop_orders ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW';
                INSERT INTO shop_orders (id, customer_id, checkout_revision, currency, total, created_at, status)
                VALUES (43, 1, 'draft', 'MXN', '0.00', '2026-01-02', 'DRAFT');
                ALTER TABLE shop_orders ADD COLUMN source VARCHAR(32) NOT NULL DEFAULT 'WEBSITE';
                INSERT INTO shop_orders (id, customer_id, checkout_revision, currency, total, created_at, status, source)
                VALUES (44, 1, 'production', 'MXN', '12.50', '2026-01-03', 'IN_PRODUCTION', 'ADMIN'),
                       (45, 1, 'ready', 'MXN', '12.50', '2026-01-04', 'READY_FOR_FULFILLMENT', 'ADMIN'),
                       (46, 1, 'fulfilled', 'MXN', '25.00', '2026-01-05', 'FULFILLED', 'WEBSITE');
                ALTER TABLE shop_orders ADD COLUMN fulfillment_status VARCHAR(32) NOT NULL DEFAULT 'UNFULFILLED';
                INSERT INTO shop_orders (id, customer_id, checkout_revision, currency, total, created_at, status, source, fulfillment_status)
                VALUES (47, 1, 'scheduled', 'MXN', '12.50', '2026-01-06', 'CONFIRMED', 'WEBSITE', 'SCHEDULED'),
                       (48, 1, 'rejected', 'MXN', '12.50', '2026-01-07', 'REJECTED', 'WEBSITE', 'UNFULFILLED'),
                       (49, 1, 'cancelled', 'MXN', '12.50', '2026-01-08', 'CANCELLED', 'WEBSITE', 'UNFULFILLED'),
                       (50, 1, 'new', 'MXN', '12.50', '2026-01-09', 'CONFIRMED', 'WEBSITE', 'UNFULFILLED');
                INSERT INTO shop_order_items (order_id, product_id, name, quantity, unit_price)
                VALUES (45, 7, 'Print', 1, '12.50'), (46, 7, 'Print', 2, '12.50');
            """)

        @contextmanager
        def migration_database():
            connection = sqlite3.connect(self.path)

            class MigrationCursor:
                def __init__(self):
                    self.cursor = connection.cursor()
                    self.engine_query = False

                def execute(self, query, values=()):
                    self.engine_query = query.startswith("SELECT ENGINE")
                    if self.engine_query or "CREATE TABLE IF NOT EXISTS" in query:
                        return
                    if query.startswith("SHOW COLUMNS FROM "):
                        table = query.removeprefix("SHOW COLUMNS FROM ")
                        self.cursor.execute("PRAGMA table_info(" + table + ")")
                    elif query.startswith("UPDATE shop_order_items i JOIN"):
                        self.cursor.execute(
                            "UPDATE shop_order_items SET prepared_quantity=quantity "
                            "WHERE order_id IN (SELECT id FROM shop_orders WHERE status='FULFILLED')"
                        )
                    else:
                        self.cursor.execute(query.replace("%s", "?").replace("UTC_TIMESTAMP()", "CURRENT_TIMESTAMP"), values)

                def fetchone(self):
                    if self.engine_query:
                        return {"ENGINE": "InnoDB"}
                    return self.cursor.fetchone()

                def fetchall(self):
                    return [{"Field": row[1]} for row in self.cursor.fetchall()]

            db = type("Database", (), {})()
            db.connection = connection
            db.cursor = MigrationCursor()
            try:
                yield db
            finally:
                connection.close()

        with patch("cart.database", migration_database):
            result = app.test_cli_runner().invoke(args=["init-cart"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(self.rows("SELECT status FROM shop_orders WHERE id=44"), [("PREPARING",)])
            self.execute("UPDATE shop_orders SET status='FULFILLED' WHERE id=44")
            result = app.test_cli_runner().invoke(args=["init-cart"])
            self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.rows(
            "SELECT id, customer_id, total, customer_name, customer_phone, comments, status, source, customer_visible "
            "FROM shop_orders ORDER BY id"
        ), [(42, 1, "12.50", None, None, "Already migrated", "NEW", "WEBSITE", 1),
            (43, 1, "0.00", None, None, None, "DRAFT", "WEBSITE", 0),
            (44, 1, "12.50", None, None, None, "FULFILLED", "OTHER", 1),
            (45, 1, "12.50", None, None, None, "PREPARING", "OTHER", 1),
            (46, 1, "25.00", None, None, None, "DELIVERED", "WEBSITE", 1),
            (47, 1, "12.50", None, None, None, "FULFILLED", "WEBSITE", 1),
            (48, 1, "12.50", None, None, None, "REJECTED", "WEBSITE", 1),
            (49, 1, "12.50", None, None, None, "CANCELLED", "WEBSITE", 1),
            (50, 1, "12.50", None, None, None, "NEW", "WEBSITE", 1)])
        self.assertEqual(self.rows(
            "SELECT id, fulfillment_status, payment_status, created_by FROM shop_orders WHERE id BETWEEN 44 AND 46 ORDER BY id"
        ), [(44, "IN_PRODUCTION", "UNPAID", "ADMIN"), (45, "READY_TO_PREPARE", "UNPAID", "ADMIN"),
            (46, "FULFILLED", "UNPAID", "WEBSITE")])
        self.assertEqual(self.rows("SELECT order_id, prepared_quantity FROM shop_order_items ORDER BY order_id"),
                         [(45, 0), (46, 2)])

    def test_quantity_availability_and_csrf_validation(self):
        for value in ("0", "-1", "1.5", "4294967296", "9" * 100, ""):
            self.post("/catalog/cart/add/7", quantity=value)
        self.post("/catalog/cart/add/999", quantity="1")
        self.assertEqual(self.client.post("/catalog/cart/add/7", data={"quantity": "1"}).status_code, 400)
        self.assertEqual(self.rows("SELECT * FROM shop_cart_items"), [])
        self.post("/catalog/cart/add/7", quantity="4294967295")
        self.post("/catalog/cart/add/7", quantity="1")
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(4294967295,)])
        self.assertIn(b"53687091187.50", self.review()[0].data)
        self.execute("UPDATE catalog_products SET available=0 WHERE id=7")
        response, token = self.review()
        self.assertIn(b"unavailable", response.data)
        self.assertIsNone(token)
        self.post("/catalog/cart/update/7", quantity="1")
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(4294967295,)])
        self.post("/catalog/cart/remove/7")
        self.assertEqual(self.rows("SELECT * FROM shop_cart_items"), [])

    def test_checkout_revalidates_and_preserves_cart_on_change(self):
        self.post("/catalog/cart/add/7", quantity="2")
        _, token = self.review()
        self.execute("UPDATE catalog_products SET price='13.00' WHERE id=7")
        changed = self.post("/catalog/checkout", checkout_token=token, comments="Please call")
        self.assertEqual(changed.status_code, 409)
        self.assertIn(b"prices or currency have changed", changed.data)
        self.assertIn(b"Please call", changed.data)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(2,)])
        response, token = self.review()
        self.assertIn(b"Order total: MXN $26.00", response.data)
        self.execute("DELETE FROM catalog_products WHERE id=7")
        self.post("/catalog/checkout", checkout_token=token)
        response, token = self.review()
        self.assertIn(b"no longer available", response.data)
        self.assertIsNone(token)
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(2,)])

    def test_checkout_is_atomic_and_retries_return_original_order(self):
        self.post("/catalog/cart/add/7", quantity="2")
        _, token = self.review()
        self.execute("""
            CREATE TRIGGER fail_order BEFORE INSERT ON shop_order_items
            BEGIN SELECT RAISE(ABORT, 'failed to save order'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT * FROM shop_order_status_events"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(2,)])
        self.execute("DROP TRIGGER fail_order")
        first = self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(self.rows("SELECT total FROM shop_orders"), [("25.00",)])
        self.assertEqual(self.rows("SELECT * FROM shop_cart_items"), [])
        self.post("/catalog/cart/add/8", quantity="1")
        again = self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(first.location, again.location)
        self.assertEqual(len(self.rows("SELECT id FROM shop_orders")), 1)
        self.assertEqual(self.rows("SELECT product_id FROM shop_cart_items"), [(8,)])
        self.assertEqual(self.rows(
            "SELECT previous_status, status, actor FROM shop_order_status_events"
        ), [(None, "PENDING_REVIEW", "WEBSITE")])
        self.assertIn(b"Order total: MXN $25.00", self.client.get(first.location).data)
        self.assertEqual(self.make_client("2").get(first.location).status_code, 404)

    def test_checkout_rolls_back_if_status_history_cannot_be_recorded(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        self.execute("""
            CREATE TRIGGER fail_status BEFORE INSERT ON shop_order_status_events
            BEGIN SELECT RAISE(ABORT, 'history failure'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(1,)])

    def test_checkout_records_contact_comments_and_order_details(self):
        self.post("/catalog/cart/add/7", quantity="2")
        self.post("/catalog/cart/add/8", quantity="1")
        checkout = self.client.get("/catalog/checkout")
        for expected in (
            b"Pat", b"+525512345678", b"Print", b"Pin", b"2", b"12.50",
            b"28.25", b"name=\"comments\"", b"does not guarantee acceptance",
            b"confirmed delivery date",
        ):
            self.assertIn(expected, checkout.data)
        token = re.search(rb'name="checkout_token" value="([^"]+)"', checkout.data).group(1).decode()
        response = self.post("/catalog/checkout", checkout_token=token, comments="Please call first")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows(
            "SELECT customer_id, customer_name, customer_phone, comments, status, source, created_at "
            "FROM shop_orders"
        )[0][:6], (1, "Pat", "+525512345678", "Please call first", "PENDING_REVIEW", "WEBSITE"))
        self.assertIsNotNone(self.rows("SELECT created_at FROM shop_orders")[0][0])
        self.assertEqual(self.rows(
            "SELECT name, quantity, unit_price FROM shop_order_items ORDER BY product_id"
        ), [("Print", 2, "12.50"), ("Pin", 1, "3.25")])
        self.execute("UPDATE shop_customers SET name='New name', phone='+12025550123' WHERE id=1")
        order = self.client.get(response.location)
        for expected in (
            b"ORD-00000001", b"Pat", b"+525512345678", b"Please call first",
            b"Status: pending review", b"does not guarantee acceptance", b"confirmed delivery date",
        ):
            self.assertIn(expected, order.data)
        self.assertNotIn(b"New name", order.data)
        retry = self.post("/catalog/checkout", checkout_token=token, comments="Different")
        self.assertEqual(retry.location, response.location)
        self.assertEqual(self.rows("SELECT comments FROM shop_orders"), [("Please call first",)])

    def test_contact_change_requires_new_review(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        self.execute("UPDATE shop_customers SET phone='+12025550123' WHERE id=1")
        response = self.post("/catalog/checkout", checkout_token=token, comments="Call me")
        self.assertEqual(response.status_code, 409)
        self.assertIn(b"Contact information", response.data)
        self.assertIn(b"Call me", response.data)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(1,)])
        token = re.search(rb'name="checkout_token" value="([^"]+)"', response.data).group(1).decode()
        self.post("/catalog/checkout", checkout_token=token, comments="Call me")
        self.assertEqual(self.rows("SELECT customer_phone, comments FROM shop_orders"), [("+12025550123", "Call me")])

    def test_oversized_comments_are_rejected_without_clearing_cart(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        response = self.post("/catalog/checkout", checkout_token=token, comments="\u00e9" * 32768)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"65535 bytes", response.data)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(1,)])

    def test_checkout_rejects_newly_unavailable_product_and_currency_changes(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        self.execute("UPDATE catalog_products SET available=0 WHERE id=7")
        self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(1,)])
        self.execute("UPDATE catalog_products SET available=1 WHERE id=7")
        app.config["CATALOG_CURRENCY"] = "USD"
        self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertIn(b"USD $12.50", self.review()[0].data)

    def test_order_keeps_prices_and_names_after_catalog_changes(self):
        self.post("/catalog/cart/add/7", quantity="2")
        self.post("/catalog/cart/add/8", quantity="1")
        _, token = self.review()
        response = self.post("/catalog/checkout", checkout_token=token)
        self.execute("UPDATE catalog_products SET name='Changed', price='99.00' WHERE id=7")
        order = self.client.get(response.location)
        self.assertIn(b"Print", order.data)
        self.assertIn(b"MXN $12.50", order.data)
        self.assertIn(b"Order total: MXN $28.25", order.data)
        self.assertNotIn(b"Changed", order.data)

    def test_simultaneous_checkout_creates_one_order(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        clients = [self.make_client(), self.make_client()]
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda client: self.post("/catalog/checkout", client=client, checkout_token=token),
                clients,
            ))
        self.assertEqual(responses[0].location, responses[1].location)
        self.assertEqual(len(self.rows("SELECT id FROM shop_orders")), 1)

    def test_stale_or_invalid_confirmation_cannot_order_changed_cart(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        self.post("/catalog/cart/update/7", quantity="2")
        self.post("/catalog/checkout", checkout_token=token)
        self.assertEqual(self.rows("SELECT * FROM shop_orders"), [])
        self.assertEqual(self.post("/catalog/checkout", checkout_token="invalid").status_code, 400)
        self.assertIn(b"Your cart is empty", self.make_client("bad").get("/catalog/cart").data)

    def test_guest_cart_survives_login_and_merges_once_at_checkout(self):
        guest = self.make_client("bad")
        self.post("/catalog/cart/add/7", client=guest, quantity="2")
        self.post("/catalog/cart/add/8", client=guest, quantity="1")
        self.post("/catalog/cart/update/8", client=guest, quantity="3")
        self.post("/catalog/cart/add/7", quantity="1")
        self.assertIn(b"Subtotal: $25.00", guest.get("/catalog/cart").data)
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(1,)])
        self.assertEqual(guest.get("/catalog/checkout").location, "/catalog/login")
        with patch("customers.authenticate", return_value="1"):
            response = self.post("/catalog/login", client=guest, phone="5512345678", pin="1234")
        self.assertEqual(response.location, "/catalog/checkout")
        review = guest.get(response.location)
        self.assertIn(b"Order total: MXN $47.25", review.data)
        self.assertEqual(self.rows("SELECT product_id, quantity FROM shop_cart_items ORDER BY product_id"), [(7, 3), (8, 3)])
        self.assertEqual(self.rows("SELECT * FROM shop_guest_cart_items"), [])
        self.assertIn(b"Order total: MXN $47.25", guest.get("/catalog/checkout").data)
        token = re.search(rb'name="checkout_token" value="([^"]+)"', review.data).group(1).decode()
        response = self.post("/catalog/checkout", client=guest, checkout_token=token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rows("SELECT customer_id FROM shop_orders"), [(1,)])

    def test_guest_merge_overflow_preserves_both_carts_and_can_be_corrected(self):
        guest = self.make_client("bad")
        self.post("/catalog/cart/add/7", client=guest, quantity="2")
        self.post("/catalog/cart/add/7", quantity="4294967294")
        guest.set_cookie("customer_session", "1")
        response = guest.get("/catalog/cart")
        self.assertIn(b"combined quantity exceeds", response.data)
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(4294967294,)])
        self.assertEqual(self.rows("SELECT quantity FROM shop_guest_cart_items"), [(2,)])
        self.post("/catalog/cart/update/7", client=guest, quantity="1")
        self.assertEqual(self.rows("SELECT quantity FROM shop_guest_cart_items"), [(1,)])
        self.assertIn(b"53687091187.50", guest.get("/catalog/cart").data)
        self.assertEqual(self.rows("SELECT quantity FROM shop_cart_items"), [(4294967295,)])

    def test_guest_carts_are_isolated_and_merge_is_atomic(self):
        guest = self.make_client("bad")
        other = self.make_client("bad")
        response = self.post("/catalog/cart/add/7", client=guest, quantity="2")
        self.assertEqual(response.location, "/catalog/#collection")
        self.assertIn(b"Your cart is empty", other.get("/catalog/cart").data)
        self.post("/catalog/cart/add/8", client=guest, quantity="1")
        self.execute("""
            CREATE TRIGGER fail_merge BEFORE INSERT ON shop_cart_items
            WHEN NEW.product_id=8
            BEGIN SELECT RAISE(ABORT, 'merge failure'); END
        """)
        guest.set_cookie("customer_session", "1")
        with self.assertRaises(sqlite3.IntegrityError):
            guest.get("/catalog/cart")
        self.assertEqual(self.rows("SELECT * FROM shop_cart_items"), [])
        self.assertEqual(len(self.rows("SELECT * FROM shop_guest_cart_items")), 2)
        self.execute("DROP TRIGGER fail_merge")
        self.assertEqual(guest.post("/catalog/cart/clear").status_code, 400)
        self.assertEqual(len(self.rows("SELECT * FROM shop_guest_cart_items")), 2)
        self.assertIn(b"Print", guest.get("/catalog/cart").data)
        self.assertEqual(len(self.rows("SELECT * FROM shop_cart_items")), 2)

    def test_registration_during_guest_checkout_returns_to_checkout_after_login(self):
        guest = self.make_client("bad")
        self.post("/catalog/cart/add/7", client=guest, quantity="1")
        guest.get("/catalog/checkout")
        with patch("customers.register_customer", return_value=True):
            response = self.post(
                "/catalog/register", client=guest, name="Pat", phone="5512345678", pin="1234",
            )
        self.assertEqual(response.location, "/catalog/login")
        with patch("customers.authenticate", return_value="1"):
            response = self.post("/catalog/login", client=guest, phone="5512345678", pin="1234")
        self.assertEqual(response.location, "/catalog/checkout")
        self.assertIn(b"Print", guest.get(response.location).data)

    def test_order_history_only_lists_visible_owned_non_drafts(self):
        self.post("/catalog/cart/add/7", quantity="1")
        _, token = self.review()
        self.post("/catalog/checkout", checkout_token=token)
        self.execute("INSERT INTO shop_orders (id, customer_id, status, customer_visible) VALUES (2, 1, 'DRAFT', 1)")
        self.execute("INSERT INTO shop_orders (id, customer_id, status, customer_visible) VALUES (3, 1, 'CANCELLED', 0)")
        self.execute("INSERT INTO shop_orders (id, customer_id, status, customer_visible) VALUES (4, 2, 'CONFIRMED', 1)")
        history = self.client.get("/catalog/orders")
        self.assertIn(b"ORD-00000001", history.data)
        for number in (b"ORD-00000002", b"ORD-00000003", b"ORD-00000004"):
            self.assertNotIn(number, history.data)
        self.assertEqual(self.client.get("/catalog/orders/3").status_code, 404)
        self.assertEqual(self.client.get("/catalog/orders/4").status_code, 404)
        self.assertEqual(self.make_client("bad").get("/catalog/orders").status_code, 302)


if __name__ == "__main__":
    unittest.main()
