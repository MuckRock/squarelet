"""The `category` and `frequency` metadata the accountant's Stripe reports read.

The payout reconciliation report shows them as `payment_metadata[category]`
and `payment_metadata[frequency]`, read from the PaymentIntent, and as
`refund_metadata[...]` for refunds.
"""

# Standard Library
import logging

logger = logging.getLogger(__name__)

REPORTING_KEYS = ("category", "frequency")

# Keyed by the `action` MuckRock sends with a charge.
ONE_OFF_CATEGORIES = {
    "Request Purchase": "Request charges",
    "Request Fee": "Request fees",
}

FREQUENCIES = {"monthly": "monthly", "annual": "annually"}
ONE_OFF = "one off"


def one_off_metadata(action):
    """Reporting metadata for a one-off charge made through `make_charge`."""
    metadata = {"frequency": ONE_OFF}
    category = ONE_OFF_CATEGORIES.get(action)
    if category:
        metadata["category"] = category
    else:
        logger.warning("[CHARGE-METADATA] No category for charge action %r", action)
    return metadata


def invoice_price_ids(invoice):
    """The Stripe Price ids an invoice bills."""
    return [
        line["pricing"]["price_details"]["price"]
        for line in invoice["lines"]["data"]
        if (line.get("pricing") or {}).get("price_details")
    ]


def invoice_subscription_id(invoice):
    """The Stripe subscription an invoice was raised for, if any."""
    parent = invoice.get("parent") or {}
    return (parent.get("subscription_details") or {}).get("subscription")


def membership_metadata(prices, subscription):
    """Reporting metadata for the payment of a subscription invoice.

    `prices` are the PlanPrices the invoice bills; `subscription` is ours, or
    None.  Empty when neither names a plan, as for a MuckRock donation.  One
    invoice can bill Classic and Sunlight plans together; both are listed.
    """
    plans = [price.plan for price in prices]
    if not plans and subscription:
        plans = [item.plan for item in subscription.items.all()]
    if not plans:
        return {}

    if subscription and subscription.kind == "one_off":
        frequencies = {ONE_OFF}
    elif subscription:
        frequencies = {FREQUENCIES[subscription.interval]}
    else:
        frequencies = {FREQUENCIES[price.interval] for price in prices}
    categories = {
        "Membership Sunlight" if plan.is_sunlight_plan else "Membership Classic"
        for plan in plans
    }
    return {
        "category": ", ".join(sorted(categories)),
        "frequency": ", ".join(sorted(frequencies)),
    }


def reporting_metadata(metadata):
    """The category and frequency from a payment's metadata."""
    metadata = metadata or {}
    return {key: metadata[key] for key in REPORTING_KEYS if key in metadata}
