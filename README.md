# Unproductive Suite

## Catalog setup

The public catalog is at `/catalog/`; the editor is at `/catalog/admin`. Customer accounts are available, but checkout, orders, and payment are not yet implemented.

1. Install Python dependencies: `python -m pip install -r requirements.txt`.
2. Fill in `.env` (or copy `.env.example` to `.env`). Set `ENVIRONMENT=local` to connect through SSH, or `ENVIRONMENT=production` to connect directly to MySQL. The existing connector uses MySQL port 3306 and SSH password authentication.
3. Set `SECRET_KEY` to a long, random value (generate one with `python -c "import secrets; print(secrets.token_hex(32))"`), and set a separate, strong `CATALOG_ADMIN_PASSWORD`. Keep both private. `.env` is ignored by Git.
4. Run `flask --app flask_app init-catalog` once to create `catalog_products` in the configured database. The MySQL user needs permission to create the table, and subsequently to select, insert, update, and delete its rows. The command does not overwrite existing products.
5. Run `flask --app flask_app run` and open `/catalog/admin` to add products. `CATALOG_CURRENCY` controls the currency label; prices are stored as decimal amounts.

In the editor, upload a JPEG, PNG, or WebP image (up to 5 MB and 16 megapixels), or enter a public HTTP(S) image URL. A new upload replaces the URL; clearing the URL removes the image from the product. Uploads are public and are stored on disk, not in MySQL. By default they are stored in the app's `instance/catalog_uploads` directory. On PythonAnywhere, set `CATALOG_UPLOAD_DIR` in `.env` to a persistent absolute directory, for example `/home/yourusername/catalog_uploads`, and ensure the web app can write to it. Back up this directory along with the database; it must persist across deployments and be shared by all app workers. Files are not automatically deleted when products are edited or deleted, so remove unused images manually if needed.

After updating an existing deployment, install the updated requirements and reload the PythonAnywhere web app. No database migration is needed for uploads.

For production, serve the app over HTTPS behind a production WSGI server and set `ENVIRONMENT=production` so session cookies are marked secure. Protect the admin login with rate limiting at the reverse proxy; the application does not provide distributed login throttling. Do not expose the Flask development server to the internet. Database connection and query failures are reported as server errors rather than an empty catalog.

Run the focused tests with `python -m unittest discover -s tests`.

## Customer accounts

After backing up the database, run `flask --app flask_app init-customers` to apply the initial customer schema (migration 1). The command creates separate InnoDB tables and does not modify existing products. Run it before using the customer or customer-management pages; re-running it is safe for the schema it creates. The database user needs permission to create tables and subsequently read and write them.

Customers can register at `/catalog/register` and sign in at `/catalog/login`. Local 10-digit phone numbers are interpreted as Mexican numbers; use `+` and the country code for other international numbers. Phone numbers are unverified. A manually created customer cannot sign in until an administrator independently confirms their identity and enables login with a PIN. Administrators can manage records at `/catalog/admin/customers`, disable access, or reset a PIN. Changing login access or a phone number revokes existing customer sessions.

Customer sessions use separate, random, server-revocable tokens and last 30 days by default. Set `CUSTOMER_SESSION_DAYS` to a positive integer to change the lifetime for new sessions. Set `ENVIRONMENT=production` and serve only over HTTPS to enable secure cookies. Authentication uses scrypt hashes, database-backed per-phone delays and lockouts, and per-client limits; behind a reverse proxy, configure trusted client IP handling and proxy-level rate limiting appropriately. Do not trust arbitrary forwarded headers. The existing administrator password must also be rate-limited at the proxy.

A four-digit PIN and an unverified phone number cannot provide strong identity assurance. Never use these accounts to protect payment details or highly sensitive data. An administrator must verify identity independently before granting access to a manual record, changing its phone number, or resetting a PIN; a phone number by itself is not proof of identity.
