import io
import os
import re
import tempfile
import unittest
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from flask import render_template
from PIL import Image

from flask_app import app


PRODUCT = {
    "id": 7, "name": "Small print", "category": "Art",
    "description": "A little print", "price": Decimal("12.50"),
    "image_url": "", "available": True,
}


class CatalogTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SECRET_KEY="test-secret", CATALOG_ADMIN_PASSWORD="test-password")
        self.client = app.test_client()

    def token(self):
        with self.client.session_transaction() as state:
            return state["csrf_token"]

    def login(self):
        self.client.get("/catalog/admin/login")
        return self.client.post("/catalog/admin/login", data={
            "csrf_token": self.token(), "password": "test-password",
        })

    def test_root_redirects_to_catalog(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/catalog/")

    def test_stylesheet_url_changes_with_content_for_catalog_and_print(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(app, "_static_folder", directory):
            css = Path(directory) / "catalog.css"
            css.write_text(".first { color: red; }", encoding="utf-8")

            def stylesheet_url():
                html = self.client.get("/catalog/admin/login").data
                match = re.search(rb'href="(/static/catalog\.css\?v=[0-9a-f]+)"', html)
                self.assertIsNotNone(match)
                return match.group(1).decode()

            first = stylesheet_url()
            self.assertEqual(first, stylesheet_url())
            with closing(self.client.get(first)) as response:
                self.assertEqual(response.data, css.read_bytes())
            with app.test_request_context():
                printed = render_template("fulfillment_print.html", orders=[], items=[])
            self.assertIn(f'href="{first}"', printed)
            css.write_text(".second { color: blue; }", encoding="utf-8")
            second = stylesheet_url()
            self.assertNotEqual(first, second)
            with closing(self.client.get(second)) as response:
                self.assertEqual(response.data, css.read_bytes())

    def test_public_catalog_filters_and_renders_products(self):
        other = dict(PRODUCT, id=8, name="Pin", category="Accessories")
        with patch("catalog.get_products", return_value=[PRODUCT, other]):
            response = self.client.get("/catalog/?category=Art")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Small print", response.data)
        self.assertIn(b"$12.50", response.data)
        self.assertNotIn(b">Pin<", response.data)
        self.assertIn(b"Accessories", response.data)

    def test_admin_requires_configuration_and_authentication(self):
        self.assertEqual(self.client.get("/catalog/admin").status_code, 302)
        app.config["CATALOG_ADMIN_PASSWORD"] = ""
        self.assertEqual(self.client.get("/catalog/admin/login").status_code, 503)

    def test_login_rejects_bad_password_and_csrf(self):
        self.client.get("/catalog/admin/login")
        response = self.client.post("/catalog/admin/login", data={
            "csrf_token": self.token(), "password": "wrong",
        })
        self.assertIn(b"Incorrect password", response.data)
        self.assertEqual(self.client.post("/catalog/admin/login", data={
            "csrf_token": "é", "password": "test-password",
        }).status_code, 400)
        self.assertEqual(self.login().status_code, 302)

    def test_create_update_and_delete_use_parameterized_queries(self):
        self.login()
        self.client.get("/catalog/admin/new")
        db = MagicMock()
        db.cursor.rowcount = 1

        @contextmanager
        def fake_database():
            yield db

        data = {
            "csrf_token": self.token(), "name": "New print", "category": "Art",
            "description": "A print", "price": "12.50", "image_url": "",
            "available": "on",
        }
        with patch("catalog.database", fake_database), patch("catalog.get_product", return_value=PRODUCT):
            self.assertEqual(self.client.post("/catalog/admin/new", data=data).status_code, 302)
            sql, values = db.cursor.execute.call_args.args
            self.assertIn("INSERT INTO catalog_products", sql)
            self.assertEqual(values[0], "New print")
            self.assertEqual(values[3], Decimal("12.50"))
            self.assertEqual(self.client.post("/catalog/admin/7/edit", data=data).status_code, 302)
            sql, values = db.cursor.execute.call_args.args
            self.assertIn("UPDATE catalog_products", sql)
            self.assertEqual(values[-1], 7)
            self.assertEqual(self.client.post("/catalog/admin/7/delete", data={
                "csrf_token": self.token(),
            }).status_code, 302)
            self.assertEqual(db.cursor.execute.call_args.args[1], (7,))
            self.assertEqual(db.connection.commit.call_count, 3)

    def test_invalid_product_and_missing_csrf_do_not_write(self):
        self.login()
        self.client.get("/catalog/admin/new")
        db = MagicMock()

        @contextmanager
        def fake_database():
            yield db

        with patch("catalog.database", fake_database):
            response = self.client.post("/catalog/admin/new", data={
                "csrf_token": self.token(), "name": "Print", "category": "Art",
                "price": "1.999", "image_url": "",
            })
            self.assertIn(b"at most two decimal places", response.data)
            response = self.client.post("/catalog/admin/new", data={
                "csrf_token": self.token(), "name": "Print", "category": "Art",
                "price": "10", "image_url": "http://[invalid",
            })
            self.assertIn(b"valid HTTP or HTTPS URL", response.data)
            self.assertEqual(self.client.post("/catalog/admin/7/delete").status_code, 400)
            db.cursor.execute.assert_not_called()

    def test_database_errors_are_not_hidden(self):
        with patch("catalog.get_products", side_effect=RuntimeError("database unavailable")):
            with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                self.client.get("/catalog/")

    def test_connector_is_closed_when_connection_fails(self):
        db = MagicMock()
        db.connect.side_effect = RuntimeError("connection failed")
        with patch("catalog.MySQLDatabase", return_value=db):
            with self.assertRaisesRegex(RuntimeError, "connection failed"):
                self.client.get("/catalog/")
        db.close_connection.assert_called_once()

    def test_init_catalog_creates_table_without_replacing_data(self):
        db = MagicMock()
        with patch("catalog.MySQLDatabase", return_value=db):
            result = app.test_cli_runner().invoke(args=["init-catalog"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS catalog_products" in call.args[0]
                            for call in db.cursor.execute.call_args_list))
        db.connection.commit.assert_called_once()
        db.close_connection.assert_called_once()

    def test_upload_is_saved_served_and_preserved_on_edit(self):
        self.login()
        self.client.get("/catalog/admin/new")
        db = MagicMock()

        @contextmanager
        def fake_database():
            yield db

        image = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(image, format="PNG")
        image.seek(0)
        with tempfile.TemporaryDirectory() as upload_dir:
            app.config["CATALOG_UPLOAD_DIR"] = upload_dir
            with patch("catalog.database", fake_database):
                response = self.client.post("/catalog/admin/new", data={
                    "csrf_token": self.token(), "name": "Print", "category": "Art",
                    "price": "10", "image_url": "https://example.com/old.png",
                    "image_file": (image, "../../untrusted.txt"),
                })
                self.assertEqual(response.status_code, 302)
                image_url = db.cursor.execute.call_args.args[1][4]
                self.assertRegex(image_url, r"^/catalog/images/[0-9a-f]{32}\.png$")
                self.assertEqual(len(os.listdir(upload_dir)), 1)
                response = self.client.get(image_url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "image/png")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                response.close()
                with patch("catalog.get_product", return_value=dict(PRODUCT, image_url=image_url)):
                    response = self.client.post("/catalog/admin/7/edit", data={
                        "csrf_token": self.token(), "name": "Print", "category": "Art",
                        "price": "10", "image_url": image_url,
                    })
                self.assertEqual(response.status_code, 302)
                self.assertEqual(db.cursor.execute.call_args.args[1][4], image_url)
            self.assertEqual(self.client.get("/catalog/images/not-an-image.png").status_code, 404)

    def test_upload_rejects_invalid_and_oversized_files_without_writing(self):
        self.login()
        self.client.get("/catalog/admin/new")
        db = MagicMock()

        @contextmanager
        def fake_database():
            yield db

        with tempfile.TemporaryDirectory() as upload_dir:
            app.config["CATALOG_UPLOAD_DIR"] = upload_dir
            with patch("catalog.database", fake_database):
                for data, message in (
                    (b"not an image", b"Could not read that image"),
                    (b"x" * (5 * 1024 * 1024 + 1), b"5 MB or smaller"),
                ):
                    response = self.client.post("/catalog/admin/new", data={
                        "csrf_token": self.token(), "name": "Print", "category": "Art",
                        "price": "10", "image_file": (io.BytesIO(data), "image.png"),
                    })
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(message, response.data)
                db.cursor.execute.assert_not_called()
                self.assertEqual(os.listdir(upload_dir), [])

    def test_upload_requires_admin_and_csrf(self):
        self.assertEqual(self.client.post("/catalog/admin/new").status_code, 302)
        self.login()
        self.assertEqual(self.client.post("/catalog/admin/new", data={
            "image_file": (io.BytesIO(b"image"), "image.png"),
        }).status_code, 400)


if __name__ == "__main__":
    unittest.main()
