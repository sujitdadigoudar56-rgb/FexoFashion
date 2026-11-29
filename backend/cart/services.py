"""Guest bags and the merge into a customer's bag at sign-in.

A guest bag is a Cart without a user, found by a random token kept in
`session_key`. Only tokens issued here are honoured. The storefront holds the
token in an httpOnly cookie and sends it as the X-Cart-Id header.
"""

import secrets

from django.db import transaction

from .models import Cart


def find_guest_cart(token):
    if not token:
        return None
    return Cart.objects.filter(session_key=token, user__isnull=True).first()


def create_guest_cart():
    return Cart.objects.create(session_key=secrets.token_urlsafe(32))


@transaction.atomic
def merge_guest_cart(token, user):
    """Move a guest bag into `user`'s bag and delete it. Quantities of the
    same product variant (size + colour) are added together, capped at the
    stock available. Does nothing if the guest bag no longer exists, so
    concurrent requests can't merge it twice."""
    if not token:
        return
    # Locked until commit: a second request waits, then finds it gone.
    guest = Cart.objects.select_for_update().filter(session_key=token, user__isnull=True).first()
    if guest is None:
        return
    cart, _ = Cart.objects.get_or_create(user=user)

    for item in guest.items.select_related('variant'):
        same = cart.items.filter(product_id=item.product_id, variant_id=item.variant_id)
        quantity = item.quantity + sum(line.quantity for line in same)
        # The guest's row is the one kept, so the line ids ticked for
        # checkout before signing in still point at it afterwards.
        same.delete()
        if item.variant:
            quantity = min(quantity, item.variant.stock_quantity)
        if quantity:
            item.cart = cart
            item.quantity = quantity
            item.save(update_fields=['cart', 'quantity'])

    if guest.coupon and not cart.coupon:
        cart.coupon = guest.coupon
        cart.save(update_fields=['coupon', 'updated_at'])
    guest.delete()
