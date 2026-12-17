"""Dodo payment completion must persist the invoice subscription link."""

import json
from datetime import datetime, timezone as utc_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from standardwebhooks import Webhook

from accounts.models import User
from subscriptions.models import Currency, Duration, Invoice, Package, PackagePlan, PackagePlanPrice, Subscription
from subscriptions.webhooks import handle_payment_succeeded


@override_settings(DODO_PAYMENTS_API_KEY="test-key", DODO_WEBHOOK_SECRET="whsec_dGVzdC1zZWNyZXQ=")
class DodoInvoiceSubscriptionLinkTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="dodo-buyer@example.com", password="password123", full_name="Dodo Buyer",
        )
        currency = Currency.objects.create(code="NPR", name="Nepalese Rupee")
        duration = Duration.objects.create(name="Monthly", days=30)
        package = Package.objects.create(title="Pro", description="Paid plan")
        plan = PackagePlan.objects.create(package=package, duration=duration)
        self.invoice = Invoice.objects.create(
            user=self.user, package_plan=plan, amount=Decimal("100.00"),
            total=Decimal("100.00"), currency=currency,
            due_date=timezone.now() + timezone.timedelta(days=1),
        )
        self.client = APIClient()

    def post_event(self, event_type, data, event_id="evt_test"):
        now = datetime.now(utc_timezone.utc)
        body = json.dumps({"type": event_type, "data": data})
        return self.client.post(
            "/api/webhook/dodo/", body, content_type="application/json",
            HTTP_WEBHOOK_ID=event_id,
            HTTP_WEBHOOK_TIMESTAMP=str(int(now.timestamp())),
            HTTP_WEBHOOK_SIGNATURE=Webhook(settings.DODO_WEBHOOK_SECRET).sign(event_id, now, body),
        )

    def test_payment_success_saves_subscription_on_invoice(self):
        event = {
            "payment_id": "pay_invoice_link_test",
            "subscription_id": "sub_invoice_link_test",
            "metadata": {"invoice_number": self.invoice.invoice_number},
        }

        response = self.post_event("payment.succeeded", event)

        self.invoice.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)
        self.assertIsNotNone(self.invoice.subscription_id)
        self.assertEqual(self.invoice.subscription.status, Subscription.Status.ACTIVE)
        self.assertEqual(self.invoice.subscription.dodo_subscription_id, event["subscription_id"])

        original_expiry = self.invoice.subscription.expires_at
        self.post_event("payment.succeeded", event, event_id="another_delivery")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.subscription.expires_at, original_expiry)
        self.assertEqual(Subscription.objects.filter(user=self.user, package_plan=self.invoice.package_plan).count(), 1)

    def test_unsigned_and_subscription_active_events_do_not_grant_access(self):
        data = {
            "payment_id": "pay_first",
            "subscription_id": "sub_test",
            "metadata": {"invoice_number": self.invoice.invoice_number},
        }
        unauthenticated = self.client.post(
            "/api/webhook/dodo/", {"type": "payment.succeeded", "data": data}, format="json",
        )
        self.assertEqual(unauthenticated.status_code, 400)
        self.assertEqual(self.post_event("subscription.active", data).status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PENDING)
        self.assertIsNone(self.invoice.subscription_id)

        self.assertEqual(self.post_event("payment.failed", data).status_code, 200)
        payment = {"payment_id": "pay_first", "subscription_id": "sub_test"}
        self.assertEqual(self.post_event("payment.succeeded", payment).status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)

    def test_failed_payment_cancels_existing_dodo_invoice_without_provider_key(self):
        data = {"metadata": {"invoice_number": self.invoice.invoice_number}}
        self.assertEqual(self.post_event("payment.failed", data).status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.CANCELLED)

    def test_one_term_dodo_purchase_turns_off_provider_renewal(self):
        self.invoice.metadata = {"auto_renew": False}
        self.invoice.save(update_fields=["metadata"])
        data = {
            "payment_id": "pay_one_term",
            "subscription_id": "sub_one_term",
            "metadata": {"invoice_number": self.invoice.invoice_number},
        }
        with patch("subscriptions.webhooks._get_dodo_client") as client:
            client.return_value.subscriptions.update.return_value = SimpleNamespace(
                cancel_at_next_billing_date=True, status="active",
            )
            self.assertEqual(handle_payment_succeeded(data).status_code, 200)
            client.return_value.subscriptions.update.assert_called_once_with(
                "sub_one_term", cancel_at_next_billing_date=True,
            )
        self.invoice.refresh_from_db()
        self.assertFalse(self.invoice.subscription.auto_renew)

    def test_payment_can_retry_after_activation_fails(self):
        data = {
            "payment_id": "pay_retry",
            "subscription_id": "sub_retry",
            "metadata": {"invoice_number": self.invoice.invoice_number},
        }
        with patch.object(Subscription, "get_or_create_subscription", side_effect=RuntimeError):
            self.assertEqual(self.post_event("payment.succeeded", data).status_code, 503)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PENDING)
        self.assertEqual(self.post_event("payment.succeeded", data).status_code, 200)
        self.invoice.refresh_from_db()
        self.assertIsNotNone(self.invoice.subscription_id)

    def test_renewal_with_original_metadata_extends_once_and_preserves_original_invoice(self):
        data = {
            "payment_id": "pay_initial",
            "subscription_id": "sub_renew",
            "metadata": {"invoice_number": self.invoice.invoice_number},
        }
        self.assertEqual(self.post_event("payment.succeeded", data).status_code, 200)
        self.invoice.refresh_from_db()
        subscription = self.invoice.subscription
        expiry = subscription.expires_at
        renewal = {**data, "payment_id": "pay_renewal"}
        self.assertEqual(self.post_event("subscription.renewed", renewal).status_code, 200)
        self.assertEqual(self.post_event("payment.succeeded", renewal).status_code, 200)
        self.assertEqual(self.post_event("payment.succeeded", renewal).status_code, 200)
        self.invoice.refresh_from_db()
        subscription.refresh_from_db()
        self.assertEqual(self.invoice.dodo_payment_id, "pay_initial")
        self.assertEqual(Invoice.objects.filter(subscription=subscription, status=Invoice.Status.PAID).count(), 2)
        self.assertEqual(subscription.expires_at, expiry + timezone.timedelta(days=30))

    def test_mid_term_purchase_controls_web_usage_until_the_new_term_expires(self):
        annual = PackagePlan.objects.create(
            package=Package.objects.create(title="Basic", description="Basic tier"),
            duration=Duration.objects.create(name="Annual", days=365),
            max_qrs=3,
        )
        old_invoice = Invoice.objects.create(
            user=self.user, package_plan=annual, amount=Decimal("100.00"),
            total=Decimal("100.00"), currency=self.invoice.currency,
            due_date=timezone.now() + timezone.timedelta(days=1),
        )
        old_invoice.metadata = {"auto_renew": False}
        old_invoice.mark_as_paid(subscription_id="sub_old_plan")
        self.client.force_authenticate(self.user)
        base = "/api/v1.1/user/subscriptions/"
        self.assertEqual(self.client.get(base + "usage/").data["package_title"], "Basic")

        old_plan = {"subscription_id": str(old_invoice.subscription_id)}
        with patch("subscriptions.normal_user.views.PaymentViewSet._get_dodo_client") as client:
            blocked = self.client.post(base + "payments/enable-auto-renew/", old_plan)
            self.assertEqual(blocked.status_code, 409)
            client.assert_not_called()

        data = {"payment_id": "pay_upgrade", "metadata": {"invoice_number": self.invoice.invoice_number}}
        self.assertEqual(self.post_event("payment.succeeded", data).status_code, 200)
        self.invoice.refresh_from_db()
        self.assertLess(self.invoice.subscription.expires_at, old_invoice.subscription.expires_at)
        self.assertEqual(self.client.get(base + "usage/").data["package_title"], "Pro")
        billing = self.client.get(base + "payments/status/", {"invoice_number": self.invoice.invoice_number})
        self.assertEqual(billing.data["subscription"]["end_date"], self.invoice.subscription.expires_at)
        self.assertEqual(self.client.post(base + "payments/enable-auto-renew/", old_plan).status_code, 409)

        Subscription.objects.filter(pk=self.invoice.subscription_id).update(
            expires_at=timezone.now() - timezone.timedelta(seconds=1),
        )
        self.assertEqual(self.client.get(base + "usage/").data["package_title"], "Basic")

    def test_web_renewal_controls_update_local_state_only_on_dodo_success(self):
        self.invoice.mark_as_paid(subscription_id="sub_controls")
        subscription = self.invoice.subscription
        expiry = subscription.expires_at
        self.client.force_authenticate(self.user)
        base = "/api/v1.1/user/subscriptions/payments/"
        payload = {"subscription_id": str(subscription.pk)}
        with patch("subscriptions.normal_user.views.PaymentViewSet._get_dodo_client") as client:
            update = client.return_value.subscriptions.update
            update.side_effect = RuntimeError
            self.assertEqual(self.client.post(base + "disable-auto-renew/", payload).status_code, 502)
            subscription.refresh_from_db()
            self.assertTrue(subscription.auto_renew)

            update.side_effect = None
            update.return_value = SimpleNamespace(cancel_at_next_billing_date=True, status="active")
            self.assertEqual(self.client.post(base + "disable-auto-renew/", payload).status_code, 200)
            update.assert_called_with("sub_controls", cancel_at_next_billing_date=True)
            subscription.refresh_from_db()
            self.assertFalse(subscription.auto_renew)
            self.assertEqual(subscription.expires_at, expiry)
            self.assertTrue(subscription.is_active())

            update.return_value = SimpleNamespace(cancel_at_next_billing_date=False, status="active")
            self.assertEqual(self.client.post(base + "enable-auto-renew/", payload).status_code, 200)
            update.assert_called_with("sub_controls", cancel_at_next_billing_date=False)
            subscription.refresh_from_db()
            self.assertTrue(subscription.auto_renew)

    @override_settings(ESEWA_PRODUCT_CODE="TEST", ESEWA_SECRET_KEY="test", ESEWA_CALLBACK_BASE_URL="https://example.test")
    def test_web_checkout_reuses_a_pending_order_and_guards_cross_provider_overlap(self):
        price = PackagePlanPrice.objects.create(
            package_plan=self.invoice.package_plan, currency=self.invoice.currency,
            price=self.invoice.total, dodo_product_id="prod_test",
        )
        self.client.force_authenticate(self.user)
        path = "/api/v1.1/user/subscriptions/payments/"
        payload = {
            "package_plan_id": str(price.package_plan_id),
            "package_plan_price_id": str(price.pk),
            "auto_renew": True,
        }
        with patch("subscriptions.normal_user.views.PaymentViewSet._get_dodo_client") as client:
            create = client.return_value.checkout_sessions.create
            create.return_value = {"session_id": "session_test", "checkout_url": "https://example.test/order"}
            self.invoice.metadata = {"payment_provider": "esewa"}
            self.invoice.save(update_fields=["metadata"])
            self.assertEqual(self.client.post(path, payload).status_code, 409)
            self.invoice.status = Invoice.Status.CANCELLED
            self.invoice.save(update_fields=["status"])
            first = self.client.post(path, payload)
            repeated = self.client.post(path, payload)
            esewa_payload = {**payload, "auto_renew": False}
            self.assertEqual(self.client.post(path + "esewa/initiate/", esewa_payload).status_code, 409)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(repeated.status_code, 201)
        self.assertEqual(first.data, repeated.data)
        create.assert_called_once()

    def test_next_paid_invoice_links_to_existing_subscription(self):
        first_event = {
            "payment_id": "pay_first_invoice",
            "subscription_id": "sub_existing_plan",
            "metadata": {"invoice_number": self.invoice.invoice_number},
        }
        handle_payment_succeeded(first_event)
        self.invoice.refresh_from_db()
        subscription = self.invoice.subscription
        first_expiry = subscription.expires_at

        next_invoice = Invoice.objects.create(
            user=self.user, package_plan=self.invoice.package_plan,
            amount=Decimal("100.00"), total=Decimal("100.00"),
            currency=self.invoice.currency,
            due_date=timezone.now() + timezone.timedelta(days=1),
        )
        next_event = {
            "payment_id": "pay_next_invoice",
            "subscription_id": "sub_existing_plan",
            "metadata": {"invoice_number": next_invoice.invoice_number},
        }

        response = handle_payment_succeeded(next_event)

        next_invoice.refresh_from_db()
        subscription.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(next_invoice.subscription_id, subscription.pk)
        self.assertEqual(subscription.expires_at, first_expiry + timezone.timedelta(days=30))
        self.assertEqual(Subscription.objects.filter(user=self.user, package_plan=self.invoice.package_plan).count(), 1)

    def test_new_contract_extends_same_plan_and_late_old_charge_keeps_current_contract(self):
        self.invoice.mark_as_paid(payment_id="pay_old", subscription_id="sub_old")
        expiry = self.invoice.subscription.expires_at
        replacement = Invoice.objects.create(
            user=self.user, package_plan=self.invoice.package_plan,
            amount=self.invoice.amount, total=self.invoice.total, currency=self.invoice.currency,
            due_date=timezone.now() + timezone.timedelta(days=1),
            metadata={"auto_renew": True},
        )
        new_charge = {
            "payment_id": "pay_replacement", "subscription_id": "sub_replacement",
            "metadata": {"invoice_number": replacement.invoice_number},
        }
        with patch("subscriptions.webhooks._get_dodo_client") as client:
            provider = client.return_value.subscriptions
            provider.retrieve.return_value = SimpleNamespace(cancel_at_next_billing_date=False, status="active")
            provider.update.return_value = SimpleNamespace(cancel_at_next_billing_date=True, status="active")
            self.assertEqual(handle_payment_succeeded(new_charge).status_code, 200)
            provider.update.assert_called_once_with("sub_old", cancel_at_next_billing_date=True)
        old_charge = {"payment_id": "pay_old_late", "subscription_id": "sub_old"}
        self.assertEqual(self.post_event("payment.succeeded", old_charge).status_code, 200)
        self.assertEqual(self.post_event("subscription.cancelled", old_charge).status_code, 200)
        subscription = Subscription.objects.get(pk=self.invoice.subscription_id)
        self.assertEqual(subscription.dodo_subscription_id, "sub_replacement")
        self.assertTrue(subscription.auto_renew)
        self.assertEqual(subscription.expires_at, expiry + timezone.timedelta(days=60))
