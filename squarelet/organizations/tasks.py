# Django
from celery import shared_task
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F, Q
from django.utils.timezone import get_current_timezone
from django.utils.translation import gettext_lazy as _

# Standard Library
import logging
import re
import sys
from datetime import date, datetime
from random import randint

# Third Party
import requests
import stripe
import weasyprint

# Squarelet
from squarelet.core.mail import ORG_TO_ADMINS, send_mail
from squarelet.core.models import Interval
from squarelet.core.utils import get_stripe_dashboard_url, is_production_env
from squarelet.oidc.middleware import send_cache_invalidations
from squarelet.organizations import wix
from squarelet.organizations.charge_metadata import (
    invoice_price_ids,
    invoice_subscription_id,
    membership_metadata,
    reporting_metadata,
)
from squarelet.organizations.models.invoice import Invoice
from squarelet.organizations.models.organization import Organization
from squarelet.organizations.models.payment import (
    Charge,
    Customer,
    EntitlementGrant,
    PaymentMethod,
    Plan,
    PlanPrice,
    Subscription,
    SubscriptionItem,
)
from squarelet.organizations.payments.factory import get_payment_provider
from squarelet.users.models import User

logger = logging.getLogger(__name__)

# pylint: disable=too-many-lines


@shared_task
def restore_organization():
    """End what is due today, and refresh organizations on their reset day"""
    today = date.today()

    # --- Subscriptions ---
    due_org_ids = list(
        Organization.objects.filter(update_on__lte=today).values_list("id", flat=True)
    )
    due_org_uuids = list(
        Organization.objects.filter(id__in=due_org_ids).values_list("uuid", flat=True)
    )

    # Cancellations end on their own date, rather than being served on to the
    # next reset day.  Stripe ends its own during that last day, and its
    # deletion event retires them then, so the sweep only catches a missed
    # one the day after.  One with no date (free plans and legacy records)
    # still waits for the reset day.
    ending = Subscription.objects.filter(cancelled=True).filter(
        Q(cancel_at__lt=today)
        | Q(cancel_at=today, subscription_id="")
        | Q(cancel_at__isnull=True, organization_id__in=due_org_ids)
    )
    ended_org_ids = set()
    for subscription in ending:
        ended_org_ids.add(subscription.organization_id)
        retire_subscription(subscription)
    ended_org_ids |= end_comps(today)

    # Determine which orgs still have active subscriptions
    touched_org_ids = set(due_org_ids) | ended_org_ids
    orgs_with_subs = set(
        Subscription.objects.filter(organization_id__in=touched_org_ids).values_list(
            "organization_id", flat=True
        )
    )
    orgs_without_subs = touched_org_ids - orgs_with_subs

    # Advance anchor date for due orgs that still have subscriptions
    Organization.objects.filter(id__in=set(due_org_ids) & orgs_with_subs).update(
        update_on=F("update_on") + Interval("1 month")
    )
    # Clear anchor for orgs whose last subscription just ended
    Organization.objects.filter(id__in=orgs_without_subs).update(update_on=None)
    ended_org_uuids = Organization.objects.filter(id__in=ended_org_ids).values_list(
        "uuid", flat=True
    )

    # --- Grant-only orgs ---
    # Orgs that have entitlement grants but no subscription have no stored
    # update_on.  Their resources refresh on the 1st of each month.
    grant_uuids = set()
    if today.day == 1:
        active_grants = list(EntitlementGrant.objects.filter(active=True))
        if active_grants:
            qs_list = [
                g.matching_organizations().filter(update_on__isnull=True).values("uuid")
                for g in active_grants
            ]
            union_qs = qs_list[0].union(*qs_list[1:])
            grant_uuids = {row["uuid"] for row in union_qs}

    all_uuids = list({*due_org_uuids, *ended_org_uuids, *grant_uuids})
    send_cache_invalidations("organization", all_uuids)


def end_comps(today):
    """Remove the free lines whose `ends_on` has come, and any row they empty.

    Returns the ids of the organizations that lost one.
    """
    org_ids = set()
    for item in SubscriptionItem.objects.filter(ends_on__lte=today).select_related(
        "subscription", "plan", "plan_price"
    ):
        subscription = item.subscription
        if not item.is_free:
            # Stripe would go on charging for a line deleted only here.
            logger.error(
                "[SUBSCRIPTION-ITEM] Paid line %s (%s) has an end date; not ending it",
                item.pk,
                item.plan,
            )
            continue
        org_ids.add(subscription.organization_id)
        item.delete()
        if not subscription.subscription_id and not subscription.items.exists():
            subscription.delete()
    return org_ids


# MuckRock's own payments on the shared account, which Squarelet neither
# records nor labels.
DONATION_ACTIONS = ("donation", "crowdfund-payment", "crowdfund payment")


def _resolve_invoice_details(charge_data):
    """Look up invoice info for a charge via InvoicePayment.list.

    Returns (invoice, invoice_line, plan_name, action, description), the
    invoice as a dict.
    invoice_line["plan"] was removed in Stripe API 2025-03-31.basil;
    plan/price info is now at invoice_line["pricing"]["price_details"].
    """
    # basil (2025-03-31): charge.invoice removed; find the invoice via
    # InvoicePayment.list using charge.payment_intent
    provider = get_payment_provider()
    invoice_service = provider.get_invoice_service()

    invoice_id = None
    payment_intent_id = charge_data.get("payment_intent")
    if payment_intent_id and isinstance(payment_intent_id, str):
        invoice_id = invoice_service.find_by_payment_intent(payment_intent_id)

    if not invoice_id:
        return None, None, None, None, charge_data["description"]

    # Stripe objects refuse `.get()`, which absent invoice fields need.
    invoice = invoice_service.retrieve(invoice_id).to_dict()
    try:
        invoice_line = invoice["lines"]["data"][0]
        price_details = invoice_line["pricing"]["price_details"]
        plan_name = provider.get_plan_service().retrieve_product(
            price_details["product"]
        )["name"]
        return (
            invoice,
            invoice_line,
            plan_name,
            "Subscription Payment",
            f"Subscription Payment for {plan_name} plan",
        )
    except (TypeError, IndexError, KeyError):
        return invoice, None, None, None, charge_data["description"]


def _set_membership_metadata(task, charge_data, invoice):
    """Label a subscription invoice's payment for the accountant's reports.

    Stripe copies no metadata onto the PaymentIntent an invoice creates, and
    the payout report reads the PaymentIntent's.
    """
    prices = PlanPrice.objects.filter(
        stripe_price_id__in=invoice_price_ids(invoice)
    ).select_related("plan__service")
    subscription_id = invoice_subscription_id(invoice)
    subscription = (
        Subscription.objects.filter(subscription_id=subscription_id)
        .prefetch_related("items__plan__service")
        .first()
        if subscription_id
        else None
    )
    if (
        subscription_id
        and subscription is None
        and task.request.retries < task.max_retries
    ):
        # Stripe pays a new subscription's first invoice inside the request
        # that saves our row, so it may not be committed yet; without it a
        # one-off purchase would be labelled with its price's interval.
        raise task.retry(countdown=30)
    metadata = membership_metadata(list(prices), subscription)
    if not metadata:
        logger.warning(
            "[CHARGE-METADATA] Invoice %s bills no Squarelet plan; charge %s "
            "has no category",
            invoice["id"],
            charge_data["id"],
        )
        return {}
    charge_service = get_payment_provider().get_charge_service()
    try:
        charge_service.set_payment_intent_metadata(
            charge_data["payment_intent"], metadata
        )
        charge_service.set_charge_metadata(charge_data["id"], metadata)
    except stripe.RateLimitError:
        raise
    except stripe.StripeError as exc:
        logger.warning(
            "[CHARGE-METADATA] Failed to set metadata on charge %s: %s",
            charge_data["id"],
            exc,
        )
        # Recording labels Stripe lacks would hide the gap in the report.
        return {}
    return metadata


@shared_task(
    name="squarelet.organizations.tasks.handle_charge_succeeded",
    bind=True,
    autoretry_for=(Organization.DoesNotExist, stripe.RateLimitError),
    max_retries=5,
    retry_backoff=True,
)
def handle_charge_succeeded(self, charge_data):
    """Handle receiving a charge.succeeded event from the Stripe webhook"""

    # We autoretry if the organization does not exist, as that should mean the webhook
    # is being processed before the database synced the customer id to the organization.
    # After max_retries, we treat the charge as anonymous and skip it.

    if charge_data["customer"] is None:
        # Customer should only be blank for anonymous donations or crowdfunds
        # from MuckRock - no need to log those here
        return

    invoice, invoice_line, plan_name, action, description = _resolve_invoice_details(
        charge_data
    )

    # do not send receipts for MuckRock donations and crowdfunds
    if (
        invoice
        and invoice_line
        and invoice_line["pricing"]["price_details"]["price"]
        .lower()
        .startswith(("donate", "crowdfund"))
    ):
        return
    if (
        not invoice
        and charge_data["metadata"].get("action", "").lower() in DONATION_ACTIONS
    ):
        return

    try:
        organization = Organization.objects.get(
            customers__customer_id=charge_data["customer"]
        )
    except Organization.DoesNotExist:
        if self.request.retries >= self.max_retries:
            logger.warning(
                "Charge (%s) for customer (%s) has no matching organization "
                "after %d retries — treating as anonymous charge, skipping",
                charge_data["id"],
                charge_data["customer"],
                self.request.retries,
            )
            return
        raise

    metadata = charge_data["metadata"]
    if invoice:
        metadata.update(_set_membership_metadata(self, charge_data, invoice))
    if plan_name is not None:
        metadata["plan"] = plan_name
    if action is not None:
        metadata["action"] = action

    charge, _ = Charge.objects.get_or_create(
        charge_id=charge_data["id"],
        defaults={
            "amount": charge_data["amount"],
            "fee_amount": int(charge_data["metadata"].get("fee amount", 0)),
            "organization": organization,
            "created_at": datetime.fromtimestamp(
                charge_data["created"], tz=get_current_timezone()
            ),
            "description": description,
            "metadata": metadata,
        },
    )

    receipt_url = charge_data.get("receipt_url")
    if receipt_url and not charge.receipt_pdf:
        download_receipt_pdf.delay(charge.pk, receipt_url)


@shared_task(
    name="squarelet.organizations.tasks.handle_refund_created",
    autoretry_for=(stripe.RateLimitError,),
    max_retries=5,
    retry_backoff=True,
)
def handle_refund_created(refund_data):
    """Give a refund the category and frequency of the payment it refunds."""
    charge_service = get_payment_provider().get_charge_service()
    if refund_data.get("payment_intent"):
        payment = charge_service.retrieve_payment_intent(refund_data["payment_intent"])
    else:
        payment = charge_service.retrieve(refund_data["charge"])
    metadata = reporting_metadata(payment["metadata"])
    if not metadata:
        action = (payment["metadata"] or {}).get("action", "").lower()
        log = logger.info if action in DONATION_ACTIONS else logger.warning
        log(
            "[CHARGE-METADATA] Refund %s: its payment has no category",
            refund_data["id"],
        )
        return
    try:
        charge_service.set_refund_metadata(refund_data["id"], metadata)
    except stripe.RateLimitError:
        raise
    except stripe.StripeError as exc:
        logger.warning(
            "[CHARGE-METADATA] Failed to set metadata on refund %s: %s",
            refund_data["id"],
            exc,
        )


_IMG_TAG_RE = re.compile(rb"<img\b[^>]*>", re.IGNORECASE)
_WIDTH_ATTR_RE = re.compile(rb'\bwidth\s*=\s*["\']?(\d+)["\']?', re.IGNORECASE)
_HEIGHT_ATTR_RE = re.compile(rb'\bheight\s*=\s*["\']?(\d+)["\']?', re.IGNORECASE)
_STYLE_ATTR_RE = re.compile(rb'\bstyle\s*=\s*"([^"]*)"', re.IGNORECASE)


def _pin_image_dimensions(html):
    """Force every <img>'s rendered size to match its width/height HTML
    attributes, overriding any conflicting CSS.

    Stripe's receipt-email HTML relies on browsers honoring legacy width/
    height attributes as sizing hints, and ships high-DPI "@2x" image assets
    sized for that. WeasyPrint doesn't apply those attributes and instead
    renders images at native pixel size, making every decorative image
    (card logos, download icons, the header banner) come out roughly 2x too
    big. Injecting the attribute values into the style as !important fixes
    every affected image in one pass rather than special-casing each one.
    """

    def _pin(match):
        tag = match.group(0)
        width = _WIDTH_ATTR_RE.search(tag)
        height = _HEIGHT_ATTR_RE.search(tag)
        if not (width and height):
            return tag
        size_css = (
            f"width:{width.group(1).decode()}px !important;"
            f"height:{height.group(1).decode()}px !important;"
        ).encode()
        style = _STYLE_ATTR_RE.search(tag)
        if style:
            return (
                tag[: style.start(1)]
                + style.group(1)
                + b";"
                + size_css
                + tag[style.end(1) :]
            )
        return tag[:-1] + b' style="' + size_css + b'">'

    return _IMG_TAG_RE.sub(_pin, html)


@shared_task(
    name="squarelet.organizations.tasks.download_receipt_pdf",
    autoretry_for=(requests.RequestException,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 5},
)
def download_receipt_pdf(charge_id, receipt_url):
    """Download a Stripe receipt and attach it to the Charge as a PDF.

    Stripe's charge.receipt_url is a fully server-rendered, static HTML
    receipt page (no client-side JS needed for content) - but Stripe only
    provides an actual PDF rendition for invoice-backed receipts, not for
    one-off/non-invoice charges. To get a PDF for every charge uniformly,
    render the same HTML receipt page through WeasyPrint rather than relying
    on Stripe's (inconsistent) hosted PDF availability.
    """
    charge = Charge.objects.get(pk=charge_id)
    if charge.receipt_pdf:
        return
    response = requests.get(receipt_url, timeout=30)
    response.raise_for_status()
    html = _pin_image_dimensions(response.content)
    pdf_bytes = weasyprint.HTML(string=html, base_url=receipt_url).write_pdf()
    charge.receipt_pdf.save(
        f"{charge.charge_id}.pdf",
        ContentFile(pdf_bytes),
        save=True,
    )


@shared_task(name="squarelet.organizations.tasks.handle_invoice_failed")
def handle_invoice_failed(invoice_data):
    """Handle receiving a invoice.payment_failed event from the Stripe webhook"""
    try:
        organization = Organization.objects.get(
            customers__customer_id=invoice_data["customer"]
        )
    except Organization.DoesNotExist:
        try:
            # plan was removed in 2025-03-31.basil;
            # pricing.price_details is the new path
            line = invoice_data["lines"]["data"][0]
            plan_id = (
                line.get("pricing", {}).get("price_details", {}).get("price")
                or (line.get("plan") or {}).get("id")
                or ""
            )
        except (IndexError, TypeError):
            plan_id = ""
        if plan_id == "donate":
            # donations are handled through muckrock - do not log an error
            return
        logger.error(
            "Invoice failed (%s) for customer (%s) with no matching organization",
            invoice_data["id"],
            invoice_data["customer"],
        )
        return

    organization.payment_failed = True
    organization.save()

    logger.info("Payment failed: %s", invoice_data)

    attempt = invoice_data["attempt_count"]
    if attempt == 4:
        subject = _("Your subscription has been cancelled")
        # Look up the specific subscription from the invoice data
        subscription = None
        parent = invoice_data.get("parent")
        if parent and parent.get("type") == "subscription_details":
            stripe_sub_id = parent.get("subscription_details", {}).get("subscription")
            if stripe_sub_id:
                try:
                    subscription = Subscription.objects.get(
                        subscription_id=stripe_sub_id
                    )
                except Subscription.DoesNotExist:
                    logger.error(
                        "Invoice failed (%s): no local subscription found for "
                        "Stripe subscription %s on organization %s — "
                        "manual intervention required",
                        invoice_data["id"],
                        stripe_sub_id,
                        organization.uuid,
                    )
                    return
        if subscription is None:
            logger.error(
                "Invoice failed (%s): could not determine subscription for "
                "organization %s — manual intervention required",
                invoice_data["id"],
                organization.uuid,
            )
            return
        organization.subscription_cancelled(subscription=subscription)
    else:
        subject = _("Your payment has failed")

    send_mail(
        subject=subject,
        template="organizations/email/payment_failed.html",
        organization=organization,
        organization_to=ORG_TO_ADMINS,
        extra_context={"attempt": "final" if attempt == 4 else attempt},
    )


@shared_task(name="squarelet.organizations.tasks.handle_invoice_created")
def handle_invoice_created(invoice_data):
    """Handle receiving an invoice.created event from the Stripe webhook"""
    try:
        organization = Organization.objects.get(
            customers__customer_id=invoice_data["customer"]
        )
    except Organization.DoesNotExist:
        invoice_id = invoice_data["id"]
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.error(
            "[STRIPE-WEBHOOK-INVOICE] Invoice created for customer with no matching "
            "organization: %s (%s)",
            invoice_id,
            stripe_link,
        )
        return

    # Get the subscription from the parent object — only track subscription invoices
    subscription = None
    parent = invoice_data.get("parent")
    if parent and parent.get("type") == "subscription_details":
        subscription_id = parent.get("subscription_details", {}).get("subscription")
        if subscription_id:
            try:
                subscription = Subscription.objects.get(subscription_id=subscription_id)
            except Subscription.DoesNotExist:
                invoice_id = invoice_data["id"]
                stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
                logger.warning(
                    "[STRIPE-WEBHOOK-INVOICE] Invoice references missing subscription, "
                    "skipping: %s (%s)",
                    invoice_id,
                    stripe_link,
                )
                return

    if subscription is None:
        invoice_id = invoice_data["id"]
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Skipping invoice with no subscription: %s (%s)",
            invoice_id,
            stripe_link,
        )
        return

    # Create or update the invoice
    # Note: Invoice may already exist if created synchronously during subscription start
    _invoice, created = Invoice.create_or_update_from_stripe(
        invoice_data, organization, subscription
    )
    invoice_id = invoice_data["id"]
    stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
    action = "created" if created else "updated"
    logger.info(
        "[STRIPE-WEBHOOK-INVOICE] Invoice %s via webhook: %s (%s)",
        action,
        invoice_id,
        stripe_link,
    )

    # Propagate subscription metadata to the invoice while it is still in draft.
    # Stripe does not inherit subscription metadata automatically.
    if subscription:
        metadata = {
            "organization": str(organization.uuid),
            "plan": ", ".join(
                str(item.plan) for item in subscription.items.select_related("plan")
            ),
            "subscription_id": subscription.subscription_id,
        }
        try:
            get_payment_provider().get_invoice_service().modify(
                invoice_id, metadata=metadata
            )
        except stripe.StripeError as exc:
            logger.warning(
                "[STRIPE-WEBHOOK-INVOICE] Failed to set metadata on invoice %s: %s",
                invoice_id,
                exc,
            )


@shared_task(name="squarelet.organizations.tasks.handle_invoice_updated")
def handle_invoice_updated(invoice_data):
    """Handle receiving an invoice.updated event from the Stripe webhook"""
    invoice_id = invoice_data["id"]
    try:
        invoice = Invoice.objects.get(invoice_id=invoice_id)
    except Invoice.DoesNotExist:
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Received update event for invoice not tracked "
            "in our system: %s (%s)",
            invoice_id,
            stripe_link,
        )
        return

    Invoice.create_or_update_from_stripe(
        invoice_data, invoice.organization, invoice.subscription
    )
    stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
    logger.info(
        "[STRIPE-WEBHOOK-INVOICE] Invoice updated: %s (%s)", invoice_id, stripe_link
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_invoice_finalized",
    bind=True,
    max_retries=5,
)
def handle_invoice_finalized(self, invoice_data):
    """Handle receiving an invoice.finalized event from the Stripe webhook"""
    invoice_id = invoice_data["id"]
    try:
        invoice = Invoice.objects.get(invoice_id=invoice_id)
    except Invoice.DoesNotExist as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=10)
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Received finalized event for invoice not tracked "
            "in our system after %d retries: %s (%s)",
            self.max_retries,
            invoice_id,
            stripe_link,
        )
        return

    Invoice.create_or_update_from_stripe(
        invoice_data, invoice.organization, invoice.subscription
    )
    stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
    logger.info(
        "[STRIPE-WEBHOOK-INVOICE] Invoice finalized: %s (%s)", invoice_id, stripe_link
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_customer_updated",
    autoretry_for=(stripe.RateLimitError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def handle_customer_updated(customer_data):
    """Handle receiving a customer.updated event from the Stripe webhook"""
    customer_id = customer_data.get("id")
    try:
        customer = Customer.objects.get(customer_id=customer_id)
    except Customer.DoesNotExist:
        logger.warning(
            "[STRIPE-WEBHOOK-CUSTOMER] customer.updated for unknown customer: %s",
            customer_id,
        )
        return

    customer_service = get_payment_provider().get_customer_service()
    pm_id = (customer_data.get("invoice_settings", {}) or {}).get(
        "default_payment_method"
    )
    default_source = customer_data.get("default_source")

    if pm_id and isinstance(pm_id, str) and pm_id.startswith("pm_"):
        # Modern PaymentMethod — details nested under .card/.us_bank_account
        pm = customer_service.retrieve_payment_method(pm_id)
        details = getattr(pm, pm.type, None)
        customer.save_payment_cache(details, pm_id, method_type=pm.type or "card")
    elif default_source and isinstance(default_source, str):
        # Legacy Source — retrieve and read brand/last4 directly
        source = customer_service.retrieve_source(customer_id, default_source)
        if source.object == "card":
            customer.save_payment_cache(source, source.id)
        else:
            customer.clear_payment_cache()
            logger.info(
                "[STRIPE-WEBHOOK-CUSTOMER] customer.updated "
                "cleared payment cache for: %s",
                customer_id,
            )
            return
    else:
        customer.clear_payment_cache()
        logger.info(
            "[STRIPE-WEBHOOK-CUSTOMER] customer.updated "
            "cleared payment cache for: %s",
            customer_id,
        )
        return
    logger.info(
        "[STRIPE-WEBHOOK-CUSTOMER] customer.updated cached payment for: %s",
        customer_id,
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_payment_method_updated",
    autoretry_for=(stripe.RateLimitError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def handle_payment_method_updated(pm_data):
    """Handle payment_method.updated and payment_method.automatically_updated events.
    Refreshes our cached payment method details from the Stripe event payload."""
    stripe_id = pm_data.get("id")
    try:
        pm = PaymentMethod.objects.select_related("customer").get(stripe_id=stripe_id)
    except PaymentMethod.DoesNotExist:
        logger.info(
            "[STRIPE-WEBHOOK-PM] payment_method.updated for uncached PM: %s", stripe_id
        )
        return
    method_type = pm_data.get("type", "card")
    details = pm_data.get(method_type)
    pm.customer.save_payment_cache(details, stripe_id, method_type=method_type)
    logger.info(
        "[STRIPE-WEBHOOK-PM] payment_method.updated refreshed cache for: %s", stripe_id
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_payment_method_detached",
    autoretry_for=(stripe.RateLimitError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def handle_payment_method_detached(pm_data):
    """Handle payment_method.detached events. Removes our cached payment method."""
    stripe_id = pm_data.get("id")
    try:
        pm = PaymentMethod.objects.select_related("customer").get(stripe_id=stripe_id)
    except PaymentMethod.DoesNotExist:
        logger.info(
            "[STRIPE-WEBHOOK-PM] payment_method.detached for uncached PM: %s", stripe_id
        )
        return
    if pm.is_default:
        pm.customer.clear_payment_cache()
    else:
        pm.delete()
    logger.info(
        "[STRIPE-WEBHOOK-PM] payment_method.detached cleared cache for: %s", stripe_id
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_payment_method_attached",
    autoretry_for=(stripe.RateLimitError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def handle_payment_method_attached(pm_data):
    """Handle payment_method.attached events.
    Always saves the PM locally; marks it as default only if it is the
    customer's current Stripe default."""
    stripe_id = pm_data.get("id")
    customer_id = pm_data.get("customer")
    if not customer_id:
        return
    try:
        customer = Customer.objects.get(customer_id=customer_id)
    except Customer.DoesNotExist:
        logger.warning(
            "[STRIPE-WEBHOOK-PM] payment_method.attached for unknown customer: %s",
            customer_id,
        )
        return
    method_type = pm_data.get("type", "card")
    details = pm_data.get(method_type) or {}
    # Retrieve the Stripe customer to check whether this PM is the default.
    # customer.updated will also fire in this scenario, so this is
    # idempotent defense-in-depth.
    customer_svc = get_payment_provider().get_customer_service()
    stripe_customer = customer_svc.retrieve(customer_id)
    invoice_settings = getattr(stripe_customer, "invoice_settings", None)
    default_pm_id = invoice_settings and getattr(
        invoice_settings, "default_payment_method", None
    )
    is_default = default_pm_id == stripe_id
    if is_default:
        customer.save_payment_cache(details, stripe_id, method_type=method_type)
        logger.info(
            "[STRIPE-WEBHOOK-PM] payment_method.attached cached default PM: %s",
            stripe_id,
        )
    else:
        with transaction.atomic():
            # save_payment_cache takes the same lock, so only one caches the card.
            Customer.objects.select_for_update().get(pk=customer.pk)
            # A cached copy may be the default already: the default read above
            # can be older than the customer.updated event that set it.
            PaymentMethod.objects.get_or_create(
                customer=customer,
                stripe_id=stripe_id,
                defaults={
                    "method_type": method_type,
                    "brand": getattr(details, "brand", ""),
                    "last4": getattr(details, "last4", ""),
                    "exp_month": getattr(details, "exp_month", None),
                    "exp_year": getattr(details, "exp_year", None),
                    "is_default": False,
                },
            )
        logger.info(
            "[STRIPE-WEBHOOK-PM] payment_method.attached saved non-default PM: %s",
            stripe_id,
        )


def retire_subscription(subscription):
    """End the paid lines on a subscription and keep whatever is free.

    A cancellation ends what was being billed.  A free or comped line has
    no Stripe counterpart at all - before the split it had a subscription
    row of its own, and a cancellation could only reach the plan it was
    about.  One row now carries every line, so deleting the row revokes
    access nobody cancelled.

    Anything left keeps the row, minus the Stripe identity.  The id and
    the line item ids have to go with it: left behind they would be sent
    to whatever subscription is started next, which has never heard of
    them, and the cached period would have the pages announcing a renewal
    for a subscription that no longer exists.

    Returns how many lines survived.
    """
    for item in subscription.items.select_related("plan", "plan_price"):
        if not item.is_free:
            item.delete()

    # `subscription.items.count()` would answer from a prefetch cache with
    # the pre-delete number.
    survivors = SubscriptionItem.objects.filter(subscription=subscription).count()
    if survivors:
        subscription.subscription_id = ""
        subscription.stripe_status = ""
        subscription.current_period_end = None
        subscription.remember_stripe_subscription(None)
        subscription.items.update(stripe_item_id="")
        subscription.clear_cancellation()
        subscription.save(
            update_fields=[
                "subscription_id",
                *Subscription.STRIPE_CACHED_FIELDS,
                *Subscription.CANCELLATION_FIELDS,
            ]
        )
    else:
        subscription.delete()
    return survivors


def _reconcile_cancelled_subscription(subscription, reason):
    """End what Stripe ended, and no more."""
    organization_uuid = subscription.organization.uuid
    subscription_id = subscription.subscription_id

    survivors = retire_subscription(subscription)

    send_cache_invalidations("organization", [organization_uuid])
    logger.info(
        "[STRIPE-WEBHOOK-SUBSCRIPTION] Reconciled cancelled subscription %s (%s); "
        "kept %d free line(s) and invalidated cache for org %s",
        subscription_id,
        reason,
        survivors,
        organization_uuid,
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_subscription_updated",
    autoretry_for=(stripe.RateLimitError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def handle_subscription_updated(subscription_data):
    """Handle receiving a customer.subscription.updated event from Stripe"""
    subscription_id = subscription_data.get("id")
    try:
        subscription = Subscription.objects.get(subscription_id=subscription_id)
    except Subscription.DoesNotExist:
        logger.warning(
            "[STRIPE-WEBHOOK-SUBSCRIPTION] subscription.updated for unknown "
            "subscription: %s",
            subscription_id,
        )
        return

    # A terminal status means Stripe has ended the subscription (e.g. it was
    # cancelled directly in the dashboard). Reconcile by removing the local
    # record so the org no longer appears subscribed. Stripe normally also
    # sends customer.subscription.deleted, but handling it here is idempotent
    # (the other event will hit DoesNotExist). Check before caching fields so a
    # terminal payload that omits period data does not need to be parsed.
    if subscription_data.get("status") == "canceled":
        _reconcile_cancelled_subscription(subscription, "status=canceled")
        return

    stripe_sub = stripe.Subscription.construct_from(subscription_data, key=None)
    subscription.cache_stripe_subscription_fields(stripe_sub)
    # Mirror Stripe's pending-cancellation state onto the local record. This
    # covers cancellations scheduled outside our own flow (dashboard, or the
    # cancel_at_period_end set for auto_renew=False plans). The record is
    # finally deleted when Stripe sends the deletion event at period end.
    if subscription_data.get("cancel_at_period_end"):
        subscription.mark_cancelled(subscription.current_period_end)
    elif subscription_data.get("cancel_at"):
        # An extended purchase or a fixed term ends past its period, which
        # Stripe sends without `cancel_at_period_end`.
        subscription.mark_cancelled(
            datetime.fromtimestamp(
                subscription_data["cancel_at"], tz=get_current_timezone()
            )
        )
    else:
        subscription.clear_cancellation()
    subscription.save(
        update_fields=[
            *Subscription.STRIPE_CACHED_FIELDS,
            *Subscription.CANCELLATION_FIELDS,
        ]
    )
    logger.info(
        "[STRIPE-WEBHOOK-SUBSCRIPTION] subscription.updated cached status for: %s "
        "(cancelled=%s)",
        subscription_id,
        subscription.cancelled,
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_subscription_deleted",
    autoretry_for=(stripe.RateLimitError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
)
def handle_subscription_deleted(subscription_data):
    """Handle receiving a customer.subscription.deleted event from Stripe"""
    subscription_id = subscription_data.get("id")
    try:
        subscription = Subscription.objects.get(subscription_id=subscription_id)
    except Subscription.DoesNotExist:
        logger.warning(
            "[STRIPE-WEBHOOK-SUBSCRIPTION] subscription.deleted for unknown "
            "subscription: %s",
            subscription_id,
        )
        return

    _reconcile_cancelled_subscription(subscription, "subscription.deleted")


@shared_task(
    name="squarelet.organizations.tasks.handle_invoice_paid",
    bind=True,
    max_retries=5,
)
def handle_invoice_paid(self, invoice_data):
    """Handle receiving an invoice.paid event from the Stripe webhook"""
    invoice_id = invoice_data["id"]
    try:
        invoice = Invoice.objects.get(invoice_id=invoice_id)
    except Invoice.DoesNotExist as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=10)
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Received payment succeeded event for invoice "
            "not tracked in our system after %d retries: %s (%s)",
            self.max_retries,
            invoice_id,
            stripe_link,
        )
        return

    Invoice.create_or_update_from_stripe(
        invoice_data, invoice.organization, invoice.subscription
    )

    # Clear payment_failed flag on the organization
    organization = invoice.organization
    stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
    if organization.payment_failed:
        organization.payment_failed = False
        organization.save()
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Cleared "
            "payment_failed flag for org %s (invoice paid): "
            "%s (%s)",
            organization.uuid,
            invoice_id,
            stripe_link,
        )

    logger.info(
        "[STRIPE-WEBHOOK-INVOICE] Invoice payment succeeded: %s (%s)",
        invoice_id,
        stripe_link,
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_invoice_marked_uncollectible",
    bind=True,
    max_retries=5,
)
def handle_invoice_marked_uncollectible(self, invoice_data):
    """Handle receiving an invoice.marked_uncollectible event from the Stripe webhook"""
    invoice_id = invoice_data["id"]
    try:
        invoice = Invoice.objects.get(invoice_id=invoice_id)
    except Invoice.DoesNotExist as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=10)
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Received marked uncollectible event for invoice "
            "not tracked in our system after %d retries: %s (%s)",
            self.max_retries,
            invoice_id,
            stripe_link,
        )
        return

    invoice.status = "uncollectible"
    invoice.save()
    stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
    logger.info(
        "[STRIPE-WEBHOOK-INVOICE] Invoice marked uncollectible: %s (%s)",
        invoice_id,
        stripe_link,
    )


@shared_task(
    name="squarelet.organizations.tasks.handle_invoice_voided",
    bind=True,
    max_retries=5,
)
def handle_invoice_voided(self, invoice_data):
    """Handle receiving an invoice.voided event from the Stripe webhook"""
    invoice_id = invoice_data["id"]
    try:
        invoice = Invoice.objects.get(invoice_id=invoice_id)
    except Invoice.DoesNotExist as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=10)
        stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
        logger.info(
            "[STRIPE-WEBHOOK-INVOICE] Received voided event for invoice not tracked "
            "in our system after %d retries: %s (%s)",
            self.max_retries,
            invoice_id,
            stripe_link,
        )
        return

    invoice.status = "void"
    invoice.save()
    stripe_link = get_stripe_dashboard_url("invoices", invoice_id)
    logger.info(
        "[STRIPE-WEBHOOK-INVOICE] Invoice voided: %s (%s)", invoice_id, stripe_link
    )


def _cancel_subscription_for_invoice(invoice, organization):
    """Cancel the subscription associated with an overdue invoice."""
    if invoice.subscription:
        organization.subscription_cancelled(invoice.subscription)
        invoice.subscription = None


def _should_send_overdue_email(organization, invoice, email_interval_days):
    """Return True if an overdue warning email should be sent now."""
    if not organization.payment_failed:
        organization.payment_failed = True
        organization.save()
        logger.info(
            "[STRIPE-PROCESS-OVERDUE-INVOICE] Set payment_failed flag for org %s",
            organization.uuid,
        )
        return True
    if invoice.last_overdue_email_sent is None:
        return True
    days_since_last_email = (date.today() - invoice.last_overdue_email_sent).days
    return days_since_last_email >= email_interval_days


@shared_task(name="squarelet.organizations.tasks.process_overdue_invoice")
def process_overdue_invoice(invoice_id):
    """Process a single overdue invoice"""
    try:
        invoice = Invoice.objects.get(id=invoice_id)
    except Invoice.DoesNotExist:
        logger.error(
            "[STRIPE-PROCESS-OVERDUE-INVOICE] Invoice %s not found",
            invoice_id,
        )
        return

    if invoice.status != "open":
        logger.info(
            "[STRIPE-PROCESS-OVERDUE-INVOICE] Skipping invoice %s (status: %s)",
            invoice.invoice_id,
            invoice.status,
        )
        return

    if invoice.amount == 0:
        logger.info(
            "[STRIPE-PROCESS-OVERDUE-INVOICE] Skipping $0 invoice %s",
            invoice.invoice_id,
        )
        return

    organization = invoice.organization
    grace_period_days = settings.OVERDUE_INVOICE_GRACE_PERIOD_DAYS
    days_overdue = (date.today() - invoice.due_date).days

    logger.info(
        "[STRIPE-PROCESS-OVERDUE-INVOICE] Processing invoice %s for org "
        "%s (%d days overdue)",
        invoice.invoice_id,
        organization.uuid,
        days_overdue,
    )

    if days_overdue >= grace_period_days:
        logger.info(
            "[STRIPE-PROCESS-OVERDUE-INVOICE] Cancelling subscription for "
            "org %s due to invoice %s",
            organization.uuid,
            invoice.invoice_id,
        )
        _cancel_subscription_for_invoice(invoice, organization)
        try:
            invoice.mark_uncollectible_in_stripe()
            invoice.status = "uncollectible"
            invoice.save()
            logger.info(
                "[STRIPE-PROCESS-OVERDUE-INVOICE] Marked invoice %s as uncollectible",
                invoice.invoice_id,
            )
        except stripe.StripeError as exc:
            logger.error(
                "[STRIPE-PROCESS-OVERDUE-INVOICE] Failed to mark invoice %s "
                "as uncollectible: %s",
                invoice.invoice_id,
                exc,
                exc_info=sys.exc_info(),
            )
        send_mail(
            subject=_("Your subscription has been cancelled due to non-payment"),
            template="organizations/email/invoice_cancelled.html",
            organization=organization,
            organization_to=ORG_TO_ADMINS,
            extra_context={
                "invoice": invoice,
                "days_overdue": days_overdue,
            },
        )
    else:
        email_interval_days = max(1, grace_period_days // 10)
        if _should_send_overdue_email(organization, invoice, email_interval_days):
            send_mail(
                subject=_("Your invoice is overdue"),
                template="organizations/email/invoice_overdue.html",
                organization=organization,
                organization_to=ORG_TO_ADMINS,
                extra_context={
                    "invoice": invoice,
                    "days_overdue": days_overdue,
                    "grace_period_days": grace_period_days,
                    "days_until_cancellation": grace_period_days - days_overdue,
                    "hosted_invoice_url": invoice.get_hosted_invoice_url(),
                },
            )
            invoice.last_overdue_email_sent = date.today()
            invoice.save()
            logger.info(
                "[STRIPE-PROCESS-OVERDUE-INVOICE] Sent overdue email for "
                "invoice %s (days overdue: %d, interval: %d days)",
                invoice.invoice_id,
                days_overdue,
                email_interval_days,
            )


@shared_task(name="squarelet.organizations.tasks.check_overdue_invoices")
def check_overdue_invoices():
    """Find all overdue invoices and dispatch tasks to process them"""
    # Get all open invoices that are past due with a non-zero amount
    all_overdue_invoices = Invoice.objects.filter(
        status="open", due_date__lt=date.today(), amount__gt=0
    )

    invoice_count = all_overdue_invoices.count()
    logger.info(
        "[STRIPE-CHECK-OVERDUE-INVOICES] Found %d overdue invoices, dispatching tasks",
        invoice_count,
    )

    # Dispatch a task for each overdue invoice
    for invoice in all_overdue_invoices:
        process_overdue_invoice.delay(invoice.id)


@shared_task(
    bind=True,
    max_retries=3,
    name="squarelet.organizations.tasks.send_slack_notification",
)
def send_slack_notification(self, slack_webhook, subject, message):
    if isinstance(message, dict):
        # The message is in Slack's block format
        payload = message
        # Fallback text field
        if "text" not in payload:
            payload["text"] = f"{subject}\n\n{message}"
    else:
        # Convert to block format
        payload = {
            "text": f"{subject}\n\n{message}",
            "blocks": [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*{subject}*\n\n{message}"},
                }
            ],
        }

    try:
        response = requests.post(slack_webhook, json=payload, timeout=5)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise self.retry(
            countdown=2**self.request.retries * 30 + randint(0, 30),
            exc=exc,
        )


@shared_task(
    autoretry_for=(requests.exceptions.RequestException,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 3},
)
def sync_wix(org_id, plan_id, user_id):
    # Only sync to Wix in production
    if not is_production_env():
        logger.info(
            "[WIX-SYNC] Skipping Wix sync in non-production environment (ENV=%s)",
            settings.ENV,
        )
        return

    org = Organization.objects.get(pk=org_id)
    plan = Plan.objects.get(pk=plan_id)
    user = User.objects.get(pk=user_id)
    wix.sync_wix(org, plan, user)


@shared_task(
    autoretry_for=(requests.exceptions.RequestException,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 3},
)
def sync_wix_for_group_member(member_org_id, group_org_id, plan_id):
    """Sync all users of a member organization to Wix using the group's plan.

    This is used when:
    - An organization joins a group that has a Wix plan with share_resources=True
    - A group subscribes to a Wix plan and needs to sync all member org users
    - share_resources is toggled on for a group with a Wix plan
    """
    if not is_production_env():
        logger.info(
            "[WIX-SYNC] Skipping group member Wix sync "
            "in non-production environment (ENV=%s)",
            settings.ENV,
        )
        return

    member_org = Organization.objects.get(pk=member_org_id)
    group_org = Organization.objects.get(pk=group_org_id)
    plan = Plan.objects.get(pk=plan_id)

    # Verify conditions still apply
    if not group_org.share_resources:
        logger.info(
            "[WIX-SYNC] Group %s no longer shares resources, skipping sync",
            group_org_id,
        )
        return

    if not plan.wix:
        logger.info(
            "[WIX-SYNC] Plan %s no longer has wix enabled, skipping sync",
            plan_id,
        )
        return

    logger.info(
        "[WIX-SYNC] Syncing %d users from member org %s to group %s's Wix plan %s",
        member_org.users.count(),
        member_org_id,
        group_org_id,
        plan_id,
    )

    for user in member_org.users.all():
        wix.sync_wix(member_org, plan, user)


@shared_task(
    autoretry_for=(requests.exceptions.RequestException,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 3},
)
def unsync_wix(org_id, plan_id, user_id):
    """Remove Wix labels for a user when they leave an organization or plan changes."""
    if not is_production_env():
        logger.info(
            "[WIX-SYNC] Skipping Wix unsync in non-production environment (ENV=%s)",
            settings.ENV,
        )
        return

    org = Organization.objects.get(pk=org_id)
    plan = Plan.objects.get(pk=plan_id)
    user = User.objects.get(pk=user_id)
    wix.unsync_wix(org, plan, user)


@shared_task(
    autoretry_for=(requests.exceptions.RequestException,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 3},
)
def unsync_wix_for_group_member(member_org_id, group_org_id, plan_id):
    """Remove Wix labels for all users of a member organization.

    This is used when:
    - An organization leaves a group that has a Wix plan
    - A group's Wix plan subscription is cancelled
    - share_resources is toggled off for a group with a Wix plan
    """
    if not is_production_env():
        logger.info(
            "[WIX-SYNC] Skipping group member Wix unsync "
            "in non-production environment (ENV=%s)",
            settings.ENV,
        )
        return

    member_org = Organization.objects.get(pk=member_org_id)
    group_org = Organization.objects.get(pk=group_org_id)
    plan = Plan.objects.get(pk=plan_id)

    if not group_org.share_resources:
        logger.info(
            "[WIX-SYNC] Group %s no longer shares resources, skipping unsync",
            group_org_id,
        )
        return

    if not plan.wix:
        logger.info(
            "[WIX-SYNC] Plan %s no longer has wix enabled, skipping unsync",
            plan_id,
        )
        return

    logger.info(
        "[WIX-SYNC] Unsyncing %d users from member org %s "
        "from group %s's Wix plan %s",
        member_org.users.count(),
        member_org_id,
        group_org_id,
        plan_id,
    )

    for user in member_org.users.all():
        wix.unsync_wix(member_org, plan, user)


@shared_task(
    autoretry_for=(requests.exceptions.RequestException,),
    retry_backoff=60,
    retry_kwargs={"max_retries": 3},
)
def add_to_waitlist(org_id, plan_id, user_id):
    """Add user to waitlist in Wix"""
    # Only add to waitlist in production
    if not is_production_env():
        logger.info(
            "[WIX-WAITLIST] Skipping Wix waitlist"
            " in non-production environment (ENV=%s)",
            settings.ENV,
        )
        return

    org = Organization.objects.get(pk=org_id)
    plan = Plan.objects.get(pk=plan_id)
    user = User.objects.get(pk=user_id)
    wix.add_to_waitlist(org, plan, user)
