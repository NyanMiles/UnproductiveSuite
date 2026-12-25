from functools import wraps

from flask import (
    Blueprint, abort, current_app, flash, g, make_response, redirect, render_template,
    request, session, url_for,
)
from pymysql.err import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from catalog import admin_required, check_csrf, database
from customer_data import (
    authenticate, digest, get_session_customer, normalize_phone, register_customer,
    revoke_session, validate_name, validate_pin,
)


customers_bp = Blueprint("customers", __name__, url_prefix="/catalog")
COOKIE_NAME = "customer_session"


@customers_bp.before_request
def require_session_config():
    if not current_app.secret_key:
        abort(503, description="Customer accounts are not configured.")


@customers_bp.after_request
def prevent_account_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def customer_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        g.customer = get_session_customer(request.cookies.get(COOKIE_NAME))
        if not g.customer:
            return redirect(url_for("customers.login"))
        return view(*args, **kwargs)
    return wrapped


def client_address():
    return request.remote_addr or "unknown"


@customers_bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        check_csrf()
        try:
            name = validate_name(request.form.get("name", ""))
            phone = normalize_phone(request.form.get("phone", ""))
            pin = validate_pin(request.form.get("pin", ""))
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            if not register_customer(name, phone, pin, client_address()):
                flash("Too many registration attempts. Please try again later.", "error")
                return render_template("customer_auth.html", registration=True), 429
            flash("If registration can be completed, you can now sign in.", "success")
            return redirect(url_for("customers.login"))
    return render_template("customer_auth.html", registration=True)


@customers_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        check_csrf()
        try:
            phone = normalize_phone(request.form.get("phone", ""))
            pin = validate_pin(request.form.get("pin", ""))
        except ValueError:
            flash("Unable to sign in. Check your details or try again later.", "error")
        else:
            days = current_app.config["CUSTOMER_SESSION_DAYS"]
            token = authenticate(phone, pin, request.cookies.get(COOKIE_NAME), days)
            if token:
                destination = "cart.review_checkout" if session.pop("checkout_after_login", False) else "customers.profile"
                response = make_response(redirect(url_for(destination)))
                response.set_cookie(
                    COOKIE_NAME, token, max_age=days * 86400, httponly=True,
                    secure=current_app.config["SESSION_COOKIE_SECURE"], samesite="Lax",
                )
                return response
            flash("Unable to sign in. Check your details or try again later.", "error")
    return render_template("customer_auth.html", registration=False)


@customers_bp.post("/logout")
@customer_required
def logout():
    check_csrf()
    revoke_session(request.cookies.get(COOKIE_NAME))
    response = make_response(redirect(url_for("catalog.index")))
    response.delete_cookie(
        COOKIE_NAME, httponly=True, secure=current_app.config["SESSION_COOKIE_SECURE"], samesite="Lax",
    )
    return response


@customers_bp.route("/account", methods=["GET", "POST"])
@customer_required
def profile():
    if request.method == "POST":
        check_csrf()
        try:
            name = validate_name(request.form.get("name", ""))
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            with database() as db:
                db.cursor.execute(
                    "UPDATE shop_customers SET name=%s, updated_at=UTC_TIMESTAMP() WHERE id=%s",
                    (name, g.customer["id"]),
                )
                db.connection.commit()
            flash("Profile updated.", "success")
            return redirect(url_for("customers.profile"))
    return render_template("customer_profile.html", customer=g.customer)


@customers_bp.post("/account/pin")
@customer_required
def change_pin():
    check_csrf()
    try:
        current_pin = validate_pin(request.form.get("current_pin", ""))
        new_pin = validate_pin(request.form.get("new_pin", ""))
        if new_pin != request.form.get("confirm_pin", ""):
            raise ValueError("New PINs do not match.")
        with database() as db:
            db.cursor.execute(
                "SELECT pin_hash, login_enabled FROM shop_customers WHERE id=%s FOR UPDATE",
                (g.customer["id"],),
            )
            customer = db.cursor.fetchone()
            if not customer or not customer["login_enabled"] or not customer["pin_hash"] or not check_password_hash(
                customer["pin_hash"], current_pin
            ):
                raise ValueError("Current PIN is incorrect.")
            db.cursor.execute(
                "SELECT token_hash FROM shop_customer_sessions WHERE customer_id=%s AND token_hash=%s "
                "AND expires_at>UTC_TIMESTAMP() FOR UPDATE",
                (g.customer["id"], digest(request.cookies[COOKIE_NAME])),
            )
            if not db.cursor.fetchone():
                abort(403, description="Your session has expired. Sign in again.")
            db.cursor.execute(
                "UPDATE shop_customers SET pin_hash=%s, updated_at=UTC_TIMESTAMP() WHERE id=%s",
                (generate_password_hash(new_pin, method="scrypt"), g.customer["id"]),
            )
            db.cursor.execute(
                "DELETE FROM shop_customer_sessions WHERE customer_id=%s AND token_hash<>%s",
                (g.customer["id"], digest(request.cookies[COOKIE_NAME])),
            )
            db.cursor.execute(
                "INSERT INTO shop_customer_access_events (customer_id, action, created_at) "
                "VALUES (%s, %s, UTC_TIMESTAMP())", (g.customer["id"], "pin_change"),
            )
            db.connection.commit()
    except ValueError as exc:
        flash(str(exc), "error")
    else:
        flash("PIN updated. Other sessions have been signed out.", "success")
    return redirect(url_for("customers.profile"))


@customers_bp.route("/admin/customers", methods=["GET", "POST"])
@admin_required
def admin_customers():
    if request.method == "POST":
        check_csrf()
        try:
            name = validate_name(request.form.get("name", ""))
            raw_phone = request.form.get("phone", "").strip()
            phone = normalize_phone(raw_phone) if raw_phone else None
            with database() as db:
                db.cursor.execute(
                    "INSERT INTO shop_customers (name, phone, created_at, updated_at) "
                    "VALUES (%s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP())", (name, phone),
                )
                db.connection.commit()
        except ValueError as exc:
            flash(str(exc), "error")
        except IntegrityError as exc:
            if not exc.args or exc.args[0] != 1062:
                raise
            flash("That phone number is already on a customer record. Review the existing record.", "error")
        else:
            flash("Customer created without login access.", "success")
            return redirect(url_for("customers.admin_customers"))
    query = request.args.get("q", "").strip()
    with database() as db:
        db.cursor.execute(
            "SELECT id, name, phone, login_enabled FROM shop_customers "
            "WHERE name LIKE %s OR phone LIKE %s ORDER BY name, id LIMIT 200",
            ("%" + query + "%", "%" + query + "%"),
        )
        customers = db.cursor.fetchall()
    return render_template("customer_admin.html", customers=customers, query=query)


@customers_bp.route("/admin/customers/<int:customer_id>", methods=["GET", "POST"])
@admin_required
def admin_customer(customer_id):
    with database() as db:
        db.cursor.execute(
            "SELECT id, name, phone, login_enabled FROM shop_customers WHERE id=%s"
            + (" FOR UPDATE" if request.method == "POST" else ""), (customer_id,),
        )
        customer = db.cursor.fetchone()
        if not customer:
            abort(404)
        if request.method == "POST":
            check_csrf()
            try:
                name = validate_name(request.form.get("name", ""))
                raw_phone = request.form.get("phone", "").strip()
                phone = normalize_phone(raw_phone) if raw_phone else None
                action = request.form.get("access", "keep")
                if action not in ("keep", "enable", "disable"):
                    abort(400)
                pin = validate_pin(request.form.get("pin", "")) if action == "enable" else None
                if action == "enable" and not phone:
                    raise ValueError("A phone number is required to enable login.")
                if (action == "enable" or phone != customer["phone"]) and not request.form.get("identity_confirmed"):
                    raise ValueError("Confirm the customer's identity before changing login access or phone.")
                if action == "keep" and customer["login_enabled"] and not phone:
                    raise ValueError("Disable login before removing the phone number.")
                pin_hash = generate_password_hash(pin, method="scrypt") if pin else None
                db.cursor.execute(
                    "UPDATE shop_customers SET name=%s, phone=%s, "
                    "pin_hash=CASE WHEN %s='enable' THEN %s ELSE pin_hash END, "
                    "login_enabled=CASE WHEN %s='enable' THEN TRUE WHEN %s='disable' THEN FALSE "
                    "ELSE login_enabled END, updated_at=UTC_TIMESTAMP() WHERE id=%s",
                    (name, phone, action, pin_hash, action, action, customer_id),
                )
                if action != "keep" or phone != customer["phone"]:
                    db.cursor.execute("DELETE FROM shop_customer_sessions WHERE customer_id=%s", (customer_id,))
                    event = "phone_change" if action == "keep" else action
                    db.cursor.execute(
                        "INSERT INTO shop_customer_access_events (customer_id, action, created_at) "
                        "VALUES (%s, %s, UTC_TIMESTAMP())", (customer_id, event),
                    )
                db.connection.commit()
            except ValueError as exc:
                flash(str(exc), "error")
            except IntegrityError as exc:
                if not exc.args or exc.args[0] != 1062:
                    raise
                flash("That phone number is already on another record.", "error")
            else:
                flash("Customer updated.", "success")
                return redirect(url_for("customers.admin_customer", customer_id=customer_id))
    return render_template("customer_admin_edit.html", customer=customer)
