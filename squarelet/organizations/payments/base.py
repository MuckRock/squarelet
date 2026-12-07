"""
Abstract interfaces for the payment provider abstraction layer.

These interfaces decouple business logic from Stripe-specific implementation.
Service methods return raw Stripe objects.
"""

# Standard Library
from abc import ABC, abstractmethod


class PaymentActionRequired(Exception):
    """Raised when a PaymentIntent requires client-side 3DS/SCA confirmation.

    Carries the client_secret needed for stripe.confirmCardPayment() and the
    payment_intent_id for the follow-up confirmation request to squarelet.
    """

    def __init__(self, client_secret, payment_intent_id):
        self.client_secret = client_secret
        self.payment_intent_id = payment_intent_id
        super().__init__(f"Payment requires action: {payment_intent_id}")


class CustomerService(ABC):
    """Manages Stripe Customer objects and their payment sources."""

    @abstractmethod
    def create(self, description, email, name):
        """Create a new customer in the payment provider."""

    @abstractmethod
    def retrieve(self, customer_id):
        """Retrieve an existing customer by ID."""

    @abstractmethod
    def modify(self, customer_id, **kwargs):
        """Modify an existing customer's attributes."""

    @abstractmethod
    def save_card(self, stripe_customer, token):
        """Set a card token as the customer's default payment source."""

    @abstractmethod
    def remove_payment_method(self, customer_id, source_id):
        """Remove a payment source from a customer."""

    @abstractmethod
    def retrieve_source(self, customer_id, source_id):
        """Retrieve a specific payment source for a customer."""

    @abstractmethod
    def add_source(self, stripe_customer, token):
        """Add a non-default payment source to a customer for a single charge."""

    @abstractmethod
    def remove_source(self, source_or_pm):
        """Remove a temporary payment source or payment method after a one-time charge.

        Accepts either a payment source/method object (with an .id attribute) or,
        for the modern provider only, a PM ID string.
        """

    @abstractmethod
    def get_payment_method(self, stripe_customer):
        """Return the customer's default saved payment method or source, or None."""

    @abstractmethod
    def retrieve_payment_method(self, pm_id):
        """Retrieve a PaymentMethod object by ID."""


class SubscriptionService(ABC):
    """Manages Stripe Subscription objects."""

    @abstractmethod
    def create(  # pylint: disable=too-many-positional-arguments
        self,
        stripe_customer,
        items,
        billing,
        metadata,
        days_until_due,
        anchor_day=None,
        cancel_at_period_end=False,
    ):
        """Create a new subscription for a customer.

        `items` is a list of Stripe line specs, e.g.
        `[{"plan": plan_id, "quantity": 1}]` - one per SubscriptionItem, since
        a subscription may bill several plans at once.
        """

    @abstractmethod
    def retrieve(self, subscription_id):
        """Retrieve an existing subscription by ID. Returns None if not found."""

    @abstractmethod
    def modify(self, subscription_id, **kwargs):
        """Modify an existing subscription."""

    @abstractmethod
    def list(self, **params):
        """Iterate every subscription matching `params`, paging as needed."""

    @abstractmethod
    def cancel_at_period_end(self, stripe_subscription):
        """Mark a subscription to cancel at the end of the current period.

        Returns the updated Stripe subscription object, which includes the
        ``cancel_at`` timestamp when cancellation is scheduled.
        """

    @abstractmethod
    def uncancel(self, stripe_subscription):
        """Re-enable a subscription that was set to cancel at period end.

        Clears both ``cancel_at_period_end`` and any ``cancel_at`` timestamp,
        so the subscription will auto-renew as normal.
        Returns the updated Stripe subscription object.
        """

    @abstractmethod
    def delete(self, stripe_subscription):
        """Immediately cancel and delete a subscription."""

    @abstractmethod
    def preview_removal(self, customer_id, subscription_id, item_id, proration_date):
        """Preview the next invoice as if `item_id` were removed at `proration_date`."""

    @abstractmethod
    def preview_addition(
        self, customer_id, price_id, subscription_id=None, anchor=None
    ):
        """Preview the invoice adding one of `price_id` raises now.

        Added to `subscription_id` when given, else to a new subscription whose
        first period ends at the `anchor` timestamp, or runs a full period.
        """

    @abstractmethod
    def get_current_period_end(self, stripe_subscription):
        """Return the current period end timestamp for a subscription.

        The field location changed in API version 2025-03-31.basil:
        prior versions expose it at the subscription root; basil and later
        expose it on each subscription item.
        """


class ChargeService(ABC):
    """Manages Stripe Charge objects."""

    @abstractmethod
    def create(  # pylint: disable=too-many-positional-arguments
        self,
        amount,
        currency,
        customer,
        description,
        source,
        metadata,
        statement_descriptor_suffix,
        idempotency_key,
    ):
        """Create a charge against a customer's payment source."""

    @abstractmethod
    def retrieve(self, charge_id):
        """Retrieve an existing charge by ID."""

    @abstractmethod
    def confirm_payment_intent(self, payment_intent_id):
        """Retrieve a confirmed PaymentIntent and return (latest_charge, pm_id).

        Verifies the PaymentIntent has status 'succeeded' and returns the
        underlying Charge object together with the payment_method ID used.
        Raises ValueError if the PaymentIntent has not succeeded.
        """

    @abstractmethod
    def retrieve_payment_intent(self, payment_intent_id):
        """Retrieve an existing PaymentIntent by ID."""

    @abstractmethod
    def set_payment_intent_metadata(self, payment_intent_id, metadata):
        """Merge keys into a PaymentIntent's metadata."""

    @abstractmethod
    def set_charge_metadata(self, charge_id, metadata):
        """Merge keys into a charge's metadata."""

    @abstractmethod
    def set_refund_metadata(self, refund_id, metadata):
        """Merge keys into a refund's metadata."""


class InvoiceService(ABC):
    """Manages Stripe Invoice objects."""

    @abstractmethod
    def retrieve(self, invoice_id, expand=None):
        """Retrieve an existing invoice by ID.

        Pass expand=['confirmation_secret'] to expand the confirmation secret
        inline for 3DS/SCA detection on a newly created subscription invoice.
        (invoice.payment_intent was removed in API version 2025-03-31.basil.)
        """

    @abstractmethod
    def pay(self, stripe_invoice, paid_out_of_band=False):
        """Mark an invoice as paid."""

    @abstractmethod
    def modify(self, invoice_id, **kwargs):
        """Modify an existing invoice (only valid while in draft state)."""

    @abstractmethod
    def mark_uncollectible(self, invoice_id):
        """Mark an invoice as uncollectible."""

    @abstractmethod
    def find_by_payment_intent(self, payment_intent_id):
        """Find the invoice ID associated with a payment intent, if any.

        (charge.invoice was removed in API version 2025-03-31.basil; the
        invoice must now be looked up via InvoicePayment.list.)
        """


class PlanService(ABC):
    """Manages Stripe Plan and Product objects."""

    @abstractmethod
    def create(self, plan_id, currency, interval, product, **kwargs):
        """Create a plan in the payment provider."""

    @abstractmethod
    def retrieve(self, plan_id):
        """Retrieve an existing plan by ID."""

    @abstractmethod
    def delete(self, stripe_plan):
        """Delete a plan."""

    @abstractmethod
    def retrieve_product(self, product_id):
        """Retrieve a product by ID."""

    @abstractmethod
    def retrieve_price(self, price_id):
        """Retrieve a price by ID.

        The counterpart of `retrieve_product`.  Use this whenever the ID is
        known; `find_price` is for the case where it is not, which is a
        narrower situation than it looks.
        """

    @abstractmethod
    def delete_product(self, stripe_product):
        """Delete a product."""

    @abstractmethod
    def find_product(self, slug):
        """Return the Product tagged with `slug`, or None.

        The Product counterpart of `find_price`, and needed for the same
        reason: a Product that Stripe has created but whose ID never reached
        the database cannot be found again by ID, only by what it is.  Use
        `retrieve_product` when the ID is known - callers reach this only
        after finding they have none.
        """

    @abstractmethod
    def create_product(self, name, **kwargs):
        """Create a Product.

        One Product per logical plan tier; its monthly and annual variants
        are Prices underneath it.  This replaces the legacy model of one
        Stripe Plan per squarelet Plan.
        """

    @abstractmethod
    def find_price(self, product_id, variant_key):
        """Return the Price under `product_id` tagged with `variant_key`, or None.

        Lets price creation be retried safely.  A Stripe Price cannot be
        rolled back, so if the database transaction that was going to record
        one aborts, the Price survives with nothing pointing at it.  Looking
        it up by a key derived from what the price *is* - rather than from
        the local row's primary key, which a rollback discards - means the
        retry adopts the orphan instead of creating a second one.
        """

    @abstractmethod
    def archive_price(self, price_id):
        """Deactivate a Price; Stripe can't delete one."""

    @abstractmethod
    def archive_product(self, product_id):
        """Deactivate a Product; Stripe can't delete one that has a Price."""

    @abstractmethod
    def create_price(self, product_id, unit_amount, currency, interval, **kwargs):
        """Create a recurring Price under a Product.

        `unit_amount` is in cents.  `interval` is squarelet's own value
        ("monthly" or "annual"), translated to Stripe's by the provider.
        """


class PaymentProvider(ABC):
    """
    Top-level provider interface.

    Instantiated via get_payment_provider() and holds provider configuration
    (API keys, API version). Returns configured service instances for each
    payment domain.
    """

    @abstractmethod
    def get_customer_service(self) -> CustomerService:
        """Return the customer service for this provider."""

    @abstractmethod
    def get_subscription_service(self) -> SubscriptionService:
        """Return the subscription service for this provider."""

    @abstractmethod
    def get_charge_service(self) -> ChargeService:
        """Return the charge service for this provider."""

    @abstractmethod
    def get_invoice_service(self) -> InvoiceService:
        """Return the invoice service for this provider."""

    @abstractmethod
    def get_plan_service(self) -> PlanService:
        """Return the plan service for this provider."""
