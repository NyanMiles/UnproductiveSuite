import os

from flask import Flask, redirect, render_template, url_for
from api.todoist import todoist_bp
from catalog import catalog_bp, init_catalog
from customer_data import init_customers
from customers import customers_bp
from cart import cart_bp, init_cart
from admin import admin_bp, init_admin
from fulfillment import fulfillment_bp
from inventory import init_inventory, inventory_bp, migrate_fulfillment
from production import production_bp
from dotenv import load_dotenv

load_dotenv()
app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY"),
    CATALOG_ADMIN_PASSWORD=os.getenv("CATALOG_ADMIN_PASSWORD"),
    CATALOG_CURRENCY=os.getenv("CATALOG_CURRENCY", "MXN"),
    CATALOG_UPLOAD_DIR=os.getenv("CATALOG_UPLOAD_DIR") or os.path.join(app.instance_path, "catalog_uploads"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("ENVIRONMENT") == "production",
    CUSTOMER_SESSION_DAYS=int(os.getenv("CUSTOMER_SESSION_DAYS", "30")),
)
if app.config["CUSTOMER_SESSION_DAYS"] <= 0:
    raise ValueError("CUSTOMER_SESSION_DAYS must be a positive integer.")
app.register_blueprint(todoist_bp)
app.register_blueprint(catalog_bp)
app.register_blueprint(customers_bp)
app.register_blueprint(cart_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(fulfillment_bp)
app.register_blueprint(inventory_bp)
app.register_blueprint(production_bp)
app.cli.add_command(init_catalog)
app.cli.add_command(init_customers)
app.cli.add_command(init_cart)
app.cli.add_command(init_admin)
app.cli.add_command(init_inventory)
app.cli.add_command(migrate_fulfillment)

@app.route("/")
def home():
    return redirect(url_for("catalog.index"))


@app.route("/nfc")
def nfc():
    return render_template("landing.html")


if __name__ == "__main__":
    app.run(debug=False, use_reloader=False, host="0.0.0.0", port=5000)