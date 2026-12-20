import json
import stripe
from decimal import Decimal
from flask import (Blueprint, render_template, request, session, jsonify,
                   redirect, url_for, flash, current_app)
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import StringField, SelectField, validators
from datetime import datetime
from app.extensions import db
from app.models import (Order, OrderItem, ShippingAddress, ShippingRate, Product,
                        ProductVariant, PaymentLink, PendingCheckout, is_pickup_option)
from app.helpers import get_cart_items, generate_order_number, get_site_setting
from app.services.visits import track_event
from app.services import pickup, pricing

checkout_bp = Blueprint('checkout', __name__)


def _promo_code():
    return session.get('promo_code', '')


def _quote(items, rate, cash=False, email='', state=''):
    return pricing.quote(items, rate, cash=cash, promo_code=_promo_code(), email=email,
                         state=state)


def _active_rate(rate_id):
    try:
        rate_id = int(rate_id or 0)
    except (TypeError, ValueError):
        return None
    return ShippingRate.query.filter_by(id=rate_id, is_active=True).first() if rate_id else None


def _active_rates():
    return ShippingRate.query.filter_by(is_active=True)\
        .order_by(ShippingRate.sort_order, ShippingRate.price).all()


_UNSET = object()


def _save_order(data, items, rate, q, *, user_id=_UNSET, in_browser=True, **fields):
    """Save the order, its address and items, take the stock and empty the cart.

    in_browser=False is for Stripe's webhook: there is no shopper session to
    empty and no visit to count.
    """
    if user_id is _UNSET:
        user_id = current_user.id if current_user.is_authenticated else None
    order = Order(
        order_number=generate_order_number(),
        user_id=user_id,
        subtotal=q['subtotal'],
        tax=q['tax'],
        shipping_cost=q['shipping'],
        service_fee=q['fee'],
        promo_code=q['promo_code'] or None,
        promo_discount=q['promo_discount'],
        cash_discount=q['cash_discount'],
        total=q['total'],
        shipping_method=rate.name if rate else None,
        **fields,
    )
    if q['promo'] is not None:
        q['promo'].uses = (q['promo'].uses or 0) + 1
    db.session.add(order)
    db.session.flush()

    address = ShippingAddress(
        order_id=order.id,
        first_name=data.get('first_name', ''),
        last_name=data.get('last_name', ''),
        email=data.get('email', ''),
        phone=data.get('phone', ''),
        address_line1=data.get('address_line1', '') or '',
        address_line2=data.get('address_line2', '') or '',
        city=data.get('city', '') or '',
        state=data.get('state', '') or '',
        zip_code=data.get('zip_code', '') or '',
        country=data.get('country', 'US'),
    )
    db.session.add(address)

    for item in items:
        product = item['product']
        variant = item.get('variant')
        qty = item['quantity']
        unit_price = item['unit_price']
        order_item = OrderItem(
            order_id=order.id,
            product_id=product.id,
            variant_id=variant.id if variant else None,
            product_name=product.name,
            product_sku=(variant.sku if variant and variant.sku else product.sku) or '',
            product_color=variant.color_name if variant else None,
            quantity=qty,
            unit_price=unit_price,
            total_price=unit_price * qty,
        )
        db.session.add(order_item)

        if product.track_inventory:
            if variant is not None:
                variant.stock_quantity = max(0, variant.stock_quantity - qty)
            else:
                product.stock_quantity = max(0, product.stock_quantity - qty)

    db.session.commit()
    if in_browser:
        track_event('order', order_total=order.total)
        _clear_checkout_session()
    return order


def _clear_checkout_session():
    for key in ('cart', 'pending_payment_intent', 'payment_intents', 'promo_code'):
        session.pop(key, None)


def _pickup_rate():
    for rate in _active_rates():
        if is_pickup_option(rate.name):
            return rate
    return None


class CheckoutForm(FlaskForm):
    first_name = StringField('First Name', [validators.DataRequired(), validators.Length(max=100)])
    last_name = StringField('Last Name', [validators.DataRequired(), validators.Length(max=100)])
    email = StringField('Email', [validators.DataRequired(), validators.Email()])
    phone = StringField('Phone', [validators.Optional(), validators.Length(max=30)])
    address_line1 = StringField('Address', [validators.DataRequired(), validators.Length(max=255)])
    address_line2 = StringField('Apt/Suite', [validators.Optional(), validators.Length(max=255)])
    city = StringField('City', [validators.DataRequired(), validators.Length(max=100)])
    state = StringField('State', [validators.DataRequired(), validators.Length(max=50)])
    zip_code = StringField('ZIP Code', [validators.DataRequired(), validators.Length(max=20)])
    shipping_rate_id = SelectField('Shipping Method', coerce=int)


@checkout_bp.route('/checkout', methods=['GET'])
def checkout():
    items = get_cart_items()
    if not items:
        flash('Your cart is empty.', 'warning')
        return redirect(url_for('cart.cart'))

    form = CheckoutForm()
    shipping_rates = _active_rates()
    form.shipping_rate_id.choices = [(r.id, f'{r.name} — ${r.price} ({r.estimated_days})')
                                     for r in shipping_rates]

    if current_user.is_authenticated:
        form.first_name.data = current_user.first_name
        form.last_name.data = current_user.last_name
        form.email.data = current_user.email

    card_quote = _quote(items, None)
    if card_quote['promo_error']:
        # The code stopped working (expired, cart changed…): drop it and say why.
        flash(f'Promo code {_promo_code()} was removed: {card_quote["promo_error"]}', 'warning')
        session.pop('promo_code', None)
        card_quote = _quote(items, None)

    # Pay-cash-at-pickup option (Admin → Settings / Discounts).
    cash = pickup.cash_settings()
    pickup_rate = _pickup_rate()
    cash_option = None
    if cash['active'] and pickup_rate:
        cash_quote = _quote(items, pickup_rate, cash=True)
        cash_option = {
            'rate': pickup_rate,
            'quote': cash_quote,
            'total': cash_quote['total'],
            'percent': pricing.cash_discount_percent(),
            'hold_hours': cash['hold_hours'],
            'deadline': pickup.format_local(pickup.pickup_deadline(settings=cash)),
            'blocked': pickup.cash_block_reason(cash_quote['total'], settings=cash),
        }

    rate_states = pricing.rate_states(shipping_rates, items, _promo_code())
    return render_template('checkout.html',
                           form=form,
                           items=items,
                           quote=card_quote,
                           subtotal=card_quote['subtotal'],
                           tax=card_quote['tax'],
                           tax_percent=pricing.tax_rate() * 100,
                           tax_home_state_only=pricing.tax_home_state_only(),
                           shipping_rates=shipping_rates,
                           rate_states=rate_states,
                           first_open_rate_id=next((r.id for r in shipping_rates
                                                    if not rate_states.get(r.id)), None),
                           cash_option=cash_option,
                           fee_active=get_site_setting('service_fee_active', '1') == '1')


@checkout_bp.route('/checkout/promo', methods=['POST'])
def apply_promo():
    data = request.get_json() or {}
    items = get_cart_items()
    if not items:
        return jsonify({'error': 'Your cart is empty.'}), 400
    if data.get('remove'):
        session.pop('promo_code', None)
        return jsonify({'success': True, 'message': 'Promo code removed.'})
    code = pricing.normalize_code(data.get('code'))
    if not code:
        return jsonify({'error': 'Please type a promo code.'}), 400
    email = (data.get('email') or '').strip()
    q = pricing.quote(items, None, promo_code=code, email=email)
    if q['promo_error']:
        return jsonify({'error': q['promo_error']}), 400
    if q['promo'].once_per_customer and not email:
        return jsonify({'error': 'This code is once per customer. Please enter your email above first.'}), 400
    session['promo_code'] = q['promo_code']
    return jsonify({'success': True, 'code': q['promo_code'],
                    'message': f'{q["promo_code"]} applied: {q["promo"].label}.'})


@checkout_bp.route('/checkout/quote', methods=['POST'])
def checkout_quote():
    """Totals for the option the shopper picked (used for the cash option)."""
    data = request.get_json() or {}
    items = get_cart_items()
    if not items:
        return jsonify({'error': 'Your cart is empty.'}), 400
    cash = bool(data.get('cash'))
    rate = _pickup_rate() if cash else _active_rate(data.get('shipping_rate_id'))
    q = _quote(items, rate, cash=cash, email=data.get('email', ''), state=data.get('state', ''))
    return jsonify(pricing.quote_json(q))


@checkout_bp.route('/checkout/create-payment-intent', methods=['POST'])
def create_payment_intent():
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    data = request.get_json() or {}
    shipping_rate_id = data.get('shipping_rate_id')

    items = get_cart_items()
    if not items:
        return jsonify({'error': 'Cart is empty'}), 400

    rate = _active_rate(shipping_rate_id)
    if shipping_rate_id and rate is None:
        return jsonify({'error': 'That delivery option is not available right now.'}), 400
    q = _quote(items, rate, email=data.get('email', ''), state=data.get('state', ''))
    if q['rate_error']:
        return jsonify({'error': q['rate_error'], **pricing.quote_json(q)}), 400
    amount_cents = int(q['total'] * 100)

    try:
        intent = stripe.PaymentIntent.create(
            amount=amount_cents,
            currency='usd',
            automatic_payment_methods={'enabled': True},
            metadata={
                'subtotal': str(q['subtotal']),
                'discount': str(q['discount']),
                'promo_code': q['promo_code'],
                'tax': str(q['tax']),
                'shipping': str(q['shipping']),
                'service_fee': str(q['fee']),
                'delivery_option': rate.name if rate else '',
            }
        )
        session['pending_payment_intent'] = intent.id
        # Every payment started in this browser, so /checkout/prepare only
        # accepts this shopper's own (the page makes a new one per option).
        session['payment_intents'] = (session.get('payment_intents') or [])[-9:] + [intent.id]
        return jsonify({'client_secret': intent.client_secret, 'payment_intent_id': intent.id,
                        **pricing.quote_json(q)})
    except stripe.error.StripeError as e:
        return jsonify({'error': str(e.user_message)}), 400


# ─── Card payments ───────────────────────────────────────────────────────────
#
# The card is charged in the shopper's browser. Most payments come straight
# back to the checkout page, which calls /checkout/confirm. Some (Cash App Pay,
# Klarna, some bank card checks) leave for another app and return to
# /checkout/return, often in a different browser with an empty cart. So just
# before paying, the page saves what is being bought (/checkout/prepare), and
# the order is built from that by whichever arrives first: the page, the
# return page or Stripe's payment_intent.succeeded webhook.

CUSTOMER_FIELDS = ('first_name', 'last_name', 'email', 'phone', 'address_line1',
                   'address_line2', 'city', 'state', 'zip_code', 'country')
PAID_STATUSES = ('succeeded', 'processing', 'requires_capture')


def _intent_field(intent, key):
    """Read a field from a Stripe object, a webhook payload or a test double."""
    value = getattr(intent, key, None)
    if value is None and hasattr(intent, 'get'):
        value = intent.get(key)
    return value


def _payment_fields(intent):
    """Order columns that come from the payment: status, charge, live/test."""
    if intent is None:
        # Stripe unreachable: keep the order as pending; the webhook marks it paid.
        return {'status': 'pending', 'stripe_charge_id': None, 'stripe_livemode': None}
    return {'status': 'processing' if _intent_field(intent, 'status') == 'succeeded' else 'pending',
            'stripe_charge_id': _intent_field(intent, 'latest_charge'),
            'stripe_livemode': bool(_intent_field(intent, 'livemode'))}


def _amount_note(intent, q):
    """Never turn away a payment that went through; flag a mismatch for the owner."""
    charged = _intent_field(intent, 'amount') if intent is not None else None
    if isinstance(charged, int) and charged != int(q['total'] * 100):
        return (f'Check this order: Stripe charged ${charged / 100:.2f} but the order '
                f'adds up to ${q["total"]:.2f}.')
    return None


def _order_for_intent(payment_intent_id):
    return Order.query.filter_by(stripe_payment_intent_id=payment_intent_id)\
        .order_by(Order.id).first()


def _finish_paid_checkout(payment_intent_id, intent, in_browser=True):
    """The order for a paid payment, made from its saved checkout if need be.

    Returns None when there is no order and nothing saved to build one from.
    The saved checkout's row is locked while this runs, so the page, the
    return page and the webhook arriving together still make one order.
    """
    pending = PendingCheckout.query.filter_by(payment_intent_id=payment_intent_id)\
        .with_for_update().first()
    order = _order_for_intent(payment_intent_id)
    if order is not None or pending is None:
        if pending is not None and pending.order_id is None and order is not None:
            pending.order_id = order.id
        db.session.commit()   # release the lock
        return order

    items = get_cart_items(json.loads(pending.cart or '{}'))
    if not items:
        db.session.commit()
        current_app.logger.error('Paid payment %s: its saved cart has no products left',
                                 payment_intent_id)
        return None
    data = json.loads(pending.customer or '{}')
    rate = ShippingRate.query.get(pending.shipping_rate_id) if pending.shipping_rate_id else None
    # The card was charged with the code applied, so keep it even if it expired
    # or ran out in the meantime.
    q = pricing.quote(items, rate, promo_code=pending.promo_code or '',
                      email=data.get('email', ''), enforce_promo=False,
                      state=data.get('state', ''))
    order = _save_order(data, items, rate, q,
                        user_id=pending.user_id,
                        in_browser=in_browser,
                        notes=_amount_note(intent, q),
                        stripe_payment_intent_id=payment_intent_id,
                        **_payment_fields(intent))
    pending.order_id = order.id
    db.session.commit()
    pickup.notify_new_order(order)
    return order


@checkout_bp.route('/checkout/prepare', methods=['POST'])
def prepare_payment():
    """Save the cart and customer details just before the card is charged."""
    data = request.get_json() or {}
    payment_intent_id = (data.get('payment_intent_id') or '').strip()
    started_here = session.get('payment_intents') or []
    if not payment_intent_id or payment_intent_id not in started_here:
        return jsonify({'error': 'Your payment form is out of date. Please refresh the page.'}), 400
    items = get_cart_items()
    if not items:
        return jsonify({'error': 'Your cart is empty.'}), 400
    for field, label in (('first_name', 'first name'), ('last_name', 'last name'),
                         ('email', 'email')):
        if not (data.get(field) or '').strip():
            return jsonify({'error': f'Please enter your {label}.'}), 400
    try:
        rate_id = int(data.get('shipping_rate_id') or 0) or None
    except (TypeError, ValueError):
        rate_id = None

    customer = {f: (str(data.get(f) or '')).strip()[:255] for f in CUSTOMER_FIELDS}
    customer['country'] = customer['country'] or 'US'
    pending = PendingCheckout.query.filter_by(payment_intent_id=payment_intent_id).first()
    if pending is None:
        pending = PendingCheckout(payment_intent_id=payment_intent_id)
        db.session.add(pending)
    elif pending.order_id:
        return jsonify({'error': 'This payment already went through. Please check your email.'}), 400
    pending.cart = json.dumps({str(k): v for k, v in (session.get('cart') or {}).items()})
    pending.customer = json.dumps(customer)
    pending.shipping_rate_id = rate_id
    pending.promo_code = _promo_code() or None
    pending.user_id = current_user.id if current_user.is_authenticated else None
    db.session.commit()

    # Best effort: show who paid in the Stripe dashboard.
    name = f'{customer["first_name"]} {customer["last_name"]}'.strip()
    try:
        stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
        stripe.PaymentIntent.modify(
            payment_intent_id,
            description=f'Website order: {name}'[:200],
            metadata={'customer_name': name[:200], 'customer_email': customer['email'][:200],
                      'customer_phone': customer['phone'][:60]})
    except stripe.error.StripeError as exc:
        current_app.logger.warning('Could not label payment %s: %s', payment_intent_id, exc)
    return jsonify({'success': True})


@checkout_bp.route('/checkout/confirm', methods=['POST'])
def confirm_order():
    data = request.get_json() or request.form
    payment_intent_id = data.get('payment_intent_id')
    shipping_rate_value = data.get('shipping_rate_id', 0)
    try:
        shipping_rate_id = int(shipping_rate_value or 0)
    except (TypeError, ValueError):
        shipping_rate_id = 0

    # Ask Stripe whether this payment really went through before saving an order.
    if not payment_intent_id:
        return jsonify({'error': 'Missing payment. Please try again.'}), 400
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.InvalidRequestError:
        return jsonify({'error': 'We could not find your payment. Please try again.'}), 400
    except stripe.error.StripeError:
        intent = None
    if intent is not None and intent.status not in PAID_STATUSES:
        return jsonify({'error': 'Your payment was not completed. Please try again.'}), 400

    # Saved before paying (or already made by the webhook): use that.
    order = _finish_paid_checkout(payment_intent_id, intent)
    if order is None:
        # Pages opened before /checkout/prepare existed: build it from this session.
        items = get_cart_items()
        if not items:
            return jsonify({'error': 'Cart is empty'}), 400
        rate = ShippingRate.query.get(shipping_rate_id) if shipping_rate_id else None
        q = pricing.quote(items, rate, promo_code=_promo_code(), email=data.get('email', ''),
                          enforce_promo=False, state=data.get('state', ''))
        order = _save_order(data, items, rate, q,
                            notes=_amount_note(intent, q),
                            stripe_payment_intent_id=payment_intent_id,
                            **_payment_fields(intent))
        pickup.notify_new_order(order)
    else:
        _clear_checkout_session()

    return jsonify({'success': True, 'order_number': order.order_number,
                    'redirect': url_for('checkout.order_confirmation',
                                        order_number=order.order_number)})


@checkout_bp.route('/checkout/return')
def checkout_return():
    """Where Stripe sends shoppers back after paying in another app (Cash App…)."""
    payment_intent_id = (request.args.get('payment_intent') or '').strip()
    client_secret = request.args.get('payment_intent_client_secret') or ''
    if not payment_intent_id:
        return redirect(url_for('cart.cart'))

    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError:
        current_app.logger.warning('Return page could not reach Stripe for %s', payment_intent_id)
        return render_template('checkout_received.html',
                               reference=payment_intent_id[-8:]), 200
    # The secret in the link proves this shopper made the payment.
    if not client_secret or _intent_field(intent, 'client_secret') != client_secret:
        return redirect(url_for('cart.cart'))

    if _intent_field(intent, 'status') not in PAID_STATUSES:
        flash('Your payment was not completed, so nothing was charged. Please try again.', 'warning')
        return redirect(url_for('checkout.checkout'))

    order = _finish_paid_checkout(payment_intent_id, intent)
    if order is None:
        current_app.logger.error('Paid payment %s came back with no saved checkout',
                                 payment_intent_id)
        return render_template('checkout_received.html',
                               reference=payment_intent_id[-8:]), 200
    _clear_checkout_session()
    return redirect(url_for('checkout.order_confirmation', order_number=order.order_number))


@checkout_bp.before_app_request
def _forget_cart_paid_elsewhere():
    """Empty this browser's cart once its payment became an order somewhere else.

    A shopper who paid in Cash App and came back in another browser would
    otherwise still see a full cart here and might pay twice.
    """
    payment_intent_id = session.get('pending_payment_intent')
    if not payment_intent_id or request.endpoint in (None, 'static'):
        return
    try:
        paid = PendingCheckout.query.filter(
            PendingCheckout.payment_intent_id == payment_intent_id,
            PendingCheckout.order_id.isnot(None)).first()
    except Exception:
        db.session.rollback()
        return
    if paid is not None:
        _clear_checkout_session()


@checkout_bp.route('/checkout/reserve-cash', methods=['POST'])
def reserve_cash():
    """Pickup order paid in cash at the counter: no card, held until a deadline."""
    data = request.get_json() or {}
    items = get_cart_items()
    if not items:
        return jsonify({'error': 'Your cart is empty.'}), 400

    for field, label in (('first_name', 'first name'), ('last_name', 'last name'),
                         ('email', 'email'), ('phone', 'phone number')):
        if not (data.get(field) or '').strip():
            return jsonify({'error': f'Please enter your {label}.'}), 400
    if not data.get('agree_deadline'):
        return jsonify({'error': 'Please confirm you can pick up before the deadline.'}), 400

    rate = _pickup_rate()
    if rate is None:
        return jsonify({'error': 'Store pickup is not available right now.'}), 400
    q = _quote(items, rate, cash=True, email=data.get('email', ''))
    if q['promo_error']:
        session.pop('promo_code', None)
        return jsonify({'error': f'Your promo code was removed: {q["promo_error"]} '
                                 'Please check your total and try again.',
                        'reload': True}), 400
    settings = pickup.cash_settings()
    blocked = pickup.cash_block_reason(q['total'], data.get('email', ''), data.get('phone', ''),
                                       settings=settings)
    if blocked:
        return jsonify({'error': blocked}), 400

    order = _save_order(data, items, rate, q,
                        status='processing',
                        payment_method='cash',
                        pickup_deadline=pickup.pickup_deadline(settings=settings))
    pickup.notify_new_order(order)
    return jsonify({'success': True, 'order_number': order.order_number,
                    'redirect': url_for('checkout.order_confirmation',
                                        order_number=order.order_number)})


@checkout_bp.route('/order/confirmation/<order_number>')
def order_confirmation(order_number):
    if order_number == 'PENDING' and request.args.get('payment_intent'):
        # Payments started before /checkout/return existed come back here.
        return redirect(url_for('checkout.checkout_return', **request.args))
    order = Order.query.filter_by(order_number=order_number).first_or_404()
    return render_template('order_confirmation.html', order=order,
                           deadline=pickup.format_local(order.pickup_deadline))


@checkout_bp.route('/stripe/webhook', methods=['POST'])
def stripe_webhook():
    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get('Stripe-Signature')
    webhook_secret = current_app.config.get('STRIPE_WEBHOOK_SECRET')

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except (ValueError, stripe.error.SignatureVerificationError):
        return '', 400

    if event['type'] == 'payment_intent.succeeded':
        pi = event['data']['object']
        # The shopper may never have come back (closed the app after paying in
        # Cash App, …): make the order from what was saved before paying.
        order = _finish_paid_checkout(pi['id'], pi, in_browser=False)
        if order is None:
            current_app.logger.info('Payment %s succeeded with no order or saved checkout '
                                    '(payment link or older page)', pi['id'])
        if order and order.status == 'pending':
            order.set_status('processing')
            order.stripe_charge_id = pi.get('latest_charge', '')
            db.session.commit()

    elif event['type'] == 'payment_intent.payment_failed':
        pi = event['data']['object']
        order = Order.query.filter_by(stripe_payment_intent_id=pi['id']).first()
        # Stock was taken when the order was placed; a failed payment gives it
        # back. Only once: an order already cancelled has had its stock back.
        if order and order.status not in ('cancelled', 'no_show', 'refunded'):
            pickup.restock(order)
            order.set_status('cancelled')
            db.session.commit()

    elif event['type'] == 'checkout.session.completed':
        sess = event['data']['object']
        payment_link_id = sess.get('payment_link')
        if not payment_link_id:
            return '', 200
        link = PaymentLink.query.filter_by(stripe_payment_link_id=payment_link_id).first()
        if not link or link.status == 'paid':
            return '', 200

        link.status = 'paid'
        link.paid_at = datetime.utcnow()
        link.stripe_checkout_session_id = sess.get('id')

        if link.deduct_stock_on_paid and link.product_id:
            product = Product.query.get(link.product_id)
            if product and product.track_inventory:
                qty = link.quantity or 1
                if link.variant_id:
                    variant = ProductVariant.query.get(link.variant_id)
                    if variant:
                        variant.stock_quantity = max(0, variant.stock_quantity - qty)
                else:
                    product.stock_quantity = max(0, product.stock_quantity - qty)

        db.session.commit()

    return '', 200
