import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from werkzeug.security import check_password_hash, generate_password_hash

from customer_data import authenticate, digest, normalize_phone, register_customer, validate_pin
from flask_app import app


class AuthCursor:
    def __init__(self, customers):
        self.customers = customers
        self.limits = {}
        self.sessions = {}
        self.result = None

    def execute(self, query, values):
        if query.startswith("INSERT INTO shop_auth_limits"):
            key, now = values
            self.limits.setdefault(key, {
                "attempts": 0, "window_started": now, "blocked_until": None,
            })
        elif query.startswith("SELECT attempts"):
            self.result = dict(self.limits[values[0]])
        elif query.startswith("UPDATE shop_auth_limits"):
            attempts, started, blocked, key = values
            self.limits[key] = {
                "attempts": attempts, "window_started": started, "blocked_until": blocked,
            }
        elif query.startswith("SELECT id, pin_hash"):
            self.result = self.customers.get(values[0])
        elif query.startswith("DELETE FROM shop_customer_sessions"):
            self.sessions.pop(values[0], None)
        elif query.startswith("INSERT INTO shop_customer_sessions"):
            self.sessions[values[0]] = values[1:]
        else:
            raise AssertionError(query)

    def fetchone(self):
        return self.result


class CustomerTests(unittest.TestCase):
    def setUp(self):
        app.config.update(
            TESTING=True, SECRET_KEY="test-secret", CATALOG_ADMIN_PASSWORD="test-password",
            CUSTOMER_SESSION_DAYS=30, SESSION_COOKIE_SECURE=True,
        )
        self.client = app.test_client()

    def token(self):
        with self.client.session_transaction() as state:
            return state["csrf_token"]

    def test_phone_and_pin_validation(self):
        self.assertEqual(normalize_phone("55 1234-5678"), "+525512345678")
        self.assertEqual(normalize_phone("+52 (55) 1234-5678"), "+525512345678")
        self.assertEqual(normalize_phone("+1 212 555 1234"), "+12125551234")
        for value in ("123", "005512345678", "+52abc5512345678"):
            with self.assertRaises(ValueError):
                normalize_phone(value)
        for pin in ("123", "12345", "１２３４", "12 4"):
            with self.assertRaises(ValueError):
                validate_pin(pin)

    def test_authentication_succeeds_after_failures_and_rotates_tokens(self):
        customer = {
            "id": 4, "pin_hash": generate_password_hash("1234", method="scrypt"),
            "login_enabled": True,
        }
        db = MagicMock()
        db.cursor = AuthCursor({"+525512345678": customer})
        old = "a" * 43
        db.cursor.sessions[digest(old)] = (4, datetime(2030, 1, 1))

        @contextmanager
        def fake_database():
            yield db

        now = datetime(2026, 1, 1)
        with patch("customer_data.database", fake_database), patch("customer_data.datetime") as clock:
            clock.utcnow.return_value = now
            for _ in range(6):
                self.assertIsNone(authenticate("+525512345678", "9999", old, 30))
            token = authenticate("+525512345678", "1234", old, 30)
        self.assertIsNotNone(token)
        self.assertNotIn(digest(old), db.cursor.sessions)
        self.assertIn(digest(token), db.cursor.sessions)
        self.assertNotIn(token, db.cursor.sessions)
        self.assertEqual(db.cursor.sessions[digest(token)][0], 4)

    def test_existing_login_limits_do_not_prevent_authentication(self):
        customer = {
            "id": 4, "pin_hash": generate_password_hash("1234", method="scrypt"),
            "login_enabled": True,
        }
        db = MagicMock()
        db.cursor = AuthCursor({"+525512345678": customer})
        now = datetime(2026, 1, 1)
        for key in ("login-ip:ip", "login-phone:+525512345678"):
            db.cursor.limits[digest(key)] = {
                "attempts": 30, "window_started": now, "blocked_until": now + timedelta(minutes=15),
            }
        original_limits = dict(db.cursor.limits)

        @contextmanager
        def fake_database():
            yield db

        with patch("customer_data.database", fake_database), patch("customer_data.datetime") as clock:
            clock.utcnow.return_value = now
            token = authenticate("+525512345678", "1234", None, 30)
        self.assertIsNotNone(token)
        self.assertEqual(db.cursor.limits, original_limits)

    def test_disabled_or_missing_customer_cannot_authenticate(self):
        db = MagicMock()
        db.cursor = AuthCursor({"+525512345678": {
            "id": 4, "pin_hash": generate_password_hash("1234", method="scrypt"),
            "login_enabled": False,
        }})

        @contextmanager
        def fake_database():
            yield db

        with patch("customer_data.database", fake_database):
            self.assertIsNone(authenticate("+525512345678", "1234", None, 30))
            self.assertIsNone(authenticate("+525512345679", "1234", None, 30))
        self.assertEqual(db.cursor.sessions, {})

    def test_registration_is_generic_and_csrf_protected(self):
        self.client.get("/catalog/register")
        data = {"csrf_token": self.token(), "name": "Pat", "phone": "5512345678", "pin": "1234"}
        with patch("customers.register_customer") as register:
            response = self.client.post("/catalog/register", data=data)
            self.assertEqual(response.status_code, 302)
            register.assert_called_once_with("Pat", "+525512345678", "1234", "127.0.0.1")
            self.assertEqual(self.client.post("/catalog/register", data={}).status_code, 400)

    def test_registration_rate_limit_is_reported(self):
        self.client.get("/catalog/register")
        with patch("customers.register_customer", return_value=False):
            response = self.client.post("/catalog/register", data={
                "csrf_token": self.token(), "name": "Pat", "phone": "5512345678", "pin": "1234",
            })
        self.assertEqual(response.status_code, 429)
        self.assertIn(b"Too many registration attempts", response.data)

    def test_registration_limit_remains_in_effect(self):
        db = MagicMock()
        db.cursor = AuthCursor({})
        now = datetime(2026, 1, 1)
        db.cursor.limits[digest("register-ip:ip")] = {
            "attempts": 10, "window_started": now, "blocked_until": None,
        }

        @contextmanager
        def fake_database():
            yield db

        with patch("customer_data.database", fake_database), patch("customer_data.datetime") as clock:
            clock.utcnow.return_value = now
            self.assertFalse(register_customer("Pat", "+525512345678", "1234", "ip"))

    def test_init_customers_creates_tables_without_modifying_products(self):
        db = MagicMock()
        with patch("catalog.MySQLDatabase", return_value=db):
            result = app.test_cli_runner().invoke(args=["init-customers"])
        self.assertEqual(result.exit_code, 0, result.output)
        queries = [call.args[0] for call in db.cursor.execute.call_args_list]
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS shop_customers" in query for query in queries))
        self.assertFalse(any("catalog_products" in query for query in queries))
        db.connection.commit.assert_called_once()

    def test_login_cookie_profile_and_logout(self):
        self.client.get("/catalog/login")
        token = "b" * 43
        with patch("customers.authenticate", return_value=token) as authenticate_mock:
            response = self.client.post("/catalog/login", data={
                "csrf_token": self.token(), "phone": "5512345678", "pin": "1234",
            })
        authenticate_mock.assert_called_once_with("+525512345678", "1234", None, 30)
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Max-Age=2592000", cookie)
        with patch("customers.get_session_customer", return_value={
            "id": 4, "name": "Pat", "phone": "+525512345678",
        }), patch("customers.revoke_session") as revoke:
            self.assertIn(b"Pat", self.client.get("/catalog/account").data)
            response = self.client.post("/catalog/logout", data={"csrf_token": self.token()})
            self.assertEqual(response.status_code, 302)
            revoke.assert_called_once_with(token)

    def test_customer_and_admin_authorization_are_separate(self):
        with patch("customers.get_session_customer", return_value=None):
            self.assertEqual(self.client.get("/catalog/account").status_code, 302)
        self.assertEqual(self.client.get("/catalog/admin/customers").status_code, 302)
        self.assertEqual(self.client.get("/catalog/admin/customers/1").status_code, 302)

    def test_pin_reset_requires_explicit_identity_confirmation(self):
        db = MagicMock()
        db.cursor.fetchone.return_value = {
            "id": 4, "name": "Pat", "phone": "+525512345678", "login_enabled": False,
        }

        @contextmanager
        def fake_database():
            yield db

        with self.client.session_transaction() as state:
            state["catalog_admin"] = True
            state["csrf_token"] = "test-token"
        form = {
            "csrf_token": "test-token", "name": "Pat", "phone": "5512345678",
            "access": "enable", "pin": "1234",
        }
        with patch("customers.database", fake_database):
            response = self.client.post("/catalog/admin/customers/4", data=form)
            self.assertIn(b"Confirm the customer", response.data)
            db.connection.commit.assert_not_called()
            db.cursor.execute.reset_mock()
            form["identity_confirmed"] = "on"
            response = self.client.post("/catalog/admin/customers/4", data=form)
        self.assertEqual(response.status_code, 302)
        queries = [call.args[0] for call in db.cursor.execute.call_args_list]
        self.assertTrue(any(query.startswith("DELETE FROM shop_customer_sessions") for query in queries))
        self.assertTrue(any(query.startswith("INSERT INTO shop_customer_access_events") for query in queries))
        db.connection.commit.assert_called_once()

    def test_customer_changes_pin_only_with_current_pin_and_revokes_other_sessions(self):
        db = MagicMock()
        customer = {"pin_hash": generate_password_hash("1234", method="scrypt"), "login_enabled": True}

        @contextmanager
        def fake_database():
            yield db

        token = "b" * 43
        self.client.set_cookie("customer_session", token)
        with self.client.session_transaction() as state:
            state["csrf_token"] = "test-token"
        form = {"csrf_token": "test-token", "current_pin": "9999", "new_pin": "4321", "confirm_pin": "4321"}
        with patch("customers.get_session_customer", return_value={"id": 4}), patch("customers.database", fake_database):
            db.cursor.fetchone.return_value = customer
            self.client.post("/catalog/account/pin", data=form)
            db.connection.commit.assert_not_called()
            form["current_pin"] = "1234"
            form["confirm_pin"] = "4322"
            self.client.post("/catalog/account/pin", data=form)
            db.connection.commit.assert_not_called()
            form["confirm_pin"] = "4321"
            db.cursor.fetchone.side_effect = [customer, {"token_hash": digest(token)}]
            response = self.client.post("/catalog/account/pin", data=form)
            self.assertEqual(self.client.post("/catalog/account/pin").status_code, 400)
        self.assertEqual(response.status_code, 302)
        updates = [call.args for call in db.cursor.execute.call_args_list if call.args[0].startswith("UPDATE shop_customers")]
        self.assertEqual(len(updates), 1)
        self.assertTrue(check_password_hash(updates[0][1][0], "4321"))
        deletes = [call.args for call in db.cursor.execute.call_args_list if call.args[0].startswith("DELETE FROM shop_customer_sessions")]
        self.assertEqual(deletes[0][1], (4, digest(token)))
        db.connection.commit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
