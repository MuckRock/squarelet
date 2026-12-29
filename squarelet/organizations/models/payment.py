# Django
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils.timezone import get_current_timezone, localdate, localtime
from django.utils.translation import gettext_lazy as _

# Standard Library
import logging
import sys
from datetime import datetime, timezone as dt_timezone
from functools import cached_property

# Third Party
import stripe
from autoslug import AutoSlugField
from dateutil.relativedelta import relativedelta

# Squarelet
from squarelet.core.storage import private_storage
from squarelet.core.utils import file_path, is_production_env, mailchimp_journey
from squarelet.organizations.payments.base import PaymentActionRequired
from squarelet.organizations.payments.exceptions import SubscriptionError
from squarelet.organizations.payments.factory import get_payment_provider
from squarelet.organizations.plan_mapping import SUNLIGHT_SERVICE_SLUG, tier_of
from squarelet.organizations.querysets import (
    ChargeQuerySet,
    EntitlementGrantQuerySet,
    EntitlementQuerySet,
    PlanQuerySet,
    SubscriptionItemQuerySet,
)

logger = logging.getLogger(__name__)

# pylint: disable=too-many-lines


def get_payment_brand(details):
    """Return the brand/institution name for a Stripe payment details sub-object.

    Handles both card (``details.brand``) and bank account
    (``details.bank_name``) sub-objects returned by ``Customer.payment_details``.
    """
    return getattr(details, "brand", None) or getattr(details, "bank_name", "")


# Resource keys that describe a level or threshold rather than a quantity, and so
# should not be added together when aggregating entitlements.
TIER_RESOURCES = frozenset({"feature_level", "minimum_users"})


def sum_resources(resources):
    """Aggregate an iterable of entitlement ``resources`` dicts into one dict.

    Quantities are summed, so a subject holding two entitlements that each grant
    50 requests gets 100. Flags are OR'd -- granted by any entitlement means
    granted. Keys in :data:`TIER_RESOURCES` take the highest value instead of
    summing. Anything else keeps the first value seen.
    """
    total = {}
    for resource in resources:
        for key, value in (resource or {}).items():
            if key not in total:
                total[key] = value
            elif isinstance(total[key], bool) or isinstance(value, bool):
                total[key] = bool(total[key]) or bool(value)
            elif not isinstance(total[key], (int, float)) or not isinstance(
                value, (int, float)
            ):
                continue  # incompatible types -- keep the first value
            elif key in TIER_RESOURCES:
                total[key] = max(total[key], value)
            else:
                # it's safe to sum these values
                total[key] = total[key] + value
    return total


def format_benefits(benefits, resources):
    """Render benefit strings, filling in quantities from ``resources``.

    Benefit copy refers to resources by name, e.g.
    ``"{base_requests} free public records requests each month"``, which lets a
    single benefit string express the aggregate of several entitlements. Format
    specs work too, e.g. ``"{pages:,} pages"``. A benefit whose placeholders
    can't be resolved is shown as authored rather than dropped.
    """
    formatted = []
    for benefit in benefits:
        try:
            formatted.append(benefit.format(**resources))
        except (KeyError, IndexError, ValueError) as exc:
            logger.warning(
                "Could not format benefit %r with resources %r: %s",
                benefit,
                resources,
                exc,
                exc_info=sys.exc_info(),
            )
            formatted.append(benefit)
    return formatted


def consolidate_plan_benefits(plans):
    """Consolidate the benefits of several ``plans`` into one display list.

    Benefit copy is deduped unformatted, then formatted once against the summed
    resources of every plan, so two plans that each grant 50 requests produce a
    single benefit reading 100 rather than two identical entries. Used to render
    one benefits list for a subject's whole set of plans instead of one list per
    plan.
    """
    templates = []
    resources = []
    for plan in plans:
        for benefit in plan.get_benefit_templates():
            if benefit not in templates:
                templates.append(benefit)
        resources.append(plan.get_resources())
    return format_benefits(templates, sum_resources(resources))


class Customer(models.Model):
    """A customer on stripe"""

    organization = models.ForeignKey(
        verbose_name=_("organization"),
        to="organizations.Organization",
        on_delete=models.CASCADE,
        related_name="customers",
        unique=True,
    )

    customer_id = models.CharField(
        _("customer id"),
        max_length=255,
        unique=True,
        null=True,
        help_text=_("The customer's corresponding ID on stripe"),
    )

    def __str__(self):
        return f"{self.organization.name}'s Customer"

    @cached_property
    def stripe_customer(self):
        """Retrieve the customer from Stripe or create one if it doesn't exist"""
        customer_service = get_payment_provider().get_customer_service()

        # first try to find an existing stripe customer
        if self.customer_id:
            try:
                stripe_customer = customer_service.retrieve(self.customer_id)
                if stripe_customer.name is None:
                    customer_service.modify(
                        stripe_customer.id, name=self.organization.user_full_name
                    )
                return stripe_customer
            except stripe.InvalidRequestError as exc:
                logger.error(
                    "[STRIPE CUSTOMER] Invalid Request Error "
                    "while fetching Customer %s "
                    "for Organization %s: %s. ",
                    self.customer_id,
                    self.organization.id,
                    exc,
                    exc_info=sys.exc_info(),
                )
                if exc.code == "resource_missing":
                    # When the customer doesn't exist on Stripe (deleted or wrong env),
                    # clear the invalid customer_id to prevent infinite network requests
                    self.customer_id = None
                    self.save()

        # if the stripe customer has not been created yet or has been removed,
        # create a new one.  Lock to avoid creating multiple in a race condition
        with transaction.atomic():
            customer = Customer.objects.filter(pk=self.pk).select_for_update().first()
            # first check if the customer was created in another thread
            if customer.customer_id:
                return customer.stripe_customer
            # create the customer on stripe
            stripe_customer = customer_service.create(
                description=customer.organization.name,
                email=customer.organization.email,
                name=customer.organization.user_full_name,
            )
            customer.customer_id = stripe_customer.id
            customer.save()
            return stripe_customer

    @cached_property
    def payment_method(self):
        """Retrieve the customer's default saved payment method or source, if any.

        Returns the raw Stripe PaymentMethod or legacy Source object.
        May be any payment method type (card, us_bank_account, etc.).
        """
        return (
            get_payment_provider()
            .get_customer_service()
            .get_payment_method(self.stripe_customer)
        )

    @cached_property
    def card(self):
        """Return card details if the default payment method is a card, else None.

        For card-specific logic only. Use payment_details for display-agnostic
        access to the payment method sub-object.
        """
        pm = self.payment_method
        if pm is None:
            return None
        if pm.object == "payment_method" and pm.type == "card":
            return pm.card
        if pm.object == "card":
            return pm
        return None

    @cached_property
    def payment_details(self):
        """Return the type-specific sub-object for the default payment method.

        Returns the appropriate sub-object exposing .last4 and type-specific
        fields, or None if no payment method is on file:
          - card PaymentMethod      → pm.card             (.brand, .last4)
          - bank account PM         → pm.us_bank_account  (.bank_name, .last4)
          - legacy Source/card      → source              (.brand, .last4)

        Warning: this calls the Stripe API. Use payment_method_display for
        latency-safe display from cached fields.
        """
        pm = self.payment_method
        if pm is None:
            return None
        if pm.object == "payment_method":
            if pm.type == "card":
                return pm.card
            if pm.type == "us_bank_account":
                return pm.us_bank_account
            return None
        if pm.object == "card":
            return pm
        return None

    def default_payment_method_obj(self):
        """Return the default PaymentMethod object, or None.

        Caches the result on the instance so multiple property
        accesses in the same request only hit the DB once.  The
        cache is cleared automatically by ``save_payment_cache``
        and ``clear_payment_cache``.
        """
        missing = object()
        cached = getattr(self, "_default_pm_cache", missing)
        if cached is not missing:
            return cached
        result = self.payment_methods.filter(is_default=True).first()
        self._default_pm_cache = result
        return result

    def _invalidate_pm_cache(self):
        try:
            del self._default_pm_cache
        except AttributeError:
            pass

    @property
    def payment_brand(self):
        pm = self.default_payment_method_obj()
        return pm.brand if pm else ""

    @property
    def payment_last4(self):
        pm = self.default_payment_method_obj()
        return pm.last4 if pm else ""

    @property
    def payment_exp_month(self):
        pm = self.default_payment_method_obj()
        return pm.exp_month if pm else None

    @property
    def payment_exp_year(self):
        pm = self.default_payment_method_obj()
        return pm.exp_year if pm else None

    @property
    def stripe_payment_method_id(self):
        pm = self.default_payment_method_obj()
        return pm.stripe_id if pm else ""

    @property
    def payment_method_display(self):
        pm = self.default_payment_method_obj()
        if pm:
            return pm.display
        return ""

    def save_payment_cache(self, details, stripe_id, method_type="card"):
        """Create or update the default PaymentMethod.

        ``details`` is the type-specific sub-object from a Stripe
        PaymentMethod or legacy Source (e.g. ``pm.card``,
        ``pm.us_bank_account``, or the Source itself).
        """
        valid_types = {c[0] for c in PaymentMethod.MethodType.choices}
        if method_type not in valid_types:
            method_type = PaymentMethod.MethodType.OTHER
        brand = get_payment_brand(details)
        last4 = getattr(details, "last4", "")
        exp_month = getattr(details, "exp_month", None)
        exp_year = getattr(details, "exp_year", None)
        with transaction.atomic():
            # handle_payment_method_attached takes the same lock, so only one
            # caches the card.
            type(self).objects.select_for_update().get(pk=self.pk)
            # attached may already hold this card as non-default; caching it
            # again would break every lookup by stripe_id.
            self.payment_methods.filter(stripe_id=stripe_id, is_default=False).delete()
            pm = self.payment_methods.filter(is_default=True).first()
            if pm:
                pm.method_type = method_type
                pm.brand = brand
                pm.last4 = last4
                pm.exp_month = exp_month
                pm.exp_year = exp_year
                pm.stripe_id = stripe_id
                pm.save()
            else:
                PaymentMethod.objects.create(
                    customer=self,
                    is_default=True,
                    method_type=method_type,
                    brand=brand,
                    last4=last4,
                    exp_month=exp_month,
                    exp_year=exp_year,
                    stripe_id=stripe_id,
                )
        self._invalidate_pm_cache()

    def clear_payment_cache(self):
        """Delete the default PaymentMethod."""
        self.payment_methods.filter(is_default=True).delete()
        self._invalidate_pm_cache()

    def save_card(self, token):
        """Save a new default card"""
        pm = (
            get_payment_provider()
            .get_customer_service()
            .save_card(self.stripe_customer, token)
        )
        if pm is not None:
            self.save_payment_cache(pm.card, pm.id or "")

    def remove_payment_method(self):
        """Remove the default payment method"""
        pm_id = self.stripe_payment_method_id
        if pm_id:
            customer_svc = get_payment_provider().get_customer_service()
            customer_svc.remove_payment_method(self.customer_id, pm_id)
            self.clear_payment_cache()

    def add_source(self, token):
        """Add a non-default source"""
        return (
            get_payment_provider()
            .get_customer_service()
            .add_source(self.stripe_customer, token)
        )


def _stripe_price_id(stripe_item):
    """The Price id on a Stripe subscription item, old field name or new.

    Subscript access: a StripeObject is dict-like but refuses `.get`.
    """
    for key in ("price", "plan"):
        try:
            price = stripe_item[key]
        except (KeyError, TypeError):
            continue
        if not price:
            continue
        try:
            return price["id"]
        except (KeyError, TypeError):
            return None
    return None


def _proration_for(line, item_id=None):
    """Whether an invoice line is a proration for Stripe subscription item `item_id`.
    If item_id is none, check if the line is a proration for any item.

    Newer API versions nest this under `parent`; older ones put it on the line.
    Subscript access: a StripeObject refuses `.get`.
    """
    parent = line["parent"] if "parent" in line else None
    if parent and "subscription_item_details" in parent:
        details = parent["subscription_item_details"]
        proration, item = details["proration"], details["subscription_item"]
    elif "proration" in line:
        proration = line["proration"]
        item = line["subscription_item"] if "subscription_item" in line else None
    else:
        return False
    return bool(proration) and (item_id is None or item == item_id)


class Cancellable:
    """The `cancelled`/`cancel_at` pair, shared by a subscription and its lines.

    The nightly sweep acts on `cancelled=True` with a `cancel_at` that has
    arrived *or is null*, so the flag without a date means "delete tonight".
    Write the pair only through these methods.  Neither saves.
    """

    CANCELLATION_FIELDS = ("cancelled", "cancel_at")

    def mark_cancelled(self, period_end):
        """Stop at the end of the period closing at `period_end`.

        No period end means the sweep reads the null date as due immediately.
        """
        self.cancelled = True
        # Local time, as `next_date` reads it: the column is UTC, so a period
        # ending after 20:00 local would fall on the next day.
        self.cancel_at = localtime(period_end).date() if period_end else None

    def clear_cancellation(self):
        """No longer stopping - back to renewing normally."""
        self.cancelled = False
        self.cancel_at = None


LIVE_ON_THE_SAME_BILLING = (
    "This organization already has a live subscription on the same billing.  "
    "These plans can be added to it once this one ends."
)


class Subscription(Cancellable, models.Model):
    """A subscription on Stripe.

    One row per Stripe subscription; its lines are SubscriptionItems.  Stripe
    requires every item to share a billing interval and collection method, so
    an organization needs one subscription per combination it holds - what the
    uniqueness constraint below encodes.
    """

    # Its whole life on Stripe lives here: start, cancel, uncancel, extend.
    # pylint: disable=too-many-public-methods

    INTERVAL_CHOICES = [
        ("monthly", _("Monthly")),
        ("annual", _("Annual")),
    ]
    COLLECTION_CHOICES = [
        ("charge_automatically", _("Charge automatically")),
        ("send_invoice", _("Send invoice")),
    ]

    organization = models.ForeignKey(
        verbose_name=_("organization"),
        to="organizations.Organization",
        on_delete=models.CASCADE,
        related_name="subscriptions",
    )
    subscription_id = models.CharField(
        _("subscription id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            "The subscription ID on stripe.  Blank for subscriptions that "
            "never reach Stripe, which is every comped one."
        ),
    )
    interval = models.CharField(
        _("interval"),
        max_length=20,
        choices=INTERVAL_CHOICES,
        default="monthly",
        help_text=_("Billing interval shared by every item"),
    )
    collection_method = models.CharField(
        _("collection method"),
        max_length=30,
        choices=COLLECTION_CHOICES,
        default="charge_automatically",
        help_text=_("How Stripe collects payment, shared by every item"),
    )
    KIND_CHOICES = (
        ("renewing", _("Renewing")),
        ("one_off", _("One-off")),
        ("free", _("Free")),
    )
    kind = models.CharField(
        _("kind"),
        max_length=20,
        choices=KIND_CHOICES,
        default="renewing",
        help_text=_(
            "Renewing paid plans share a subscription per billing shape, a "
            "one-off purchase gets its own, and free plans never reach Stripe."
        ),
    )

    # Cancellation takes effect at period end, when the record is deleted.
    cancelled = models.BooleanField(default=False)
    cancel_at = models.DateField(
        _("cancel at"),
        null=True,
        blank=True,
        help_text=_(
            "Date when Stripe will terminate this subscription.  Set when "
            "cancel() is called.  Null for free subscriptions."
        ),
    )
    stripe_status = models.CharField(max_length=30, blank=True, default="")
    current_period_end = models.DateTimeField(null=True, blank=True)

    plans = models.ManyToManyField(
        verbose_name=_("plans"),
        to="organizations.Plan",
        through="organizations.SubscriptionItem",
        related_name="subscriptions",
        help_text=_("Plans billed on this subscription"),
        blank=True,
    )

    # Callers save by explicit field list, so a field missing here is never
    # persisted.
    STRIPE_CACHED_FIELDS = (
        "stripe_status",
        "collection_method",
        "current_period_end",
    )

    @cached_property
    def stripe_subscription(self):
        if self.subscription_id:
            return (
                get_payment_provider()
                .get_subscription_service()
                .retrieve(self.subscription_id)
            )
        return None

    @staticmethod
    def kind_for(plan, plan_price=None):
        """Which kind of subscription a line for `plan` belongs on."""
        # A $0 price on a paid plan never reaches Stripe.
        free = plan_price.amount == 0 if plan_price else plan.free
        if free:
            return "free"
        if not plan.auto_renew:
            return "one_off"
        return "renewing"

    @property
    def free(self):
        """A subscription costs nothing when every line does."""
        # A related manager's select_related ignores a prefetch, so use it only
        # when there is none.
        if "items" in getattr(self, "_prefetched_objects_cache", {}):
            items = self.items.all()
        else:
            items = self.items.select_related("plan", "plan_price")
        return all(item.is_free for item in items)

    @property
    def auto_renew(self):
        """Does the subscription renew?  True while any line still does."""
        items = list(self.items.all())
        if not items:
            return True
        return any(item.plan.auto_renew for item in items)

    @property
    def end_date(self):
        """The day this subscription stops, or None while it renews.

        `cancel_at` first: a fixed term billed monthly ends months after
        `next_date`.
        """
        if not self.cancelled:
            return None
        return self.cancel_at or self.next_date

    @property
    def next_date(self):
        """The date this subscription next renews, or ends if cancelled.

        Read from the cached `current_period_end`; the billing pages render
        one row per line and cannot afford a Stripe call each.
        """
        if not self.current_period_end:
            return None
        return localtime(self.current_period_end).date()

    def stripe_items(self, include_ids=False):
        """Stripe line specs for every item on this subscription.

        Pass include_ids when modifying: Stripe needs each line's own id to
        update it in place rather than replace it.
        """
        specs = []
        for item in self.items.select_related("plan", "plan_price"):
            if item.is_free:
                # Naming a free plan's missing Stripe Plan fails the whole call.
                continue
            spec = {"plan": item.stripe_price_id, "quantity": item.quantity}
            if include_ids and item.stripe_item_id:
                spec["id"] = item.stripe_item_id
            specs.append(spec)
        return specs

    def sync_stripe_item_ids(self, stripe_sub):
        """Record the Stripe id of each line, matching them up by Price.

        A spec with no `stripe_item_id` asks Stripe to *add* a line, so a
        blank id is rejected or silently billed twice.  Matching on the Price
        is safe because a subscription cannot hold the same Price twice.
        Note `stripe_sub["items"]` - attribute access reaches the dict method.
        """
        try:
            data = stripe_sub["items"]["data"]
        except (KeyError, TypeError):
            return

        by_price = {}
        for stripe_item in data:
            price_id = _stripe_price_id(stripe_item)
            if price_id:
                by_price[price_id] = stripe_item["id"]

        for item in self.items.select_related("plan", "plan_price"):
            if item.is_free:
                continue
            # Must read what `stripe_items` sent, or nothing matches.  The legacy
            # id too: a newly priced line's item bills it until it is swapped.
            item_id = by_price.get(item.stripe_price_id) or by_price.get(
                item.plan.stripe_id
            )
            if item_id and item_id != item.stripe_item_id:
                item.stripe_item_id = item_id
                item.save(update_fields=["stripe_item_id"])

    def remember_stripe_subscription(self, stripe_sub):
        """Seed or clear the `stripe_subscription` cache.

        `start()` consults the cached_property before there is an id, so it
        caches None; later reads on the same instance would keep seeing it.
        """
        self.__dict__["stripe_subscription"] = stripe_sub

    def cache_stripe_subscription_fields(self, stripe_sub):
        """Cache subscription status and period end from a Stripe subscription.

        Webhooks omit `items` for a bare cancel_at_period_end toggle, so a
        payload with no period end must not overwrite the stored date - the
        sweep reads a cancellation with no date as due immediately.
        """
        self.stripe_status = stripe_sub.status or ""
        # Derived from `plan.annual` this mislabels annual card payers as
        # `send_invoice`, hiding their subscription from `get_or_create`.
        try:
            collection_method = stripe_sub["collection_method"]
        except (KeyError, TypeError):
            collection_method = None
        if collection_method:
            self.collection_method = collection_method
        ts = (
            get_payment_provider()
            .get_subscription_service()
            .get_current_period_end(stripe_sub)
        )
        if ts:
            self.current_period_end = datetime.fromtimestamp(
                ts, tz=get_current_timezone()
            )

    def start(self, payment_method="card", anchor_day=None):
        """Create this subscription on Stripe, with all of its items.

        Returns the Stripe subscription, or None when every line is free.
        """
        if self.stripe_subscription:
            logger.error(
                "Trying to start an existing subscription: %s %s",
                self.pk,
                self.subscription_id,
            )
            return None
        if self.free:
            return None

        # Annual subscriptions support payment by invoice
        if self.interval == "annual" and payment_method == "invoice":
            billing = "send_invoice"
            days_until_due = 30
        else:
            billing = "charge_automatically"
            days_until_due = None
        self.collection_method = billing

        stripe_subscription = (
            get_payment_provider()
            .get_subscription_service()
            .create(
                stripe_customer=self.organization.customer().stripe_customer,
                items=self.stripe_items(),
                billing=billing,
                metadata={"action": f"Subscription ({self.organization})"},
                days_until_due=days_until_due,
                anchor_day=anchor_day,
                cancel_at_period_end=not self.auto_renew,
            )
        )
        self.subscription_id = stripe_subscription.id
        self.remember_stripe_subscription(stripe_subscription)
        self.cache_stripe_subscription_fields(stripe_subscription)
        if not self.auto_renew and self.current_period_end:
            # A date without the flag reads as "renews" to every caller.
            self.mark_cancelled(self.current_period_end)
        # Save before creating the invoice
        self.save()

        # An unidentified line makes the next modify ask Stripe to add a line
        # it already has.
        self.sync_stripe_item_ids(stripe_subscription)

        # Check for 3DS/SCA on the first invoice payment.
        if stripe_subscription.status == "incomplete":
            self._check_3ds_action_required(stripe_subscription)

        self._sync_latest_invoice(stripe_subscription)
        return stripe_subscription

    def _check_3ds_action_required(self, stripe_subscription):
        """Raise PaymentActionRequired if the first invoice requires 3DS authentication.

        invoice.confirmation_secret.client_secret has the form pi_xxx_secret_yyy;
        the PaymentIntent ID is the prefix before '_secret_'.
        """
        invoice_ref = stripe_subscription.latest_invoice
        if invoice_ref is None:
            return
        invoice_id = invoice_ref if isinstance(invoice_ref, str) else invoice_ref.id
        fresh_invoice = (
            get_payment_provider()
            .get_invoice_service()
            .retrieve(invoice_id, expand=["confirmation_secret"])
        )
        # Stripe returns a confirmation secret either way; only the invoice
        # status says whether authentication is required.
        if fresh_invoice.status == "paid":
            return

        cs = fresh_invoice.confirmation_secret
        if cs and not isinstance(cs, str):
            client_secret = cs.client_secret
            if client_secret:
                pi_id = client_secret.split("_secret_")[0]
                raise PaymentActionRequired(client_secret, pi_id)

    def _sync_latest_invoice(self, stripe_subscription):
        """Create or update the local Invoice record for the subscription's
        first invoice.

        Logs and swallows errors so that a retrieval failure does not prevent the
        subscription from being saved — the webhook handler is the fallback.
        """
        invoice_ref = stripe_subscription.latest_invoice
        if not invoice_ref:
            return
        invoice_id = invoice_ref if isinstance(invoice_ref, str) else invoice_ref.id
        try:
            # Import here to avoid circular imports
            # pylint: disable=import-outside-toplevel
            # Squarelet
            from squarelet.organizations.models import Invoice  # Squarelet

            stripe_invoice = (
                get_payment_provider().get_invoice_service().retrieve(invoice_id)
            )
            _, created = Invoice.create_or_update_from_stripe(
                stripe_invoice.to_dict(), self.organization, self
            )
            logger.info(
                "[SUBSCRIPTION-START] Invoice %s synchronously: %s",
                "created" if created else "updated",
                stripe_invoice.id,
            )
        except stripe.StripeError as exc:
            logger.error(
                "[SUBSCRIPTION-START] Failed to retrieve invoice %s: %s",
                stripe_subscription.latest_invoice,
                exc,
                exc_info=True,
            )
        except Exception as exc:  # pylint: disable=broad-except
            logger.error(
                "[SUBSCRIPTION-START] Unexpected error creating invoice %s: %s",
                stripe_subscription.latest_invoice,
                exc,
                exc_info=True,
            )

    def settle_added_line(self, stripe_subscription):
        """Finish the charge Stripe made for a line just added.

        A card payer is invoiced for the proration immediately (see
        `proration_behavior`), so it may need authenticating and produces an
        invoice worth keeping.  No-op for an invoiced organization.
        """
        # Its latest invoice is the one it hasn't paid yet, which reads as
        # waiting on a card.
        if self.collection_method == "send_invoice":
            return
        self._check_3ds_action_required(stripe_subscription)
        self._sync_latest_invoice(stripe_subscription)

    def cancel(self):
        if self.stripe_subscription:
            updated = (
                get_payment_provider()
                .get_subscription_service()
                .cancel_at_period_end(self.stripe_subscription)
            )
            if updated:
                self.cache_stripe_subscription_fields(updated)
        self.mark_cancelled(self.current_period_end)
        self.save()

        # The notification names a plan, so it belongs to the lines.
        for item in self.items.select_related("plan"):
            item.send_slack_notification("cancelled")

    def uncancel(self):
        """Re-enable renewal for a subscription that was pending cancellation.

        Clears the cancelled flag and cancel_at date locally, and removes
        cancel_at_period_end on the Stripe subscription so it auto-renews.
        """
        if self.kind == "one_off":
            raise SubscriptionError(
                "A one-time purchase ends when its term does.  Buy it again for "
                "another term."
            )
        if (
            self.kind == "renewing"
            and Subscription.objects.filter(
                organization=self.organization,
                interval=self.interval,
                collection_method=self.collection_method,
                kind="renewing",
                cancelled=False,
            )
            .exclude(pk=self.pk)
            .exists()
        ):
            raise SubscriptionError(LIVE_ON_THE_SAME_BILLING)
        customer = self.organization.customer()
        if not customer.stripe_payment_method_id:
            raise ValidationError(
                _(
                    "No payment method on file. "
                    "Please add a payment method before re-subscribing."
                )
            )
        with transaction.atomic():
            # Saved before Stripe hears of it: a same-shape purchase made since
            # the check fails here, not after Stripe has resumed billing.
            self.clear_cancellation()
            try:
                with transaction.atomic():
                    self.save()
            except IntegrityError as exc:
                self.refresh_from_db()
                raise SubscriptionError(LIVE_ON_THE_SAME_BILLING) from exc
            if self.stripe_subscription:
                updated = (
                    get_payment_provider()
                    .get_subscription_service()
                    .uncancel(self.stripe_subscription)
                )
                if updated:
                    self.cache_stripe_subscription_fields(updated)
                    self.save()

    @property
    def extended(self):
        """Whether this already runs past its current period."""
        return bool(
            self.cancelled
            and self.cancel_at
            and self.next_date
            and self.cancel_at > self.next_date
        )

    @property
    def awaiting_payment(self):
        """Does any of this subscription's invoices still need paying?"""
        return self.invoices.exclude(status__in=["paid", "void"]).exists()

    @property
    def offers_extension(self):
        """Can this plan be extended?"""
        return (
            self.kind == "one_off"
            and not self.extended
            and self.stripe_status == "active"
            and not self.awaiting_payment
        )

    def check_extendable(self):
        """Raise SubscriptionError saying why this can't be extended now.

        Reads the subscription from Stripe, so it can raise a StripeError too.
        """
        if self.kind != "one_off":
            raise SubscriptionError("Only a one-time purchase can be extended.")
        if self.extended:
            raise SubscriptionError(f"This already runs until {self.end_date}.")
        stripe_sub = self.stripe_subscription
        if stripe_sub is None:
            raise SubscriptionError("This purchase has ended.")
        # Stripe calls an invoiced subscription active before its invoice is paid.
        if stripe_sub.status != "active" or self.awaiting_payment:
            raise SubscriptionError(
                "This purchase can be extended once its payment has gone through."
            )

    @transaction.atomic
    def extend(self):
        """Run a one-time purchase for one more term, charged when it renews.

        Returns the new end date.  Stripe is changed last, so make any other
        writes in the same transaction before calling this.
        """
        self.check_extendable()
        if (
            self.collection_method == "charge_automatically"
            and not self.organization.customer().stripe_payment_method_id
        ):
            raise ValidationError(
                _(
                    "No payment method on file. "
                    "Please add a payment method before extending."
                )
            )
        new_end = self.next_term_end
        self.mark_cancelled(new_end)
        self.save()
        # Last: a database write after it would roll back without undoing it.
        get_payment_provider().get_subscription_service().modify(
            self.subscription_id,
            cancel_at=int(new_end.timestamp()),
            # Ending off a period boundary would prorate the last term.
            proration_behavior="none",
        )
        return self.cancel_at

    @property
    def next_term_end(self):
        """When the term after this one would end, as Stripe bills it.

        Stripe counts periods from the anchor's day, so a term billed from the
        31st that ends on Feb 28 runs to Mar 31, not Mar 28.  Raises
        SubscriptionError when Stripe has no current period for it.
        """
        stripe_sub = self.stripe_subscription
        period_end = (
            get_payment_provider()
            .get_subscription_service()
            .get_current_period_end(stripe_sub)
        )
        if period_end is None:
            raise SubscriptionError("Stripe has no current term for this purchase.")
        period_end = datetime.fromtimestamp(period_end, tz=dt_timezone.utc)
        anchor = datetime.fromtimestamp(
            stripe_sub["billing_cycle_anchor"], tz=dt_timezone.utc
        )
        months = 12 if self.interval == "annual" else 1
        return period_end + relativedelta(months=months, day=anchor.day)

    def sync_to_stripe(self, payment_method="card"):
        """Make Stripe match this subscription, from whatever state it is in.

        Returns the Stripe subscription only when it created one.  Handles
        the three transitions a plan change causes - become free (delete),
        become paid (create), stay paid (update).  `stripe_modify` covers
        only the last, and no-ops without a Stripe subscription.
        """
        if self.free:
            if self.subscription_id:
                # Cancelled in the Stripe dashboard: already the state we want.
                if self.stripe_subscription is not None:
                    get_payment_provider().get_subscription_service().delete(
                        self.stripe_subscription
                    )
                self.subscription_id = ""
                self.remember_stripe_subscription(None)
                # Sending these to the next subscription raises "No such
                # subscription_item".
                self.items.update(stripe_item_id="")
                # A flag left without a date reads as due immediately, and the
                # sweep would delete the subscription just downgraded to.
                self.clear_cancellation()
                self.save(update_fields=["subscription_id", *self.CANCELLATION_FIELDS])
            return None
        if not self.subscription_id:
            return self.start(payment_method=payment_method)
        self.stripe_modify()
        # `self.stripe_subscription` would cost a Stripe round trip per change.
        return None

    @property
    def proration_behavior(self):
        """How Stripe should settle a mid-period change to these lines.

        A card payer gets the invoice at the moment they act; Stripe's
        default would defer it to the upcoming invoice, leaving
        `settle_added_line` nothing to authenticate.  So does an annual
        invoiced organization, whose next invoice could be a year away.  One
        invoiced monthly waits for its next invoice, at most a month off,
        rather than getting a second one mid-term.
        """
        if self.collection_method == "send_invoice" and self.interval == "monthly":
            return "create_prorations"
        return "always_invoice"

    def stripe_modify(self, proration_behavior=None):
        """Push local state to Stripe for every item on this subscription.

        `proration_behavior` overrides the subscription's own for one call;
        "none" for a change that leaves what the customer pays alone.
        """
        stripe_sub = self.stripe_subscription
        if stripe_sub:
            # A line sent without a `stripe_item_id` asks Stripe to *add* it,
            # which it refuses - the Price is already on the subscription.
            self.sync_stripe_item_ids(stripe_sub)
            fixed_end = self.stripe_end_after_period(stripe_sub)
            if fixed_end:
                # Either `cancel_at_period_end` value wipes this date on Stripe.
                cancellation = {"cancel_at": fixed_end}
            else:
                # `not auto_renew` alone would reverse a pending cancellation
                # on the next unrelated change.
                cancellation = {
                    "cancel_at_period_end": self.cancelled or not self.auto_renew
                }
            updated = (
                get_payment_provider()
                .get_subscription_service()
                .modify(
                    self.subscription_id,
                    **cancellation,
                    items=self.stripe_items(include_ids=True),
                    # Deriving this from `annual` stops auto-charging annual
                    # card payers.
                    billing=self.collection_method,
                    metadata={"action": f"Subscription ({self.organization})"},
                    days_until_due=(
                        30 if self.collection_method == "send_invoice" else None
                    ),
                    proration_behavior=proration_behavior or self.proration_behavior,
                )
            )
            if updated:
                self.cache_stripe_subscription_fields(updated)
                self.sync_stripe_item_ids(updated)
            if fixed_end:
                self.mark_cancelled(
                    datetime.fromtimestamp(fixed_end, tz=get_current_timezone())
                )
            # Clearing this here would revive a cancelled subscription on any
            # unrelated line change.
            elif self.cancelled or not self.auto_renew:
                self.mark_cancelled(self.current_period_end)
            self.save()
            return updated
        return None

    @staticmethod
    def stripe_end_after_period(stripe_sub):
        """Stripe's own end date, as a timestamp, when it is past this period.

        A fixed term billed monthly ends this way; anything else is None.
        """
        cancel_at = stripe_sub["cancel_at"] if "cancel_at" in stripe_sub else None
        period_end = (
            get_payment_provider()
            .get_subscription_service()
            .get_current_period_end(stripe_sub)
        )
        if cancel_at and period_end and cancel_at > period_end:
            return cancel_at
        return None

    class Meta:
        ordering = ("organization", "interval")
        constraints = [
            # Comped subscriptions leave it blank, so the constraint is partial.
            models.UniqueConstraint(
                fields=["subscription_id"],
                condition=~models.Q(subscription_id=""),
                name="unique_stripe_subscription_id_when_set",
            ),
            # A cancelling subscription runs out beside its replacement.
            models.UniqueConstraint(
                fields=["organization", "interval", "collection_method"],
                condition=models.Q(kind="renewing", cancelled=False),
                name="unique_live_renewing_subscription_per_shape",
            ),
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(kind="free"),
                name="unique_free_subscription_per_organization",
            ),
        ]

    def __str__(self):
        return (
            f"{self.organization.name}: {self.get_interval_display()}, "
            f"{self.get_collection_method_display()}"
        )


class SubscriptionItem(models.Model):
    """One line on a Stripe subscription.

    The organization is reached through `subscription`, never duplicated here.
    """

    objects = SubscriptionItemQuerySet.as_manager()

    plan = models.ForeignKey(
        verbose_name=_("plan"),
        to="organizations.Plan",
        on_delete=models.CASCADE,
        related_name="subscription_items",
    )

    subscription = models.ForeignKey(
        verbose_name=_("subscription"),
        to="organizations.Subscription",
        on_delete=models.CASCADE,
        related_name="items",
        help_text=_(
            "The Stripe subscription this is a line on.  Required: a line "
            "reaches its organization, its billing period and its "
            "cancellation through here, so one without a parent has no "
            "organization and cannot be rendered, billed or cancelled."
        ),
    )
    stripe_item_id = models.CharField(
        _("stripe item id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            "The subscription item ID on stripe.  Blank for items that never "
            "reach Stripe, which is every comped one."
        ),
    )
    ends_on = models.DateField(
        _("ends on"),
        null=True,
        blank=True,
        help_text=_(
            "The day a free line stops, such as a comp that runs out.  Paid lines "
            "end with their subscription."
        ),
    )

    quantity = models.PositiveIntegerField(
        _("quantity"),
        default=1,
        help_text=_(
            "Number of units of this plan's resources granted to the organization"
        ),
    )

    plan_price = models.ForeignKey(
        verbose_name=_("plan price"),
        to="organizations.PlanPrice",
        on_delete=models.PROTECT,
        related_name="subscription_items",
        help_text=_("The price this line is billed at"),
    )

    granted_reason = models.TextField(
        _("granted reason"),
        blank=True,
        default="",
        help_text=_(
            "Why this subscription received non-standard pricing (comped, or a "
            "partner coupon).  Blank for ordinary self-serve subscriptions."
        ),
    )
    granted_by = models.ForeignKey(
        verbose_name=_("granted by"),
        to="users.User",
        on_delete=models.PROTECT,
        related_name="granted_subscriptions",
        blank=True,
        null=True,
        help_text=_(
            "Staff user who authorized the non-standard pricing.  Blank for "
            "ordinary self-serve subscriptions."
        ),
    )

    class Meta:
        # Per subscription only; add_subscription() enforces it across the
        # organization.
        unique_together = ("subscription", "plan")
        ordering = ("plan",)

    def __str__(self):
        plan_name = self.plan.name if self.plan else "Free"
        return f"SubscriptionItem: {self.subscription.organization} to {plan_name}"

    def clean(self):
        # The daily job won't end a paid line: Stripe would go on billing it.
        if self.ends_on and not self.is_free:
            raise ValidationError(
                {"ends_on": _("Only a free line can end on a date of its own.")}
            )

    @property
    def organization(self):
        """The owning organization, reached through the parent subscription.

        Read-only.  Select or prefetch `subscription__organization` before
        touching this in a loop.
        """
        return self.subscription.organization

    @property
    def cancelled(self):
        """Whether this line is going away.

        Whole-subscription: Stripe ends one whole.  Exposed per line because
        the UI lists lines.
        """
        return self.subscription.cancelled

    @property
    def cancel_at(self):
        """When this line stops, which is when its subscription does."""
        return self.subscription.cancel_at

    @property
    def next_date(self):
        """When this line next renews, or ends if it is cancelled.

        Delegates to the subscription; every line on one shares a period.
        """
        return self.subscription.next_date

    @property
    def is_free(self):
        """Whether this line costs anything; the price decides once there is one."""
        if self.plan_price_id:
            return self.plan_price.amount == 0
        return self.plan is None or self.plan.free

    @property
    def is_nonprofit(self):
        """Whether this line bills at a nonprofit rate."""
        return bool(self.plan_price_id and self.plan_price.label == "nonprofit")

    @property
    def bills_annually(self):
        """Whether this line bills yearly; the price decides once there is one."""
        if self.plan_price_id:
            return self.plan_price.interval == "annual"
        return self.plan.annual

    @property
    def price(self):
        """What this line bills per period, in dollars."""
        if not self.plan_price_id:
            return self.plan.base_price
        dollars, cents = divmod(self.plan_price.amount, 100)
        return dollars if not cents else self.plan_price.amount / 100

    @property
    def stripe_price_id(self):
        """The Stripe object this line bills against.

        The plan's legacy id until the line has a price with a Stripe Price,
        so a line not yet moved keeps billing as it did.
        """
        if self.plan_price_id and self.plan_price.stripe_price_id:
            return self.plan_price.stripe_price_id
        return self.plan.stripe_id

    def modify(self, plan, quantity=None):
        """Change which plan this line bills, and how many of it if given.

        Raises SubscriptionError for a change of interval or kind, which
        belongs on another subscription; from a negotiated rate, which belongs
        to one tier; for a nonprofit line to a plan with no nonprofit rate;
        and to a plan with no price at all.
        """
        if self.plan_price_id and self.plan_price.code:
            raise SubscriptionError(
                f"Cannot change {self.plan} to {plan} in place: it bills the "
                f"negotiated rate {self.plan_price.code!r}, which does not carry "
                f"to another plan."
            )
        organization = self.organization
        canonical_plan, plan_price = SubscriptionItem.objects.resolve_purchase(
            plan, nonprofit=self.is_nonprofit, organization=organization
        )
        grant = (
            PriceGrant.for_tier(organization, canonical_plan.slug).get(
                plan_price.interval
            )
            if plan_price
            else None
        )
        if (
            self.is_nonprofit
            and grant is None
            and not (plan_price and plan_price.label == "nonprofit")
        ):
            raise SubscriptionError(
                f"Cannot change {self.plan} to {plan} in place: {plan} has no "
                f"nonprofit rate."
            )
        if plan_price is None:
            raise SubscriptionError(
                f"Cannot change {self.plan} to {plan}: {plan} has no price"
            )
        if plan_price:
            interval = plan_price.interval
        else:
            interval = "annual" if plan.annual else "monthly"
        if interval != self.subscription.interval:
            raise SubscriptionError(
                f"Cannot change {self.plan} to {plan} in place: it bills "
                f"{interval} and this subscription bills "
                f"{self.subscription.interval}.  Remove the line and add the "
                f"new plan, which puts it on the right subscription."
            )
        kind = Subscription.kind_for(canonical_plan, plan_price)
        if kind != self.subscription.kind:
            raise SubscriptionError(
                f"Cannot change {self.plan} to {plan} in place: one is "
                f"{self.subscription.kind} and the other {kind}, and those never "
                f"share a subscription.  Remove the line and add the new plan."
            )

        if plan_price:
            # As in start(): the price may have missed Stripe when made.
            plan_price.ensure_stripe_price()

        # Identified while the price still matches, or the item is sent with no
        # id, which Stripe adds alongside the old one: billed for both.
        stripe_sub = self.subscription.stripe_subscription
        if stripe_sub is not None:
            self.subscription.sync_stripe_item_ids(stripe_sub)
            # It wrote straight to the rows, so this instance is stale.
            self.refresh_from_db()

        if grant is not None:
            self.granted_reason = grant.reason
            self.granted_by = grant.granted_by
        elif self.plan_price in (
            g.price for g in PriceGrant.for_tier(organization, self.plan.slug).values()
        ):
            # The deal stays behind on the tier it was given for.
            self.granted_reason = ""
            self.granted_by = None
        self.plan = canonical_plan
        self.plan_price = plan_price
        if quantity is not None:
            self.quantity = quantity
        self.save()
        self.subscription.sync_to_stripe()

    @property
    def removes_now(self):
        """Whether stopping this plan takes it off now rather than at period end.

        A free plan always does.  A paid one does while other plans stay on its
        renewing subscription, which carries the credit for its unused time.
        """
        subscription = self.subscription
        if subscription.kind == "free":
            return True
        return (
            subscription.kind == "renewing"
            and not subscription.cancelled
            # Through `all()` so a prefetch, as the billing page has, serves it.
            and any(line.pk != self.pk for line in subscription.items.all())
        )

    def removal_credit(self, proration_date, removes_now=None):
        """The credit that removing this line at `proration_date` gives, in cents.

        Positive.  None when Stripe can't be asked or doesn't answer, so the
        page falls back to saying a credit is coming without its amount.  Pass
        `removes_now` if already read: the property queries the other lines.
        """
        if removes_now is None:
            removes_now = self.removes_now
        if self.is_free or not removes_now:
            return None
        subscription = self.subscription
        # The ids already stored are enough; showing a page shouldn't write.
        if not (subscription.subscription_id and self.stripe_item_id):
            return None
        try:
            preview = (
                get_payment_provider()
                .get_subscription_service()
                .preview_removal(
                    subscription.organization.customer().customer_id,
                    subscription.subscription_id,
                    self.stripe_item_id,
                    proration_date,
                )
            )
        except stripe.StripeError as exc:
            logger.warning("[SUBSCRIPTION-ITEM] Removal preview failed: %s", exc)
            return None
        # Stripe gives a credit as a negative amount.
        return -sum(
            line["amount"]
            for line in preview["lines"]["data"]
            if _proration_for(line, self.stripe_item_id)
        )

    def cancel(self, proration_date=None):
        """Stop this plan.  Returns True if it came off now.

        Otherwise the whole subscription cancels at period end: Stripe has no
        per-item cancel_at_period_end, and with nothing else billing there is no
        invoice to credit.
        """
        if self.removes_now:
            subscription = self.subscription
            self.remove_from_stripe(proration_date)
            if subscription.kind == "free" and not subscription.items.exists():
                subscription.delete()
            return True
        if not self.subscription.cancelled:
            self.subscription.cancel()
        return False

    def uncancel(self):
        """Reverse a pending cancellation, whole-subscription like `cancel`."""
        self.subscription.uncancel()

    def remove_from_stripe(self, proration_date=None):
        """Drop this line from the Stripe subscription and delete it locally.

        Stripe credits the unused time against the next invoice, counted from
        `proration_date` when given so it matches a credit already shown.
        Identifies the line first: the only id that could find it again goes
        with the row.
        """
        stripe_sub = self.subscription.stripe_subscription
        if stripe_sub is not None:
            # A wrong id is worse than a missing one: Stripe rejects the whole
            # call rather than the line.
            self.subscription.sync_stripe_item_ids(stripe_sub)
            # It wrote straight to the rows, so this instance is stale.
            self.refresh_from_db()

        if stripe_sub is not None and self.stripe_item_id:
            removal = {
                "items": [{"id": self.stripe_item_id, "deleted": True}],
                "proration_behavior": "create_prorations",
            }
            service = get_payment_provider().get_subscription_service()
            try:
                service.modify(
                    self.subscription.subscription_id,
                    **removal,
                    **({"proration_date": proration_date} if proration_date else {}),
                )
            except stripe.InvalidRequestError:
                if not proration_date:
                    raise
                # The period can renew between pricing and removing, leaving
                # the moment outside it; Stripe then prices it at now.
                service.modify(self.subscription.subscription_id, **removal)
        elif not self.is_free:
            # Delete anyway - it is what the customer asked for - but log it:
            # the charge may outlive the record of what it was for.
            logger.error(
                "[SUBSCRIPTION-ITEM] Removing paid line %s (%s) for %s with "
                "no Stripe item to remove; check subscription %s for a "
                "charge that should have stopped.",
                self.pk,
                self.plan,
                self.subscription.organization,
                self.subscription.subscription_id or "(none)",
            )
        self.delete()

    def notify_started(self):
        """Announce a newly added line.

        Fires only for the line that first grants the organization
        entitlement, so an org is not enrolled twice.
        """
        organization = self.subscription.organization
        if self.plan_id and self.plan.entitlements.filter(slug="organization").exists():
            already_has_org_entitlement = (
                SubscriptionItem.objects.filter(
                    subscription__organization=organization,
                    plan__entitlements__slug="organization",
                )
                .exclude(pk=self.pk)
                .exists()
            )
            if not already_has_org_entitlement:
                journey_key = (
                    "verified_premium_org"
                    if organization.verified_journalist
                    else "unverified_premium_org"
                )
                for user in organization.users.all():
                    mailchimp_journey(user.email, journey_key)

        self.send_slack_notification("started")

    def send_slack_notification(self, event, **kwargs):
        """Queue a Slack notification asynchronously for subscription events."""
        if not is_production_env():
            return

        if not self.plan.slack_webhook_url:
            return

        # pylint:disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.tasks import send_slack_notification

        # Link to the organization
        org_url = self.organization.get_absolute_url()
        domain = getattr(
            settings, "SQUARELET_URL", "https://accounts.muckrock.com"
        ).rstrip(
            "/"
        )  # avoid double slashes
        org_link = (
            f"<{domain}{org_url}|{self.organization.name}>"
            if org_url
            else self.organization.name
        )

        event_messages = {
            "started": {
                "subject": "New Subscription",
                "message": (
                    f"{org_link} has just subscribed to "
                    f"the *{self.plan.name}* plan."
                ),
            },
            "cancelled": {
                "subject": "Subscription Cancelled",
                "message": (
                    f"{org_link} has cancelled their subscription "
                    f"to the *{self.plan.name}* plan."
                ),
            },
        }

        if event not in event_messages:
            logger.warning("Unknown subscription event: %s", event)
            return

        event_data = event_messages[event]
        subject = event_data["subject"]
        message = event_data["message"]

        # Build the base section block
        section_block = {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{subject}*\n\n{message}"},
            "accessory": {
                "type": "image",
                "image_url": self.organization.avatar_url,
                "alt_text": f"{self.organization.name} avatar",
            },
        }

        slack_message = {
            "text": f"{subject}\n\n{message}",  # Fallback text for notifications
            "blocks": [section_block],
        }

        send_slack_notification.delay(
            self.plan.slack_webhook_url, subject, slack_message
        )


def plan_file_path(instance, filename):
    return file_path("plan_icons", instance, filename)


class Plan(models.Model):
    """Plans that organizations can subscribe to"""

    # pylint: disable=too-many-public-methods

    CHECKOUT_INTERVALS = ("annual", "monthly")

    objects = PlanQuerySet.as_manager()

    name = models.CharField(_("name"), max_length=255, help_text=_("The plan's name"))
    slug = AutoSlugField(
        _("slug"),
        populate_from="name",
        unique=True,
        editable=True,
        help_text=_("A unique slug to identify the plan"),
    )

    service = models.ForeignKey(
        "services.Service",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="plans",
        verbose_name=_("service"),
        help_text=_(
            "Which service this plan is marketed under, for grouping tiers on "
            "the plan page.  This is a display label, not a description of "
            "what the plan grants - most plans span more than one service.  "
            "Do NOT use this to decide whether a plan switch is an upgrade; "
            "compare the entitlement client sets instead."
        ),
    )
    stripe_product_id = models.CharField(
        _("stripe product id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("The Product ID on stripe that this plan's Prices hang off"),
    )

    # DEPRECATED: minimum_users and price_per_user encode the per-user
    # resource-block pricing model, which is being replaced by flat-rate plans
    # plus quantity-based add-on packs.  Both are load-bearing until every
    # per-user subscriber has been decomposed into a base + pack subscription
    # (see the Stripe modernization plan), and are removed after that.  Do not
    # zero them out early - the decomposition reads them to compute pack
    # quantity.
    minimum_users = models.PositiveSmallIntegerField(
        _("minimum users"),
        default=1,
        help_text=_("The minimum number of users allowed on this plan"),
    )
    base_price = models.PositiveSmallIntegerField(
        _("base price"),
        default=0,
        help_text=_(
            "The price per month for this plan with the minimum number of users"
        ),
    )
    price_per_user = models.PositiveSmallIntegerField(
        _("price per user"),
        default=0,
        help_text=_("The additional cost per month per user over the minimum"),
    )

    archived = models.BooleanField(
        _("archived"),
        default=False,
        help_text=_(
            "Retired: nobody is on it and it can no longer be bought.  Kept "
            "rather than deleted because the change log references it."
        ),
    )
    public = models.BooleanField(
        _("public"),
        default=False,
        help_text=_("Is this plan available for anybody to sign up for?"),
    )
    annual = models.BooleanField(
        _("annual"),
        default=False,
        help_text=_("Invoice this plan annually instead of charging monthly"),
    )
    auto_renew = models.BooleanField(
        _("auto renew"),
        default=True,
        help_text=_(
            "Automatically renew subscriptions to this plan at the end of each "
            "billing period. Disable for plans, such as high-value annual plans, "
            "that should not automatically renew."
        ),
    )
    for_individuals = models.BooleanField(
        _("for individuals"),
        default=True,
        help_text=_("Is this plan usable for individual organizations?"),
    )
    for_groups = models.BooleanField(
        _("for groups"),
        default=True,
        help_text=_("Is this plan usable for non-individual organizations?"),
    )
    # remove
    requires_updates = models.BooleanField(
        _("requires updates"),
        default=True,
        help_text=_(
            "Specifies if this plan requires monthly updates, in order for client "
            "sites to restore montly consumable resources"
        ),
    )

    entitlements = models.ManyToManyField(
        verbose_name=_("entitlements"),
        to="organizations.Entitlement",
        related_name="plans",
        help_text=_("Entitlements granted by this plan"),
        blank=True,
    )

    private_organizations = models.ManyToManyField(
        verbose_name=_("private organizations"),
        to="organizations.Organization",
        related_name="private_plans",
        help_text=_(
            "For private plans, organizations which should have access to this plan"
        ),
        blank=True,
    )

    slack_webhook_url = models.URLField(
        _("Slack webhook URL"),
        blank=True,
        null=True,
        help_text=_(
            "Webhook URL to notify when an organization subscribes to this plan"
        ),
    )

    # do we need to sync users on this plan to wix?
    wix = models.BooleanField(default=False)

    benefits = models.JSONField(
        _("benefits"),
        default=list,
        help_text=_("List of benefits included with this plan"),
        blank=True,
    )
    short_description = models.TextField(
        _("description"),
        blank=True,
        help_text=_("A short description of the plan, used in lists"),
    )
    description = models.TextField(
        _("description"),
        blank=True,
        help_text=_("Detailed description of the plan, in Markdown"),
    )
    icon = models.ImageField(
        _("icon"),
        upload_to=plan_file_path,
        blank=True,
        help_text=_("Icon for the plan"),
    )

    class Meta:
        ordering = ("slug",)

    def clean(self):
        # A flat Price can't bill per user; extra units are a usage pack.
        if self.price_per_user and not self.pk:
            raise ValidationError(
                {
                    "price_per_user": _(
                        "New plans are priced flat; sell extra units as a "
                        "usage pack instead."
                    )
                }
            )
        # Archiving under subscribers hides their plan from renewal choices.
        if self.archived and self.pk:
            lines = self.subscription_items.count()
            if lines:
                raise ValidationError(
                    {
                        "archived": _(
                            "%(count)d subscription line(s) are still on this "
                            "plan; move or remove them before archiving it."
                        )
                        % {"count": lines}
                    }
                )

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("plan_detail", kwargs={"pk": self.pk, "slug": self.slug})

    @property
    def free(self):
        return self.base_price == 0 and self.price_per_user == 0

    def get_resources(self):
        """The resources this plan grants, aggregated across its entitlements."""
        return sum_resources(
            entitlement.resources
            for entitlement in self.entitlements.all()  # reuses any prefetch
        )

    def get_benefit_templates(self):
        """Effective benefit copy for display, before quantities are filled in.

        If any of this plan's entitlements define benefits, the deduplicated,
        order-preserving union of those overrides ``self.benefits``. Otherwise
        fall back to ``self.benefits``. This supports migrating benefit copy
        from plans onto entitlements one plan at a time.

        Callers that combine several plans should dedupe these templates and
        format them once against the plans' summed resources; everyone else
        wants :meth:`get_benefits`.
        """
        entitlement_benefits = []
        for entitlement in self.entitlements.all():  # reuses any prefetch
            for benefit in entitlement.benefits or []:
                if benefit not in entitlement_benefits:
                    entitlement_benefits.append(benefit)
        return entitlement_benefits or self.benefits

    def get_benefits(self):
        """Effective benefits for display, with resource quantities filled in."""
        return format_benefits(self.get_benefit_templates(), self.get_resources())

    @property
    def list_price(self):
        """The price a purchase of this row is sold at, at its own interval.

        Resolved as a purchase is, so the pages that show it show what is
        charged; None when it isn't for sale.
        """
        _plan, price = SubscriptionItem.objects.resolve_purchase(self)
        return price

    def requires_payment(self):
        """Does this plan require immediate payment?

        Free plans never require payment.  Annual payments are invoiced and
        do not require payment at time of purchase.  Read off the list
        price, so a plan with nothing to sell needs no payment either.
        """
        price = self.list_price
        return price is not None and price.amount > 0 and price.interval == "monthly"

    def has_available_slots(self):
        """Check if new subscriptions are allowed for this plan"""
        # Only Sunlight plans have subscription limits
        if self.is_sunlight_plan and self.wix:
            current_count = SubscriptionItem.objects.sunlight_active_count()
            return current_count < settings.MAX_SUNLIGHT_SUBSCRIPTIONS
        return True

    def checkout_prices(self, interval, nonprofit):
        """The price buying this plan at `interval` bills, and its list price.

        Resolved as `add_subscription` resolves them, so checkout quotes what is
        billed. `(None, None)` when the plan has no price at `interval`.
        """
        resolve = SubscriptionItem.objects.resolve_purchase
        _plan, standard = resolve(self, interval=interval)
        if nonprofit:
            _plan, discounted = resolve(self, nonprofit=True, interval=interval)
            if discounted is not None:
                return discounted, standard
        return standard, standard

    def default_interval(self, nonprofit):
        """Annual where this plan is sold annually, else monthly; None if neither."""
        for interval in self.CHECKOUT_INTERVALS:
            if self.checkout_prices(interval, nonprofit)[0] is not None:
                return interval
        return None

    def get_checkout_url(self, organization):
        """The checkout link for `organization`, which picks its interval on arrival.

        None when `organization` may not buy this plan or it is sold at neither
        interval; callers keep the plan page.
        """
        if not Plan.objects.choices(organization).filter(pk=self.pk).exists():
            return None
        return self._checkout_url(organization, {})

    def _checkout_url(self, organization, intervals):
        """`get_checkout_url` for an `organization` already known to be eligible."""
        if not self.is_enterprise:
            nonprofit = organization.nonprofit
            if nonprofit not in intervals:
                intervals[nonprofit] = self.default_interval(nonprofit)
            if intervals[nonprofit] is None:
                return None
        if organization.individual:
            return reverse(
                "users:plan",
                kwargs={"username": organization.user.username, "plan_slug": self.slug},
            )
        return reverse(
            "organizations:plan",
            kwargs={"slug": organization.slug, "plan_slug": self.slug},
        )

    def eligible_accounts(self, user):
        """The accounts `user` may buy this plan for: their own, then the
        organizations they administer, by name."""
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.organization import Organization

        if self.archived:
            return []
        accounts = Q(pk__in=[])
        if self.for_individuals:
            accounts |= Q(uuid=user.individual_organization_id)
        if self.for_groups:
            accounts |= Q(
                memberships__user=user, memberships__admin=True, individual=False
            )
        offered = (
            Q() if self.public else Q(subscriptions__plans=self) | Q(private_plans=self)
        )
        return list(
            Organization.objects.filter(accounts)
            .filter(offered)
            .select_related("user")
            .distinct()
            .order_by("-individual", "name")
        )

    def checkout_urls(self, user):
        """`(organization, checkout url)` for each of `user`'s eligible accounts
        this plan is sold to."""
        intervals = {}
        urls = []
        for organization in self.eligible_accounts(user):
            url = self._checkout_url(organization, intervals)
            if url is not None:
                urls.append((organization, url))
        return urls

    def cost(self, users):
        """Total monthly cost for a given number of resource blocks

        DEPRECATED: superseded by PlanPrice.amount plus the subscription's
        pack quantity.  Kept accurate deliberately - flattening it to
        base_price early would misreport the price of every per-user
        subscriber that has not been decomposed yet.  Retire this along with
        its call sites before dropping base_price.
        """
        return (
            self.base_price + max(users - self.minimum_users, 0) * self.price_per_user
        )

    @property
    def is_enterprise(self):
        """Enterprise page offers contact in place of checkout."""
        return self.slug.startswith("sunlight-enterprise")

    @property
    def is_sunlight_plan(self):
        """Whether this plan is marketed under Sunlight Research Center.

        By its own service, or its tier's: a negotiated row such as the cohort
        sells a Sunlight tier, and counts toward the cap like one.
        """
        tier = tier_of(self.slug)
        service = self.service
        return (service is not None and service.slug == SUNLIGHT_SERVICE_SLUG) or (
            tier != self.slug and tier.startswith("sunlight-")
        )

    @property
    def nonprofit_variant_slug(self):
        """Get the nonprofit variant slug for this plan"""
        if self.slug.startswith("sunlight-nonprofit-"):
            return self.slug  # Already a nonprofit variant
        elif self.slug.startswith("sunlight-"):
            # Convert sunlight-essential -> sunlight-nonprofit-essential
            # Convert sunlight-essential-annual -> sunlight-nonprofit-essential-annual
            return self.slug.replace("sunlight-", "sunlight-nonprofit-", 1)
        return None

    @property
    def stripe_id(self):
        """Namespace the stripe ID to not conflict with previous plans we have made"""
        return f"squarelet_plan_{self.slug}"

    def ensure_stripe_product(self):
        """Create this plan's Stripe Product if it does not have one.

        One Product per plan; its prices hang off it as Stripe Prices.  The
        ID is saved immediately rather than by the caller, because a Product
        that exists in Stripe but whose ID was never persisted is an orphan
        nothing can find again.

        Safe to call repeatedly, including after a failure part-way through:
        an existing Product for this plan is adopted rather than duplicated.
        Saving the ID immediately is not enough on its own, because
        ATOMIC_REQUESTS makes every admin request a transaction that can
        still roll that save back afterwards.

        Returns the Stripe Product ID.
        """
        if self.stripe_product_id:
            return self.stripe_product_id

        plan_service = get_payment_provider().get_plan_service()
        product = plan_service.find_product(self.slug)
        if product is None:
            product = plan_service.create_product(
                name=self.name, metadata={"squarelet_plan_slug": self.slug}
            )
        self.stripe_product_id = product.id
        self.save(update_fields=["stripe_product_id"])
        return product.id

    def make_stripe_plan(self):
        """Give a newly created plan a Stripe Product and a list Price.

        The price row is made even for a free plan, which gets no Stripe
        Price, so every plan has a price a subscription can point at.
        """
        if self.price_per_user:
            # A flat Price has no per-user tier; extra blocks sell as a pack.
            # Say so, or the rate is silently dropped.
            logger.warning(
                "Plan %s was created with price_per_user=%s, which the "
                "consolidated pricing model does not use - sell the extra "
                "units as a usage pack instead.",
                self.slug,
                self.price_per_user,
            )

        price, _ = self.prices.get_or_create(
            interval="annual" if self.annual else "monthly",
            label="standard",
            code="",
            defaults={"amount": 100 * self.base_price, "currency": "usd"},
        )
        price.ensure_stripe_price()
        return price

    def archive_stripe_plan(self):
        """Retire this plan's Stripe objects: every Price, then the Product.

        Stripe can't delete a Price, so retiring means deactivating.  Free and
        comped rows go too, so a retired plan no longer resolves.  Safe to run
        twice.
        """
        plan_service = get_payment_provider().get_plan_service()

        for price in self.prices.filter(active=True):
            if price.stripe_price_id:
                _archive_on_stripe(plan_service.archive_price, price.stripe_price_id)
            price.active = False
            price.save(update_fields=["active"])

        if self.stripe_product_id:
            _archive_on_stripe(plan_service.archive_product, self.stripe_product_id)


def _archive_on_stripe(archive, stripe_id):
    """Archive one Stripe object, logging rather than raising a failure.

    Runs after commit, often for many plans at once; one error must not stop
    the rest.  The inactive local row already stops new sales.
    """
    try:
        archive(stripe_id)
    except stripe.InvalidRequestError:
        pass  # Already inactive or gone.
    except stripe.StripeError as exc:
        logger.error("[PLAN] Could not archive %s on Stripe: %s", stripe_id, exc)


class PlanPrice(models.Model):
    """A Stripe Price belonging to a Plan

    Monthly and annual variants of one plan are Prices under a single Stripe
    Product, replacing the legacy one-Stripe-Plan-per-Plan model.

    `interval` and `label` are orthogonal: a nonprofit on an annual plan has
    interval="annual" and label="nonprofit".

    An individually negotiated rate is a price of its own, identified by
    `code` rather than by a label.  Stripe has no negative coupon, so a rate
    *above* list cannot be expressed as a discount on one - and a rate below
    list is the same kind of thing, so both are handled the same way.
    Coupons are kept for time-limited promotions, where expiry and redemption
    limits are what is wanted.
    """

    # Recurring only.  A Stripe Price with no `recurring` block cannot be a
    # subscription item, and access here is granted exclusively through
    # subscription lines - so a one-time price would bill correctly and grant
    # nothing.  A genuine one-off purchase needs its own model, and the
    # requirements that come with it (expiry, refunds, whether it grants
    # entitlements at all) should shape that rather than being guessed now.
    # Plans that should bill once and stop use Plan.auto_renew instead.
    INTERVAL_CHOICES = [
        ("monthly", _("Monthly")),
        ("annual", _("Annual")),
    ]
    LABEL_CHOICES = [
        ("standard", _("Standard")),
        ("nonprofit", _("Nonprofit")),
        ("comped", _("Comped")),
    ]

    plan = models.ForeignKey(
        verbose_name=_("plan"),
        to="organizations.Plan",
        on_delete=models.PROTECT,
        related_name="prices",
        help_text=_("The plan this price belongs to"),
    )
    stripe_price_id = models.CharField(
        _("stripe price id"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            "The Price ID on stripe.  Blank for comped prices: those never "
            "create a Stripe subscription, so they have no Stripe counterpart "
            "to point at.  Uniqueness is enforced only on non-blank values."
        ),
    )
    interval = models.CharField(
        _("interval"),
        max_length=20,
        choices=INTERVAL_CHOICES,
        help_text=_("How often this price is billed"),
    )
    label = models.CharField(
        _("label"),
        max_length=20,
        choices=LABEL_CHOICES,
        default="standard",
        help_text=_("Ongoing structural rate class this price represents"),
    )
    code = models.SlugField(
        _("code"),
        max_length=50,
        blank=True,
        default="",
        help_text=_(
            "Blank for list pricing - one such price per plan, interval and "
            "label.  Set to a short slug naming an individually negotiated "
            "deal (e.g. 'insideclimate'), which may sit above or below list: "
            "Stripe has no negative coupon, so a rate above list can only be "
            "expressed as a price of its own.  Coupons are for time-limited "
            "promotions."
        ),
    )
    amount = models.PositiveIntegerField(
        _("amount"),
        help_text=_(
            "Amount in cents, matching Charge.amount and Stripe's unit_amount.  "
            "Note the legacy Plan.base_price is in whole dollars - the two "
            "coexist until that field is removed."
        ),
    )
    currency = models.CharField(
        _("currency"),
        max_length=3,
        default="usd",
        help_text=_("ISO 4217 currency code"),
    )
    active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_(
            "Whether new subscriptions use this price.  Stripe Prices are "
            "immutable, so changing what a tier costs means superseding this "
            "row rather than editing it: the old row stays, inactive, still "
            "pointing at the Stripe Price its existing subscribers are "
            "billed against."
        ),
    )

    class Meta:
        ordering = ("plan", "interval", "label", "code")
        constraints = [
            # Partial: every real Stripe Price ID must be unique, but any
            # number of comped prices may leave it blank.
            models.UniqueConstraint(
                fields=["stripe_price_id"],
                condition=~models.Q(stripe_price_id=""),
                name="unique_stripe_price_id_when_set",
            ),
            # One *active* price per variant, where a negotiated `code`
            # makes its own variant.  List pricing (code="") therefore keeps
            # exactly one active row per plan/interval/label, while any
            # number of negotiated deals coexist alongside it.  Superseded
            # rows accumulate freely so existing subscribers keep billing at
            # what they signed up for.
            models.UniqueConstraint(
                fields=["plan", "interval", "label", "code"],
                condition=models.Q(active=True),
                name="unique_active_plan_price",
            ),
        ]

    def __str__(self):
        parts = [self.get_interval_display(), self.get_label_display()]
        if self.code:
            parts.append(self.code)
        if not self.active:
            parts.append("superseded")
        return f"{self.plan.name} ({', '.join(parts)})"

    # The terms Stripe bakes into a Price and will not let you change.
    # `label` and `code` are local classification and stay editable.
    STRIPE_BOUND_FIELDS = ("amount", "currency", "interval")

    def clean(self):
        """Refuse edits that would make this row disagree with Stripe.

        A Stripe Price is immutable, so changing what this row says it costs
        would leave the UI quoting one figure while subscribers keep being
        billed another - the same silent divergence between display and
        Stripe that this project already has one live bug from.  Supersede
        instead: it retires this row and creates a replacement carrying the
        new terms.
        """
        super().clean()
        if not self.pk or not self.stripe_price_id:
            return

        original = (
            PlanPrice.objects.filter(pk=self.pk)
            .values(*self.STRIPE_BOUND_FIELDS)
            .first()
        )
        if original is None:
            return

        changed = [
            field
            for field in self.STRIPE_BOUND_FIELDS
            if original[field] != getattr(self, field)
        ]
        if changed:
            raise ValidationError(
                {
                    field: _(
                        "This price already exists on Stripe and cannot be "
                        "changed. Use supersede to retire it and create a "
                        "replacement at the new terms."
                    )
                    for field in changed
                }
            )

    @property
    def amount_dollars(self):
        return self.amount / 100.0

    @property
    def variant_key(self):
        """A stable identity for what this price *is*.

        Deliberately derived from the price's terms rather than from its
        primary key: if the transaction that created the row aborts after
        Stripe has already made the Price, the row - and its pk - are gone,
        but the terms someone retries with are identical.  That is what lets
        the retry find the orphaned Price instead of making another.
        """
        return ":".join(
            str(part)
            for part in (
                self.plan.slug,
                self.interval,
                self.label,
                self.code,
                self.amount,
                self.currency,
            )
        )

    def ensure_stripe_price(self):
        """Point this row at a Stripe Price, creating one only if needed.

        No-ops for comped prices - they cost nothing, never create a Stripe
        subscription, and so have no Stripe counterpart - and for rows that
        already have a Price.  Creates the plan's Product first if it does
        not have one yet.

        Safe to call repeatedly, including after a failure part-way through:
        an existing Price for these terms is adopted rather than duplicated.
        That matters because ATOMIC_REQUESTS wraps every admin request in a
        transaction, so any later error rolls the database back while
        leaving anything already created in Stripe untouched.

        Returns the Stripe Price ID, or None for a comped price.
        """
        if self.amount == 0:
            return None
        if self.stripe_price_id:
            return self.stripe_price_id

        product_id = self.plan.ensure_stripe_product()
        plan_service = get_payment_provider().get_plan_service()
        variant_key = self.variant_key

        price = plan_service.find_price(product_id, variant_key)
        if price is None:
            price = plan_service.create_price(
                product_id=product_id,
                unit_amount=self.amount,
                currency=self.currency,
                interval=self.interval,
                metadata={
                    "squarelet_plan_slug": self.plan.slug,
                    "label": self.label,
                    "squarelet_variant": variant_key,
                },
            )
        self.stripe_price_id = price.id
        self.save(update_fields=["stripe_price_id"])
        return price.id

    def supersede(self, amount):
        """Retire this price and return its replacement at a new amount.

        Stripe Prices cannot be edited, so a price change is a new Price.
        This row is marked inactive and keeps pointing at the Stripe Price
        its existing subscribers are billed against; the returned row is the
        one new subscriptions should use.

        Callers are responsible for moving subscribers over if that is
        wanted - superseding alone changes nobody's bill.
        """
        if not self.active:
            raise ValueError("Cannot supersede an already superseded price")

        # Only the database work is atomic.  Wrapping the Stripe call too
        # would mean a rollback could discard the local record of a Price
        # that Stripe has already made and cannot undo.
        with transaction.atomic():
            self.active = False
            self.save(update_fields=["active"])

            replacement = PlanPrice.objects.create(
                plan=self.plan,
                stripe_price_id="",
                interval=self.interval,
                label=self.label,
                # Carried over deliberately: superseding a negotiated rate
                # must produce a new rate for the same deal, not a list price.
                code=self.code,
                amount=amount,
                currency=self.currency,
            )

        # Idempotent, so a failure here is finished by calling it again -
        # which matters under ATOMIC_REQUESTS, where the caller's request is
        # itself a transaction that this cannot escape.
        replacement.ensure_stripe_price()
        return replacement


class PriceGrant(models.Model):
    """A comped or negotiated price staff have given one organization.

    When the organization buys the price's plan at its interval, it pays this
    price instead of the list or nonprofit price.  The reason, approver and
    end date are copied onto the line it buys.  The deal follows its price's
    terms (interval, label and code) to whichever row is active, so it
    survives the price being retired and replaced; delete the grant, or give
    a comp an end date, to end it.
    """

    organization = models.ForeignKey(
        verbose_name=_("organization"),
        to="organizations.Organization",
        on_delete=models.CASCADE,
        related_name="price_grants",
    )
    plan_price = models.ForeignKey(
        verbose_name=_("plan price"),
        to="organizations.PlanPrice",
        on_delete=models.PROTECT,
        related_name="grants",
        help_text=_("The price this organization pays when it buys the plan"),
    )
    reason = models.TextField(
        _("reason"), help_text=_("Why this organization gets this price")
    )
    granted_by = models.ForeignKey(
        verbose_name=_("granted by"),
        to="users.User",
        on_delete=models.PROTECT,
        related_name="price_grants_given",
        help_text=_("Staff member who approved the price"),
    )
    ends_on = models.DateField(
        _("ends on"),
        null=True,
        blank=True,
        help_text=_(
            "For a free price: the day the line it buys stops.  Paid prices end "
            "with their subscription."
        ),
    )
    created_at = models.DateTimeField(_("created at"), auto_now_add=True)

    class Meta:
        ordering = ("organization", "plan_price")

    def __str__(self):
        return f"{self.organization} at {self.plan_price}"

    @classmethod
    def for_tier(cls, organization, slug):
        """`{interval: grant}` for `organization`'s live deals on tier `slug`.

        Each grant's `price` is the active row with its price's terms.  A grant
        past its end date, or whose terms have no active row, is left out.
        """
        active = {
            (price.interval, price.label, price.code): price
            for price in PlanPrice.objects.select_related("plan").filter(
                plan__slug=slug, active=True
            )
        }
        grants = (
            cls.objects.select_related("plan_price", "granted_by")
            .filter(organization=organization, plan_price__plan__slug=slug)
            .exclude(ends_on__lt=localdate())
        )
        live = {}
        for grant in grants:
            terms = grant.plan_price
            grant.price = active.get((terms.interval, terms.label, terms.code))
            if grant.price is not None:
                live[grant.price.interval] = grant
        return live

    def clean(self):
        if self.plan_price_id is None:
            return
        price = self.plan_price
        if not price.active:
            raise ValidationError(
                {"plan_price": _("A retired price can't be bought, so can't be given.")}
            )
        # A paid line can't take an end date: Stripe would go on billing it.
        if self.ends_on and price.amount != 0:
            raise ValidationError(
                {"ends_on": _("Only a free price can end on a date of its own.")}
            )
        if self.ends_on and self.ends_on < localdate():
            raise ValidationError({"ends_on": _("That date has already passed.")})
        # Purchases look the grant up by plan and interval, so two would tie.
        others = PriceGrant.objects.filter(
            organization_id=self.organization_id,
            plan_price__plan_id=price.plan_id,
            plan_price__interval=price.interval,
        ).exclude(pk=self.pk)
        if others.exists():
            raise ValidationError(
                _("This organization already has a price on %(plan)s, %(interval)s.")
                % {"plan": price.plan, "interval": price.interval}
            )


class Charge(models.Model):
    """A payment charged to an organization through Stripe"""

    objects = ChargeQuerySet.as_manager()

    amount = models.PositiveIntegerField(_("amount"), help_text=_("Amount in cents"))
    fee_amount = models.PositiveSmallIntegerField(
        _("fee amount"), default=0, help_text=_("Fee percantage")
    )
    organization = models.ForeignKey(
        verbose_name=_("organization"),
        to="organizations.Organization",
        related_name="charges",
        on_delete=models.PROTECT,
        help_text=_("The organization charged"),
    )
    created_at = models.DateTimeField(
        _("created at"), help_text=_("When the charge was created")
    )
    charge_id = models.CharField(
        _("charge_id"),
        max_length=255,
        unique=True,
        help_text=_("The strip ID for the charge"),
    )

    description = models.CharField(
        _("description"),
        max_length=255,
        help_text=_("A description of what the charge was for"),
    )

    metadata = models.JSONField(_("metadata"), default=dict)

    receipt_pdf = models.FileField(
        _("receipt pdf"),
        upload_to="receipts/",
        storage=private_storage,
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"${self.amount / 100:.2f} charge to {self.organization.name}"

    def get_absolute_url(self):
        return reverse("organizations:charge", kwargs={"pk": self.pk})

    @cached_property
    def charge(self):
        return get_payment_provider().get_charge_service().retrieve(self.charge_id)

    @property
    def amount_dollars(self):
        return self.amount / 100.0

    def items(self):
        if self.fee_amount:
            fee_multiplier = 1 + (self.fee_amount / 100.0)
            base_price = int(self.amount / fee_multiplier)
            fee_price = self.amount - base_price
            return [
                {"name": self.description, "price": base_price / 100},
                {"name": "Processing Fee", "price": fee_price / 100},
            ]
        else:
            return [{"name": self.description, "price": self.amount_dollars}]

    @property
    def pdf_url(self):
        if self.receipt_pdf:
            return self.receipt_pdf.url
        return None


def entitlement_slug(instance):
    return f"{instance.client.name}-{instance.name}"


class Entitlement(models.Model):
    """Grants access to some service for a given client"""

    name = models.CharField(
        _("name"), max_length=255, help_text=_("The entitlement's name")
    )
    client = models.ForeignKey(
        verbose_name=_("client"),
        to="oidc_provider.Client",
        on_delete=models.CASCADE,
        related_name="entitlements",
        help_text=_("Client this entitlement grants access to"),
    )
    slug = AutoSlugField(
        _("slug"),
        populate_from="name",
        unique_with="client",
        editable=True,
        help_text=_("A slug to identify the entitlement"),
    )
    description = models.TextField(
        _("description"),
        help_text=_("A brief description of the service this grants access to"),
    )
    resources = models.JSONField(
        _("resources"),
        default=dict,
        help_text=_(
            "Allows clients to track metadata for the resources this entitlement grants"
        ),
    )
    benefits = models.JSONField(
        _("benefits"),
        default=list,
        blank=True,
        help_text=_(
            "Plain-language benefits granted by this entitlement. Refer to "
            "quantities by resource name instead of hard-coding them, e.g. "
            '"{base_requests} free requests each month", so that quantities from '
            "several entitlements can be summed into one benefit. When any of a "
            "plan's entitlements define benefits, they override the plan's own "
            "benefits list for display."
        ),
    )

    objects = EntitlementQuerySet.as_manager()

    class Meta:
        unique_together = [("name", "client"), ("slug", "client")]
        ordering = ("slug",)

    def __str__(self):
        return f"{self.client} - {self.name}"

    @property
    def public(self):
        return self.plans.filter(public=True).exists()


class EntitlementGrant(models.Model):
    """Grants Entitlements to organizations, explicitly or by rule."""

    name = models.CharField(_("name"), max_length=255)
    description = models.TextField(_("description"), blank=True, default="")

    entitlements = models.ManyToManyField(
        verbose_name=_("entitlements"),
        to="organizations.Entitlement",
        related_name="grants",
        help_text=_("Entitlements this grant extends"),
    )
    organizations = models.ManyToManyField(
        verbose_name=_("organizations"),
        to="organizations.Organization",
        related_name="entitlement_grants",
        blank=True,
        help_text=_("Organizations explicitly granted these entitlements"),
    )

    require_verified = models.BooleanField(
        _("require verified"),
        default=False,
        help_text=_("Match organizations whose verified_journalist=True"),
    )
    require_active_subscription = models.BooleanField(
        _("require active subscription"),
        default=False,
        help_text=_("Match organizations with at least one active subscription"),
    )

    for_individuals = models.BooleanField(
        _("for individuals"),
        default=True,
        help_text=_("Apply this grant to individual organizations"),
    )
    for_groups = models.BooleanField(
        _("for groups"),
        default=True,
        help_text=_("Apply this grant to non-individual organizations"),
    )

    active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_("Inactive grants do not apply to any organization"),
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = EntitlementGrantQuerySet.as_manager()

    class Meta:
        ordering = ("-created_at", "name")

    def __str__(self):
        return self.name

    def matches(self, org):
        if not self.active:
            return False
        # Org-type filter applies to both explicit and rule-based matches.
        if org.individual and not self.for_individuals:
            return False
        if not org.individual and not self.for_groups:
            return False
        # Uses `.all()` so a prefetched `organizations` relation is reused.
        if self.organizations.filter(pk=org.pk).exists():
            return True
        checks = []
        if self.require_verified:
            checks.append(bool(org.verified_journalist))
        if self.require_active_subscription:
            checks.append(org.has_active_subscription())
        if not checks:
            return False
        return all(checks)

    def matching_organizations(self):
        """Return queryset of organizations this grant currently matches.

        Reverse of `matches(org)`. Used by the celery refresh task and by signal
        handlers to compute the set of orgs whose cache must be invalidated.
        """
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.organization import Organization

        if not self.active:
            return Organization.objects.none()

        if self.for_individuals and self.for_groups:
            eligible = Organization.objects.all()
        elif self.for_individuals:
            eligible = Organization.objects.filter(individual=True)
        elif self.for_groups:
            eligible = Organization.objects.filter(individual=False)
        else:
            return Organization.objects.none()

        explicit_q = Q(entitlement_grants=self)

        rule_clauses = []
        if self.require_verified:
            rule_clauses.append(Q(verified_journalist=True))
        if self.require_active_subscription:
            # Mirrors org.has_active_subscription() = bool(subscriptions.first())
            rule_clauses.append(Q(subscriptions__items__isnull=False))

        if rule_clauses:
            rule_q = rule_clauses[0]
            for clause in rule_clauses[1:]:
                rule_q &= clause
            return eligible.filter(explicit_q | rule_q).distinct()
        return eligible.filter(explicit_q)


class ReceiptEmail(models.Model):
    """The billing email address for an organization"""

    organization = models.OneToOneField(
        verbose_name=_("organization"),
        to="organizations.Organization",
        related_name="receipt_email",
        on_delete=models.CASCADE,
        help_text=_("The organization this billing email corresponds to"),
    )
    email = models.EmailField(
        _("email"),
        help_text=_("The email address to send the receipt to"),
        db_collation="case_insensitive",
    )
    failed = models.BooleanField(
        _("failed"),
        default=False,
        help_text=_("Has sending to this email address failed?"),
    )

    def __str__(self):
        return f"Receipt Email: <{self.email}>"


class PaymentMethod(models.Model):
    """A cached payment method for a Customer."""

    class MethodType(models.TextChoices):
        CARD = "card", "Card"
        BANK_ACCOUNT = "bank_account", "Bank Account"
        OTHER = "other", "Other"

    customer = models.ForeignKey(
        "organizations.Customer",
        on_delete=models.CASCADE,
        related_name="payment_methods",
    )
    method_type = models.CharField(
        max_length=20,
        choices=MethodType.choices,
        default=MethodType.CARD,
    )
    brand = models.CharField(max_length=64, blank=True, default="")
    last4 = models.CharField(max_length=4, blank=True, default="")
    exp_month = models.PositiveSmallIntegerField(null=True, blank=True)
    exp_year = models.PositiveSmallIntegerField(null=True, blank=True)
    stripe_id = models.CharField(max_length=255, blank=True, default="")
    is_default = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["customer"],
                condition=models.Q(is_default=True),
                name="unique_default_per_customer",
            ),
            # Webhooks look a card up by its Stripe id.
            models.UniqueConstraint(
                fields=["stripe_id"],
                condition=~models.Q(stripe_id=""),
                name="unique_payment_method_stripe_id",
            ),
        ]

    def __str__(self):
        return f"{self.get_method_type_display()}" f" {self.brand} x{self.last4}"

    @property
    def display(self):
        if self.brand and self.last4:
            return f"{self.brand}: x{self.last4}"
        return ""
