"""Card payments that leave for another app (Cash App Pay…) and come back.

The shopper may return in a different browser with an empty cart, or never
come back at all. The order must still be made, once, from the details saved
just before paying.
"""
import json
from decimal import Decimal

import stripe

from app.models import Order, PendingCheckout, ShippingRate


PI = 'pi_cashapp'
SECRET = 'pi_cashapp_secret_abc'


class FakeIntent(dict):
    """Stands in for a Stripe PaymentIntent (attribute and key access)."""

    def __init__(self, status='succeeded', amount=None, client_secret=SECRET, pi=PI):
        super().__init__(id=pi, status=status, latest_charge='py_1', livemode=True,
                         amount=amount, client_secret=client_secret)
        self.__dict__.update(self)


CUSTOMER = {'first_name': 'Asa', 'last_name': 'N', 'email': 'asa@example.com',
            'phone': '5165550100', 'address_line1': '1 Main St', 'city': 'Babylon',
            'state': 'NY', 'zip_code': '11704'}


def _start_checkout(client, db, product, monkeypatch, quantity=1):
    """Cart, delivery option and a started payment in this browser."""
    delivery = ShippingRate(name='Standard Shipping', price=Decimal('4.99'), is_active=True)
    db.session.add(delivery)
    db.session.commit()
    with client.session_transaction() as sess:
        sess['cart'] = {f'{product.id}:0': quantity}
    monkeypatch.setattr(stripe.PaymentIntent, 'create',
                        lambda **kw: type('PI', (), {'id': PI, 'client_secret': SECRET})())
    labels = {}
    monkeypatch.setattr(stripe.PaymentIntent, 'modify',
                        lambda pid, **kw: labels.update(kw))
    data = client.post('/checkout/create-payment-intent',
                       json={'shipping_rate_id': delivery.id}).get_json()
    assert data['payment_intent_id'] == PI
    return delivery, data, labels


def _prepare(client, delivery, pi=PI):
    return client.post('/checkout/prepare',
                       json={**CUSTOMER, 'payment_intent_id': pi, 'shipping_rate_id': delivery.id})


def _paid(monkeypatch, **kw):
    monkeypatch.setattr(stripe.PaymentIntent, 'retrieve', lambda pid: FakeIntent(**kw))


def _webhook(client, monkeypatch, pi=None):
    pi = pi or dict(FakeIntent())
    event = {'type': 'payment_intent.succeeded', 'data': {'object': pi}}
    monkeypatch.setattr(stripe.Webhook, 'construct_event', lambda *a, **k: event)
    return client.post('/stripe/webhook', data='{}', headers={'Stripe-Signature': 'x'})


def test_prepare_saves_cart_and_customer_and_labels_payment(client, db, simple_product,
                                                            monkeypatch):
    delivery, _, labels = _start_checkout(client, db, simple_product, monkeypatch, quantity=2)
    assert _prepare(client, delivery).get_json()['success']
    pending = PendingCheckout.query.one()
    assert json.loads(pending.cart) == {f'{simple_product.id}:0': 2}
    assert json.loads(pending.customer)['email'] == 'asa@example.com'
    assert pending.shipping_rate_id == delivery.id
    assert pending.order_id is None
    assert labels['metadata']['customer_email'] == 'asa@example.com'
    assert 'Asa N' in labels['description']


def test_prepare_refuses_a_payment_not_started_in_this_browser(client, db, simple_product,
                                                              monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    resp = _prepare(client, delivery, pi='pi_someone_else')
    assert resp.status_code == 400
    assert PendingCheckout.query.count() == 0


def test_prepare_still_works_when_stripe_cannot_be_labelled(client, db, simple_product,
                                                           monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)

    def down(pid, **kw):
        raise stripe.error.APIConnectionError('offline')
    monkeypatch.setattr(stripe.PaymentIntent, 'modify', down)
    assert _prepare(client, delivery).get_json()['success']
    assert PendingCheckout.query.count() == 1


def test_return_in_another_browser_makes_the_order(app, client, db, simple_product, monkeypatch):
    delivery, quote, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    _paid(monkeypatch, amount=int(Decimal(str(quote['total'])) * 100))

    other_browser = app.test_client()   # Safari after Cash App: empty session
    resp = other_browser.get(f'/checkout/return?payment_intent={PI}'
                             f'&payment_intent_client_secret={SECRET}&redirect_status=succeeded')
    order = Order.query.one()
    assert resp.status_code == 302
    assert resp.headers['Location'].endswith(f'/order/confirmation/{order.order_number}')
    assert order.status == 'processing'
    assert order.stripe_payment_intent_id == PI
    assert order.shipping_method == 'Standard Shipping'
    assert order.shipping_address.email == 'asa@example.com'
    assert order.shipping_address.address_line1 == '1 Main St'
    assert order.items[0].product_id == simple_product.id
    assert order.notes is None                 # charged amount matches
    assert simple_product.stock_quantity == 19  # stock taken once
    assert PendingCheckout.query.one().order_id == order.id

    # Back in the first browser, the paid cart is gone so nobody pays twice.
    client.get('/cart')
    with client.session_transaction() as sess:
        assert not sess.get('cart')


def test_old_pending_link_goes_to_the_return_page(app, client, db, simple_product, monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    _paid(monkeypatch)
    resp = app.test_client().get(f'/order/confirmation/PENDING?payment_intent={PI}'
                                 f'&payment_intent_client_secret={SECRET}', follow_redirects=True)
    assert resp.status_code == 200
    assert Order.query.count() == 1


def test_webhook_makes_the_order_when_the_shopper_never_returns(client, db, simple_product,
                                                                 monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    assert _webhook(client, monkeypatch).status_code == 200
    order = Order.query.one()
    assert order.status == 'processing'
    assert order.shipping_address.first_name == 'Asa'
    assert order.stripe_charge_id == 'py_1'


def test_page_webhook_and_return_page_make_one_order(app, client, db, simple_product,
                                                     monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    _paid(monkeypatch)
    _webhook(client, monkeypatch)
    resp = client.post('/checkout/confirm', json={**CUSTOMER, 'payment_intent_id': PI,
                                                  'shipping_rate_id': delivery.id})
    app.test_client().get(f'/checkout/return?payment_intent={PI}'
                          f'&payment_intent_client_secret={SECRET}')
    _webhook(client, monkeypatch)
    order = Order.query.one()
    assert resp.get_json()['order_number'] == order.order_number
    assert simple_product.stock_quantity == 19


def test_return_with_a_wrong_secret_makes_nothing(app, client, db, simple_product, monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    _paid(monkeypatch)
    resp = app.test_client().get(f'/checkout/return?payment_intent={PI}'
                                 '&payment_intent_client_secret=guess')
    assert resp.status_code == 302
    assert Order.query.count() == 0


def test_return_after_a_failed_payment_makes_nothing(app, client, db, simple_product,
                                                     monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    _paid(monkeypatch, status='requires_payment_method')
    resp = client.get(f'/checkout/return?payment_intent={PI}'
                      f'&payment_intent_client_secret={SECRET}&redirect_status=failed')
    assert resp.status_code == 302
    assert '/checkout' in resp.headers['Location']
    assert Order.query.count() == 0


def test_paid_but_nothing_saved_shows_payment_received(app, db, monkeypatch):
    # e.g. a payment started before this release: no 404, and the store's phone.
    _paid(monkeypatch)
    resp = app.test_client().get(f'/checkout/return?payment_intent={PI}'
                                 f'&payment_intent_client_secret={SECRET}')
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert 'We received your payment' in html
    assert '516-851-8097' in html
    assert Order.query.count() == 0


def test_amount_mismatch_is_flagged_not_refused(app, client, db, simple_product, monkeypatch):
    delivery, _, _ = _start_checkout(client, db, simple_product, monkeypatch)
    _prepare(client, delivery)
    _paid(monkeypatch, amount=100)
    app.test_client().get(f'/checkout/return?payment_intent={PI}'
                          f'&payment_intent_client_secret={SECRET}')
    assert 'Stripe charged $1.00' in Order.query.one().notes


def test_old_saved_checkouts_are_cleared(app, db):
    from datetime import datetime, timedelta
    from init_db import purge_old_pending_checkouts
    old = PendingCheckout(payment_intent_id='pi_old', cart='{}', customer='{}',
                          created_at=datetime.utcnow() - timedelta(days=31))
    new = PendingCheckout(payment_intent_id='pi_new', cart='{}', customer='{}')
    db.session.add_all([old, new])
    db.session.commit()
    assert purge_old_pending_checkouts() == 1
    assert [p.payment_intent_id for p in PendingCheckout.query.all()] == ['pi_new']
