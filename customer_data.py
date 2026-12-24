import hashlib
import re
import secrets
from datetime import datetime, timedelta

import click
from pymysql.err import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from catalog import database


PHONE_CHARS = re.compile(r"^\+?[0-9 ()-]+$")
PIN = re.compile(r"^[0-9]{4}$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
DUMMY_PIN_HASH = generate_password_hash("0000", method="scrypt")


def normalize_phone(value):
    value = value.strip()
    if len(value) > 40 or not PHONE_CHARS.fullmatch(value):
        raise ValueError("Enter a valid phone number.")
    digits = re.sub(r"[^0-9]", "", value)
    if not value.startswith("+"):
        if len(digits) != 10:
            raise ValueError("Use a 10-digit Mexican number or an international number beginning with +.")
        digits = "52" + digits
    if not 8 <= len(digits) <= 15 or digits.startswith("0"):
        raise ValueError("Enter a valid international phone number.")
    return "+" + digits


def validate_name(value):
    value = value.strip()
    if not value or len(value) > 150:
        raise ValueError("Enter a name of at most 150 characters.")
    return value


def validate_pin(value):
    if not PIN.fullmatch(value):
        raise ValueError("PIN must contain exactly four digits.")
    return value


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@click.command("init-customers")
def init_customers():
    """Create the customer tables without modifying existing catalog data."""
    with database() as db:
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_schema_migrations (
                version INT UNSIGNED NOT NULL PRIMARY KEY,
                applied_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_customers (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(150) NOT NULL,
                phone VARCHAR(16) NULL UNIQUE,
                pin_hash VARCHAR(255) NULL,
                login_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_customer_sessions (
                token_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
                customer_id BIGINT UNSIGNED NOT NULL,
                expires_at DATETIME NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES shop_customers(id) ON DELETE CASCADE,
                INDEX (customer_id),
                INDEX (expires_at)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_auth_limits (
                limit_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL PRIMARY KEY,
                attempts INT UNSIGNED NOT NULL DEFAULT 0,
                window_started DATETIME NOT NULL,
                blocked_until DATETIME NULL
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS shop_customer_access_events (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                customer_id BIGINT UNSIGNED NOT NULL,
                action VARCHAR(40) NOT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES shop_customers(id),
                INDEX (customer_id, created_at)
            ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4
        """)
        db.cursor.execute(
            "INSERT INTO shop_schema_migrations (version, applied_at) VALUES (1, UTC_TIMESTAMP()) "
            "ON DUPLICATE KEY UPDATE version=VALUES(version)"
        )
        db.connection.commit()
    click.echo("Customer tables are ready.")


def _lock_limit(cursor, key, now, window):
    key = digest(key)
    cursor.execute(
        "INSERT INTO shop_auth_limits (limit_key, attempts, window_started) VALUES (%s, 0, %s) "
        "ON DUPLICATE KEY UPDATE limit_key=VALUES(limit_key)", (key, now),
    )
    cursor.execute(
        "SELECT attempts, window_started, blocked_until FROM shop_auth_limits WHERE limit_key=%s FOR UPDATE",
        (key,),
    )
    state = cursor.fetchone()
    if now - state["window_started"] >= window and (
        not state["blocked_until"] or now >= state["blocked_until"]
    ):
        state = {"attempts": 0, "window_started": now, "blocked_until": None}
    return key, state


def _save_limit(cursor, key, state):
    cursor.execute(
        "UPDATE shop_auth_limits SET attempts=%s, window_started=%s, blocked_until=%s WHERE limit_key=%s",
        (state["attempts"], state["window_started"], state["blocked_until"], key),
    )


def register_customer(name, phone, pin, address):
    now = datetime.utcnow()
    with database() as db:
        key, limit = _lock_limit(db.cursor, "register-ip:" + address, now, timedelta(hours=1))
        if limit["attempts"] >= 10:
            db.connection.commit()
            return False
        limit["attempts"] += 1
        _save_limit(db.cursor, key, limit)
        pin_hash = generate_password_hash(pin, method="scrypt")
        try:
            db.cursor.execute(
                "INSERT INTO shop_customers (name, phone, pin_hash, login_enabled, created_at, updated_at) "
                "VALUES (%s, %s, %s, TRUE, %s, %s)", (name, phone, pin_hash, now, now),
            )
        except IntegrityError as exc:
            if not exc.args or exc.args[0] != 1062:
                raise
        db.connection.commit()
        return True


def authenticate(phone, pin, address, old_token, session_days):
    now = datetime.utcnow()
    with database() as db:
        # Acquire locks in the same order for every login.
        ip_key, ip = _lock_limit(db.cursor, "login-ip:" + address, now, timedelta(minutes=15))
        if ip["attempts"] >= 30:
            db.connection.commit()
            return None
        ip["attempts"] += 1
        _save_limit(db.cursor, ip_key, ip)
        phone_key, account = _lock_limit(db.cursor, "login-phone:" + phone, now, timedelta(minutes=15))
        if account["blocked_until"] and now < account["blocked_until"]:
            db.connection.commit()
            return None
        db.cursor.execute(
            "SELECT id, pin_hash, login_enabled FROM shop_customers WHERE phone=%s", (phone,),
        )
        customer = db.cursor.fetchone()
        pin_hash = customer["pin_hash"] if customer and customer["pin_hash"] else DUMMY_PIN_HASH
        valid = check_password_hash(pin_hash, pin)
        if not customer or not customer["login_enabled"] or not valid:
            account["attempts"] += 1
            delay = 900 if account["attempts"] >= 5 else 2 ** (account["attempts"] - 1)
            account["blocked_until"] = now + timedelta(seconds=delay)
            _save_limit(db.cursor, phone_key, account)
            db.connection.commit()
            return None
        account.update(attempts=0, window_started=now, blocked_until=None)
        _save_limit(db.cursor, phone_key, account)
        if old_token and TOKEN.fullmatch(old_token):
            db.cursor.execute("DELETE FROM shop_customer_sessions WHERE token_hash=%s", (digest(old_token),))
        token = secrets.token_urlsafe(32)
        db.cursor.execute(
            "INSERT INTO shop_customer_sessions (token_hash, customer_id, expires_at) VALUES (%s, %s, %s)",
            (digest(token), customer["id"], now + timedelta(days=session_days)),
        )
        db.connection.commit()
        return token


def get_session_customer(token):
    if not token or not TOKEN.fullmatch(token):
        return None
    with database() as db:
        db.cursor.execute(
            "SELECT c.id, c.name, c.phone FROM shop_customer_sessions s "
            "JOIN shop_customers c ON c.id=s.customer_id "
            "WHERE s.token_hash=%s AND s.expires_at>%s AND c.login_enabled=TRUE",
            (digest(token), datetime.utcnow()),
        )
        return db.cursor.fetchone()


def revoke_session(token):
    if token and TOKEN.fullmatch(token):
        with database() as db:
            db.cursor.execute("DELETE FROM shop_customer_sessions WHERE token_hash=%s", (digest(token),))
            db.connection.commit()
