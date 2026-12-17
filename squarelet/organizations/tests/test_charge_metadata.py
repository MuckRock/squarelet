# A fixture and the parameter that receives it necessarily share a name.
# pylint: disable=redefined-outer-name

# Django
from celery.exceptions import Retry

# Third Party
import pytest
import stripe

# Squarelet
from squarelet.organizations import tasks
from squarelet.organizations.charge_metadata import (
    invoice_price_ids,
    invoice_subscription_id,
    membership_metadata,
    one_off_metadata,
)
from squarelet.organizations.models import Charge, Organization
from squarelet.organizations.plan_mapping import SUNLIGHT_SERVICE_SLUG
from squarelet.organizations.tests.factories import (
    OrganizationFactory,
    PlanFactory,
    PlanPriceFactory,
    SubscriptionFactory,
    SubscriptionItemFactory,
)
from squarelet.services.tests.factories import ServiceFactory


def classic_price(interval="monthly"):
    return PlanPriceFactory.build(plan=PlanFactory.build(), interval=interval)


def sunlight_price(interval="monthly"):
    plan = PlanFactory.build(service=ServiceFactory.build(slug=SUNLIGHT_SERVICE_SLUG))
    return PlanPriceFactory.build(plan=plan, interval=interval)


class TestOneOffMetadata:
    def test_an_unknown_action_still_gets_a_frequency(self):
        assert one_off_metadata("Something new") == {"frequency": "one off"}


class TestMembershipMetadata:
    def test_a_classic_monthly_plan(self):
        subscription = SubscriptionFactory.build(interval="monthly")
        assert membership_metadata([classic_price()], subscription) == {
            "category": "Membership Classic",
            "frequency": "monthly",
        }

    def test_a_sunlight_annual_plan(self):
        subscription = SubscriptionFactory.build(interval="annual")
        assert membership_metadata([sunlight_price("annual")], subscription) == {
            "category": "Membership Sunlight",
            "frequency": "annually",
        }

    def test_an_invoice_billing_both_lists_both(self):
        subscription = SubscriptionFactory.build(interval="monthly")
        metadata = membership_metadata(
            [classic_price(), sunlight_price()], subscription
        )
        assert metadata["category"] == "Membership Classic, Membership Sunlight"

    def test_a_one_time_purchase_is_one_off(self):
        subscription = SubscriptionFactory.build(interval="annual", kind="one_off")
        metadata = membership_metadata([classic_price("annual")], subscription)
        assert metadata["frequency"] == "one off"

    def test_without_our_subscription_the_price_gives_the_frequency(self):
        metadata = membership_metadata([classic_price("annual")], None)
        assert metadata["frequency"] == "annually"

    @pytest.mark.django_db()
    def test_a_price_we_do_not_know_falls_back_to_the_subscription(self):
        """A legacy Stripe price still labels its subscription's payment."""
        item = SubscriptionItemFactory(
            plan=PlanFactory(service=ServiceFactory(slug=SUNLIGHT_SERVICE_SLUG))
        )
        metadata = membership_metadata([], item.subscription)
        assert metadata["category"] == "Membership Sunlight"

    def test_nothing_we_sell_gets_no_labels(self):
        """A MuckRock donation invoice is not a membership."""
        assert not membership_metadata([], None)


class TestInvoiceFields:
    def test_price_ids_skip_lines_without_a_price(self):
        invoice = {
            "lines": {
                "data": [
                    {"pricing": {"price_details": {"price": "price_a"}}},
                    {"pricing": None},
                ]
            }
        }
        assert invoice_price_ids(invoice) == ["price_a"]

    def test_subscription_id(self):
        invoice = {
            "parent": {
                "type": "subscription_details",
                "subscription_details": {"subscription": "sub_1"},
            }
        }
        assert invoice_subscription_id(invoice) == "sub_1"
        assert invoice_subscription_id({"parent": None}) is None


@pytest.fixture
def provider(mocker):
    return mocker.patch("squarelet.organizations.tasks.get_payment_provider")()


def invoice_charge(customer_id):
    return {
        "amount": 2500,
        "created": 1767225600,
        "customer": customer_id,
        "description": "Payment for invoice",
        "id": "ch_invoice",
        "payment_intent": "pi_invoice",
        "metadata": {},
        "object": "charge",
    }


def bill(provider, price, subscription_id=None):
    """Have Stripe report `price` billed on an invoice paid by the charge."""
    parent = (
        {
            "type": "subscription_details",
            "subscription_details": {"subscription": subscription_id},
        }
        if subscription_id
        else None
    )
    invoice = {
        "id": "in_1",
        "parent": parent,
        "lines": {
            "data": [
                {
                    "pricing": {
                        "price_details": {
                            "price": price.stripe_price_id,
                            "product": "prod_1",
                        }
                    }
                }
            ]
        },
    }
    provider.get_invoice_service().find_by_payment_intent.return_value = "in_1"
    # Stripe's own object, which refuses `.get()`.
    provider.get_invoice_service().retrieve.return_value = (
        stripe.Invoice.construct_from(invoice, "sk_test")
    )
    provider.get_plan_service().retrieve_product.return_value = {"name": "Plan"}


@pytest.fixture
def sunlight_annual():
    return PlanPriceFactory(
        plan=PlanFactory(service=ServiceFactory(slug=SUNLIGHT_SERVICE_SLUG)),
        interval="annual",
    )


@pytest.mark.django_db()
class TestHandleChargeSucceededLabelsMemberships:
    @pytest.fixture(autouse=True)
    def no_receipts(self, mocker):
        mocker.patch("squarelet.organizations.tasks.download_receipt_pdf.delay")

    def test_the_invoice_payment_gets_its_plan_category(
        self, provider, sunlight_annual
    ):
        organization = OrganizationFactory(customer__customer_id="cus_label")
        bill(provider, sunlight_annual)

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            invoice_charge("cus_label")
        )

        labels = {"category": "Membership Sunlight", "frequency": "annually"}
        charges = provider.get_charge_service()
        charges.set_payment_intent_metadata.assert_called_once_with(
            "pi_invoice", labels
        )
        charges.set_charge_metadata.assert_called_once_with("ch_invoice", labels)
        charge = Charge.objects.get(charge_id="ch_invoice", organization=organization)
        assert charge.metadata["category"] == "Membership Sunlight"

    def test_the_invoice_is_fetched_once(self, provider, sunlight_annual):
        OrganizationFactory(customer__customer_id="cus_label")
        bill(provider, sunlight_annual)

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            invoice_charge("cus_label")
        )

        provider.get_invoice_service().retrieve.assert_called_once_with("in_1")

    def test_nothing_is_written_while_the_organization_is_unknown(
        self, provider, sunlight_annual
    ):
        """The task retries then, and would repeat every Stripe write."""
        bill(provider, sunlight_annual)

        with pytest.raises(Organization.DoesNotExist):
            tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
                invoice_charge("cus_unknown")
            )

        provider.get_charge_service().set_payment_intent_metadata.assert_not_called()


@pytest.mark.django_db()
class TestAPaymentBeforeItsSubscriptionIsSaved:
    """Stripe pays a new subscription's first invoice before our row commits."""

    @pytest.fixture(autouse=True)
    def no_receipts(self, mocker):
        mocker.patch("squarelet.organizations.tasks.download_receipt_pdf.delay")

    def test_the_labels_wait_for_the_subscription(self, provider, sunlight_annual):
        OrganizationFactory(customer__customer_id="cus_label")
        bill(provider, sunlight_annual, subscription_id="sub_unsaved")

        with pytest.raises(Retry):
            tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
                invoice_charge("cus_label")
            )

        provider.get_charge_service().set_payment_intent_metadata.assert_not_called()

    def test_the_last_attempt_labels_from_the_price(
        self, provider, sunlight_annual, mocker
    ):
        """A subscription made in Stripe's dashboard never reaches us."""
        mocker.patch.object(tasks.handle_charge_succeeded, "max_retries", 0)
        OrganizationFactory(customer__customer_id="cus_label")
        bill(provider, sunlight_annual, subscription_id="sub_dashboard")

        tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
            invoice_charge("cus_label")
        )

        labels = {"category": "Membership Sunlight", "frequency": "annually"}
        charges = provider.get_charge_service()
        charges.set_payment_intent_metadata.assert_called_once_with(
            "pi_invoice", labels
        )


@pytest.mark.django_db()
def test_labels_stripe_refused_are_not_recorded_locally(
    provider, sunlight_annual, mocker
):
    mocker.patch("squarelet.organizations.tasks.download_receipt_pdf.delay")
    OrganizationFactory(customer__customer_id="cus_label")
    bill(provider, sunlight_annual)
    provider.get_charge_service().set_payment_intent_metadata.side_effect = (
        stripe.InvalidRequestError("no", "metadata")
    )

    tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
        invoice_charge("cus_label")
    )

    assert "category" not in Charge.objects.get(charge_id="ch_invoice").metadata


@pytest.mark.django_db()
class TestRateLimitsAreRetried:
    """The task retries on a rate limit; swallowing one loses the labels."""

    def test_labelling_a_payment(self, provider, sunlight_annual):
        OrganizationFactory(customer__customer_id="cus_label")
        bill(provider, sunlight_annual)
        provider.get_charge_service().set_payment_intent_metadata.side_effect = (
            stripe.RateLimitError("slow down")
        )

        with pytest.raises(stripe.RateLimitError):
            tasks.handle_charge_succeeded(  # pylint: disable=no-value-for-parameter
                invoice_charge("cus_label")
            )

    def test_labelling_a_refund(self, provider):
        charges = provider.get_charge_service()
        charges.retrieve_payment_intent.return_value = {
            "metadata": {"category": "Request fees"}
        }
        charges.set_refund_metadata.side_effect = stripe.RateLimitError("slow down")

        with pytest.raises(stripe.RateLimitError):
            tasks.handle_refund_created({"id": "re_1", "payment_intent": "pi_1"})


class TestHandleRefundCreated:
    def test_the_refund_gets_its_payment_labels(self, provider):
        charges = provider.get_charge_service()
        charges.retrieve_payment_intent.return_value = {
            "metadata": {
                "category": "Request fees",
                "frequency": "one off",
                "action": "Request Fee",
            }
        }

        tasks.handle_refund_created(
            {"id": "re_1", "payment_intent": "pi_1", "charge": "ch_1"}
        )

        charges.retrieve_payment_intent.assert_called_once_with("pi_1")
        charges.set_refund_metadata.assert_called_once_with(
            "re_1", {"category": "Request fees", "frequency": "one off"}
        )

    def test_a_refund_of_a_charge_without_an_intent(self, provider):
        charges = provider.get_charge_service()
        charges.retrieve.return_value = {"metadata": {"category": "Request charges"}}

        tasks.handle_refund_created(
            {"id": "re_1", "payment_intent": None, "charge": "ch_1"}
        )

        charges.set_refund_metadata.assert_called_once_with(
            "re_1", {"category": "Request charges"}
        )

    @pytest.mark.parametrize(
        "action, level", [("Crowdfund Payment", "INFO"), ("Request Fee", "WARNING")]
    )
    def test_only_an_unexpected_gap_warns(self, provider, caplog, action, level):
        """MuckRock's donations and crowdfunds are never labelled."""
        charges = provider.get_charge_service()
        charges.retrieve_payment_intent.return_value = {"metadata": {"action": action}}

        with caplog.at_level("INFO", logger="squarelet.organizations.tasks"):
            tasks.handle_refund_created({"id": "re_1", "payment_intent": "pi_1"})

        (record,) = [r for r in caplog.records if "CHARGE-METADATA" in r.message]
        assert record.levelname == level

    def test_an_unlabelled_payment_leaves_the_refund_alone(self, provider):
        charges = provider.get_charge_service()
        charges.retrieve_payment_intent.return_value = {"metadata": {}}

        tasks.handle_refund_created({"id": "re_1", "payment_intent": "pi_1"})

        charges.set_refund_metadata.assert_not_called()
