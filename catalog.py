import hashlib
import hmac
import io
import os
import re
import secrets
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urlparse

import click
from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from PIL import Image, ImageOps, UnidentifiedImageError

from database import MySQLDatabase


catalog_bp = Blueprint("catalog", __name__, url_prefix="/catalog")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
IMAGE_EXTENSIONS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
IMAGE_FILENAME = re.compile(r"[0-9a-f]{32}\.(jpg|png|webp)\Z")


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
                sku VARCHAR(100) NULL,
                category VARCHAR(100) NOT NULL,
                description TEXT NOT NULL,
                price DECIMAL(10, 2) NOT NULL,
                image_url VARCHAR(2048) NOT NULL,
                available BOOLEAN NOT NULL DEFAULT TRUE
            ) ENGINE=InnoDB CHARACTER SET utf8mb4
        """)
        db.cursor.execute("SHOW COLUMNS FROM catalog_products")
        if "sku" not in {row["Field"] for row in db.cursor.fetchall()}:
            db.cursor.execute("ALTER TABLE catalog_products ADD COLUMN sku VARCHAR(100) NULL")
        db.connection.commit()
    click.echo("Catalog table is ready.")


def get_products():
    with database() as db:
        db.cursor.execute(
            "SELECT id, name, sku, category, description, price, image_url, available "
            "FROM catalog_products ORDER BY category, name, id"
        )
        return db.cursor.fetchall()


def get_product(product_id):
    with database() as db:
        db.cursor.execute(
            "SELECT id, name, sku, category, description, price, image_url, available "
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


def catalog_stylesheet_url():
    static_folder = current_app.static_folder
    if not static_folder:
        raise RuntimeError("The static folder is not configured.")
    with open(os.path.join(static_folder, "catalog.css"), "rb") as stylesheet:
        version = hashlib.sha256(stylesheet.read()).hexdigest()[:16]
    return url_for("static", filename="catalog.css", v=version)


@catalog_bp.app_context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token, "catalog_stylesheet_url": catalog_stylesheet_url}


@catalog_bp.after_request
def prevent_admin_caching(response):
    if request.path.startswith("/catalog/admin"):
        response.headers["Cache-Control"] = "no-store"
    return response


def check_csrf():
    token = session.get("csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not token or not hmac.compare_digest(token.encode("utf-8"), submitted.encode("utf-8")):
        abort(400, description="Invalid form token. Refresh the page and try again.")


def product_from_form():
    name = request.form.get("name", "").strip()
    sku = request.form.get("sku", "").strip()
    category = request.form.get("category", "").strip()
    description = request.form.get("description", "").strip()
    image_url = request.form.get("image_url", "").strip()
    raw_price = request.form.get("price", "").strip()
    product = {
        "name": name, "sku": sku, "category": category, "description": description,
        "price": raw_price, "image_url": image_url,
        "available": "available" in request.form,
    }
    if not name or len(name) > 150 or not category or len(category) > 100:
        return product, "Name and category are required (150 and 100 characters maximum)."
    if len(sku) > 100:
        return product, "SKU must be at most 100 characters."
    if len(description.encode("utf-8")) > 65535:
        return product, "Description is too long."
    if image_url:
        try:
            parsed_url = urlparse(image_url)
            local_prefix = url_for("catalog.uploaded_image", filename="")
            is_upload = image_url.startswith(local_prefix) and IMAGE_FILENAME.fullmatch(image_url[len(local_prefix):])
            if len(image_url) > 2048 or not (
                is_upload or (parsed_url.scheme in ("http", "https") and parsed_url.hostname)
            ):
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


def prepare_image(upload):
    data = upload.stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return None, None, "Image must be 5 MB or smaller."
    try:
        with Image.open(io.BytesIO(data)) as image:
            extension = IMAGE_EXTENSIONS.get(image.format)
            if not extension:
                return None, None, "Choose a JPEG, PNG, or WebP image."
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return None, None, "Image must be at most 16 megapixels."
            image.load()
            output = io.BytesIO()
            ImageOps.exif_transpose(image).save(output, format=image.format)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return None, None, "Could not read that image. Choose a valid JPEG, PNG, or WebP file."
    return output.getvalue(), extension, None


@catalog_bp.get("/images/<filename>")
def uploaded_image(filename):
    if not IMAGE_FILENAME.fullmatch(filename):
        abort(404)
    response = send_from_directory(current_app.config["CATALOG_UPLOAD_DIR"], filename)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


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
            return redirect(url_for("admin.dashboard"))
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
        if request.content_length is not None and request.content_length > MAX_IMAGE_BYTES + 1024 * 1024:
            abort(413, description="Upload is too large. Images must be 5 MB or smaller.")
        check_csrf()
        product, error = product_from_form()
        upload = request.files.get("image_file")
        image_data = extension = None
        if not error and upload and upload.filename:
            image_data, extension, error = prepare_image(upload)
        if error:
            flash(error, "error")
        else:
            if image_data is not None:
                filename = f"{secrets.token_hex(16)}.{extension}"
                upload_dir = current_app.config["CATALOG_UPLOAD_DIR"]
                os.makedirs(upload_dir, exist_ok=True)
                with open(os.path.join(upload_dir, filename), "xb") as image_file:
                    image_file.write(image_data)
                product["image_url"] = url_for("catalog.uploaded_image", filename=filename)
            values = (
                product["name"], product["category"], product["description"],
                product["price"], product["image_url"], product["available"], product["sku"] or None,
            )
            with database() as db:
                if product_id is None:
                    db.cursor.execute(
                        "INSERT INTO catalog_products (name, category, description, price, image_url, available, sku) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)", values,
                    )
                else:
                    db.cursor.execute(
                        "UPDATE catalog_products SET name=%s, category=%s, description=%s, "
                        "price=%s, image_url=%s, available=%s, sku=%s WHERE id=%s", values + (product_id,),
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
        db.cursor.execute(
            "INSERT INTO shop_stock_archived_products (product_id, name) "
            "SELECT p.id, p.name FROM catalog_products p WHERE p.id=%s "
            "AND NOT EXISTS (SELECT 1 FROM shop_stock_archived_products a WHERE a.product_id=p.id) "
            "AND (EXISTS (SELECT 1 FROM shop_stock_events e WHERE e.product_id=p.id) "
            "OR EXISTS (SELECT 1 FROM shop_order_items i WHERE i.product_id=p.id))",
            (product_id,),
        )
        db.cursor.execute(
            "DELETE FROM catalog_products WHERE id = %s "
            "AND NOT EXISTS (SELECT 1 FROM shop_stock_lots l WHERE l.product_id=catalog_products.id AND l.quantity>0) "
            "AND NOT EXISTS (SELECT 1 FROM shop_production_batches b WHERE b.product_id=catalog_products.id "
            "AND b.status IN ('PLANNED','IN_PROGRESS')) "
            "AND NOT EXISTS (SELECT 1 FROM shop_order_items i JOIN shop_orders o ON o.id=i.order_id "
            "WHERE i.product_id=catalog_products.id AND o.status IN "
            "('PENDING_REVIEW','IN_FULFILLMENT','READY_FOR_DELIVERY'))", (product_id,),
        )
        if not db.cursor.rowcount:
            db.cursor.execute("SELECT id FROM catalog_products WHERE id=%s", (product_id,))
            if not db.cursor.fetchone():
                abort(404)
            flash("Products with stock, active batches, or active orders cannot be deleted.", "error")
            return redirect(url_for("catalog.admin"))
        db.connection.commit()
    flash("Product deleted.", "success")
    return redirect(url_for("catalog.admin"))
