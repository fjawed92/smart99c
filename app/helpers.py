import base64
import hashlib
from decimal import Decimal
from flask import session, current_app
from app.extensions import db


def _parse_line_key(key):
    """Return (product_id, variant_id) where variant_id may be 0 (= no variant).

    Accepts both legacy keys ('5') and composite keys ('5:12').
    """
    s = str(key)
    if ':' in s:
        pid, vid = s.split(':', 1)
        try:
            return int(pid), int(vid)
        except (TypeError, ValueError):
            return None, None
    try:
        return int(s), 0
    except (TypeError, ValueError):
        return None, None


def make_line_key(product_id, variant_id=None):
    """Build a cart key. variant_id None or 0 means 'no variant'."""
    return f'{int(product_id)}:{int(variant_id or 0)}'


def _normalize_cart(cart, save=True):
    """Upgrade legacy '<product_id>' keys to '<product_id>:0' shape.

    save=True also writes the upgraded cart back to the shopper's session.
    """
    if not cart:
        return cart
    fixed = {}
    changed = False
    for key, qty in cart.items():
        if ':' not in str(key):
            try:
                new_key = f'{int(key)}:0'
                fixed[new_key] = qty
                changed = True
                continue
            except (TypeError, ValueError):
                continue
        fixed[str(key)] = qty
    if changed:
        if save:
            session['cart'] = fixed
            session.modified = True
        return fixed
    return cart


def get_cart_count():
    cart = _normalize_cart(session.get('cart', {}))
    return sum(cart.values())


def get_cart_items(cart=None):
    """Priced lines of the shopper's cart, or of `cart` ({line_key: qty}) if given.

    Passing a cart prices one saved earlier (see PendingCheckout) without
    touching the session.
    """
    from app.models import Product, ProductVariant
    if cart is None:
        cart = _normalize_cart(session.get('cart', {}))
    else:
        cart = _normalize_cart(cart, save=False) or {}
    items = []
    for key, quantity in cart.items():
        product_id, variant_id = _parse_line_key(key)
        if not product_id:
            continue
        product = Product.query.get(product_id)
        if not product or not product.is_active:
            continue
        variant = None
        if variant_id:
            variant = ProductVariant.query.get(variant_id)
            if not variant or variant.product_id != product.id or not variant.is_active:
                continue
        base_price = Decimal(str(variant.effective_price if variant else product.price))
        unit_price = Decimal(str(product.price_for(variant)))
        items.append({
            'product': product,
            'variant': variant,
            'quantity': quantity,
            'unit_price': unit_price,
            'was_price': base_price if base_price > unit_price else None,
            'total': unit_price * quantity,
            'line_key': key,
        })
    return items


def get_cart_subtotal():
    items = get_cart_items()
    return sum((item['total'] for item in items), Decimal('0'))


def get_site_setting(key, default=''):
    from app.models import SiteSettings
    try:
        setting = SiteSettings.query.filter_by(key=key).first()
        return setting.value if setting else default
    except Exception:
        return default


def service_fee_for(amount, paid_by_card=True):
    """Online service fee that covers Stripe's card fee on `amount`.

    Grossed up so that after Stripe takes its percent + fixed fee (on the
    whole charge, fee included) the store still receives `amount`.
    Every card payment pays it; cash paid at pickup does not.
    """
    from decimal import Decimal, ROUND_UP, InvalidOperation
    if get_site_setting('service_fee_active', '1') != '1':
        return Decimal('0.00')
    if not paid_by_card or amount <= 0:
        return Decimal('0.00')
    try:
        pct = Decimal(get_site_setting('service_fee_percent', '') or '2.9') / 100
        fixed = Decimal(get_site_setting('service_fee_fixed', '') or '0.30')
    except InvalidOperation:
        pct, fixed = Decimal('0.029'), Decimal('0.30')
    if pct < 0 or pct >= 1 or fixed < 0:
        return Decimal('0.00')
    gross = (Decimal(amount) + fixed) / (1 - pct)
    return (gross - Decimal(amount)).quantize(Decimal('0.01'), rounding=ROUND_UP)


def generate_slug(text):
    try:
        from slugify import slugify
        return slugify(text)
    except ImportError:
        import re
        text = text.lower()
        text = re.sub(r'[^\w\s-]', '', text)
        text = re.sub(r'[\s_-]+', '-', text)
        return text.strip('-')


def generate_order_number():
    from app.models import Order
    last = Order.query.order_by(Order.id.desc()).first()
    next_id = (last.id + 1) if last else 1
    return f'S99-{next_id:05d}'


def _fernet():
    """Build a Fernet from SECRET_KEY so encrypted SiteSettings values stay
    portable across deploys that share the same SECRET_KEY."""
    from cryptography.fernet import Fernet
    secret = (current_app.config.get('SECRET_KEY') or 'dev-secret-key').encode('utf-8')
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)


def encrypt_secret(plaintext):
    if not plaintext:
        return ''
    return _fernet().encrypt(plaintext.encode('utf-8')).decode('ascii')


def decrypt_secret(token):
    if not token:
        return ''
    try:
        return _fernet().decrypt(token.encode('ascii')).decode('utf-8')
    except Exception:
        return ''


def set_site_setting(key, value):
    from app.models import SiteSettings
    setting = SiteSettings.query.filter_by(key=key).first()
    if setting:
        setting.value = value
    else:
        db.session.add(SiteSettings(key=key, value=value))
