# Unproductive Suite

## Catalog setup

The public catalog is at `/catalog/`; the editor is at `/catalog/admin`. This is a catalog only, not a checkout or payment system. Product images are public HTTP(S) URLs, not uploads.

1. Install Python dependencies: `python -m pip install -r requirements.txt`.
2. Fill in `.env` (or copy `.env.example` to `.env`). Set `ENVIRONMENT=local` to connect through SSH, or `ENVIRONMENT=production` to connect directly to MySQL. The existing connector uses MySQL port 3306 and SSH password authentication.
3. Set `SECRET_KEY` to a long, random value (generate one with `python -c "import secrets; print(secrets.token_hex(32))"`), and set a separate, strong `CATALOG_ADMIN_PASSWORD`. Keep both private. `.env` is ignored by Git.
4. Run `flask --app flask_app init-catalog` once to create `catalog_products` in the configured database. The MySQL user needs permission to create the table, and subsequently to select, insert, update, and delete its rows. The command does not overwrite existing products.
5. Run `flask --app flask_app run` and open `/catalog/admin` to add products. `CATALOG_CURRENCY` controls the currency label; prices are stored as decimal amounts.

For production, serve the app over HTTPS behind a production WSGI server and set `ENVIRONMENT=production` so session cookies are marked secure. Protect the admin login with rate limiting at the reverse proxy; the application does not provide distributed login throttling. Do not expose the Flask development server to the internet. Database connection and query failures are reported as server errors rather than an empty catalog.

Run the focused tests with `python -m unittest discover -s tests`.
