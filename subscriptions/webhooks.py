import json
import logging

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from dodopayments import DodoPayments
from rest_framework.decorators import api_view, authentication_classes, permission_classes, schema
from rest_framework.permissions import AllowAny
from rest_framework.schemas.openapi import AutoSchema
from standardwebhooks.webhooks import WebhookVerificationError

from accounts.models import User

from .models import Invoice, PaymentMethod, Subscription

logger = logging.getLogger(__name__)


def _get_dodo_client():
    return DodoPayments(
        bearer_token=settings.DODO_PAYMENTS_API_KEY,
        environment="test_mode" if settings.DEBUG else "live_mode",
    )


def _select_saved_payment_method(payment_methods, event_data):
    payment_method_id = event_data.get("payment_method_id")
    if payment_method_id:
        for item in payment_methods:
            if getattr(item, "payment_method_id", None) == payment_method_id:
                return item

    card_last_four = event_data.get("card_last_four")
    card_network = (event_data.get("card_network") or "").strip().lower()

    if card_last_four:
        for item in payment_methods:
            card = getattr(item, "card", None)
            method_last_four = getattr(card, "last4_digits", None)
            method_network = (getattr(card, "card_network", "") or "").strip().lower()
            if method_last_four == card_last_four and (
                not card_network or not method_network or method_network == card_network
            ):
                return item

    recurring_methods = [
        item for item in payment_methods if getattr(item, "recurring_enabled", False)
    ]
    if len(recurring_methods) == 1:
        return recurring_methods[0]
    if recurring_methods:
        recurring_methods.sort(
            key=lambda item: (
                getattr(item, "last_used_at", None).timestamp()
                if getattr(item, "last_used_at", None)
                else 0
            ),
            reverse=True,
        )
        return recurring_methods[0]

    if len(payment_methods) == 1:
        return payment_methods[0]

    if payment_methods:
        payment_methods.sort(
            key=lambda item: (
                getattr(item, "last_used_at", None).timestamp()
                if getattr(item, "last_used_at", None)
                else 0
            ),
            reverse=True,
        )
        return payment_methods[0]

    return None


def _sync_payment_method(invoice, event_data):
    customer = event_data.get("customer", {}) or {}
    customer_id = customer.get("customer_id")
    if not customer_id:
        return None

    try:
        response = _get_dodo_client().customers.retrieve_payment_methods(customer_id)
    except Exception:
        logger.warning("Could not retrieve saved payment methods from Dodo")
        return None

    items = list(getattr(response, "items", []) or [])
    payment_method_data = _select_saved_payment_method(items, event_data)
    payment_method_id = getattr(payment_method_data, "payment_method_id", None) or event_data.get("payment_method_id")
    if not payment_method_id:
        return None

    card = getattr(payment_method_data, "card", None) if payment_method_data else None
    payment_method, _created = PaymentMethod.objects.update_or_create(
        dodo_payment_method_id=payment_method_id,
        defaults={
            "user": invoice.user,
            "payment_type": PaymentMethod.PaymentType.CARD,
            "dodo_customer_id": customer_id,
            "card_last_four": getattr(card, "last4_digits", None) or event_data.get("card_last_four") or "",
            "card_brand": getattr(card, "card_network", None) or event_data.get("card_network") or "",
            "card_expiry_month": getattr(card, "expiry_month", None) or "",
            "card_expiry_year": getattr(card, "expiry_year", None) or "",
            "is_default": True,
            "is_active": True,
            "billing_address": event_data.get("billing") or {},
        },
    )

    PaymentMethod.objects.filter(
        user=invoice.user,
        is_default=True,
    ).exclude(pk=payment_method.pk).update(is_default=False)

    return payment_method


def _extract_billing_address(event_data, payment_method=None):
    billing = (event_data or {}).get("billing") or {}
    if billing:
        return billing
    if payment_method and getattr(payment_method, "billing_address", None):
        return payment_method.billing_address
    return {}


class DodoWebhookSchema(AutoSchema):
    def get_tags(self, path, method):
        return ["Subscription"]

    def get_operation_id(self, path, method):
        return "dodo_webhook"

    def get_request_body(self, path, method):
        if method.upper() != "POST":
            return {}
        return {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "description": "Dodo event type, for example payment.succeeded.",
                            },
                            "data": {
                                "type": "object",
                                "description": "Webhook event payload.",
                                "properties": {
                                    "payment_id": {
                                        "type": "string",
                                        "description": "Dodo payment identifier.",
                                    },
                                    "subscription_id": {
                                        "type": "string",
                                        "description": "Dodo subscription identifier when available.",
                                    },
                                    "metadata": {
                                        "type": "object",
                                        "properties": {
                                            "invoice_number": {
                                                "type": "string",
                                                "description": "Invoice number stored in the checkout metadata.",
                                            }
                                        },
                                    },
                                },
                            },
                        },
                        "required": ["type", "data"],
                    }
                }
            }
        }


@csrf_exempt
@api_view(["POST"])
@schema(DodoWebhookSchema())
@authentication_classes([])
@permission_classes([AllowAny])
@require_http_methods(["POST"])
def dodo_webhook(request):
    if not settings.DODO_WEBHOOK_SECRET:
        logger.error("Dodo webhook signing secret is not configured")
        return JsonResponse({"status": "unavailable"}, status=503)

    try:
        body = request.body.decode("utf-8")
        headers = {name.lower(): value for name, value in request.headers.items()}
        _get_dodo_client().webhooks.unwrap(body, headers=headers, key=settings.DODO_WEBHOOK_SECRET)
        event = json.loads(body)
    except (ValueError, WebhookVerificationError):
        return JsonResponse({"status": "invalid_webhook"}, status=400)

    if not isinstance(event, dict) or not isinstance(event.get("data"), dict) or not event.get("type"):
        return JsonResponse({"status": "invalid_webhook"}, status=400)
    event_type = event["type"]
    data = event["data"]
    try:
        if event_type == "payment.succeeded":
            return handle_payment_succeeded(data)
        if event_type == "payment.failed":
            handle_payment_failed(data)
        if event_type == "subscription.active":
            handle_subscription_active(data)
        if event_type == "subscription.cancelled":
            handle_subscription_cancelled(data)
        # Subscription status events do not represent an additional charge.
        # Initial and recurring payments are both applied by payment.succeeded.
    except (Invoice.DoesNotExist, Subscription.DoesNotExist):
        return JsonResponse({"status": "retry"}, status=503)
    except Exception:
        logger.error("Could not apply Dodo event %s", event_type)
        return JsonResponse({"status": "retry"}, status=503)

    return JsonResponse({"status": "success"})


def _new_renewal_invoice(subscription, previous_invoice):
    return Invoice(
        user_id=subscription.user_id,
        subscription=subscription,
        package_plan_id=subscription.package_plan_id,
        payment_method_id=subscription.payment_method_id,
        currency_id=previous_invoice.currency_id if previous_invoice else subscription.currency_id,
        amount=previous_invoice.amount if previous_invoice else subscription.price,
        tax=previous_invoice.tax if previous_invoice else 0,
        total=previous_invoice.total if previous_invoice else subscription.price,
        due_date=timezone.now(),
        metadata={"source": "subscription_renewal", "auto_renew": subscription.auto_renew},
    )


def _stop_dodo_renewal(provider, subscription_id):
    remote = provider.update(subscription_id, cancel_at_next_billing_date=True)
    if getattr(remote, "cancel_at_next_billing_date", None) is None:
        remote = provider.retrieve(subscription_id)
    if remote.cancel_at_next_billing_date is not True and remote.status not in {"cancelled", "expired", "failed"}:
        raise RuntimeError("Dodo did not confirm the end of auto-renew")


@transaction.atomic
def handle_subscription_active(event_data):
    subscription_id = event_data.get("subscription_id")
    invoice_number = (event_data.get("metadata") or {}).get("invoice_number")
    if not subscription_id or not invoice_number:
        return
    invoice = Invoice.objects.filter(invoice_number=invoice_number).first()
    if not invoice:
        return
    User.objects.select_for_update().get(pk=invoice.user_id)
    invoice.refresh_from_db()
    if (invoice.metadata or {}).get("payment_provider", "dodo") != "dodo":
        return
    if invoice.status in {Invoice.Status.PENDING, Invoice.Status.CANCELLED} and not invoice.dodo_subscription_id:
        invoice.dodo_subscription_id = subscription_id
        invoice.save(update_fields=["dodo_subscription_id", "updated_at"])


@transaction.atomic
def handle_payment_succeeded(event_data):
    payment_id = event_data.get("payment_id")
    subscription_id = event_data.get("subscription_id")
    invoice_number = (event_data.get("metadata") or {}).get("invoice_number")
    if not payment_id or not (invoice_number or subscription_id):
        return JsonResponse({"status": "missing_payment_reference"}, status=400)

    invoice = Invoice.objects.filter(invoice_number=invoice_number).first() if invoice_number else None
    if invoice is None and subscription_id:
        invoice = Invoice.objects.filter(
            dodo_subscription_id=subscription_id,
            status__in=[Invoice.Status.PENDING, Invoice.Status.CANCELLED, Invoice.Status.PAID],
        ).first()
    subscription = (
        Subscription.objects.filter(dodo_subscription_id=subscription_id).first()
        if subscription_id else None
    )
    if invoice is None and subscription is None:
        raise Invoice.DoesNotExist

    user_id = invoice.user_id if invoice else subscription.user_id
    User.objects.select_for_update().get(pk=user_id)
    if invoice:
        invoice.refresh_from_db()
        if (invoice.metadata or {}).get("payment_provider", "dodo") != "dodo":
            return JsonResponse({"status": "invoice_mismatch"}, status=400)
        subscription_id = subscription_id or invoice.dodo_subscription_id

    # Resolve again after taking the lock. The first delivery may have just
    # created the provider subscription or linked it to its original invoice.
    if subscription_id:
        subscription = Subscription.objects.filter(dodo_subscription_id=subscription_id).first()
        if not subscription and invoice and invoice.dodo_subscription_id == subscription_id:
            subscription = invoice.subscription
    if subscription and (
        subscription.user_id != user_id
        or (invoice and subscription.package_plan_id != invoice.package_plan_id)
    ):
        return JsonResponse({"status": "invoice_mismatch"}, status=400)
    if Invoice.objects.filter(dodo_payment_id=payment_id, status=Invoice.Status.PAID).exists():
        return JsonResponse({"status": "already_processed"})

    if invoice and invoice.dodo_subscription_id not in (None, "", subscription_id):
        return JsonResponse({"status": "invoice_mismatch"}, status=400)

    # Dodo can include the original checkout metadata on subsequent charges.
    # A distinct charge gets its own invoice and must not overwrite that receipt.
    if not invoice or invoice.status == Invoice.Status.PAID:
        if not subscription:
            return JsonResponse({"status": "invoice_already_paid"}, status=409)
        invoice = _new_renewal_invoice(subscription, invoice)
    elif subscription:
        invoice.subscription = subscription
        invoice.metadata = {**(invoice.metadata or {}), "auto_renew": subscription.auto_renew}
    elif subscription_id:
        # Pre-existing checkout links can still complete after another purchase.
        previous_contracts = list(Subscription.objects.filter(
            user_id=user_id, auto_renew=True, dodo_subscription_id__isnull=False,
        ).exclude(dodo_subscription_id=""))
        one_term = (invoice.metadata or {}).get("auto_renew") is False
        if previous_contracts or one_term:
            provider = _get_dodo_client().subscriptions
            for previous in previous_contracts:
                remote = provider.retrieve(previous.dodo_subscription_id)
                if not remote.cancel_at_next_billing_date and remote.status not in {"cancelled", "expired", "failed"}:
                    _stop_dodo_renewal(provider, previous.dodo_subscription_id)
                previous.disable_auto_renew()
            if one_term:
                # A duration-based checkout product can still create a recurring contract.
                _stop_dodo_renewal(provider, subscription_id)

    payment_method = _sync_payment_method(invoice, event_data)
    if payment_method:
        invoice.payment_method = payment_method
    invoice.billing_address = _extract_billing_address(event_data, payment_method) or invoice.billing_address
    invoice.mark_as_paid(payment_id=payment_id, subscription_id=subscription_id)
    return JsonResponse({
        "status": "success",
        "invoice": invoice.invoice_number,
        "payment_id": payment_id,
        "subscription_id": subscription_id,
    })


def handle_payment_failed(event_data):
    invoice_number = (event_data.get("metadata") or {}).get("invoice_number")
    if not invoice_number:
        return
    pending = Invoice.objects.filter(invoice_number=invoice_number, status=Invoice.Status.PENDING)
    invoice = pending.first()
    if invoice and (invoice.metadata or {}).get("payment_provider", "dodo") == "dodo":
        pending.update(
            status=Invoice.Status.CANCELLED, updated_at=timezone.now(),
        )


@transaction.atomic
def handle_subscription_cancelled(event_data):
    subscription_id = event_data.get("subscription_id")
    if not subscription_id:
        return
    subscription = Subscription.objects.filter(dodo_subscription_id=subscription_id).first()
    if not subscription:
        if Invoice.objects.filter(dodo_subscription_id=subscription_id, subscription__isnull=False).exists():
            return  # A new provider contract already replaced this one.
        raise Subscription.DoesNotExist
    User.objects.select_for_update().get(pk=subscription.user_id)
    subscription.refresh_from_db()
    if subscription.dodo_subscription_id != subscription_id:
        return
    if subscription.is_active():
        subscription.disable_auto_renew()
    else:
        subscription.cancel()
