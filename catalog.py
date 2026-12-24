import hmac
import secrets
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urlparse

import click
from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template, request,
    session, url_for,
)

from database import MySQLDatabase


catalog_bp = Blueprint("catalog", __name__, url_prefix="/catalog")


@contextmanager
def database():
    db = MySQLDatabase()
    try:
        db.connect(as_dict=True)
        yield db
    finally:
        db.close_connection()


@click.command("init-catalog")
def init_catalog():
    """Create the catalog table in the configured MySQL database."""
    with database() as db:
        db.cursor.execute("""
            CREATE TABLE IF NOT EXISTS catalog_products (
                id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(150) NOT NULL,
                category VARCHAR(100) NOT NULL,
                description TEXT NOT NULL,
                price DECIMAL(10, 2) NOT NULL,
                image_url VARCHAR(2048) NOT NULL,
                available BOOLEAN NOT NULL DEFAULT TRUE
            ) CHARACTER SET utf8mb4
        """)
        db.connection.commit()
    click.echo("Catalog table is ready.")


def get_products():
    with database() as db:
        db.cursor.execute(
            "SELECT id, name, category, description, price, image_url, available "
            "FROM catalog_products ORDER BY category, name, id"
        )
        return db.cursor.fetchall()


def get_product(product_id):
    with database() as db:
        db.cursor.execute(
            "SELECT id, name, category, description, price, image_url, available "
            "FROM catalog_products WHERE id = %s", (product_id,)
        )
        return db.cursor.fetchone()


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        require_admin_config()
        if not session.get("catalog_admin"):
            return redirect(url_for("catalog.login"))
        return view(*args, **kwargs)
    return wrapped


def require_admin_config():
    if not current_app.secret_key or not current_app.config["CATALOG_ADMIN_PASSWORD"]:
        abort(503, description="Catalog admin is not configured.")


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


@catalog_bp.app_context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token}


def check_csrf():
    token = session.get("csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not token or not hmac.compare_digest(token.encode("utf-8"), submitted.encode("utf-8")):
        abort(400, description="Invalid form token. Refresh the page and try again.")


def product_from_form():
    name = request.form.get("name", "").strip()
    category = request.form.get("category", "").strip()
    description = request.form.get("description", "").strip()
    image_url = request.form.get("image_url", "").strip()
    raw_price = request.form.get("price", "").strip()
    product = {
        "name": name, "category": category, "description": description,
        "price": raw_price, "image_url": image_url,
        "available": "available" in request.form,
    }
    if not name or len(name) > 150 or not category or len(category) > 100:
        return product, "Name and category are required (150 and 100 characters maximum)."
    if len(description.encode("utf-8")) > 65535:
        return product, "Description is too long."
    if image_url:
        try:
            parsed_url = urlparse(image_url)
            if len(image_url) > 2048 or parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
                raise ValueError
        except ValueError:
            return product, "Image URL must be a valid HTTP or HTTPS URL."
    try:
        price = Decimal(raw_price)
        if not price.is_finite() or price < 0 or price > Decimal("99999999.99") or price.as_tuple().exponent < -2:
            raise InvalidOperation
    except InvalidOperation:
        return product, "Enter a price between 0 and 99999999.99 with at most two decimal places."
    product["price"] = price
    return product, None


@catalog_bp.get("/")
def index():
    products = get_products()
    categories = sorted({product["category"] for product in products}, key=str.casefold)
    selected = request.args.get("category", "")
    if selected:
        products = [product for product in products if product["category"] == selected]
    return render_template(
        "catalog.html", products=products, categories=categories, selected=selected,
        currency=current_app.config["CATALOG_CURRENCY"],
    )


@catalog_bp.route("/admin/login", methods=["GET", "POST"])
def login():
    require_admin_config()
    if request.method == "POST":
        check_csrf()
        password = request.form.get("password", "")
        if hmac.compare_digest(password.encode("utf-8"), current_app.config["CATALOG_ADMIN_PASSWORD"].encode("utf-8")):
            session.clear()
            session["catalog_admin"] = True
            return redirect(url_for("catalog.admin"))
        flash("Incorrect password.", "error")
    return render_template("catalog_login.html")


@catalog_bp.post("/admin/logout")
@admin_required
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("catalog.login"))


@catalog_bp.get("/admin")
@admin_required
def admin():
    return render_template("catalog_admin.html", products=get_products())


@catalog_bp.route("/admin/new", methods=["GET", "POST"])
@catalog_bp.route("/admin/<int:product_id>/edit", methods=["GET", "POST"])
@admin_required
def edit(product_id=None):
    product = get_product(product_id) if product_id is not None else {"available": True}
    if product is None:
        abort(404)
    if request.method == "POST":
        check_csrf()
        product, error = product_from_form()
        if error:
            flash(error, "error")
        else:
            values = (
                product["name"], product["category"], product["description"],
                product["price"], product["image_url"], product["available"],
            )
            with database() as db:
                if product_id is None:
                    db.cursor.execute(
                        "INSERT INTO catalog_products (name, category, description, price, image_url, available) "
                        "VALUES (%s, %s, %s, %s, %s, %s)", values,
                    )
                else:
                    db.cursor.execute(
                        "UPDATE catalog_products SET name=%s, category=%s, description=%s, "
                        "price=%s, image_url=%s, available=%s WHERE id=%s", values + (product_id,),
                    )
                db.connection.commit()
            flash("Product saved.", "success")
            return redirect(url_for("catalog.admin"))
    return render_template("catalog_edit.html", product=product, product_id=product_id)


@catalog_bp.post("/admin/<int:product_id>/delete")
@admin_required
def delete(product_id):
    check_csrf()
    with database() as db:
        db.cursor.execute("DELETE FROM catalog_products WHERE id = %s", (product_id,))
        db.connection.commit()
        if not db.cursor.rowcount:
            abort(404)
    flash("Product deleted.", "success")
    return redirect(url_for("catalog.admin"))
