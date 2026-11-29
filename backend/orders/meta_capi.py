"""Meta Conversions API: the server-side copy of the storefront's Purchase
pixel event. Both use the event id `purchase_<order_number>`, so Meta counts
the order once.

Off unless META_CAPI_ACCESS_TOKEN is set. The browser details Meta matches on
are saved with the order at checkout, because an online payment may be
confirmed later by the Razorpay webhook, and are deleted once the event is
queued. Nothing here is allowed to affect the order itself.

Docs: https://developers.facebook.com/docs/marketing-api/conversions-api
"""

import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction

log = logging.getLogger(__name__)

TIMEOUT = 10


def is_configured():
    return bool(settings.META_CAPI_ACCESS_TOKEN and settings.META_PIXEL_ID)


def browser_context(request):
    """What to remember about the checkout request; None while the API is off.
    `fbp`/`fbc` are the pixel's cookies, which the storefront sends in the body
    (they belong to its domain, not this one)."""
    if not is_configured():
        return None
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
    return {
        'client_ip_address': forwarded or request.META.get('REMOTE_ADDR', ''),
        'client_user_agent': request.META.get('HTTP_USER_AGENT', '')[:512],
        'fbp': str(request.data.get('fbp') or '')[:255],
        'fbc': str(request.data.get('fbc') or '')[:512],
    }


def _sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _normalise_phone(phone):
    """Digits with country code, as Meta expects; bare 10-digit numbers are Indian."""
    digits = re.sub(r'\D', '', phone or '').lstrip('0')
    return f'91{digits}' if len(digits) == 10 else digits


def purchase_event(order, context):
    address = order.shipping_address
    profile = getattr(order.user, 'profile', None)
    email = (order.user.email or '').strip().lower()
    phone = _normalise_phone((address and address.phone) or (profile and profile.phone))

    user_data = {key: value for key, value in context.items() if value}
    if email:
        user_data['em'] = [_sha256(email)]
    if phone:
        user_data['ph'] = [_sha256(phone)]

    items = list(order.items.select_related('product'))
    # The slug is the product ID in every pixel event too.
    contents = [
        {'id': item.product.slug, 'quantity': item.quantity, 'item_price': float(item.unit_price)}
        for item in items
        if item.product
    ]
    return {
        'event_name': 'Purchase',
        'event_time': int(time.time()),
        'event_id': f'purchase_{order.order_number}',
        'action_source': 'website',
        'event_source_url': f"{settings.FRONTEND_URL.rstrip('/')}/checkout",
        'user_data': user_data,
        'custom_data': {
            'value': float(order.grand_total),
            'currency': 'INR',
            'content_type': 'product',
            'content_ids': [c['id'] for c in contents],
            'contents': contents,
            'num_items': sum(item.quantity for item in items),
            'order_id': order.order_number,
        },
    }


def send_event(event):
    payload = {'data': [event], 'access_token': settings.META_CAPI_ACCESS_TOKEN}
    if settings.META_CAPI_TEST_EVENT_CODE:
        payload['test_event_code'] = settings.META_CAPI_TEST_EVENT_CODE
    request = urllib.request.Request(
        f'https://graph.facebook.com/{settings.META_GRAPH_VERSION}/{settings.META_PIXEL_ID}/events',
        data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT):
            pass
    except urllib.error.HTTPError as exc:
        log.warning('Meta CAPI rejected %s: %s %s', event['event_id'], exc.code, exc.read().decode(errors='replace'))
    except OSError as exc:
        log.warning('Meta CAPI unreachable for %s: %s', event['event_id'], exc)


def queue_purchase(order, context):
    """Send the Purchase once the surrounding transaction commits, off the
    request thread. A failed send is logged and not retried."""

    def dispatch():
        try:
            event = purchase_event(order, context)
            threading.Thread(target=send_event, args=(event,), daemon=True).start()
        except Exception:
            log.exception('Could not queue the Meta Purchase event for %s', order.order_number)

    if is_configured():
        transaction.on_commit(dispatch)
