from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from orders.models import Coupon
from products.models import Product, ProductVariant

from . import services
from .models import Cart, CartItem
from .serializers import CartSerializer, empty_cart_data, parse_item_ids

# The bag works signed in or as a guest. Signed-in customers have one Cart per
# user. Guests have a Cart found by the X-Cart-Id header (see services.py),
# which is merged into the user's Cart on the first request that carries both
# a sign-in token and the header.

GUEST_CART_HEADER = 'X-Cart-Id'
# Tells the storefront to forget its guest cart id.
CLEAR_GUEST_CART_HEADER = 'X-Cart-Clear'


def _to_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _error(message):
    return Response({'detail': message}, status=status.HTTP_400_BAD_REQUEST)


def _stock_error(product, variant, in_bag=0):
    name = f'{product.name} in size {variant.size}'
    if not variant.stock_quantity:
        return _error(f'{name} is out of stock.')
    already = f' You already have {in_bag} in your bag.' if in_bag else ''
    return _error(f'Only {variant.stock_quantity} left of {name}.{already}')


class CartViewBase(APIView):
    permission_classes = [permissions.AllowAny]

    def find_cart(self, request):
        """The requester's bag, or None for a guest who doesn't have one yet."""
        token = request.headers.get(GUEST_CART_HEADER)
        if request.user.is_authenticated:
            services.merge_guest_cart(token, request.user)
            cart, _ = Cart.objects.get_or_create(user=request.user)
            return cart
        return services.find_guest_cart(token)

    def cart_response(self, request, cart, selected_ids=None, code=status.HTTP_200_OK):
        if cart is None:
            return Response(empty_cart_data(), status=code)
        context = {'request': request, 'selected_ids': selected_ids}
        response = Response(CartSerializer(cart, context=context).data, status=code)
        if not request.user.is_authenticated:
            response[GUEST_CART_HEADER] = cart.session_key
        elif request.headers.get(GUEST_CART_HEADER):
            response[CLEAR_GUEST_CART_HEADER] = '1'
        return response

    def find_line(self, request, item_id):
        cart = self.find_cart(request)
        if cart is None:
            raise Http404
        return cart, get_object_or_404(CartItem, pk=item_id, cart=cart)


class CartAPIView(CartViewBase):
    """GET /api/cart/"""

    def get(self, request):
        selected_ids = parse_item_ids(request.query_params.get('items'))
        return self.cart_response(request, self.find_cart(request), selected_ids)


class CartAddAPIView(CartViewBase):
    """POST /api/cart/add/<slug>/ { variant, quantity }"""

    def post(self, request, slug):
        product = get_object_or_404(Product, slug=slug, status='published')
        quantity = max(1, _to_int(request.data.get('quantity'), 1))
        variant_id = _to_int(request.data.get('variant'), None)
        variant = ProductVariant.objects.filter(pk=variant_id, product=product).first() if variant_id else None
        if variant is None and product.variants.exists():
            return _error('Select a size.')

        cart = self.find_cart(request)
        line = cart.items.filter(product=product, variant=variant).first() if cart else None
        in_bag = line.quantity if line else 0
        if variant and in_bag + quantity > variant.stock_quantity:
            return _stock_error(product, variant, in_bag)

        # A guest bag is only created once there is something to put in it.
        cart = cart or services.create_guest_cart()
        item, created = CartItem.objects.get_or_create(cart=cart, product=product, variant=variant)
        item.quantity = quantity if created else item.quantity + quantity
        item.save()
        return self.cart_response(request, cart, code=status.HTTP_201_CREATED)


class CartUpdateAPIView(CartViewBase):
    """POST /api/cart/update/<item_id>/ { quantity }"""

    def post(self, request, item_id):
        cart, item = self.find_line(request, item_id)
        quantity = _to_int(request.data.get('quantity', 1) or 1, 1)
        if quantity <= 0:
            item.delete()
        else:
            # Lowering the quantity is always allowed, even if stock has since dropped.
            if item.variant and quantity > item.quantity and quantity > item.variant.stock_quantity:
                return _stock_error(item.product, item.variant)
            item.quantity = quantity
            item.save()
        return self.cart_response(request, cart)


class CartRemoveAPIView(CartViewBase):
    """POST /api/cart/remove/<item_id>/"""

    def post(self, request, item_id):
        cart, item = self.find_line(request, item_id)
        item.delete()
        return self.cart_response(request, cart)


class CartApplyCouponAPIView(CartViewBase):
    """POST /api/cart/coupon/apply/ { code }"""

    def post(self, request):
        cart = self.find_cart(request)
        code = (request.data.get('code') or '').strip().upper()
        coupon = Coupon.objects.filter(code=code).first()
        if not coupon or not coupon.is_valid:
            return _error('That coupon is invalid or expired.')
        if cart is None:
            return _error('Add something to your bag first.')
        cart.coupon = coupon
        cart.save()
        return self.cart_response(request, cart)
