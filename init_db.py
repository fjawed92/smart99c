"""
Start-up database check — safe to run on every deploy.

Render's start command runs this before gunicorn:
    python init_db.py && gunicorn run:app

It:
    1. creates any missing tables (a brand-new, empty database works),
    2. adds columns introduced by later releases (same checks as upgrade_db.py),
    3. adds starter categories and delivery options to an empty store,
    4. creates the first admin from ADMIN_EMAIL / ADMIN_PASSWORD when the
       database has no admin yet,
    5. clears visitor-analytics rows older than about 13 months,
    6. clears checkout details saved before payment (see PendingCheckout)
       older than 30 days; a paid one is a real order by then.

Apart from those two, nothing here deletes or overwrites data.
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(__file__))

from sqlalchemy import inspect, text

from app import create_app
from app.extensions import db
from app.models import User, Category, ShippingRate, PendingCheckout
from app.defaults import ensure_defaults
from app.helpers import generate_slug
from app.services.visits import purge_old_visits, RETENTION_DAYS

# (table, column, SQL type) added after the first release.
EXTRA_COLUMNS = [
    ('product_images', 'variant_id', 'INTEGER REFERENCES product_variants(id) ON DELETE SET NULL'),
    ('order_items', 'variant_id', 'INTEGER REFERENCES product_variants(id) ON DELETE SET NULL'),
    ('order_items', 'product_color', 'VARCHAR(60)'),
    ('products', 'upc', 'VARCHAR(120)'),
    ('products', 'izyops_product_id', 'INTEGER'),
    ('products', 'sort_order', 'INTEGER NOT NULL DEFAULT 0'),
    ('orders', 'shipping_method', 'VARCHAR(100)'),
    ('orders', 'stripe_livemode', 'BOOLEAN'),
    ('orders', 'service_fee', 'NUMERIC(10, 2) NOT NULL DEFAULT 0'),
    ('orders', 'payment_method', "VARCHAR(20) NOT NULL DEFAULT 'card'"),
    ('orders', 'pickup_deadline', 'TIMESTAMP'),
    ('orders', 'ready_at', 'TIMESTAMP'),
    ('orders', 'picked_up_at', 'TIMESTAMP'),
    ('orders', 'cash_paid_at', 'TIMESTAMP'),
    ('orders', 'reminder_sent_at', 'TIMESTAMP'),
    ('orders', 'promo_code', 'VARCHAR(40)'),
    ('orders', 'promo_discount', 'NUMERIC(10, 2) NOT NULL DEFAULT 0'),
    ('orders', 'cash_discount', 'NUMERIC(10, 2) NOT NULL DEFAULT 0'),
    ('orders', 'shipped_at', 'TIMESTAMP'),
    ('orders', 'delivered_at', 'TIMESTAMP'),
    ('orders', 'cancelled_at', 'TIMESTAMP'),
    ('orders', 'no_show_at', 'TIMESTAMP'),
    ('orders', 'refunded_at', 'TIMESTAMP'),
    ('orders', 'amount_refunded', 'NUMERIC(10, 2) NOT NULL DEFAULT 0'),
    ('orders', 'deleted_at', 'TIMESTAMP'),
]


def ensure_schema():
    db.create_all()
    inspector = inspect(db.engine)
    for table, column, sql_type in EXTRA_COLUMNS:
        if table not in inspector.get_table_names():
            continue
        existing = {c['name'] for c in inspector.get_columns(table)}
        if column in existing:
            continue
        print(f'Adding {table}.{column}…')
        with db.engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {column} {sql_type}'))


def ensure_admin():
    if User.query.filter_by(is_admin=True).first():
        return
    email = (os.environ.get('ADMIN_EMAIL') or '').strip().lower()
    password = os.environ.get('ADMIN_PASSWORD') or ''
    if not email or not password:
        print('No admin account yet — set ADMIN_EMAIL and ADMIN_PASSWORD to create one.')
        return
    admin = User(email=email, first_name='Store', last_name='Admin',
                 is_admin=True, is_active=True, force_password_change=False)
    admin.set_password(password)
    db.session.add(admin)
    db.session.commit()
    print(f'Created admin account {email}.')


PENDING_CHECKOUT_DAYS = 30


def purge_old_pending_checkouts(now=None):
    cutoff = (now or datetime.utcnow()) - timedelta(days=PENDING_CHECKOUT_DAYS)
    removed = PendingCheckout.query.filter(PendingCheckout.created_at < cutoff)\
        .delete(synchronize_session=False)
    db.session.commit()
    return removed


def init_db(app=None):
    app = app or create_app(os.environ.get('FLASK_ENV', 'development'))
    with app.app_context():
        ensure_schema()
        for what in ensure_defaults(db, Category, ShippingRate, generate_slug):
            print(f'Created starter {what}.')
        ensure_admin()
        removed = purge_old_visits()
        if removed:
            print(f'Removed {removed} visitor records older than {RETENTION_DAYS} days.')
        removed = purge_old_pending_checkouts()
        if removed:
            print(f'Removed {removed} saved checkouts older than {PENDING_CHECKOUT_DAYS} days.')
    print('Database ready.')


if __name__ == '__main__':
    init_db()
