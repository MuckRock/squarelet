"""Tests for data migrations.

Migrations run once, on production, with no way to try again - so the ones
that move data are worth exercising against real rows rather than reasoning
about.  These roll the schema back to just before the migration under test,
build the rows it will find, and roll forward.
"""

# Historical models come back from `apps.get_model` as classes, and are named
# like classes.
# pylint: disable=invalid-name

# Django
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader

# Standard Library
from datetime import date

# Third Party
import pytest

# Squarelet
from squarelet.organizations.plan_mapping import SUNLIGHT_SERVICE_SLUG
from squarelet.services.tests.factories import ServiceFactory

APP = "organizations"
# Found by name, not number: branches above add migrations of their own.
PARENT = "subscription_parent"
ITEM_CANCELLATION = "subscription_item_cancellation"
KIND = "subscription_kind"
UNIQUE_CARD = "payment_method_unique_stripe_id"
PRICE_REQUIRED = "plan_price_required"
# By full name: the merge migration above it ends in the same words.
PLAN_SERVICE = ("0088_organization_nonprofit", "0089_plan_service")
LEGACY_SUNLIGHT_SERVICE = "legacy_sunlight_plan_service"


def _bracket(suffix):
    """Return the named migration and the one immediately before it."""
    loader = MigrationLoader(connection)
    target = next(
        name for app, name in loader.graph.nodes if app == APP and name.endswith(suffix)
    )
    before = next(
        name for app, name in loader.graph.node_map[(APP, target)].parents if app == APP
    )
    return before, target


def migrate_to(target):
    """Run the organizations app to `target` and return its model registry.

    The registry describes what is *applied*, not `target`'s ancestry.  A
    sibling branch stays applied and its column stays in the table, so a model
    built from `target` alone would write NULL into a NOT NULL column.  Every
    merge migration adds such a branch.
    """
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate([(APP, target)])
    executor.loader.build_graph()
    applied = [
        node
        for node in executor.loader.applied_migrations
        if node[0] == APP and node in executor.loader.graph.nodes
    ]
    return executor.loader.project_state(applied).apps


def migrate_to_latest():
    """Put the app back at its newest migration, whatever that is.

    Not the migration under test: branches above add migrations after it, and
    a short schema breaks every test that runs next.
    """
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes(APP))


@pytest.mark.django_db(transaction=True)
class TestAdoptItemsIntoSubscriptions:
    """0085 gives every subscription line a parent, one per billing shape."""

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        """Put the schema back for whatever runs next.

        The rows go first, or data 0085 refuses is refused again on the way
        back up and every later test runs against the wrong schema.
        """
        yield
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM organizations_subscriptionitem")
        migrate_to_latest()

    @staticmethod
    def _organization(apps, name):
        Organization = apps.get_model(APP, "Organization")
        return Organization.objects.create(name=name, slug=name.lower())

    @staticmethod
    def _plan(apps, name, annual=False):
        Plan = apps.get_model(APP, "Plan")
        return Plan.objects.create(name=name, slug=name.lower(), annual=annual)

    def test_lines_of_one_shape_share_a_parent(self):
        """The point of the split: two monthly lines, one Stripe subscription."""
        old = migrate_to(_bracket(PARENT)[0])
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        organization = self._organization(old, "Shared")
        SubscriptionItem.objects.create(
            organization=organization,
            plan=self._plan(old, "Paid"),
            subscription_id="sub_shared",
        )
        # Comped lines carry no id, and the old schema made `subscription_id`
        # unique - so a group holds at most one line naming Stripe.
        SubscriptionItem.objects.create(
            organization=organization, plan=self._plan(old, "Comped")
        )

        new = migrate_to(_bracket(PARENT)[1])

        Subscription = new.get_model(APP, "Subscription")
        subscriptions = Subscription.objects.filter(organization=organization.pk)
        assert subscriptions.count() == 1
        assert subscriptions.first().items.count() == 2
        assert subscriptions.first().subscription_id == "sub_shared"

    def test_a_different_shape_gets_its_own_parent(self):
        """Stripe cannot bill monthly and annual on one subscription."""
        old = migrate_to(_bracket(PARENT)[0])
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        organization = self._organization(old, "Mixed")
        SubscriptionItem.objects.create(
            organization=organization, plan=self._plan(old, "Monthly")
        )
        SubscriptionItem.objects.create(
            organization=organization,
            plan=self._plan(old, "Yearly", annual=True),
        )

        new = migrate_to(_bracket(PARENT)[1])

        Subscription = new.get_model(APP, "Subscription")
        shapes = set(
            Subscription.objects.filter(organization=organization.pk).values_list(
                "interval", "collection_method"
            )
        )
        assert shapes == {
            ("monthly", "charge_automatically"),
            ("annual", "send_invoice"),
        }

    def test_two_stripe_subscriptions_of_one_shape_are_refused(self):
        """One row holds one Stripe id, so merging would orphan the other."""
        old = migrate_to(_bracket(PARENT)[0])
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        organization = self._organization(old, "Doubled")
        for plan_name, stripe_id in (("A", "sub_a"), ("B", "sub_b")):
            SubscriptionItem.objects.create(
                organization=organization,
                plan=self._plan(old, plan_name),
                subscription_id=stripe_id,
            )

        with pytest.raises(Exception, match="more than one"):
            migrate_to(_bracket(PARENT)[1])

    def test_lines_that_disagree_about_cancelling_are_refused(self):
        """A parent holds one answer, and both ways of guessing cost money.

        `all` renews a plan the customer cancelled; `any` cancels ones they
        kept.  Nowhere to record the difference until per-line cancellation.
        """
        old = migrate_to(_bracket(PARENT)[0])
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        organization = self._organization(old, "Partly")
        SubscriptionItem.objects.create(
            organization=organization,
            plan=self._plan(old, "Staying"),
            subscription_id="sub_partly",
            cancelled=False,
        )
        SubscriptionItem.objects.create(
            organization=organization, plan=self._plan(old, "Going"), cancelled=True
        )

        with pytest.raises(Exception, match="disagree about cancelling"):
            migrate_to(_bracket(PARENT)[1])

    def test_a_group_that_agrees_carries_its_answer_up(self):
        """The shape every group has today: lines that say the same thing."""
        old = migrate_to(_bracket(PARENT)[0])
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        organization = self._organization(old, "Leaving")
        SubscriptionItem.objects.create(
            organization=organization,
            plan=self._plan(old, "First"),
            subscription_id="sub_leaving",
            cancelled=True,
            cancel_at=date(2026, 11, 1),
        )
        SubscriptionItem.objects.create(
            organization=organization,
            plan=self._plan(old, "Second"),
            cancelled=True,
            cancel_at=date(2026, 11, 1),
        )

        new = migrate_to(_bracket(PARENT)[1])

        Subscription = new.get_model(APP, "Subscription")
        subscription = Subscription.objects.get(organization=organization.pk)
        assert subscription.cancelled
        assert subscription.cancel_at == date(2026, 11, 1)


@pytest.mark.django_db(transaction=True)
class TestRollingTheSplitBack:
    """Reversing with rows in the table, which is the only case that matters.

    A migration that only reverses on an empty database is not reversible; it
    just has not been asked.
    """

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        yield
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM organizations_subscriptionitem")
        migrate_to_latest()

    def test_the_lines_survive_a_rollback(self):
        before, target = _bracket(PARENT)
        old = migrate_to(before)
        Organization = old.get_model(APP, "Organization")
        Plan = old.get_model(APP, "Plan")
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        organization = Organization.objects.create(name="Rollback", slug="rollback")
        SubscriptionItem.objects.create(
            organization=organization,
            plan=Plan.objects.create(name="Rollback Plan", slug="rollback-plan"),
            subscription_id="sub_rollback",
            stripe_status="active",
        )
        migrate_to(target)

        back = migrate_to(before)

        SubscriptionItem = back.get_model(APP, "SubscriptionItem")
        line = SubscriptionItem.objects.get()
        assert line.organization_id == organization.pk
        assert line.subscription_id == "sub_rollback"
        assert line.stripe_status == "active"


@pytest.mark.django_db(transaction=True)
class TestClassifySubscriptions:
    """The kind migration reads each subscription's kind off its lines."""

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        yield
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM organizations_subscriptionitem")
            cursor.execute("DELETE FROM organizations_subscription")
        migrate_to_latest()

    @staticmethod
    def _line(apps, name, base_price=0, auto_renew=True, subscription=None, **row):
        Organization = apps.get_model(APP, "Organization")
        Plan = apps.get_model(APP, "Plan")
        Subscription = apps.get_model(APP, "Subscription")
        SubscriptionItem = apps.get_model(APP, "SubscriptionItem")
        if subscription is None:
            if "organization" not in row:
                row["organization"] = Organization.objects.create(
                    name=name, slug=name.lower()
                )
            subscription = Subscription.objects.create(**row)
        plan = Plan.objects.create(
            name=name, slug=name.lower(), base_price=base_price, auto_renew=auto_renew
        )
        SubscriptionItem.objects.create(subscription=subscription, plan=plan)
        return subscription

    def test_each_row_takes_its_lines_kind(self):
        old = migrate_to(_bracket(KIND)[0])
        free = self._line(old, "Free")
        paid = self._line(old, "Paid", base_price=30)
        pack = self._line(old, "Pack", base_price=25, auto_renew=False)

        new = migrate_to(_bracket(KIND)[1])

        Subscription = new.get_model(APP, "Subscription")
        kinds = dict(Subscription.objects.values_list("pk", "kind"))
        assert kinds == {free.pk: "free", paid.pk: "renewing", pack.pk: "one_off"}

    def test_free_lines_leave_a_paid_row_for_a_free_one(self):
        old = migrate_to(_bracket(KIND)[0])
        paid = self._line(old, "Paid", base_price=30)
        self._line(old, "Comped", subscription=paid)

        new = migrate_to(_bracket(KIND)[1])

        SubscriptionItem = new.get_model(APP, "SubscriptionItem")
        lines = {
            item.plan.name: item.subscription
            for item in SubscriptionItem.objects.select_related("plan", "subscription")
        }
        assert lines["Paid"].kind == "renewing"
        assert lines["Comped"].kind == "free"
        assert lines["Comped"].organization_id == lines["Paid"].organization_id

    def test_free_rows_are_merged_into_one(self):
        """The same free plan on both rows keeps a single line."""
        old = migrate_to(_bracket(KIND)[0])
        monthly = self._line(old, "Free")
        annual = self._line(
            old, "Other Free", organization=monthly.organization, interval="annual"
        )
        SubscriptionItem = old.get_model(APP, "SubscriptionItem")
        SubscriptionItem.objects.create(
            subscription=annual, plan=monthly.items.get().plan
        )

        new = migrate_to(_bracket(KIND)[1])

        Subscription = new.get_model(APP, "Subscription")
        (row,) = Subscription.objects.filter(organization_id=monthly.organization_id)
        assert row.kind == "free"
        assert sorted(row.items.values_list("plan__name", flat=True)) == [
            "Free",
            "Other Free",
        ]

    def test_a_cancelled_free_row_is_not_the_merge_target(self):
        """It is due for the sweep, so free lines moving off a paid row go to a
        live free row instead of being swept with it."""
        old = migrate_to(_bracket(KIND)[0])
        ending = self._line(old, "Old Free")
        Subscription = old.get_model(APP, "Subscription")
        Subscription.objects.filter(pk=ending.pk).update(cancelled=True)
        paid = self._line(
            old,
            "Paid",
            base_price=30,
            organization=ending.organization,
            interval="annual",
        )
        self._line(old, "Comped", subscription=paid)

        new = migrate_to(_bracket(KIND)[1])

        Subscription = new.get_model(APP, "Subscription")
        assert not Subscription.objects.filter(pk=ending.pk).exists()
        (free,) = Subscription.objects.filter(
            organization_id=ending.organization_id, kind="free"
        )
        assert not free.cancelled
        assert list(free.items.values_list("plan__name", flat=True)) == ["Comped"]

    def test_a_free_row_due_to_end_passes_its_date_to_its_lines(self):
        """A free row can't end; a comp that runs out on a date still does."""
        old = migrate_to(_bracket(KIND)[0])
        trial = self._line(old, "Trial")
        Subscription = old.get_model(APP, "Subscription")
        Subscription.objects.filter(pk=trial.pk).update(
            cancelled=True, cancel_at=date(2099, 12, 31)
        )

        new = migrate_to(_bracket(KIND)[1])

        Subscription = new.get_model(APP, "Subscription")
        row = Subscription.objects.get(pk=trial.pk)
        assert (row.kind, row.cancelled, row.cancel_at) == ("free", False, None)
        assert list(row.items.values_list("ends_on", flat=True)) == [date(2099, 12, 31)]

    def test_a_free_row_still_naming_stripe_is_refused(self):
        """Deleting or keeping it would orphan a Stripe subscription."""
        old = migrate_to(_bracket(KIND)[0])
        free = self._line(old, "Free")
        Subscription = old.get_model(APP, "Subscription")
        Subscription.objects.filter(pk=free.pk).update(subscription_id="sub_stale")

        with pytest.raises(RuntimeError, match="names Stripe subscription sub_stale"):
            migrate_to(_bracket(KIND)[1])

    def test_a_one_off_beside_another_paid_line_is_refused(self):
        """Separating them would mean splitting a live Stripe subscription."""
        old = migrate_to(_bracket(KIND)[0])
        paid = self._line(old, "Paid", base_price=30)
        self._line(old, "Pack", base_price=25, auto_renew=False, subscription=paid)

        with pytest.raises(RuntimeError, match="one-off beside Pack, Paid"):
            migrate_to(_bracket(KIND)[1])


@pytest.mark.django_db(transaction=True)
class TestOneRowPerCard:
    """Before the constraint, the migration keeps one copy of each cached card."""

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        yield
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM organizations_paymentmethod")
            cursor.execute("DELETE FROM organizations_customer")
        migrate_to_latest()

    @staticmethod
    def _customer(apps, name):
        Organization = apps.get_model(APP, "Organization")
        Customer = apps.get_model(APP, "Customer")
        organization = Organization.objects.create(name=name, slug=name.lower())
        return Customer.objects.create(organization=organization)

    @staticmethod
    def _card(apps, customer, stripe_id, is_default):
        PaymentMethod = apps.get_model(APP, "PaymentMethod")
        return PaymentMethod.objects.create(
            customer_id=customer.pk, stripe_id=stripe_id, is_default=is_default
        )

    def test_the_default_copy_is_kept(self):
        old = migrate_to(_bracket(UNIQUE_CARD)[0])
        customer = self._customer(old, "Twice")
        default = self._card(old, customer, "pm_twice", is_default=True)
        self._card(old, customer, "pm_twice", is_default=False)

        new = migrate_to(_bracket(UNIQUE_CARD)[1])

        PaymentMethod = new.get_model(APP, "PaymentMethod")
        assert list(PaymentMethod.objects.values_list("pk", flat=True)) == [default.pk]

    def test_otherwise_the_newest_copy_is_kept(self):
        old = migrate_to(_bracket(UNIQUE_CARD)[0])
        customer = self._customer(old, "Spare")
        self._card(old, customer, "pm_spare", is_default=False)
        newest = self._card(old, customer, "pm_spare", is_default=False)

        new = migrate_to(_bracket(UNIQUE_CARD)[1])

        PaymentMethod = new.get_model(APP, "PaymentMethod")
        assert list(PaymentMethod.objects.values_list("pk", flat=True)) == [newest.pk]

    def test_other_cards_are_left_alone(self):
        old = migrate_to(_bracket(UNIQUE_CARD)[0])
        customer = self._customer(old, "Others")
        self._card(old, customer, "pm_dup", is_default=True)
        self._card(old, customer, "pm_dup", is_default=False)
        self._card(old, customer, "pm_alone", is_default=False)
        self._card(old, customer, "", is_default=False)
        self._card(old, customer, "", is_default=False)

        new = migrate_to(_bracket(UNIQUE_CARD)[1])

        PaymentMethod = new.get_model(APP, "PaymentMethod")
        assert sorted(PaymentMethod.objects.values_list("stripe_id", flat=True)) == [
            "",
            "",
            "pm_alone",
            "pm_dup",
        ]

    def test_a_second_copy_is_refused_after(self):
        old = migrate_to(_bracket(UNIQUE_CARD)[0])
        customer = self._customer(old, "After")

        new = migrate_to(_bracket(UNIQUE_CARD)[1])

        self._card(new, customer, "pm_after", is_default=True)
        with pytest.raises(IntegrityError):
            self._card(new, customer, "pm_after", is_default=False)


@pytest.mark.django_db(transaction=True)
class TestRequireAPrice:
    """0089 makes every line name a price, and names those that do not."""

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        yield
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM organizations_subscriptionitem")
            cursor.execute("DELETE FROM organizations_subscription")
        migrate_to_latest()

    def test_a_line_with_no_price_is_named(self):
        old = migrate_to(_bracket(PRICE_REQUIRED)[0])
        organization = old.get_model(APP, "Organization").objects.create(
            name="Unpriced", slug="unpriced"
        )
        old.get_model(APP, "SubscriptionItem").objects.create(
            subscription=old.get_model(APP, "Subscription").objects.create(
                organization=organization
            ),
            plan=old.get_model(APP, "Plan").objects.create(
                name="Legacy", slug="legacy"
            ),
        )

        with pytest.raises(RuntimeError, match="unpriced: legacy") as refused:
            migrate_to(_bracket(PRICE_REQUIRED)[1])

        # The fix it names must exist: this release deletes backfill_plan_prices.
        assert "backfill_plan_prices" not in str(refused.value)
        assert "plan_price" in str(refused.value)


@pytest.mark.django_db(transaction=True)
class TestPlanProductBecomesItsService:
    """0089 moves `Plan.product` onto the Service it names, then drops it."""

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        yield
        migrate_to_latest()

    @staticmethod
    def _plans_with_products(apps):
        """A Sunlight plan and a MuckRock one."""
        Plan = apps.get_model(APP, "Plan")
        # The current model: only the organizations app is rolled back.
        for slug in ("sunlight-research-desk", "muckrock"):
            ServiceFactory(slug=slug)
        for slug, product in [
            ("svc-sunlight", "sunlight"),
            ("svc-muckrock", "muckrock"),
        ]:
            Plan.objects.create(name=slug, slug=slug, product=product)

    def test_sunlight_lands_on_the_sunlight_research_desk(self):
        before, target = PLAN_SERVICE
        self._plans_with_products(migrate_to(before))

        new = migrate_to(target)

        Plan = new.get_model(APP, "Plan")
        services = dict(
            Plan.objects.filter(slug__startswith="svc-").values_list(
                "slug", "service__slug"
            )
        )
        assert services == {
            "svc-sunlight": "sunlight-research-desk",
            "svc-muckrock": "muckrock",
        }
        # The cap counts plans by this constant, so it must name the same row.
        assert services["svc-sunlight"] == SUNLIGHT_SERVICE_SLUG

    def test_rolling_back_restores_the_product(self):
        before, target = PLAN_SERVICE
        self._plans_with_products(migrate_to(before))
        migrate_to(target)

        old = migrate_to(before)

        Plan = old.get_model(APP, "Plan")
        products = dict(
            Plan.objects.filter(slug__startswith="svc-").values_list("slug", "product")
        )
        assert products == {
            "svc-sunlight": "sunlight",
            "svc-muckrock": "muckrock",
        }

    def test_a_product_with_no_service_gets_a_placeholder_one(self):
        """Dropping the column after would otherwise lose the product for good."""
        before, target = PLAN_SERVICE
        old = migrate_to(before)
        old.get_model(APP, "Plan").objects.create(
            name="Scout", slug="svc-scoutpost", product="scoutpost"
        )

        new = migrate_to(target)

        plan = new.get_model(APP, "Plan").objects.get(slug="svc-scoutpost")
        assert (plan.service.slug, plan.service.name) == ("scoutpost", "Scoutpost")
        assert plan.service.icon.url

        back = migrate_to(before)
        plan = back.get_model(APP, "Plan").objects.get(slug="svc-scoutpost")
        assert plan.product == "scoutpost"


@pytest.mark.django_db(transaction=True)
class TestLegacySunlightPlansGetTheirService:
    """0092 puts the Sunlight plans sold before services on the Sunlight one."""

    @pytest.fixture(autouse=True)
    def _leave_the_database_migrated(self):
        yield
        migrate_to_latest()

    @staticmethod
    def _plans(apps, services):
        """Each slug on the service named beside it, None for no service."""
        Plan = apps.get_model(APP, "Plan")
        Service = apps.get_model("services", "Service")
        for slug, service in services.items():
            Plan.objects.update_or_create(
                slug=slug,
                defaults={
                    "name": slug,
                    "service": service and Service.objects.get(slug=service),
                },
            )

    @staticmethod
    def _services(apps, slugs):
        Plan = apps.get_model(APP, "Plan")
        return dict(
            Plan.objects.filter(slug__in=slugs).values_list("slug", "service__slug")
        )

    def test_legacy_plans_without_a_service_count_as_sunlight(self):
        before, target = _bracket(LEGACY_SUNLIGHT_SERVICE)
        old = migrate_to(before)
        for slug in (SUNLIGHT_SERVICE_SLUG, "muckrock"):
            old.get_model("services", "Service").objects.get_or_create(
                slug=slug, defaults={"name": slug}
            )
        plans = {
            "sunlight-basic": None,
            "sunlight-basic-annual": None,
            "sunlight-premium": None,
            "sunlight-premium-annual": "muckrock",
            "unrelated": None,
        }
        self._plans(old, plans)

        new = migrate_to(target)

        assert self._services(new, plans) == {
            "sunlight-basic": SUNLIGHT_SERVICE_SLUG,
            "sunlight-basic-annual": SUNLIGHT_SERVICE_SLUG,
            "sunlight-premium": SUNLIGHT_SERVICE_SLUG,
            # A service set by hand is left alone.
            "sunlight-premium-annual": "muckrock",
            "unrelated": None,
        }
