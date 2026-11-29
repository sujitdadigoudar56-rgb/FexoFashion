import hashlib
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import Address
from cart.models import Cart, CartItem
from categories.models import Category
from products.models import Product, ProductVariant

from . import meta_capi, services
from .models import Order

User = get_user_model()


class ImmediateThread:
    def __init__(self, target, args=(), daemon=None):
        self.run = lambda: target(*args)

    def start(self):
        self.run()


@override_settings(META_CAPI_ACCESS_TOKEN='test-token', FRONTEND_URL='https://shop.example')
class MetaPurchaseTests(APITestCase):
    def setUp(self):
        category = Category.objects.create(name='Tees')
        self.tee = Product.objects.create(
            name='Essential Tee', sku='T-1', category=category, price=Decimal('1000.00'), status='published'
        )
        variant = ProductVariant.objects.create(product=self.tee, color='Black', size='S', stock_quantity=5)
        self.user = User.objects.create_user('asha', ' Asha@Example.com ', 'a-long-Password-1!')
        self.address = Address.objects.create(
            user=self.user, full_name='Asha', phone='+91 98765 43210', line1='1 MG Road',
            city='Bengaluru', state='KA', postal_code='560001',
        )
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=cart, product=self.tee, variant=variant, quantity=2)
        self.client.force_authenticate(self.user)

    def checkout(self):
        with mock.patch.object(meta_capi.threading, 'Thread', ImmediateThread), \
                mock.patch.object(meta_capi, 'send_event') as send, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                '/api/orders/checkout/',
                {
                    'shipping_address': self.address.id, 'billing_address': self.address.id,
                    'payment_method': 'cod', 'fbp': 'fb.1.2.3', 'fbc': '',
                },
                format='json', HTTP_USER_AGENT='TestBrowser', HTTP_X_FORWARDED_FOR='203.0.113.7, 10.0.0.1',
            )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json(), send

    def test_cod_order_sends_one_hashed_purchase(self):
        data, send = self.checkout()
        send.assert_called_once()
        event = send.call_args.args[0]
        self.assertEqual(event['event_name'], 'Purchase')
        self.assertEqual(event['event_id'], f"purchase_{data['order_number']}")
        self.assertEqual(event['action_source'], 'website')
        self.assertEqual(event['event_source_url'], 'https://shop.example/checkout')
        self.assertEqual(event['user_data'], {
            'client_ip_address': '203.0.113.7',
            'client_user_agent': 'TestBrowser',
            'fbp': 'fb.1.2.3',
            'em': [hashlib.sha256(b'asha@example.com').hexdigest()],
            'ph': [hashlib.sha256(b'919876543210').hexdigest()],
        })
        custom = event['custom_data']
        self.assertEqual(custom['value'], data['grand_total'])
        self.assertEqual(custom['currency'], 'INR')
        self.assertEqual(custom['contents'], [{'id': self.tee.slug, 'quantity': 2, 'item_price': 1000.0}])

        order = Order.objects.get()
        self.assertIsNone(order.meta_context)
        with mock.patch.object(meta_capi, 'queue_purchase') as queue:
            services.finalize_order(order)
        queue.assert_not_called()
        self.assertEqual(data['items'][0]['variant'], ProductVariant.objects.get().id)

    @override_settings(META_CAPI_ACCESS_TOKEN='')
    def test_off_without_a_token(self):
        _, send = self.checkout()
        send.assert_not_called()
        self.assertIsNone(Order.objects.get().meta_context)

    def test_failure_never_affects_the_order(self):
        with mock.patch.object(meta_capi, 'purchase_event', side_effect=RuntimeError('boom')), \
                self.assertLogs('orders.meta_capi', 'ERROR'):
            _, send = self.checkout()
        send.assert_not_called()
        self.assertTrue(Order.objects.get().is_finalized)

    def test_phone_normalisation(self):
        for raw in ('9876543210', '09876543210', '+91-98765-43210'):
            self.assertEqual(meta_capi._normalise_phone(raw), '919876543210')
        self.assertEqual(meta_capi._normalise_phone(None), '')
