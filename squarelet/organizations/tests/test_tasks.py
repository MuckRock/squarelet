# Django
from django.core.files.base import ContentFile
from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone
from django.utils.timezone import get_current_timezone

# Standard Library
import base64
import threading
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import BytesIO

# Third Party
import pytest
import requests
import stripe
import weasyprint
from dateutil.relativedelta import relativedelta
from freezegun import freeze_time
from PIL import Image

# Squarelet
from squarelet.organizations import tasks
from squarelet.organizations.models import (
    Charge,
    Customer,
    Invoice,
    PaymentMethod,
    Subscription,
    SubscriptionItem,
)
from squarelet.organizations.tests.factories import (
    EntitlementGrantFactory,
    InvoiceFactory,
    OrganizationFactory,
    SubscriptionItemFactory,
)

# pylint:disable=too-many-lines
# TODO: Refactor this file and `tasks.py` into smaller files
# https://github.com/MuckRock/squarelet/issues/558


@pytest.mark.django_db()
def test_restore_organization(organization_plan_factory, mocker):
    patched = mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
    mocker.patch("stripe.Plan.create")
    today = date.today()
    organization_plan = organization_plan_factory()

    # Org whose anchor is due today and whose only sub is cancelled -> anchor clears
    subsc_update_cancel = SubscriptionItemFactory(
        plan=organization_plan,
        subscription__cancelled=True,
        subscription__organization__update_on=today - timedelta(1),
    )
    org_cancel = subsc_update_cancel.organization

    # Org whose anchor is not due yet -> untouched
    subsc_update_later = SubscriptionItemFactory(
        plan=organization_plan,
        subscription__organization__update_on=today + timedelta(1),
    )
    org_later = subsc_update_later.organization

    # Org whose anchor is due today and still has an active sub -> anchor advances
    subsc_update = SubscriptionItemFactory(
        plan=organization_plan,
        subscription__organization__update_on=today - timedelta(1),
    )
    org_due = subsc_update.organization

    tasks.restore_organization()

    org_cancel.refresh_from_db()
    org_later.refresh_from_db()
    org_due.refresh_from_db()

    # cancelled sub in due org should have been deleted
    assert not SubscriptionItem.objects.filter(pk=subsc_update_cancel.pk).exists()
    # org with no remaining subs loses its anchor
    assert org_cancel.update_on is None

    # org not yet due is untouched
    assert org_later.update_on == today + timedelta(1)

    # org with active sub gets its anchor advanced by one month from its previous value
    assert org_due.update_on == (today - timedelta(1)) + relativedelta(months=1)

    assert patched.call_args[0][0] == "organization"
    assert set(patched.call_args[0][1]) == {
        org_due.uuid,
        org_cancel.uuid,
    }


@pytest.mark.django_db()
def test_restore_organization_annual_sub_not_deleted_early(
    organization_plan_factory, mocker
):
    """A cancelled annual sub with a future cancel_at is NOT deleted when update_on
    fires — it should persist until the annual billing period ends."""
    mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
    mocker.patch("stripe.Plan.create")
    today = date.today()
    organization_plan = organization_plan_factory()

    # Annual sub cancelled but cancel_at is ~12 months in the future
    future_cancel_at = today + timedelta(days=365)
    sub = SubscriptionItemFactory(
        plan=organization_plan,
        subscription__cancelled=True,
        subscription__cancel_at=future_cancel_at,
        subscription__organization__update_on=today - timedelta(1),
    )
    org = sub.organization

    tasks.restore_organization()

    # Sub should still exist — cancel_at has not passed
    assert SubscriptionItem.objects.filter(pk=sub.pk).exists()
    # update_on should advance (org still has a sub)
    org.refresh_from_db()
    assert org.update_on == (today - timedelta(1)) + relativedelta(months=1)


@pytest.mark.django_db()
def test_restore_organization_annual_sub_deleted_after_cancel_at(
    organization_plan_factory, mocker
):
    """A cancelled annual sub with a past cancel_at IS deleted when update_on fires."""
    mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
    mocker.patch("stripe.Plan.create")
    today = date.today()
    organization_plan = organization_plan_factory()

    # Annual sub cancelled and cancel_at is in the past
    past_cancel_at = today - timedelta(days=1)
    sub = SubscriptionItemFactory(
        plan=organization_plan,
        subscription__cancelled=True,
        subscription__cancel_at=past_cancel_at,
        subscription__organization__update_on=today - timedelta(1),
    )
    org = sub.organization

    tasks.restore_organization()

    # Sub should be deleted — cancel_at has passed
    assert not SubscriptionItem.objects.filter(pk=sub.pk).exists()
    # org lost its last sub, so update_on clears
    org.refresh_from_db()
    assert org.update_on is None


@pytest.mark.django_db
def test_restore_organization_keeps_the_free_line(
    organization_plan_factory, plan_factory, subscription_item_factory, mocker
):
    """The nightly sweep ends the paid lines, not the row.

    It bulk-deleted every cancelled subscription that was due, which after
    the split cascades to the free and comped lines sharing that row -
    access nobody cancelled, on a job that runs every night.
    """
    mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
    mocker.patch("stripe.Plan.create")
    today = date.today()
    paid = SubscriptionItemFactory(
        plan=organization_plan_factory(),
        subscription__cancelled=True,
        subscription__cancel_at=today - timedelta(days=1),
        subscription__organization__update_on=today - timedelta(1),
    )
    free = subscription_item_factory(
        subscription=paid.subscription,
        plan=plan_factory(name="Comped Line", base_price=0, price_per_user=0),
    )

    tasks.restore_organization()

    assert not SubscriptionItem.objects.filter(pk=paid.pk).exists()
    assert SubscriptionItem.objects.filter(pk=free.pk).exists()
    subscription = free.subscription
    subscription.refresh_from_db()
    assert subscription.subscription_id == ""
    assert subscription.cancelled is False


@pytest.mark.django_db()
class TestEndingOnTheirOwnDate:
    """Cancellations and comps end on their own date, not the reset day."""

    @pytest.fixture(autouse=True)
    def quiet(self, mocker):
        mocker.patch("stripe.Plan.create")
        return mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")

    @staticmethod
    def _not_due():
        return OrganizationFactory(update_on=date.today() + timedelta(10))

    def test_a_cancellation_ends_on_its_date(self, organization_plan_factory, quiet):
        organization = self._not_due()
        item = SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=organization,
            subscription__cancelled=True,
            subscription__cancel_at=date.today(),
        )

        tasks.restore_organization()

        assert not SubscriptionItem.objects.filter(pk=item.pk).exists()
        organization.refresh_from_db()
        assert organization.update_on is None
        assert organization.uuid in quiet.call_args[0][1]

    def test_a_stripe_cancellation_is_served_through_its_last_day(
        self, organization_plan_factory
    ):
        """Stripe ends it during that day; ending it at midnight takes the day."""
        item = SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=self._not_due(),
            subscription__subscription_id="sub_ending",
            subscription__cancelled=True,
            subscription__cancel_at=date.today(),
        )

        tasks.restore_organization()

        assert SubscriptionItem.objects.filter(pk=item.pk).exists()

    def test_a_stripe_cancellation_ends_the_day_after(
        self, organization_plan_factory, quiet
    ):
        """For when Stripe's deletion event never reached us."""
        organization = self._not_due()
        item = SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=organization,
            subscription__subscription_id="sub_ended",
            subscription__cancelled=True,
            subscription__cancel_at=date.today() - timedelta(1),
        )

        tasks.restore_organization()

        assert not SubscriptionItem.objects.filter(pk=item.pk).exists()
        assert organization.uuid in quiet.call_args[0][1]

    def test_a_later_cancellation_waits(self, organization_plan_factory):
        organization = self._not_due()
        item = SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=organization,
            subscription__cancelled=True,
            subscription__cancel_at=date.today() + timedelta(1),
        )

        tasks.restore_organization()

        assert SubscriptionItem.objects.filter(pk=item.pk).exists()

    def test_an_undated_cancellation_waits_for_the_reset_day(
        self, organization_plan_factory
    ):
        item = SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=self._not_due(),
            subscription__cancelled=True,
        )

        tasks.restore_organization()

        assert SubscriptionItem.objects.filter(pk=item.pk).exists()

    def test_the_reset_day_stays_while_another_subscription_does(
        self, organization_plan_factory, professional_plan_factory
    ):
        organization = self._not_due()
        SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=organization,
            subscription__cancelled=True,
            subscription__cancel_at=date.today(),
        )
        SubscriptionItemFactory(
            plan=professional_plan_factory(),
            subscription__organization=organization,
            subscription__interval="annual",
        )

        tasks.restore_organization()

        organization.refresh_from_db()
        assert organization.update_on == date.today() + timedelta(10)

    @pytest.mark.parametrize("days", [0, -1])
    def test_a_comp_ends_on_its_date(self, plan_factory, quiet, days):
        organization = self._not_due()
        comp = SubscriptionItemFactory(
            plan=plan_factory(name="Comp", base_price=0, price_per_user=0),
            subscription__organization=organization,
            subscription__kind="free",
            ends_on=date.today() + timedelta(days),
        )

        tasks.restore_organization()

        assert not SubscriptionItem.objects.filter(pk=comp.pk).exists()
        assert not Subscription.objects.filter(pk=comp.subscription_id).exists()
        organization.refresh_from_db()
        assert organization.update_on is None
        assert organization.uuid in quiet.call_args[0][1]

    def test_a_later_comp_stays(self, plan_factory):
        comp = SubscriptionItemFactory(
            plan=plan_factory(name="Comp", base_price=0, price_per_user=0),
            subscription__organization=self._not_due(),
            subscription__kind="free",
            ends_on=date.today() + timedelta(1),
        )

        tasks.restore_organization()

        assert SubscriptionItem.objects.filter(pk=comp.pk).exists()

    def test_an_ending_comp_leaves_the_other_free_lines(self, plan_factory):
        ending = SubscriptionItemFactory(
            plan=plan_factory(name="Comp", base_price=0, price_per_user=0),
            subscription__organization=self._not_due(),
            subscription__kind="free",
            ends_on=date.today(),
        )
        staying = SubscriptionItemFactory(
            plan=plan_factory(name="Other Comp", base_price=0, price_per_user=0),
            subscription=ending.subscription,
        )

        tasks.restore_organization()

        assert not SubscriptionItem.objects.filter(pk=ending.pk).exists()
        assert SubscriptionItem.objects.filter(pk=staying.pk).exists()

    def test_a_paid_line_with_an_end_date_is_left_billing(
        self, organization_plan_factory
    ):
        """Deleting it here would leave Stripe charging for it."""
        item = SubscriptionItemFactory(
            plan=organization_plan_factory(),
            subscription__organization=self._not_due(),
            ends_on=date.today(),
        )

        tasks.restore_organization()

        assert SubscriptionItem.objects.filter(pk=item.pk).exists()


class TestRestoreOrganizationGrants:
    """Coverage for grant-only org refresh in restore_organization."""

    @pytest.mark.django_db()
    @freeze_time("2026-07-01")
    def test_grant_only_org_notified_on_first_of_month(self, mocker):
        """Verified org with no subscription is notified on the 1st."""
        mock_send = mocker.patch(
            "squarelet.organizations.tasks.send_cache_invalidations"
        )
        org = OrganizationFactory(verified_journalist=True)
        EntitlementGrantFactory(require_verified=True)

        tasks.restore_organization()

        assert mock_send.call_args[0][0] == "organization"
        assert str(org.uuid) in {str(u) for u in mock_send.call_args[0][1]}

    @pytest.mark.django_db()
    @freeze_time("2026-07-15")
    def test_grant_only_org_not_notified_mid_month(self, mocker):
        """Grant-only orgs are not notified on non-1st days."""
        mock_send = mocker.patch(
            "squarelet.organizations.tasks.send_cache_invalidations"
        )
        org = OrganizationFactory(verified_journalist=True)
        EntitlementGrantFactory(require_verified=True)

        tasks.restore_organization()

        all_uuids = {str(u) for u in mock_send.call_args[0][1]}
        assert str(org.uuid) not in all_uuids

    @pytest.mark.django_db()
    @freeze_time("2026-07-01")
    def test_inactive_grant_org_not_notified(self, mocker):
        """Inactive grants do not trigger notification."""
        mock_send = mocker.patch(
            "squarelet.organizations.tasks.send_cache_invalidations"
        )
        org = OrganizationFactory(verified_journalist=True)
        EntitlementGrantFactory(require_verified=True, active=False)

        tasks.restore_organization()

        all_uuids = {str(u) for u in mock_send.call_args[0][1]}
        assert str(org.uuid) not in all_uuids

    @pytest.mark.django_db()
    @freeze_time("2026-07-01")
    def test_org_with_subscription_not_double_counted(self, mocker):
        """Org with a subscription is covered by the subscription section, not
        grants."""
        mock_send = mocker.patch(
            "squarelet.organizations.tasks.send_cache_invalidations"
        )
        mocker.patch("stripe.Plan.create")
        org = OrganizationFactory(
            verified_journalist=True,
            update_on=date(2026, 7, 1),
        )
        SubscriptionItemFactory(subscription__organization=org)
        EntitlementGrantFactory(require_verified=True)

        tasks.restore_organization()

        # Org is notified (via subscription path), not via grant path
        all_uuids = {str(u) for u in mock_send.call_args[0][1]}
        assert str(org.uuid) in all_uuids


class TestHandleChargeSucceeded:
    """Unit tests for the handle_charge_succeeded task"""

    @pytest.mark.django_db()
    def test_with_invoice(self, organization_factory, mocker):
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for invoice E28A672-0040",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
            "receipt_url": "https://stripe.com/receipt/test",
        }
        organization = organization_factory(
            customer__customer_id=charge_data["customer"]
        )
        invoice = {
            "id": "in_EwIgmFCn7cnZFB",
            "lines": {
                "data": [
                    {
                        "amount": 2500,
                        "pricing": {
                            "price_details": {
                                "price": "squarelet_plan_organization",
                                "product": "prod_BTLmRCZ5cpxsPH",
                            }
                        },
                    }
                ]
            },
        }
        product = {"name": "Organization"}
        mock_ip = mocker.MagicMock()
        mock_ip.invoice = "in_EwIgmFCn7cnZFB"
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[mock_ip]),
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.Invoice.retrieve",
            return_value=stripe.Invoice.construct_from(invoice, "sk_test"),
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.Product.retrieve",
            return_value=product,
        )
        mock_download = mocker.patch(
            "squarelet.organizations.tasks.download_receipt_pdf.delay"
        )

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

        charge = Charge.objects.get(charge_id=charge_data["id"])
        assert charge.amount == charge_data["amount"]
        assert charge.fee_amount == 0
        assert charge.organization == organization
        assert charge.created_at == timestamp
        assert charge.description == f"Subscription Payment for {product['name']} plan"
        mock_download.assert_called_once_with(charge.pk, charge_data["receipt_url"])

    @pytest.mark.django_db()
    def test_without_invoice(self, organization_factory, mocker):
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for request #123",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
            "receipt_url": "https://stripe.com/receipt/test",
        }
        organization = organization_factory(
            customer__customer_id=charge_data["customer"]
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[]),
        )
        mock_download = mocker.patch(
            "squarelet.organizations.tasks.download_receipt_pdf.delay"
        )

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

        charge = Charge.objects.get(charge_id=charge_data["id"])
        assert charge.amount == charge_data["amount"]
        assert charge.fee_amount == 0
        assert charge.organization == organization
        assert charge.created_at == timestamp
        assert charge.description == charge_data["description"]
        mock_download.assert_called_once_with(charge.pk, charge_data["receipt_url"])

    @pytest.mark.django_db()
    def test_no_receipt_url(self, organization_factory, mocker):
        """No receipt_url in charge data — no download dispatched."""
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for request #123",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
        }
        organization_factory(customer__customer_id=charge_data["customer"])
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[]),
        )
        mock_download = mocker.patch(
            "squarelet.organizations.tasks.download_receipt_pdf.delay"
        )

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

        charge = Charge.objects.get(charge_id=charge_data["id"])
        assert not charge.receipt_pdf
        mock_download.assert_not_called()


class TestDownloadReceiptPdf:
    """Unit tests for the download_receipt_pdf task"""

    @pytest.mark.django_db()
    def test_downloads_and_converts_to_pdf(self, charge_factory, mocker):
        """Fetches the hosted HTML receipt as-is and converts it via WeasyPrint."""
        charge = charge_factory(charge_id="ch_test_dl")
        mock_response = mocker.MagicMock()
        mock_response.content = b"<html><body>Receipt</body></html>"
        mocked_get = mocker.patch(
            "squarelet.organizations.tasks.requests.get",
            return_value=mock_response,
        )
        mock_html = mocker.patch("squarelet.organizations.tasks.weasyprint.HTML")
        mock_html.return_value.write_pdf.return_value = b"%PDF-1.4 fake pdf content"

        tasks.download_receipt_pdf(charge.pk, "https://stripe.com/receipt/test")

        charge.refresh_from_db()
        mocked_get.assert_called_once_with(
            "https://stripe.com/receipt/test", timeout=30
        )
        mock_html.assert_called_once_with(
            string=mock_response.content, base_url="https://stripe.com/receipt/test"
        )
        mock_html.return_value.write_pdf.assert_called_once_with()
        assert charge.receipt_pdf.name.startswith("receipts/ch_test_dl")
        with charge.receipt_pdf.open("rb") as f:
            assert f.read() == b"%PDF-1.4 fake pdf content"

    @pytest.mark.django_db()
    def test_real_weasyprint_conversion_produces_pdf(self, charge_factory, mocker):
        """Sanity check with WeasyPrint unmocked: a real (tiny) HTML receipt
        actually converts to valid PDF bytes, catching integration mistakes a
        fully-mocked test would miss."""
        charge = charge_factory(charge_id="ch_test_real")
        mock_response = mocker.MagicMock()
        mock_response.content = (
            b"<html><body><p>Receipt total: $42.00</p></body></html>"
        )
        mocker.patch(
            "squarelet.organizations.tasks.requests.get",
            return_value=mock_response,
        )

        tasks.download_receipt_pdf(charge.pk, "https://stripe.com/receipt/test")

        charge.refresh_from_db()
        with charge.receipt_pdf.open("rb") as f:
            assert f.read().startswith(b"%PDF")

    @pytest.mark.django_db()
    def test_skips_if_already_downloaded(self, charge_factory, mocker):
        """Does not re-download if receipt_pdf is already set."""
        charge = charge_factory(charge_id="ch_test_skip")
        charge.receipt_pdf.save("ch_test_skip.pdf", ContentFile(b"existing"), save=True)
        mocked_get = mocker.patch("squarelet.organizations.tasks.requests.get")

        tasks.download_receipt_pdf(charge.pk, "https://stripe.com/receipt/test")

        mocked_get.assert_not_called()

    @pytest.mark.django_db()
    def test_raises_on_failure_for_retry(self, charge_factory, mocker):
        """RequestException propagates so Celery can retry."""
        charge = charge_factory(charge_id="ch_test_fail")
        mocker.patch(
            "squarelet.organizations.tasks.requests.get",
            side_effect=requests.RequestException("timeout"),
        )

        with pytest.raises(requests.RequestException):
            tasks.download_receipt_pdf(charge.pk, "https://stripe.com/receipt/test")

    def test_without_customer(self):
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": None,
            "description": "Payment for request #123",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
        }

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

    def test_crowdfund(self):
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for request #123",
            "id": "ch_EwJiGXbaafREhT",
            "metadata": {"action": "crowdfund-payment"},
            "object": "charge",
        }

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

    def test_recurring_donation(self, mocker):
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for invoice E28A672-0040",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
        }
        invoice = {
            "id": "in_EwIgmFCn7cnZFB",
            "lines": {
                "data": [
                    {
                        "amount": 2500,
                        "pricing": {
                            "price_details": {
                                "price": "donate_monthly",
                                "product": "prod_BTLmRCZ5cpxsPH",
                            }
                        },
                    }
                ]
            },
        }
        mock_ip = mocker.MagicMock()
        mock_ip.invoice = "in_EwIgmFCn7cnZFB"
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[mock_ip]),
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.Invoice.retrieve",
            return_value=stripe.Invoice.construct_from(invoice, "sk_test"),
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.Product.retrieve",
            return_value={"name": "Professional"},
        )

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

    @pytest.mark.django_db()
    def test_with_invoice_but_no_invoice_lines(self, organization_factory, mocker):
        """Test that handle_charge_succeeded completes when invoice has no lines"""
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for invoice E28A672-0040",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
        }
        organization_factory(customer__customer_id=charge_data["customer"])
        invoice = {
            "id": "in_EwIgmFCn7cnZFB",
            "lines": {"data": []},  # Missing invoice_lines
        }
        mock_ip = mocker.MagicMock()
        mock_ip.invoice = "in_EwIgmFCn7cnZFB"
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[mock_ip]),
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.Invoice.retrieve",
            return_value=stripe.Invoice.construct_from(invoice, "sk_test"),
        )

        # This should not raise any errors
        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

    @pytest.mark.django_db()
    def test_invoice_line_missing_pricing_field(self, organization_factory, mocker):
        """Regression test: invoice line without pricing.price_details should not
        raise KeyError — falls back to charge description gracefully."""
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_Bp0Alb14pfVB9D",
            "description": "Payment for invoice E28A672-0040",
            "id": "ch_EwJiGXbaafREhT",
            "payment_intent": "pi_test",
            "metadata": {},
            "object": "charge",
        }
        organization_factory(customer__customer_id=charge_data["customer"])
        # Simulate a line item that lacks the pricing field entirely,
        # as would occur with old Stripe API versions or unexpected payloads.
        invoice = {
            "id": "in_EwIgmFCn7cnZFB",
            "lines": {"data": [{"amount": 2500}]},
        }
        mock_ip = mocker.MagicMock()
        mock_ip.invoice = "in_EwIgmFCn7cnZFB"
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[mock_ip]),
        )
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.Invoice.retrieve",
            return_value=stripe.Invoice.construct_from(invoice, "sk_test"),
        )

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )

        charge = Charge.objects.get(charge_id=charge_data["id"])
        assert charge.description == charge_data["description"]

    @pytest.mark.django_db()
    def test_duplicate_charge_idempotency(self, organization_factory, mocker):
        """Test that duplicate webhook calls don't create duplicate charges"""
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2000,
            "created": int(timestamp.timestamp()),
            "customer": "cus_duplicate",
            "description": "Duplicate test",
            "id": "ch_duplicate_test",
            "metadata": {},
            "object": "charge",
        }
        organization_factory(customer__customer_id=charge_data["customer"])
        mocker.patch(
            "squarelet.organizations.payments.providers"
            ".stripe_modern.stripe.InvoicePayment.list",
            return_value=mocker.MagicMock(data=[]),
        )
        mocker.patch("squarelet.organizations.tasks.requests.get")

        # First webhook call - creates charge
        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )
        assert Charge.objects.filter(charge_id=charge_data["id"]).count() == 1

        # Second webhook call - should not create duplicate
        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            charge_data
        )
        assert Charge.objects.filter(charge_id=charge_data["id"]).count() == 1

    @pytest.mark.django_db()
    def test_anonymous_customer_skipped_after_max_retries(self, mocker):
        """Charge with a customer ID that maps to no org skips gracefully after
        retries"""
        timestamp = timezone.now().replace(microsecond=0)
        charge_data = {
            "amount": 2500,
            "created": int(timestamp.timestamp()),
            "customer": "cus_anonymous_no_org",
            "description": "Some charge",
            "id": "ch_anonymous_test",
            "invoice": None,
            "metadata": {},
            "object": "charge",
        }
        mocked_log = mocker.patch("squarelet.organizations.tasks.logger.warning")

        task = tasks.handle_charge_succeeded
        task.push_request(retries=task.max_retries)
        try:
            task.run(charge_data)
        finally:
            task.pop_request()

        assert Charge.objects.filter(charge_id=charge_data["id"]).count() == 0
        mocked_log.assert_called_once()


class TestPinImageDimensions:
    """Unit tests for the _pin_image_dimensions HTML preprocessing helper"""

    # pylint:disable=protected-access

    def test_overrides_existing_style(self):
        html = b'<img src="x.png" width="57" height="16" style="border: 0;">'
        result = tasks._pin_image_dimensions(html)
        assert b"border: 0;" in result
        assert b"width:57px !important;" in result
        assert b"height:16px !important;" in result

    def test_adds_style_when_missing(self):
        html = b'<img src="x.png" width="12" height="12">'
        result = tasks._pin_image_dimensions(html)
        assert b'style="width:12px !important;height:12px !important;"' in result

    def test_leaves_tag_unchanged_without_both_attrs(self):
        html = b'<img src="x.png" width="12">'
        assert tasks._pin_image_dimensions(html) == html

    def test_leaves_non_image_content_unchanged(self):
        html = b"<p>no images here</p>"
        assert tasks._pin_image_dimensions(html) == html

    def test_forces_oversized_image_to_declared_size(self):
        """Regression test for the actual bug: WeasyPrint ignores width/
        height HTML attributes and renders <img> at native pixel size. Build
        a real 40x40 PNG, embed it via a data: URI (no network needed),
        declare it as 10x10 via HTML attributes, and confirm the rendered
        box is 10x10 after _pin_image_dimensions - not the native 40x40."""
        buf = BytesIO()
        Image.new("RGB", (40, 40), "red").save(buf, format="PNG")
        data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

        raw_html = f'<img src="{data_uri}" width="10" height="10">'.encode()
        fixed_html = tasks._pin_image_dimensions(raw_html)

        page_box = weasyprint.HTML(string=fixed_html).render().pages[0]._page_box
        img_box = _find_replaced_box(page_box)
        assert img_box is not None
        assert (img_box.width, img_box.height) == (10, 10)


def _find_replaced_box(box):
    """Depth-first search for the first image (ReplacedBox) in a WeasyPrint
    box tree, for tests that need to assert actual rendered image size."""
    if type(box).__name__ == "InlineReplacedBox":
        return box
    for child in getattr(box, "children", None) or []:
        found = _find_replaced_box(child)
        if found is not None:
            return found
    return None


@pytest.mark.django_db()
def test_handle_invoice_failed(organization_factory, user_factory, mailoutbox):
    user = user_factory()
    customer_id = "cus_123"
    organization = organization_factory(
        admins=[user], customer__customer_id=customer_id
    )
    invoice_data = {"id": 1, "customer": customer_id, "attempt_count": 2}
    tasks.handle_invoice_failed(invoice_data)
    organization.refresh_from_db()
    assert organization.payment_failed
    mail = mailoutbox[0]
    assert mail.subject == "Your payment has failed"
    assert mail.to == [user.email]


@pytest.mark.django_db()
def test_handle_invoice_failed_attempt_4_subscription_cancelled(
    organization_factory,
    user_factory,
    subscription_item_factory,
    plan_factory,
    mailoutbox,
    mocker,
):
    """Test 4th failed attempt cancels subscription"""
    # pylint:disable=too-many-positional-arguments
    user = user_factory()
    customer_id = "cus_cancel"
    organization = organization_factory(
        admins=[user], customer__customer_id=customer_id
    )
    plan = plan_factory()
    stripe_sub_id = "sub_cancel123"
    subscription_item_factory(
        subscription__organization=organization,
        plan=plan,
        subscription__subscription_id=stripe_sub_id,
    )

    # Mock subscription_cancelled at the class level
    mocked_cancel = mocker.patch(
        "squarelet.organizations.models.organization.Organization."
        "subscription_cancelled"
    )

    invoice_data = {
        "id": 2,
        "customer": customer_id,
        "attempt_count": 4,
        "parent": {
            "type": "subscription_details",
            "subscription_details": {"subscription": stripe_sub_id},
        },
    }
    tasks.handle_invoice_failed(invoice_data)

    organization.refresh_from_db()
    assert organization.payment_failed
    mocked_cancel.assert_called_once()
    mail = mailoutbox[0]
    assert mail.subject == "Your subscription has been cancelled"
    assert "final" in mail.body


@pytest.mark.django_db()
def test_handle_invoice_failed_subscription_cancel_error(
    organization_factory, user_factory, subscription_item_factory, plan_factory, mocker
):
    """Test that error is raised if subscription_cancelled raises error"""
    user = user_factory()
    customer_id = "cus_cancel_err"
    organization = organization_factory(
        admins=[user],
        customer__customer_id=customer_id,
    )
    plan = plan_factory()
    stripe_sub_id = "sub_cancel_err123"
    subscription_item_factory(
        subscription__organization=organization,
        plan=plan,
        subscription__subscription_id=stripe_sub_id,
    )

    # Mock subscription_cancelled to raise an error at class level
    mocker.patch(
        "squarelet.organizations.models.organization.Organization."
        "subscription_cancelled",
        side_effect=stripe.APIError("Cancellation failed"),
    )

    invoice_data = {
        "id": 3,
        "customer": customer_id,
        "attempt_count": 4,
        "parent": {
            "type": "subscription_details",
            "subscription_details": {"subscription": stripe_sub_id},
        },
    }

    # Should raise the error since it's not caught
    with pytest.raises(stripe.APIError):
        tasks.handle_invoice_failed(invoice_data)


@pytest.mark.django_db()
def test_handle_invoice_failed_donation_no_organization():
    """Test graceful handling when organization not found for donation"""
    invoice_data = {
        "id": "in_donation",
        "customer": "cus_nonexistent",
        "attempt_count": 1,
        "lines": {"data": [{"pricing": {"price_details": {"price": "donate"}}}]},
    }

    # Should not raise error, just return silently for donations
    tasks.handle_invoice_failed(invoice_data)


@pytest.mark.django_db()
def test_handle_invoice_failed_organization_not_found(mocker):
    """Test error logging when organization not found for non-donation"""
    invoice_data = {
        "id": "in_missing_org",
        "customer": "cus_nonexistent",
        "attempt_count": 2,
        "lines": {"data": [{"pricing": {"price_details": {"price": "professional"}}}]},
    }

    mock_logger = mocker.patch("squarelet.organizations.tasks.logger")

    # Should log error and return gracefully
    tasks.handle_invoice_failed(invoice_data)

    mock_logger.error.assert_called_once()
    assert "no matching organization" in mock_logger.error.call_args[0][0]


@pytest.mark.django_db()
def test_handle_invoice_failed_email_send_failure(
    organization_factory, user_factory, mocker
):
    """Test handling when email send fails"""
    user = user_factory()
    customer_id = "cus_email_fail"
    organization = organization_factory(
        admins=[user], customer__customer_id=customer_id
    )

    # Mock send_mail to raise an exception
    mocker.patch(
        "squarelet.organizations.tasks.send_mail",
        side_effect=Exception("Email server error"),
    )

    invoice_data = {"id": 4, "customer": customer_id, "attempt_count": 1}

    # Should raise exception since send_mail error is not caught
    with pytest.raises(Exception, match="Email server error"):
        tasks.handle_invoice_failed(invoice_data)

    # Verify payment_failed was still set before error
    organization.refresh_from_db()
    assert organization.payment_failed


class TestHandleInvoiceCreated:
    """Unit tests for the handle_invoice_created task"""

    @pytest.mark.django_db(transaction=True)
    def test_creates_invoice(self, organization_factory, subscription_item_factory):
        timestamp = timezone.now().replace(microsecond=0)
        due_timestamp = (timestamp + timedelta(days=30)).replace(microsecond=0)
        organization = organization_factory(customer__customer_id="cus_123")
        subscription = subscription_item_factory(
            subscription__organization=organization,
            subscription__subscription_id="sub_123",
        )

        invoice_data = {
            "id": "in_123",
            "customer": "cus_123",
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"subscription": "sub_123"},
            },
            "amount_due": 10000,
            "due_date": int(due_timestamp.timestamp()),
            "status": "draft",
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_created(invoice_data)

        invoice = Invoice.objects.get(invoice_id="in_123")
        assert invoice.organization == organization
        assert invoice.subscription == subscription.subscription
        assert invoice.amount == 10000
        assert invoice.status == "draft"

    @pytest.mark.django_db(transaction=True)
    def test_skips_invoice_with_missing_subscription(self, organization_factory):
        """Invoices referencing a non-existent subscription should not be created"""
        timestamp = timezone.now().replace(microsecond=0)
        organization_factory(customer__customer_id="cus_123")

        invoice_data = {
            "id": "in_123",
            "customer": "cus_123",
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"subscription": "no_match"},
            },
            "amount_due": 10000,
            "due_date": None,
            "status": "draft",
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_created(invoice_data)

        assert not Invoice.objects.filter(invoice_id="in_123").exists()

    @pytest.mark.django_db(transaction=True)
    def test_skips_invoice_without_subscription_parent(self, organization_factory):
        """Manually-created invoices with no parent should not be tracked"""
        timestamp = timezone.now().replace(microsecond=0)
        organization_factory(customer__customer_id="cus_123")

        invoice_data = {
            "id": "in_manual",
            "customer": "cus_123",
            "parent": None,
            "amount_due": 10000,
            "due_date": None,
            "status": "draft",
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_created(invoice_data)

        assert not Invoice.objects.filter(invoice_id="in_manual").exists()

    @pytest.mark.django_db(transaction=True)
    def test_skips_invoice_with_non_subscription_parent(self, organization_factory):
        """Invoices with a non-subscription parent type should not be tracked"""
        timestamp = timezone.now().replace(microsecond=0)
        organization_factory(customer__customer_id="cus_123")

        invoice_data = {
            "id": "in_quote",
            "customer": "cus_123",
            "parent": {
                "type": "quote_details",
                "quote_details": {"quote": "qt_123"},
            },
            "amount_due": 10000,
            "due_date": None,
            "status": "draft",
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_created(invoice_data)

        assert not Invoice.objects.filter(invoice_id="in_quote").exists()

    @pytest.mark.django_db(transaction=True)
    def test_updates_existing_invoice(
        self, organization_factory, subscription_item_factory
    ):
        timestamp = timezone.now().replace(microsecond=0)
        organization = organization_factory(customer__customer_id="cus_123")
        subscription = subscription_item_factory(
            subscription__organization=organization,
            subscription__subscription_id="sub_123",
        )
        existing_invoice = InvoiceFactory(
            invoice_id="in_123",
            organization=organization,
            subscription=subscription.subscription,
            amount=5000,
        )

        invoice_data = {
            "id": "in_123",
            "customer": "cus_123",
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"subscription": "sub_123"},
            },
            "amount_due": 10000,
            "due_date": None,
            "status": "open",
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_created(invoice_data)

        existing_invoice.refresh_from_db()
        assert existing_invoice.amount == 10000
        assert existing_invoice.status == "open"

    @pytest.mark.django_db(transaction=True)
    def test_organization_not_found(self, mocker):
        """Test error logging when organization not found"""
        invoice_data = {
            "id": "in_no_org",
            "customer": "cus_nonexistent",
            "parent": None,
            "amount_due": 10000,
            "due_date": None,
            "status": "draft",
            "created": int(timezone.now().timestamp()),
        }

        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")

        # Should log error and return gracefully
        tasks.handle_invoice_created(invoice_data)

        mock_logger.error.assert_called_once()
        assert "STRIPE-WEBHOOK-INVOICE" in mock_logger.error.call_args[0][0]
        assert "no matching organization" in mock_logger.error.call_args[0][0]

    @pytest.mark.django_db(transaction=True)
    def test_missing_subscription_logs_warning_and_skips(
        self, organization_factory, mocker
    ):
        """Missing subscription should log a warning and not create an invoice"""
        organization_factory(customer__customer_id="cus_123")

        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")

        invoice_data = {
            "id": "in_warn",
            "customer": "cus_123",
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"subscription": "sub_missing"},
            },
            "amount_due": 5000,
            "due_date": None,
            "status": "draft",
            "created": int(timezone.now().timestamp()),
        }

        tasks.handle_invoice_created(invoice_data)

        # Verify warning was logged
        mock_logger.warning.assert_called_once()
        assert "STRIPE-WEBHOOK-INVOICE" in mock_logger.warning.call_args[0][0]
        assert "missing subscription" in mock_logger.warning.call_args[0][0]

        # Verify invoice was NOT created
        assert not Invoice.objects.filter(invoice_id="in_warn").exists()


class TestHandleInvoiceUpdated:
    """Unit tests for the handle_invoice_updated task"""

    @pytest.mark.django_db
    def test_updates_invoice_amount(self, invoice_factory):
        """Amount changes on an existing invoice should be captured"""
        invoice = invoice_factory(invoice_id="in_123", amount=0, status="draft")

        invoice_data = {
            "id": "in_123",
            "amount_due": 1300000,
            "status": "draft",
            "due_date": None,
            "created": int(invoice.created_at.timestamp()),
        }

        tasks.handle_invoice_updated(invoice_data)

        invoice.refresh_from_db()
        assert invoice.amount == 1300000

    @pytest.mark.django_db
    def test_updates_invoice_status(self, invoice_factory):
        """Status changes should be captured"""
        invoice = invoice_factory(invoice_id="in_123", status="draft")

        invoice_data = {
            "id": "in_123",
            "amount_due": invoice.amount,
            "status": "open",
            "due_date": None,
            "created": int(invoice.created_at.timestamp()),
        }

        tasks.handle_invoice_updated(invoice_data)

        invoice.refresh_from_db()
        assert invoice.status == "open"

    @pytest.mark.django_db
    def test_invoice_not_found(self, mocker):
        """Should log warning and return for invoices not in our DB"""
        invoice_data = {
            "id": "in_nonexistent",
            "amount_due": 10000,
            "status": "open",
            "due_date": None,
            "created": int(timezone.now().timestamp()),
        }

        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")

        tasks.handle_invoice_updated(invoice_data)

        mock_logger.info.assert_called()
        log_messages = [call[0][0] for call in mock_logger.info.call_args_list]
        assert any("not tracked" in msg for msg in log_messages)

        # Should not create an invoice
        assert not Invoice.objects.filter(invoice_id="in_nonexistent").exists()


class TestHandleInvoiceFinalized:
    """Unit tests for the handle_invoice_finalized task"""

    @pytest.mark.django_db
    @freeze_time("2025-01-15 12:00:00")
    def test_updates_invoice_status(self, invoice_factory):
        timestamp = timezone.now().replace(microsecond=0)
        due_timestamp = (timestamp + timedelta(days=30)).replace(microsecond=0)
        invoice = invoice_factory(invoice_id="in_123", status="draft", due_date=None)

        invoice_data = {
            "id": "in_123",
            "amount_due": invoice.amount,
            "status": "open",
            "due_date": int(due_timestamp.timestamp()),
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_finalized.apply(args=[invoice_data])

        invoice.refresh_from_db()
        assert invoice.status == "open"
        assert invoice.due_date == due_timestamp.date()

    @pytest.mark.django_db
    @freeze_time("2025-01-15 12:00:00")
    def test_updates_invoice_amount(self, invoice_factory):
        """Finalization should update the invoice amount"""
        timestamp = timezone.now().replace(microsecond=0)
        due_timestamp = (timestamp + timedelta(days=30)).replace(microsecond=0)
        invoice = invoice_factory(
            invoice_id="in_123", status="draft", amount=5000, due_date=None
        )

        invoice_data = {
            "id": "in_123",
            "customer": invoice.organization.customers.first().customer_id,
            "amount_due": 10000,
            "status": "open",
            "due_date": int(due_timestamp.timestamp()),
            "created": int(timestamp.timestamp()),
        }

        tasks.handle_invoice_finalized.apply(args=[invoice_data])

        invoice.refresh_from_db()
        assert invoice.amount == 10000

    @pytest.mark.django_db()
    def test_invoice_not_found(self, mocker):
        """Test error handling when invoice doesn't exist"""
        invoice_data = {
            "id": "in_nonexistent",
            "status": "open",
            "due_date": None,
        }

        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        mocker.patch.object(tasks.handle_invoice_finalized, "max_retries", 0)

        tasks.handle_invoice_finalized.apply(args=[invoice_data])

        mock_logger.info.assert_called()
        assert "STRIPE-WEBHOOK-INVOICE" in mock_logger.info.call_args[0][0]
        assert "not tracked" in mock_logger.info.call_args[0][0]


class TestHandleInvoicePaymentSucceeded:
    """Unit tests for the handle_invoice_paid task"""

    @pytest.mark.django_db
    def test_marks_invoice_paid(self, invoice_factory):
        invoice = invoice_factory(invoice_id="in_123", status="open")

        invoice_data = {
            "id": "in_123",
            "amount_due": invoice.amount,
            "status": "paid",
            "due_date": (
                int(
                    timezone.datetime.combine(
                        invoice.due_date, timezone.datetime.min.time()
                    ).timestamp()
                )
                if invoice.due_date
                else None
            ),
            "created": int(invoice.created_at.timestamp()),
        }

        tasks.handle_invoice_paid.apply(args=[invoice_data])

        invoice.refresh_from_db()
        assert invoice.status == "paid"

    @pytest.mark.django_db
    def test_updates_invoice_amount(self, invoice_factory):
        """Payment handler should update the invoice amount"""
        invoice = invoice_factory(invoice_id="in_123", status="open", amount=0)

        invoice_data = {
            "id": "in_123",
            "amount_due": 1300000,
            "status": "paid",
            "due_date": (
                int(
                    timezone.datetime.combine(
                        invoice.due_date, timezone.datetime.min.time()
                    ).timestamp()
                )
                if invoice.due_date
                else None
            ),
            "created": int(invoice.created_at.timestamp()),
        }

        tasks.handle_invoice_paid.apply(args=[invoice_data])

        invoice.refresh_from_db()
        assert invoice.amount == 1300000

    @pytest.mark.django_db
    def test_clears_payment_failed_flag(self, organization_factory, invoice_factory):
        organization = organization_factory(payment_failed=True)
        invoice = invoice_factory(
            invoice_id="in_123", organization=organization, status="open"
        )

        invoice_data = {
            "id": "in_123",
            "amount_due": invoice.amount,
            "status": "paid",
            "due_date": None,
            "created": int(invoice.created_at.timestamp()),
        }

        tasks.handle_invoice_paid.apply(args=[invoice_data])

        organization.refresh_from_db()
        assert organization.payment_failed is False

    @pytest.mark.django_db
    def test_does_not_change_flag_if_already_false(
        self, organization_factory, invoice_factory
    ):
        organization = organization_factory(payment_failed=False)
        invoice = invoice_factory(
            invoice_id="in_123", organization=organization, status="open"
        )

        invoice_data = {
            "id": "in_123",
            "amount_due": invoice.amount,
            "status": "paid",
            "due_date": None,
            "created": int(invoice.created_at.timestamp()),
        }

        tasks.handle_invoice_paid.apply(args=[invoice_data])

        organization.refresh_from_db()
        assert organization.payment_failed is False

    @pytest.mark.django_db()
    def test_invoice_not_found(self, mocker):
        """Test error handling when invoice doesn't exist"""
        invoice_data = {"id": "in_paid_nonexistent"}

        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        mocker.patch.object(tasks.handle_invoice_paid, "max_retries", 0)

        tasks.handle_invoice_paid.apply(args=[invoice_data])

        mock_logger.info.assert_called()
        assert "STRIPE-WEBHOOK-INVOICE" in mock_logger.info.call_args[0][0]
        assert "not tracked" in mock_logger.info.call_args[0][0]


class TestHandleInvoiceMarkedUncollectible:
    """Unit tests for the handle_invoice_marked_uncollectible task"""

    @pytest.mark.django_db
    def test_marks_invoice_uncollectible(self, invoice_factory):
        invoice = invoice_factory(invoice_id="in_123", status="open")

        invoice_data = {"id": "in_123"}

        tasks.handle_invoice_marked_uncollectible.apply(args=[invoice_data])

        invoice.refresh_from_db()
        assert invoice.status == "uncollectible"


class TestHandleInvoiceVoided:
    """Unit tests for the handle_invoice_voided task"""

    @pytest.mark.django_db
    def test_marks_invoice_void(self, invoice_factory):
        invoice = invoice_factory(invoice_id="in_123", status="open")

        invoice_data = {"id": "in_123"}

        tasks.handle_invoice_voided.apply(args=[invoice_data])

        invoice.refresh_from_db()
        assert invoice.status == "void"


class TestCheckOverdueInvoices:
    """Unit tests for the check_overdue_invoices task"""

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_sets_payment_failed_for_overdue_within_grace_period(
        self, invoice_factory, organization_factory, mocker
    ):
        """Invoices overdue within grace period should set payment_failed
        and send warning"""
        org = organization_factory()
        # Invoice 20 days overdue (within 30-day grace period)
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=20),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should set payment_failed flag
        org.refresh_from_db()
        assert org.payment_failed

        # Should send overdue warning email
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert call_kwargs["template"] == "organizations/email/invoice_overdue.html"
        assert call_kwargs["extra_context"]["invoice"] == invoice
        assert call_kwargs["extra_context"]["days_overdue"] == 20
        assert call_kwargs["extra_context"]["days_until_cancellation"] == 10

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_cancels_at_grace_period_threshold(
        self, invoice_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Invoice exactly at grace period threshold should cancel subscription"""
        org = organization_factory()
        subscription = subscription_item_factory(subscription__organization=org)
        invoice = invoice_factory(
            organization=org,
            subscription=subscription.subscription,
            status="open",
            due_date=date.today() - timedelta(days=30),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")
        mocker.patch("stripe.Invoice.modify")
        mock_subscription_cancelled = mocker.patch(
            "squarelet.organizations.models.Organization.subscription_cancelled"
        )

        tasks.process_overdue_invoice(invoice.id)

        # Should cancel subscription
        mock_subscription_cancelled.assert_called_once()

        # Should send cancellation email
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert call_kwargs["template"] == "organizations/email/invoice_cancelled.html"
        assert call_kwargs["extra_context"]["invoice"] == invoice
        assert call_kwargs["extra_context"]["days_overdue"] == 30

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_does_not_resend_email_if_payment_failed_already_set(
        self, invoice_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Should not resend overdue email if payment_failed flag is already
        set (still cancels at threshold)"""
        org = organization_factory(payment_failed=True)
        subscription = subscription_item_factory(subscription__organization=org)
        invoice = invoice_factory(
            organization=org,
            subscription=subscription.subscription,
            status="open",
            due_date=date.today() - timedelta(days=30),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")
        mocker.patch("stripe.Invoice.modify")

        tasks.process_overdue_invoice(invoice.id)

        # At threshold, should cancel and send cancellation email (not overdue email)
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert call_kwargs["template"] == "organizations/email/invoice_cancelled.html"

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_cancels_subscription_past_grace_period(
        self, invoice_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Invoice past grace period should cancel subscription"""
        org = organization_factory()
        subscription = subscription_item_factory(subscription__organization=org)
        invoice = invoice_factory(
            organization=org,
            subscription=subscription.subscription,
            status="open",
            due_date=date.today() - timedelta(days=35),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")
        mock_mark_uncollectible = mocker.patch(
            "squarelet.organizations.models.invoice.Invoice."
            "mark_uncollectible_in_stripe"
        )
        mock_subscription_cancelled = mocker.patch(
            "squarelet.organizations.models.Organization.subscription_cancelled"
        )

        tasks.process_overdue_invoice(invoice.id)

        # Should cancel subscription
        mock_subscription_cancelled.assert_called_once()

        # Should mark invoice uncollectible in Stripe
        mock_mark_uncollectible.assert_called_once()

        # Should send cancellation email
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert call_kwargs["template"] == "organizations/email/invoice_cancelled.html"
        assert call_kwargs["extra_context"]["invoice"] == invoice
        assert call_kwargs["extra_context"]["days_overdue"] == 35

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_handles_stripe_error_when_marking_uncollectible(
        self, invoice_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Should handle Stripe errors gracefully when marking uncollectible"""
        org = organization_factory()
        subscription = subscription_item_factory(subscription__organization=org)
        invoice = invoice_factory(
            organization=org,
            subscription=subscription.subscription,
            status="open",
            due_date=date.today() - timedelta(days=35),
        )

        mocker.patch("squarelet.organizations.tasks.send_mail")
        mocker.patch(
            "squarelet.organizations.models.Organization.subscription_cancelled"
        )
        mock_mark_uncollectible = mocker.patch(
            "squarelet.organizations.models.invoice.Invoice."
            "mark_uncollectible_in_stripe",
            side_effect=stripe.StripeError("API Error"),
        )

        # Should not raise exception
        tasks.process_overdue_invoice(invoice.id)

        # Should still attempt to mark uncollectible
        mock_mark_uncollectible.assert_called_once()

        # Invoice status should remain unchanged due to error
        invoice.refresh_from_db()
        assert invoice.status == "open"

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_handles_organization_without_subscription(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should handle organizations without active subscriptions"""
        org = organization_factory()
        invoice = invoice_factory(
            organization=org,
            subscription=None,
            status="open",
            due_date=date.today() - timedelta(days=35),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")
        mock_mark_uncollectible = mocker.patch(
            "squarelet.organizations.models.invoice.Invoice."
            "mark_uncollectible_in_stripe"
        )

        # Should not raise exception
        tasks.process_overdue_invoice(invoice.id)

        # Should still mark invoice uncollectible and send email
        mock_mark_uncollectible.assert_called_once()
        mock_send_mail.assert_called_once()

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_does_not_cancel_org_subscription_when_invoice_has_none(
        self, invoice_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Invoice with no subscription should not cancel the org's subscription"""
        org = organization_factory()
        org_subscription = subscription_item_factory(subscription__organization=org)
        invoice = invoice_factory(
            organization=org,
            subscription=None,
            status="open",
            due_date=date.today() - timedelta(days=35),
        )

        mocker.patch("squarelet.organizations.tasks.send_mail")
        mocker.patch(
            "squarelet.organizations.models.invoice.Invoice."
            "mark_uncollectible_in_stripe"
        )
        mock_subscription_cancelled = mocker.patch(
            "squarelet.organizations.models.Organization.subscription_cancelled"
        )

        tasks.process_overdue_invoice(invoice.id)

        # Should NOT cancel the org's unrelated subscription
        mock_subscription_cancelled.assert_not_called()

        # Org's subscription should still exist
        assert SubscriptionItem.objects.filter(pk=org_subscription.pk).exists()

    @pytest.mark.django_db(transaction=True)
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_cancels_invoice_subscription_not_org_subscription(
        self, invoice_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Should cancel the invoice's subscription, not the org's current one"""
        org = organization_factory()
        org_subscription = subscription_item_factory(subscription__organization=org)
        invoice_subscription = subscription_item_factory(
            subscription__organization=org, subscription__interval="annual"
        )
        invoice = invoice_factory(
            organization=org,
            subscription=invoice_subscription.subscription,
            status="open",
            due_date=date.today() - timedelta(days=35),
        )

        mocker.patch("squarelet.organizations.tasks.send_mail")
        mocker.patch(
            "squarelet.organizations.models.invoice.Invoice."
            "mark_uncollectible_in_stripe"
        )
        # Mock Stripe deletion since subscription_cancelled tries to delete in Stripe
        mocker.patch(
            "squarelet.organizations.models.payment.Subscription.stripe_subscription",
            new_callable=mocker.PropertyMock,
            return_value=None,
        )

        tasks.process_overdue_invoice(invoice.id)

        # The invoice's subscription should be deleted
        assert not SubscriptionItem.objects.filter(pk=invoice_subscription.pk).exists()

        # The org's other subscription should still exist
        assert SubscriptionItem.objects.filter(pk=org_subscription.pk).exists()

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=45)
    def test_respects_custom_grace_period(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should respect custom grace period from settings"""
        org = organization_factory()
        # Invoice 35 days overdue (within 45-day grace period)
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=35),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should set payment_failed flag but not cancel
        org.refresh_from_db()
        assert org.payment_failed

        # Should send overdue email, not cancellation email
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert call_kwargs["template"] == "organizations/email/invoice_overdue.html"

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_does_not_process_already_paid_invoice(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should skip processing invoices that are not 'open'"""
        org = organization_factory()
        # Create a paid invoice
        invoice = invoice_factory(
            organization=org,
            status="paid",
            due_date=date.today() - timedelta(days=35),
        )

        mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should not process paid invoices - we check the invoice status in
        # the task. (This test verifies the logic works correctly even if
        # called with a paid invoice)
        invoice.refresh_from_db()
        assert invoice.status == "paid"  # Status unchanged

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_sends_intermittent_reminder_emails(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should send reminder emails at intervals during grace period"""
        org = organization_factory(payment_failed=True)
        # Invoice 20 days overdue, last email sent 7 days ago
        # Email interval = 30 // 10 = 3 days, so should send another email
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=20),
            last_overdue_email_sent=date.today() - timedelta(days=7),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should send reminder email
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert call_kwargs["template"] == "organizations/email/invoice_overdue.html"

        # Should update last email sent date
        invoice.refresh_from_db()
        assert invoice.last_overdue_email_sent == date.today()

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_does_not_send_email_if_interval_not_reached(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should not send email if interval has not been reached"""
        org = organization_factory(payment_failed=True)
        # Invoice 20 days overdue, last email sent 2 days ago
        # Email interval = 30 // 10 = 3 days, so should NOT send yet
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=20),
            last_overdue_email_sent=date.today() - timedelta(days=2),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should not send email yet
        mock_send_mail.assert_not_called()

        # Should not update last email sent date
        invoice.refresh_from_db()
        assert invoice.last_overdue_email_sent == date.today() - timedelta(days=2)

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_email_interval_scales_with_grace_period(
        self, invoice_factory, organization_factory, mocker
    ):
        """Email interval should scale with grace period (grace_period // 10)"""
        org = organization_factory(payment_failed=True)
        # Grace period = 30, interval = 3 days
        # Last email sent 2 days ago - should NOT send yet
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=20),
            last_overdue_email_sent=date.today() - timedelta(days=2),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should not send email yet (2 days < 3 day interval)
        mock_send_mail.assert_not_called()

        # Now test with 3 days passed
        invoice.last_overdue_email_sent = date.today() - timedelta(days=3)
        invoice.save()

        tasks.process_overdue_invoice(invoice.id)

        # Should send email now (3 days >= 3 day interval)
        mock_send_mail.assert_called_once()

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_sends_email_if_last_overdue_email_sent_is_none(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should send email if last_overdue_email_sent is None
        (even with payment_failed=True)"""
        org = organization_factory(payment_failed=True)
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=20),
            last_overdue_email_sent=None,
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should send email since last_overdue_email_sent is None
        mock_send_mail.assert_called_once()

        # Should set last_overdue_email_sent
        invoice.refresh_from_db()
        assert invoice.last_overdue_email_sent == date.today()

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_includes_hosted_invoice_url_in_email(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should fetch and include hosted_invoice_url in email context"""
        org = organization_factory()
        invoice = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=10),
            invoice_id="in_test_123",
            hosted_invoice_url="https://invoice.stripe.com/i/test",
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should call send_mail with hosted_invoice_url in extra_context
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]
        assert "hosted_invoice_url" in call_kwargs["extra_context"]
        assert (
            call_kwargs["extra_context"]["hosted_invoice_url"]
            == "https://invoice.stripe.com/i/test"
        )

    @pytest.mark.django_db
    @override_settings(OVERDUE_INVOICE_GRACE_PERIOD_DAYS=30)
    def test_skips_zero_amount_invoice(
        self, invoice_factory, organization_factory, mocker
    ):
        """$0 invoices should not trigger overdue processing"""
        org = organization_factory()
        invoice = invoice_factory(
            organization=org,
            status="open",
            amount=0,
            due_date=date.today() - timedelta(days=20),
        )

        mock_send_mail = mocker.patch("squarelet.organizations.tasks.send_mail")

        tasks.process_overdue_invoice(invoice.id)

        # Should NOT send email or set payment_failed
        mock_send_mail.assert_not_called()
        org.refresh_from_db()
        assert not org.payment_failed


class TestCheckOverdueInvoicesDispatcher:
    """Unit tests for the check_overdue_invoices dispatcher task"""

    @pytest.mark.django_db
    def test_dispatches_tasks_for_overdue_invoices(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should dispatch process_overdue_invoice tasks for all overdue invoices"""
        org = organization_factory()
        # Create 3 overdue invoices
        invoice1 = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=10),
        )
        invoice2 = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=20),
        )
        invoice3 = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=30),
        )

        mock_process = mocker.patch(
            "squarelet.organizations.tasks.process_overdue_invoice.delay"
        )

        tasks.check_overdue_invoices()

        # Should dispatch 3 tasks
        assert mock_process.call_count == 3
        dispatched_ids = {call[0][0] for call in mock_process.call_args_list}
        assert dispatched_ids == {invoice1.id, invoice2.id, invoice3.id}

    @pytest.mark.django_db
    def test_only_dispatches_for_open_invoices(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should only dispatch tasks for invoices with 'open' status"""
        org = organization_factory()
        # Create invoices with various statuses
        invoice_open = invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() - timedelta(days=10),
        )
        invoice_factory(
            organization=org,
            status="paid",
            due_date=date.today() - timedelta(days=10),
        )
        invoice_factory(
            organization=org,
            status="void",
            due_date=date.today() - timedelta(days=10),
        )

        mock_process = mocker.patch(
            "squarelet.organizations.tasks.process_overdue_invoice.delay"
        )

        tasks.check_overdue_invoices()

        # Should only dispatch 1 task for the open invoice
        mock_process.assert_called_once_with(invoice_open.id)

    @pytest.mark.django_db
    def test_does_not_dispatch_for_future_invoices(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should not dispatch tasks for invoices not yet due"""
        org = organization_factory()
        # Create invoice due tomorrow
        invoice_factory(
            organization=org,
            status="open",
            due_date=date.today() + timedelta(days=1),
        )

        mock_process = mocker.patch(
            "squarelet.organizations.tasks.process_overdue_invoice.delay"
        )

        tasks.check_overdue_invoices()

        # Should not dispatch any tasks
        mock_process.assert_not_called()

    @pytest.mark.django_db
    def test_does_not_dispatch_for_zero_amount_invoices(
        self, invoice_factory, organization_factory, mocker
    ):
        """Should not dispatch tasks for $0 invoices"""
        org = organization_factory()
        # $0 invoice - should be skipped
        invoice_factory(
            organization=org,
            status="open",
            amount=0,
            due_date=date.today() - timedelta(days=10),
        )
        # $100 invoice - should be dispatched
        invoice_with_amount = invoice_factory(
            organization=org,
            status="open",
            amount=10000,
            due_date=date.today() - timedelta(days=10),
        )

        mock_process = mocker.patch(
            "squarelet.organizations.tasks.process_overdue_invoice.delay"
        )

        tasks.check_overdue_invoices()

        # Should only dispatch for the non-zero invoice
        mock_process.assert_called_once_with(invoice_with_amount.id)


class TestSyncWix:
    """Unit tests for the sync_wix task"""

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_syncs_in_production(
        self, organization_factory, organization_plan_factory, user_factory, mocker
    ):
        """Should sync to Wix when running in production"""
        org = organization_factory()
        plan = organization_plan_factory()
        user = user_factory()

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix(org.id, plan.id, user.id)

        # Should call wix.sync_wix in production
        mock_wix_sync.assert_called_once_with(org, plan, user)

    @pytest.mark.django_db
    @override_settings(ENV="staging")
    def test_does_not_sync_in_staging(
        self, organization_factory, organization_plan_factory, user_factory, mocker
    ):
        """Should not sync to Wix when running in staging"""
        org = organization_factory()
        plan = organization_plan_factory()
        user = user_factory()

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix(org.id, plan.id, user.id)

        # Should not call wix.sync_wix in staging
        mock_wix_sync.assert_not_called()

    @pytest.mark.django_db
    @override_settings(ENV="dev")
    def test_does_not_sync_in_dev(
        self, organization_factory, organization_plan_factory, user_factory, mocker
    ):
        """Should not sync to Wix when running in dev"""
        org = organization_factory()
        plan = organization_plan_factory()
        user = user_factory()

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix(org.id, plan.id, user.id)

        # Should not call wix.sync_wix in dev
        mock_wix_sync.assert_not_called()


class TestAddToWaitlist:
    """Unit tests for the add_to_waitlist task"""

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_adds_to_waitlist_in_production(
        self, organization_factory, organization_plan_factory, user_factory, mocker
    ):
        """Should add to waitlist when running in production"""
        org = organization_factory()
        plan = organization_plan_factory()
        user = user_factory()

        mock_wix_waitlist = mocker.patch(
            "squarelet.organizations.tasks.wix.add_to_waitlist"
        )

        tasks.add_to_waitlist(org.id, plan.id, user.id)

        # Should call wix.add_to_waitlist in production
        mock_wix_waitlist.assert_called_once_with(org, plan, user)

    @pytest.mark.django_db
    @override_settings(ENV="staging")
    def test_does_not_add_to_waitlist_in_staging(
        self, organization_factory, organization_plan_factory, user_factory, mocker
    ):
        """Should not add to waitlist when running in staging"""
        org = organization_factory()
        plan = organization_plan_factory()
        user = user_factory()

        mock_wix_waitlist = mocker.patch(
            "squarelet.organizations.tasks.wix.add_to_waitlist"
        )

        tasks.add_to_waitlist(org.id, plan.id, user.id)

        # Should not call wix.add_to_waitlist in staging
        mock_wix_waitlist.assert_not_called()

    @pytest.mark.django_db
    @override_settings(ENV="dev")
    def test_does_not_add_to_waitlist_in_dev(
        self, organization_factory, organization_plan_factory, user_factory, mocker
    ):
        """Should not add to waitlist when running in dev"""
        org = organization_factory()
        plan = organization_plan_factory()
        user = user_factory()

        mock_wix_waitlist = mocker.patch(
            "squarelet.organizations.tasks.wix.add_to_waitlist"
        )

        tasks.add_to_waitlist(org.id, plan.id, user.id)

        # Should not call wix.add_to_waitlist in dev
        mock_wix_waitlist.assert_not_called()


class TestSyncWixForGroupMember:
    """Unit tests for the sync_wix_for_group_member task"""

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_syncs_in_production(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should sync all member org users to Wix when running in production"""
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[wix_plan]
        )
        member_org = organization_factory(users=[user_factory(), user_factory()])
        group.members.add(member_org)

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix_for_group_member(member_org.id, group.id, wix_plan.id)

        # Should call wix.sync_wix for each user in member org
        assert mock_wix_sync.call_count == 2

    @pytest.mark.django_db
    @override_settings(ENV="staging")
    def test_does_not_sync_in_staging(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should not sync to Wix when running in staging"""
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[wix_plan]
        )
        member_org = organization_factory(users=[user_factory()])
        group.members.add(member_org)

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix_for_group_member(member_org.id, group.id, wix_plan.id)

        mock_wix_sync.assert_not_called()

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_skips_when_share_resources_false(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should skip sync if group no longer shares resources"""
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=False, plans=[wix_plan]
        )
        member_org = organization_factory(users=[user_factory()])
        group.members.add(member_org)

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix_for_group_member(member_org.id, group.id, wix_plan.id)

        mock_wix_sync.assert_not_called()

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_skips_when_plan_not_wix(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should skip sync if plan no longer has wix enabled"""
        non_wix_plan = plan_factory(wix=False)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[non_wix_plan]
        )
        member_org = organization_factory(users=[user_factory()])
        group.members.add(member_org)

        mock_wix_sync = mocker.patch("squarelet.organizations.tasks.wix.sync_wix")

        tasks.sync_wix_for_group_member(member_org.id, group.id, non_wix_plan.id)

        mock_wix_sync.assert_not_called()


class TestUnsyncWix:
    """Unit tests for the unsync_wix task"""

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_unsyncs_in_production(self, plan_factory, user_factory, mocker):
        """Should unsync from Wix when running in production"""
        plan = plan_factory(wix=True)
        user = user_factory()
        org = user.individual_organization

        mock_wix_unsync = mocker.patch("squarelet.organizations.tasks.wix.unsync_wix")

        tasks.unsync_wix(org.id, plan.id, user.id)

        mock_wix_unsync.assert_called_once_with(org, plan, user)

    @pytest.mark.django_db
    @override_settings(ENV="staging")
    def test_does_not_unsync_in_staging(self, plan_factory, user_factory, mocker):
        """Should not unsync from Wix when running in staging"""
        plan = plan_factory(wix=True)
        user = user_factory()

        mock_wix_unsync = mocker.patch("squarelet.organizations.tasks.wix.unsync_wix")

        tasks.unsync_wix(user.individual_organization.id, plan.id, user.id)

        mock_wix_unsync.assert_not_called()

    @pytest.mark.django_db
    @override_settings(ENV="dev")
    def test_does_not_unsync_in_dev(self, plan_factory, user_factory, mocker):
        """Should not unsync from Wix when running in dev"""
        plan = plan_factory(wix=True)
        user = user_factory()

        mock_wix_unsync = mocker.patch("squarelet.organizations.tasks.wix.unsync_wix")

        tasks.unsync_wix(user.individual_organization.id, plan.id, user.id)

        mock_wix_unsync.assert_not_called()


class TestUnsyncWixForGroupMember:
    """Unit tests for the unsync_wix_for_group_member task"""

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_unsyncs_in_production(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should unsync all member org users from Wix in production"""
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[wix_plan]
        )
        member_org = organization_factory(users=[user_factory(), user_factory()])
        group.members.add(member_org)

        mock_wix_unsync = mocker.patch("squarelet.organizations.tasks.wix.unsync_wix")

        tasks.unsync_wix_for_group_member(member_org.id, group.id, wix_plan.id)

        assert mock_wix_unsync.call_count == 2

    @pytest.mark.django_db
    @override_settings(ENV="staging")
    def test_does_not_unsync_in_staging(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should not unsync from Wix in staging"""
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[wix_plan]
        )
        member_org = organization_factory(users=[user_factory()])
        group.members.add(member_org)

        mock_wix_unsync = mocker.patch("squarelet.organizations.tasks.wix.unsync_wix")

        tasks.unsync_wix_for_group_member(member_org.id, group.id, wix_plan.id)

        mock_wix_unsync.assert_not_called()

    @pytest.mark.django_db
    @override_settings(ENV="prod")
    def test_skips_when_share_resources_false(
        self, organization_factory, plan_factory, user_factory, mocker
    ):
        """Should skip unsync if group no longer shares resources"""
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=False, plans=[wix_plan]
        )
        member_org = organization_factory(users=[user_factory()])
        group.members.add(member_org)

        mock_wix_unsync = mocker.patch("squarelet.organizations.tasks.wix.unsync_wix")

        tasks.unsync_wix_for_group_member(member_org.id, group.id, wix_plan.id)

        mock_wix_unsync.assert_not_called()


class TestSubscriptionCancelledWithExplicitSubscription:
    """Tests for Organization.subscription_cancelled() with explicit subscription arg"""

    @pytest.mark.django_db
    def test_with_explicit_sub_cancels_only_that_sub(
        self, organization_factory, plan_factory, subscription_item_factory
    ):
        """Org with two subscriptions: cancelling one leaves the other."""
        org = organization_factory()
        plan_a = plan_factory()
        plan_b = plan_factory()
        # Different billing shapes, so these are two Stripe subscriptions
        sub_a = subscription_item_factory(subscription__organization=org, plan=plan_a)
        sub_b = subscription_item_factory(
            subscription__organization=org,
            plan=plan_b,
            subscription__interval="annual",
        )

        org.subscription_cancelled(subscription=sub_a.subscription)

        assert not SubscriptionItem.objects.filter(pk=sub_a.pk).exists()
        assert SubscriptionItem.objects.filter(pk=sub_b.pk).exists()

    @pytest.mark.django_db
    def test_handle_invoice_failed_passes_subscription(
        self, organization_factory, plan_factory, subscription_item_factory, mocker
    ):
        """handle_invoice_failed passes the matching subscription to
        subscription_cancelled on 4th failure."""
        customer_id = "cus_test_sub_pass"
        org = organization_factory(customer__customer_id=customer_id)
        plan = plan_factory()
        stripe_sub_id = "sub_test123"
        subscription_item_factory(
            subscription__organization=org,
            plan=plan,
            subscription__subscription_id=stripe_sub_id,
        )

        mocked_cancel = mocker.patch(
            "squarelet.organizations.models.organization."
            "Organization.subscription_cancelled"
        )
        mocker.patch("squarelet.organizations.tasks.send_mail")

        invoice_data = {
            "id": "in_test",
            "customer": customer_id,
            "attempt_count": 4,
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"subscription": stripe_sub_id},
            },
        }
        tasks.handle_invoice_failed(invoice_data)

        mocked_cancel.assert_called_once()
        call_kwargs = mocked_cancel.call_args[1]
        assert call_kwargs["subscription"].subscription_id == stripe_sub_id


class TestHandleCustomerUpdated:
    """Unit tests for the handle_customer_updated task"""

    @pytest.mark.django_db
    def test_with_pm_id(self, customer_factory, mocker):
        """Updates cached card fields when default PM is a pm_ ID"""
        customer = customer_factory(customer_id="cus_test")
        mock_pm = mocker.MagicMock()
        mock_pm.type = "card"
        mock_pm.card.brand = "Visa"
        mock_pm.card.last4 = "4242"
        mock_pm.card.exp_month = 12
        mock_pm.card.exp_year = 2028
        mock_provider = mocker.patch(
            "squarelet.organizations.tasks.get_payment_provider"
        ).return_value
        mock_customer_svc = mock_provider.get_customer_service.return_value
        mock_customer_svc.retrieve_payment_method.return_value = mock_pm

        tasks.handle_customer_updated(
            {
                "id": "cus_test",
                "invoice_settings": {"default_payment_method": "pm_abc123"},
            }
        )

        customer.refresh_from_db()
        assert customer.payment_brand == "Visa"
        assert customer.payment_last4 == "4242"
        assert customer.payment_exp_month == 12
        assert customer.payment_exp_year == 2028
        assert customer.stripe_payment_method_id == "pm_abc123"

    @pytest.mark.django_db
    def test_clears_when_no_pm(self, customer_factory, payment_method_factory):
        """Clears cached fields when no default PM is set"""
        customer = customer_factory(customer_id="cus_clear")
        payment_method_factory(
            customer=customer,
            brand="Visa",
            last4="4242",
            exp_month=12,
            exp_year=2028,
            stripe_id="pm_old",
        )
        tasks.handle_customer_updated(
            {
                "id": "cus_clear",
                "invoice_settings": {
                    "default_payment_method": None,
                },
            }
        )

        assert customer.payment_brand == ""
        assert customer.payment_last4 == ""
        assert customer.payment_exp_month is None
        assert customer.payment_exp_year is None
        assert customer.stripe_payment_method_id == ""

    @pytest.mark.django_db
    def test_with_legacy_source(self, customer_factory, mocker):
        """Updates cached fields from a legacy Source"""
        customer = customer_factory(customer_id="cus_legacy")
        mock_source = mocker.MagicMock()
        mock_source.object = "card"
        mock_source.brand = "Mastercard"
        mock_source.last4 = "5555"
        mock_source.exp_month = 6
        mock_source.exp_year = 2026
        mock_source.id = "card_abc123"

        mock_service = mocker.patch(
            "squarelet.organizations.tasks.get_payment_provider"
        ).return_value.get_customer_service.return_value
        mock_service.retrieve_source.return_value = mock_source

        tasks.handle_customer_updated(
            {
                "id": "cus_legacy",
                "invoice_settings": {
                    "default_payment_method": None,
                },
                "default_source": "card_abc123",
            }
        )

        customer.refresh_from_db()
        assert customer.payment_brand == "Mastercard"
        assert customer.payment_last4 == "5555"
        assert customer.payment_exp_month == 6
        assert customer.payment_exp_year == 2026
        assert customer.stripe_payment_method_id == "card_abc123"

    @pytest.mark.django_db
    def test_unknown_customer(self, mocker):
        """Logs a warning and returns gracefully for unknown customer"""
        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        tasks.handle_customer_updated({"id": "cus_unknown", "invoice_settings": {}})
        mock_logger.warning.assert_called_once()


class TestHandlePaymentMethodUpdated:
    """Unit tests for the handle_payment_method_updated task"""

    @pytest.mark.django_db
    def test_refreshes_cache(self, payment_method_factory, mocker):
        """Refreshes cached fields when PM is found"""
        pm = payment_method_factory(
            stripe_id="pm_upd",
            brand="Visa",
            last4="4242",
            exp_month=12,
            exp_year=2028,
            is_default=True,
        )
        mock_details = mocker.MagicMock()
        mock_details.brand = "Mastercard"
        mock_details.last4 = "5555"
        mock_details.exp_month = 6
        mock_details.exp_year = 2030

        tasks.handle_payment_method_updated(
            {"id": "pm_upd", "type": "card", "card": mock_details}
        )

        pm.refresh_from_db()
        assert pm.last4 == "5555"
        assert pm.brand == "Mastercard"
        assert pm.exp_month == 6
        assert pm.exp_year == 2030

    @pytest.mark.django_db
    def test_noop_when_not_cached(self, mocker):
        """Returns without error when PM is not in our cache"""
        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        tasks.handle_payment_method_updated({"id": "pm_unknown", "type": "card"})
        mock_logger.info.assert_called_once()


class TestHandlePaymentMethodDetached:
    """Unit tests for the handle_payment_method_detached task"""

    @pytest.mark.django_db
    def test_clears_default_pm(self, payment_method_factory, customer_factory):
        """Calls clear_payment_cache for a default PM"""
        customer = customer_factory(customer_id="cus_det")
        payment_method_factory(customer=customer, stripe_id="pm_det", is_default=True)

        tasks.handle_payment_method_detached({"id": "pm_det"})

        assert not customer.payment_methods.filter(is_default=True).exists()

    @pytest.mark.django_db
    def test_deletes_non_default_pm(self, payment_method_factory, customer_factory):
        """Deletes a non-default PM directly"""
        customer = customer_factory(customer_id="cus_det2")
        # create a default PM so the customer has one
        payment_method_factory(
            customer=customer, stripe_id="pm_default", is_default=True
        )
        payment_method_factory(
            customer=customer, stripe_id="pm_other", is_default=False
        )

        tasks.handle_payment_method_detached({"id": "pm_other"})

        assert not customer.payment_methods.filter(stripe_id="pm_other").exists()
        # default PM remains
        assert customer.payment_methods.filter(stripe_id="pm_default").exists()

    @pytest.mark.django_db
    def test_noop_when_not_cached(self, mocker):
        """Returns without error when PM is not in our cache"""
        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        tasks.handle_payment_method_detached({"id": "pm_unknown"})
        mock_logger.info.assert_called_once()


class TestHandlePaymentMethodAttached:
    """Unit tests for the handle_payment_method_attached task"""

    @pytest.mark.django_db
    def test_caches_when_default(self, customer_factory, mocker):
        """Caches the PM when it is the customer's current default"""
        customer = customer_factory(customer_id="cus_att")
        mock_details = mocker.MagicMock()
        mock_details.brand = "Visa"
        mock_details.last4 = "4242"
        mock_details.exp_month = 12
        mock_details.exp_year = 2028

        mock_stripe_customer = mocker.MagicMock()
        mock_stripe_customer.invoice_settings.default_payment_method = "pm_att"
        mock_provider = mocker.patch(
            "squarelet.organizations.tasks.get_payment_provider"
        ).return_value
        mock_provider.get_customer_service.return_value.retrieve.return_value = (
            mock_stripe_customer
        )

        tasks.handle_payment_method_attached(
            {
                "id": "pm_att",
                "customer": "cus_att",
                "type": "card",
                "card": mock_details,
            }
        )

        customer.refresh_from_db()
        assert customer.stripe_payment_method_id == "pm_att"

    @pytest.mark.django_db
    def test_saves_non_default_as_non_default(self, customer_factory, mocker):
        """Saves the PM as non-default when it is not the customer's current default"""
        customer = customer_factory(customer_id="cus_att2")
        mock_stripe_customer = mocker.MagicMock()
        mock_stripe_customer.invoice_settings.default_payment_method = "pm_other"
        mock_provider = mocker.patch(
            "squarelet.organizations.tasks.get_payment_provider"
        ).return_value
        mock_provider.get_customer_service.return_value.retrieve.return_value = (
            mock_stripe_customer
        )

        tasks.handle_payment_method_attached(
            {"id": "pm_att2", "customer": "cus_att2", "type": "card"}
        )

        pm = PaymentMethod.objects.get(stripe_id="pm_att2")
        assert not pm.is_default
        customer.refresh_from_db()
        assert customer.stripe_payment_method_id != "pm_att2"

    @pytest.mark.django_db
    def test_unknown_customer(self, mocker):
        """Logs a warning and returns gracefully for unknown customer"""
        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        tasks.handle_payment_method_attached(
            {"id": "pm_x", "customer": "cus_unknown", "type": "card"}
        )
        mock_logger.warning.assert_called_once()

    @pytest.mark.django_db
    def test_no_customer_in_event(self):
        """Returns immediately when the event has no customer field"""
        # Should not raise any exception
        tasks.handle_payment_method_attached({"id": "pm_x", "type": "card"})

    @pytest.mark.django_db
    def test_a_cached_default_is_not_demoted(
        self, customer_factory, payment_method_factory, mocker
    ):
        """customer.updated may cache the card as default before this event runs,
        and the Stripe default read here may already be stale"""
        customer = customer_factory(customer_id="cus_att3")
        payment_method_factory(customer=customer, stripe_id="pm_att3", is_default=True)
        mock_stripe_customer = mocker.MagicMock()
        mock_stripe_customer.invoice_settings.default_payment_method = "pm_other"
        mock_provider = mocker.patch(
            "squarelet.organizations.tasks.get_payment_provider"
        ).return_value
        mock_provider.get_customer_service.return_value.retrieve.return_value = (
            mock_stripe_customer
        )

        tasks.handle_payment_method_attached(
            {"id": "pm_att3", "customer": "cus_att3", "type": "card"}
        )

        (pm,) = PaymentMethod.objects.filter(stripe_id="pm_att3")
        assert pm.is_default


def waits_for_customer_lock(customer, write):
    """Whether ``write`` blocks while another transaction holds the customer row.

    no_key, because inserting a payment method already waits on a full lock.
    """
    done = threading.Event()

    def run():
        try:
            write()
        finally:
            connection.close()
            done.set()

    thread = threading.Thread(target=run)
    with transaction.atomic():
        Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
        thread.start()
        waited = not done.wait(0.5)
    thread.join(5)
    return waited and done.is_set()


class TestCachingACardIsSerialized:
    """payment_method.attached and customer.updated arrive together for a new
    card; run at once, each misses the other's row and the card is cached twice."""

    @pytest.mark.django_db(transaction=True)
    def test_attached_waits_for_the_customer(self, customer_factory, mocker):
        customer = customer_factory(customer_id="cus_lock")
        mock_provider = mocker.patch(
            "squarelet.organizations.tasks.get_payment_provider"
        ).return_value
        retrieve = mock_provider.get_customer_service.return_value.retrieve
        retrieve.return_value.invoice_settings.default_payment_method = "pm_other"

        assert waits_for_customer_lock(
            customer,
            lambda: tasks.handle_payment_method_attached(
                {"id": "pm_lock", "customer": "cus_lock", "type": "card"}
            ),
        )

    @pytest.mark.django_db(transaction=True)
    def test_save_payment_cache_waits_for_the_customer(self, customer_factory, mocker):
        customer = customer_factory()
        card = mocker.Mock(brand="Visa", last4="4242", exp_month=12, exp_year=2030)

        assert waits_for_customer_lock(
            customer, lambda: customer.save_payment_cache(card, "pm_lock")
        )


class TestHandleSubscriptionUpdated:
    """Unit tests for the handle_subscription_updated task"""

    @pytest.mark.django_db
    def test_updates_fields(self, subscription_factory, mocker):
        """Updates stripe_status and current_period_end from webhook data"""
        subscription = subscription_factory(subscription_id="sub_upd")
        period_end_ts = 1800000000

        mock_sub_svc = mocker.MagicMock()
        mock_sub_svc.get_current_period_end.return_value = period_end_ts
        mock_provider = mocker.patch(
            "squarelet.organizations.models.payment.get_payment_provider"
        )
        mock_provider.return_value.get_subscription_service.return_value = mock_sub_svc

        tasks.handle_subscription_updated(
            {
                "id": "sub_upd",
                "status": "active",
                "items": {"data": [{"current_period_end": period_end_ts}]},
            }
        )

        subscription.refresh_from_db()
        assert subscription.stripe_status == "active"
        assert subscription.current_period_end is not None
        assert int(subscription.current_period_end.timestamp()) == period_end_ts

    @pytest.mark.django_db
    def test_syncs_cancel_at_period_end_true(self, subscription_factory):
        """Marks the local subscription cancelled when Stripe schedules cancellation"""
        subscription = subscription_factory(subscription_id="sub_cape", cancelled=False)

        tasks.handle_subscription_updated(
            {
                "id": "sub_cape",
                "status": "active",
                "cancel_at_period_end": True,
            }
        )

        subscription.refresh_from_db()
        assert subscription.cancelled is True

    @pytest.mark.django_db
    def test_keeps_an_end_date_past_the_period(self, subscription_factory):
        """An extended purchase or a fixed term: Stripe sends `cancel_at` alone.

        Reading only `cancel_at_period_end` cleared the cancellation, and the
        purchase showed as renewing.
        """
        subscription = subscription_factory(
            subscription_id="sub_term", cancelled=True, cancel_at=date(2027, 2, 28)
        )

        tasks.handle_subscription_updated(
            {
                "id": "sub_term",
                "status": "active",
                "cancel_at_period_end": False,
                # Noon UTC, Mar 31 2027.
                "cancel_at": 1_806_494_400,
            }
        )

        subscription.refresh_from_db()
        assert subscription.cancelled is True
        assert subscription.cancel_at == date(2027, 3, 31)

    @pytest.mark.django_db
    def test_cancellation_reaches_the_lines(
        self, subscription_factory, subscription_item_factory
    ):
        """The UI lists lines, not subscriptions.

        Subscription.cancel() flags them; a cancellation scheduled outside
        our own flow - the Stripe dashboard, say - arrives here instead, and
        used to leave every line saying it would renew.
        """
        subscription = subscription_factory(
            subscription_id="sub_lines", cancelled=False
        )
        item = subscription_item_factory(subscription=subscription)

        tasks.handle_subscription_updated(
            {
                "id": "sub_lines",
                "status": "active",
                "cancel_at_period_end": True,
            }
        )

        item.refresh_from_db()
        assert item.cancelled is True

    @pytest.mark.django_db
    def test_a_payload_without_items_keeps_the_period_end(self, subscription_factory):
        """The cancellation event is exactly the one that omits `items`.

        Nulling the period end from it threw away the date `cancel()` had
        just worked out, and the cancellation was rewritten with no date -
        which the sweep treats as due tonight.
        """
        period_end = datetime(2026, 10, 20, 12, tzinfo=dt_timezone.utc)
        subscription = subscription_factory(
            subscription_id="sub_toggle",
            cancelled=True,
            cancel_at=date(2026, 10, 20),
            current_period_end=period_end,
        )

        tasks.handle_subscription_updated(
            {
                "id": "sub_toggle",
                "status": "active",
                "cancel_at_period_end": True,
            }
        )

        subscription.refresh_from_db()
        assert subscription.current_period_end == period_end
        assert subscription.cancel_at == date(2026, 10, 20)

    @pytest.mark.django_db
    def test_syncs_cancel_at_period_end_false(self, subscription_factory):
        """Clears the local cancelled flag when Stripe cancellation is reversed"""
        subscription = subscription_factory(
            subscription_id="sub_reactivate", cancelled=True
        )

        tasks.handle_subscription_updated(
            {
                "id": "sub_reactivate",
                "status": "active",
                "cancel_at_period_end": False,
            }
        )

        subscription.refresh_from_db()
        assert subscription.cancelled is False

    @pytest.mark.django_db
    def test_sets_cancel_at_when_scheduled(self, subscription_factory, mocker):
        """cancel_at is set from the period end when Stripe schedules cancellation"""
        subscription = subscription_factory(subscription_id="sub_ca", cancelled=False)
        period_end_ts = 1800000000

        mock_sub_svc = mocker.MagicMock()
        mock_sub_svc.get_current_period_end.return_value = period_end_ts
        mock_provider = mocker.patch(
            "squarelet.organizations.models.payment.get_payment_provider"
        )
        mock_provider.return_value.get_subscription_service.return_value = mock_sub_svc

        tasks.handle_subscription_updated(
            {
                "id": "sub_ca",
                "status": "active",
                "cancel_at_period_end": True,
                "items": {"data": [{"current_period_end": period_end_ts}]},
            }
        )

        subscription.refresh_from_db()
        expected = datetime.fromtimestamp(period_end_ts, tz=get_current_timezone())
        assert subscription.cancelled is True
        assert subscription.cancel_at == expected.date()

    @pytest.mark.django_db
    def test_clears_cancel_at_on_reactivation(self, subscription_factory, mocker):
        """cancel_at is cleared when a scheduled cancellation is reversed"""
        subscription = subscription_factory(
            subscription_id="sub_react_ca",
            cancelled=True,
            cancel_at=date.today() + timedelta(days=10),
        )
        period_end_ts = 1800000000

        mock_sub_svc = mocker.MagicMock()
        mock_sub_svc.get_current_period_end.return_value = period_end_ts
        mock_provider = mocker.patch(
            "squarelet.organizations.models.payment.get_payment_provider"
        )
        mock_provider.return_value.get_subscription_service.return_value = mock_sub_svc

        tasks.handle_subscription_updated(
            {
                "id": "sub_react_ca",
                "status": "active",
                "cancel_at_period_end": False,
                "items": {"data": [{"current_period_end": period_end_ts}]},
            }
        )

        subscription.refresh_from_db()
        assert subscription.cancelled is False
        assert subscription.cancel_at is None

    @pytest.mark.django_db
    def test_canceled_status_reconciles_subscription(
        self, subscription_factory, mocker
    ):
        """A terminal 'canceled' status deletes the record and invalidates the cache"""
        patched = mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
        subscription = subscription_factory(subscription_id="sub_upd_cancel")
        org_uuid = subscription.organization.uuid

        tasks.handle_subscription_updated(
            {"id": "sub_upd_cancel", "status": "canceled"}
        )

        assert not Subscription.objects.filter(pk=subscription.pk).exists()
        patched.assert_called_once_with("organization", [org_uuid])

    @pytest.mark.django_db
    def test_unknown_subscription(self, mocker):
        """Logs a warning and returns gracefully for unknown subscription"""
        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        tasks.handle_subscription_updated({"id": "sub_unknown", "status": "active"})
        mock_logger.warning.assert_called_once()


class TestHandleSubscriptionDeleted:
    """Unit tests for the handle_subscription_deleted task"""

    @pytest.mark.django_db
    def test_deletes_subscription_and_invalidates_cache(
        self, subscription_factory, mocker
    ):
        """Deleting on Stripe removes the local record and invalidates the cache"""
        patched = mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
        subscription = subscription_factory(subscription_id="sub_del")
        org_uuid = subscription.organization.uuid

        tasks.handle_subscription_deleted({"id": "sub_del", "status": "canceled"})

        assert not Subscription.objects.filter(pk=subscription.pk).exists()
        patched.assert_called_once_with("organization", [org_uuid])

    @pytest.mark.django_db
    def test_unknown_subscription(self, mocker):
        """Logs a warning and returns gracefully for unknown subscription"""
        mock_logger = mocker.patch("squarelet.organizations.tasks.logger")
        tasks.handle_subscription_deleted({"id": "sub_unknown"})
        mock_logger.warning.assert_called_once()


@pytest.mark.django_db
class TestReconcilingACancelledSubscription:
    """Stripe ending a subscription ends the paid lines on it, not the row.

    Before the split each plan had a subscription of its own, so a
    cancellation could only reach the plan it was about.  One row now
    carries every line, and a free or comped line has no Stripe
    counterpart at all - deleting the row would revoke access nobody
    cancelled, on the normal end-of-life event Stripe fires at period end.
    """

    def _mixed(self, subscription_factory, subscription_item_factory, plan_factory):
        subscription = subscription_factory(subscription_id="sub_mixed")
        paid = subscription_item_factory(
            subscription=subscription,
            plan=plan_factory(name="Paid Plan", base_price=100),
            stripe_item_id="si_paid",
        )
        free = subscription_item_factory(
            subscription=subscription,
            plan=plan_factory(name="Comped Plan", base_price=0, price_per_user=0),
        )
        return subscription, paid, free

    def test_the_free_line_survives(
        self, subscription_factory, subscription_item_factory, plan_factory, mocker
    ):
        mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
        subscription, paid, free = self._mixed(
            subscription_factory, subscription_item_factory, plan_factory
        )

        tasks.handle_subscription_deleted({"id": "sub_mixed", "status": "canceled"})

        assert not SubscriptionItem.objects.filter(pk=paid.pk).exists()
        assert SubscriptionItem.objects.filter(pk=free.pk).exists()
        assert Subscription.objects.filter(pk=subscription.pk).exists()

    def test_the_survivors_forget_stripe(
        self, subscription_factory, subscription_item_factory, plan_factory, mocker
    ):
        """Ids left behind are sent to whatever subscription starts next,
        which has never heard of them - and a cached period has the pages
        announcing a renewal for something that no longer exists."""
        mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
        subscription, _paid, free = self._mixed(
            subscription_factory, subscription_item_factory, plan_factory
        )
        SubscriptionItem.objects.filter(pk=free.pk).update(stripe_item_id="si_free")
        subscription.mark_cancelled(subscription.current_period_end)

        tasks.handle_subscription_deleted({"id": "sub_mixed", "status": "canceled"})

        subscription.refresh_from_db()
        free.refresh_from_db()
        assert subscription.subscription_id == ""
        assert subscription.stripe_status == ""
        assert subscription.current_period_end is None
        assert subscription.cancelled is False
        assert subscription.cancel_at is None
        assert free.stripe_item_id == ""

    def test_a_wholly_paid_subscription_is_still_deleted(
        self, subscription_factory, subscription_item_factory, plan_factory, mocker
    ):
        """The behaviour every subscription had before the split."""
        mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
        subscription = subscription_factory(subscription_id="sub_paid_only")
        subscription_item_factory(
            subscription=subscription, plan=plan_factory(name="Paid", base_price=100)
        )

        tasks.handle_subscription_deleted({"id": "sub_paid_only", "status": "canceled"})

        assert not Subscription.objects.filter(pk=subscription.pk).exists()
        assert not SubscriptionItem.objects.filter(
            subscription__pk=subscription.pk
        ).exists()

    def test_the_updated_webhook_takes_the_same_path(
        self, subscription_factory, subscription_item_factory, plan_factory, mocker
    ):
        """status=canceled arrives before the deletion event and is the one
        that usually fires first."""
        mocker.patch("squarelet.organizations.tasks.send_cache_invalidations")
        _subscription, paid, free = self._mixed(
            subscription_factory, subscription_item_factory, plan_factory
        )

        tasks.handle_subscription_updated({"id": "sub_mixed", "status": "canceled"})

        assert not SubscriptionItem.objects.filter(pk=paid.pk).exists()
        assert SubscriptionItem.objects.filter(pk=free.pk).exists()


class TestHandleInvoiceFinalizedHostedUrl:
    """Tests for hosted_invoice_url caching in handle_invoice_finalized"""

    @pytest.mark.django_db
    def test_captures_hosted_invoice_url(self, invoice_factory):
        """handle_invoice_finalized stores hosted_invoice_url when present"""
        invoice = invoice_factory(invoice_id="in_hurl", status="draft")
        invoice_data = {
            "id": "in_hurl",
            "status": "open",
            "due_date": None,
            "amount_due": 1000,
            "created": 1700000000,
            "hosted_invoice_url": "https://invoice.stripe.com/i/test",
        }
        tasks.handle_invoice_finalized.apply(args=[invoice_data])
        invoice.refresh_from_db()
        assert invoice.hosted_invoice_url == "https://invoice.stripe.com/i/test"

    @pytest.mark.django_db
    def test_no_hosted_url_leaves_field_empty(self, invoice_factory):
        """handle_invoice_finalized does not overwrite existing empty field"""
        invoice = invoice_factory(invoice_id="in_nourl", status="draft")
        invoice_data = {
            "id": "in_nourl",
            "status": "open",
            "due_date": None,
            "amount_due": 1000,
            "created": 1700000000,
        }
        tasks.handle_invoice_finalized.apply(args=[invoice_data])
        invoice.refresh_from_db()
        assert invoice.hosted_invoice_url == ""
