from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from categories.models import Category
from orders.models import Coupon
from products.models import Product, ProductVariant

from .models import Cart, CartItem

User = get_user_model()


class CartTestCase(APITestCase):
    def setUp(self):
        category = Category.objects.create(name='Tees')
        self.tee = Product.objects.create(
            name='Essential Tee', sku='T-1', category=category, price=Decimal('1000.00'), status='published'
        )
        self.small = ProductVariant.objects.create(product=self.tee, color='Black', size='S', stock_quantity=5)
        self.medium = ProductVariant.objects.create(product=self.tee, color='Black', size='M', stock_quantity=3)
        self.sold_out = ProductVariant.objects.create(product=self.tee, color='Charcoal', size='S', stock_quantity=0)
        self.user = User.objects.create_user('asha', 'asha@example.com', 'a-long-Password-1!')

    def add(self, variant, quantity=1, guest=None, **headers):
        if guest:
            headers['HTTP_X_CART_ID'] = guest
        return self.client.post(
            f'/api/cart/add/{self.tee.slug}/',
            {'variant': variant.id if variant else None, 'quantity': quantity},
            format='json',
            **headers,
        )

    def sign_in(self):
        token, _ = Token.objects.get_or_create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')

    def user_lines(self):
        return {i.variant_id: i.quantity for i in CartItem.objects.filter(cart__user=self.user)}


class GuestCartTests(CartTestCase):
    def test_browsing_creates_no_cart(self):
        response = self.client.get('/api/cart/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'], [])
        self.assertEqual(response.json()['selection']['item_ids'], [])
        self.assertNotIn('X-Cart-Id', response)
        self.assertFalse(Cart.objects.exists())

    def test_add_view_update_remove(self):
        response = self.add(self.small, 2)
        self.assertEqual(response.status_code, 201)
        guest = response['X-Cart-Id']
        line = response.json()['items'][0]['id']

        again = self.add(self.small, 1, guest=guest)
        self.assertEqual(again['X-Cart-Id'], guest)
        self.assertEqual(again.json()['items'][0]['quantity'], 3)

        got = self.client.get('/api/cart/', HTTP_X_CART_ID=guest).json()
        self.assertEqual(got['subtotal'], 3000)

        updated = self.client.post(f'/api/cart/update/{line}/', {'quantity': 4}, format='json', HTTP_X_CART_ID=guest)
        self.assertEqual(updated.json()['items'][0]['quantity'], 4)
        removed = self.client.post(f'/api/cart/remove/{line}/', HTTP_X_CART_ID=guest)
        self.assertEqual(removed.json()['items'], [])

    def test_unknown_token_is_not_adopted(self):
        response = self.add(self.small, guest='chosen-by-the-client')
        self.assertNotEqual(response['X-Cart-Id'], 'chosen-by-the-client')

    def test_guests_cannot_touch_other_bags(self):
        line = self.add(self.small).json()['items'][0]['id']
        other = self.add(self.medium)['X-Cart-Id']
        for headers in ({}, {'HTTP_X_CART_ID': other}):
            self.assertEqual(self.client.post(f'/api/cart/remove/{line}/', **headers).status_code, 404)
            self.assertEqual(self.client.post(f'/api/cart/update/{line}/', {'quantity': 2}, **headers).status_code, 404)

    def test_size_required(self):
        response = self.add(None)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['detail'], 'Select a size.')
        self.assertFalse(Cart.objects.exists())

    def test_sold_out_and_over_stock_rejected(self):
        self.assertIn('out of stock', self.add(self.sold_out).json()['detail'])
        self.assertEqual(self.add(self.medium, 4).status_code, 400)
        self.assertFalse(Cart.objects.exists())

        guest = self.add(self.medium, 2)['X-Cart-Id']
        response = self.add(self.medium, 2, guest=guest)
        self.assertEqual(response.status_code, 400)
        self.assertIn('already have 2', response.json()['detail'])
        line = CartItem.objects.get()
        self.assertEqual(line.quantity, 2)
        over = self.client.post(f'/api/cart/update/{line.id}/', {'quantity': 4}, format='json', HTTP_X_CART_ID=guest)
        self.assertEqual(over.status_code, 400)

    def test_quantity_can_be_lowered_after_stock_drops(self):
        guest = self.add(self.small, 4)['X-Cart-Id']
        ProductVariant.objects.filter(pk=self.small.pk).update(stock_quantity=1)
        line = CartItem.objects.get()
        response = self.client.post(f'/api/cart/update/{line.id}/', {'quantity': 3}, format='json', HTTP_X_CART_ID=guest)
        self.assertEqual(response.status_code, 200)

    def test_coupon(self):
        Coupon.objects.create(code='TEN', discount_value=10)
        guest = self.add(self.small)['X-Cart-Id']
        response = self.client.post('/api/cart/coupon/apply/', {'code': 'ten'}, format='json', HTTP_X_CART_ID=guest)
        self.assertEqual(response.json()['coupon_code'], 'TEN')
        self.sign_in()
        merged = self.client.get('/api/cart/', HTTP_X_CART_ID=guest)
        self.assertEqual(merged.json()['coupon_code'], 'TEN')


class MergeTests(CartTestCase):
    def test_merge_adds_quantities_caps_at_stock_and_clears_guest(self):
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=cart, product=self.tee, variant=self.small, quantity=1)
        CartItem.objects.create(cart=cart, product=self.tee, variant=self.medium, quantity=2)
        guest = self.add(self.small, 2)['X-Cart-Id']
        self.add(self.medium, 3, guest=guest)
        ticked = set(CartItem.objects.filter(cart__session_key=guest).values_list('id', flat=True))

        self.sign_in()
        response = self.client.get('/api/cart/', HTTP_X_CART_ID=guest)

        self.assertEqual(response['X-Cart-Clear'], '1')
        # 1 + 2 small; 2 + 3 medium capped at the 3 in stock.
        self.assertEqual(self.user_lines(), {self.small.id: 3, self.medium.id: 3})
        self.assertEqual({i['id'] for i in response.json()['items']}, ticked)
        self.assertFalse(Cart.objects.filter(user__isnull=True).exists())

        # Sending the stale id again changes nothing.
        self.client.get('/api/cart/', HTTP_X_CART_ID=guest)
        self.assertEqual(self.user_lines(), {self.small.id: 3, self.medium.id: 3})

    def test_merge_into_new_account_keeps_the_bag(self):
        guest = self.add(self.small, 2)['X-Cart-Id']
        self.sign_in()
        self.client.get('/api/cart/', HTTP_X_CART_ID=guest)
        self.assertEqual(self.user_lines(), {self.small.id: 2})

    def test_merge_drops_what_has_sold_out(self):
        guest = self.add(self.small, 2)['X-Cart-Id']
        ProductVariant.objects.filter(pk=self.small.pk).update(stock_quantity=0)
        self.sign_in()
        self.client.get('/api/cart/', HTTP_X_CART_ID=guest)
        self.assertEqual(self.user_lines(), {})

    def test_signed_in_cart_still_works(self):
        self.sign_in()
        response = self.add(self.small)
        self.assertEqual(response.status_code, 201)
        self.assertNotIn('X-Cart-Id', response)
        self.assertEqual(self.user_lines(), {self.small.id: 1})
