# Django
from django.contrib.auth.models import AnonymousUser
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.timezone import get_current_timezone

# Standard Library
import calendar
import logging
from datetime import datetime, timedelta
from uuid import uuid4

# Third Party
import stripe
from fuzzywuzzy import fuzz, process

# Squarelet
from squarelet.organizations.choices import ChangeLogReason
from squarelet.organizations.payments.exceptions import NotForSale
from squarelet.organizations.payments.factory import get_payment_provider
from squarelet.organizations.plan_mapping import (
    LEGACY_PLAN_MAP,
    PACK_SLUGS,
    SUNLIGHT_SERVICE_SLUG,
    resolve_target,
    tier_of,
)

logger = logging.getLogger(__name__)

# pylint:disable=too-many-positional-arguments


def next_billing_day(day, now):
    """The first moment after `now` on `day` of a month, at `now`'s time of day.

    Clamped to a short month's last day, as Stripe clamps `day_of_month`.
    """
    year, month = now.year, now.month
    while True:
        last = calendar.monthrange(year, month)[1]
        candidate = now.replace(year=year, month=month, day=min(day, last))
        if candidate > now:
            return candidate
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


class OrganizationQuerySet(models.QuerySet):
    def get_viewable(self, user):
        if user.is_staff:
            # staff can always view all organizations
            return self

        qs = self
        if user.is_authenticated:
            # other users may not see private organizations unless they are a member
            # or they can auto join that org
            # and they can only see public organizations that are visible
            # (verified or have charges or paid invoices)
            auto_join_org_pks = user.get_potential_organizations().values("pk")
            viewable_filter = (
                Q(private=False, verified_journalist=True)
                | Q(private=False, charges__isnull=False)
                | Q(private=False, invoices__status="paid")
                | Q(users=user)
                | Q(pk__in=auto_join_org_pks)
            )
            return qs.filter(viewable_filter).distinct()
        else:
            return qs.filter(
                Q(private=False, verified_journalist=True)
                | Q(private=False, charges__isnull=False)
                | Q(private=False, invoices__status="paid")
            ).distinct()

    def fuzzy_search(self, name, limit=10, score_cutoff=83):
        """Fuzzy search for non-individual organizations by name"""
        group_orgs = dict(
            self.filter(individual=False)
            .values_list("pk", "name")
            .iterator(chunk_size=200)
        )
        matching_orgs = process.extractBests(
            name,
            group_orgs,
            limit=limit,
            scorer=fuzz.partial_ratio,
            score_cutoff=score_cutoff,
        )
        matched_pks = [pk for _, _, pk in matching_orgs]
        if not matched_pks:
            return self.none()
        # Preserve match order using CASE/WHEN
        preserved = models.Case(
            *[models.When(pk=pk, then=pos) for pos, pk in enumerate(matched_pks)]
        )
        return self.filter(pk__in=matched_pks).order_by(preserved)

    def create_individual(self, user, uuid=None):
        """Create an individual organization for user
        The user model must be unsaved
        """
        kwargs = {}
        if uuid is not None:
            kwargs["uuid"] = uuid
        user.individual_organization = self.create(
            name=user.username, individual=True, private=False, max_users=1, **kwargs
        )
        user.save()
        user.individual_organization.add_creator(user)
        user.individual_organization.change_logs.create(
            reason=ChangeLogReason.created,
            user=user,
            to_plan=user.individual_organization.get_plans().first(),
            to_max_users=user.individual_organization.max_users,
        )
        return user.individual_organization


class MembershipQuerySet(models.QuerySet):
    def get_viewable(self, user):
        """Returns memberships in public orgs or any org the user is a member of"""
        # you can view membership info if:
        #  * this organization is public, regardless of your membership
        #  * or, you are a member of the org
        return self.filter(Q(organization__private=False) | Q(organization__users=user))


class PlanQuerySet(models.QuerySet):
    def get_viewable(self, user):
        if user.is_staff:
            return self
        elif user.is_authenticated:
            return self.filter(
                Q(public=True)
                | Q(subscriptions__organization__in=user.organizations.all())
                | Q(private_organizations__in=user.organizations.all())
            ).distinct()
        else:
            return self.filter(public=True)

    def get_public(self):
        return self.get_viewable(AnonymousUser())

    def not_archived(self):
        """Plans that may still be offered; for customer-facing lookups."""
        return self.filter(archived=False)

    def choices(self, organization):
        """Return the plan choices for the given organization

        Never an archived plan, even to an organization on one: retired is
        retired for renewals too.  Never a pack: one is sold only alongside a
        base plan, though comps hold them as lines of their own.
        """
        queryset = self.not_archived().exclude(slug__in=PACK_SLUGS)
        if organization.individual:
            queryset = queryset.filter(for_individuals=True)
        else:
            queryset = queryset.filter(for_groups=True)

        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import PriceGrant

        # show public plans, the organizations current plan, any custom plan
        # to which they have been granted explicit access, and any plan staff
        # have given them a price on that is still in force
        granted = PriceGrant.live().filter(organization=organization)
        return queryset.filter(
            Q(public=True)
            | Q(subscriptions__organization=organization)
            | Q(private_organizations=organization)
            | Q(pk__in=granted.values("plan_price__plan"))
        ).distinct()

    def free(self):
        """Free plans"""
        return self.filter(base_price=0, price_per_user=0)


class EntitlementQuerySet(models.QuerySet):
    def get_viewable(self, user):
        if user.is_staff:
            return self
        elif user.is_authenticated:
            return self.filter(Q(plans__public=True) | Q(client__owner=user)).distinct()
        else:
            return self.filter(plans__public=True)

    def get_public(self):
        return self.get_viewable(AnonymousUser())

    def get_subscribed(self, user):
        if user.is_authenticated:
            return self.filter(
                plans__subscriptions__organization__in=user.organizations.all()
            ).distinct()
        else:
            return self.none()

    def get_owned(self, user):
        if user.is_authenticated:
            return self.filter(client__owner=user)
        else:
            return self.none()

    def for_organization(self, org, client=None):
        """Return the deduped union of plan-derived and grant-derived entitlements
        currently available to `org`. Optionally scoped to a single OIDC client."""
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import EntitlementGrant

        matching_grants = EntitlementGrant.objects.for_org(org)
        qs = self.filter(
            Q(plans__subscriptions__organization=org) | Q(grants__in=matching_grants)
        )
        if client is not None:
            qs = qs.filter(client=client)
        return qs.distinct()


class EntitlementGrantQuerySet(models.QuerySet):
    def active(self):
        return self.filter(active=True)

    def for_org(self, org):
        """Active grants that apply to `org`.

        A grant matches when the org type is compatible AND either:
        - the org is explicitly listed in `organizations`, OR
        - the grant has at least one rule flag set and every active rule is
          satisfied by this org's attributes.
        """
        org_type_q = Q(for_individuals=True) if org.individual else Q(for_groups=True)
        explicit_q = org_type_q & Q(organizations=org)

        at_least_one_rule = Q(require_verified=True) | Q(
            require_active_subscription=True
        )
        # If the org fails a requirement, exclude grants that set that flag.
        verified_ok = Q() if org.verified_journalist else Q(require_verified=False)
        sub_ok = (
            Q()
            if org.has_active_subscription()
            else Q(require_active_subscription=False)
        )
        rule_q = org_type_q & at_least_one_rule & verified_ok & sub_ok

        return self.active().filter(explicit_q | rule_q).distinct()


class InvitationQuerySet(models.QuerySet):
    def get_open(self):
        return self.filter(accepted_at=None, rejected_at=None, withdrawn_at=None)

    def get_withdrawn(self):
        return self.exclude(withdrawn_at=None)

    def get_pending(self):
        return self.get_open().filter()

    def get_pending_invitations(self):
        return self.get_open().filter(request=False)

    def get_pending_requests(self):
        return self.get_open().filter(request=True)

    def get_rejected_requests(self):
        return self.filter(request=True, rejected_at__isnull=False)

    def get_accepted(self):
        return self.exclude(accepted_at=None)

    def get_rejected(self):
        return self.exclude(rejected_at=None)

    def for_user(self, user):
        """Filter invitations/requests for a user's emails or user field

        Matches against all of the user's email addresses (verified or not) so
        that users who haven't confirmed their email can still see their
        invitations.  Accepting an admin-role invitation is separately gated
        behind email verification (see
        InvitationAcceptForm.requires_email_verification).
        """
        emails = user.get_emails()
        return self.filter(Q(email__in=emails) | Q(user=user))

    def get_user_invitations(self, user):
        """Get all invitations (request=False) for a user"""
        return (
            self.for_user(user)
            .filter(request=False)
            .select_related("organization")
            .order_by("-created_at")
        )

    def get_user_requests(self, user):
        """Get all requests (request=True) for a user"""
        return (
            self.for_user(user)
            .filter(request=True)
            .select_related("organization")
            .order_by("-created_at")
        )

    def get_org_invitations(self, organization):
        """Get all invitations (request=False) sent by an organization"""
        return (
            self.filter(organization=organization, request=False)
            .select_related("user")
            .order_by("-created_at")
        )

    def get_org_requests(self, organization):
        """Get all requests (request=True) received by an organization"""
        return (
            self.filter(organization=organization, request=True)
            .select_related("user")
            .order_by("-created_at")
        )


class OrganizationInvitationQuerySet(models.QuerySet):
    def pending(self):
        """Return pending invitations (neither accepted, rejected, nor withdrawn)"""
        return self.filter(accepted_at=None, rejected_at=None, withdrawn_at=None)

    def withdrawn(self):
        """Return withdrawn invitations"""
        return self.exclude(withdrawn_at=None)

    def accepted(self):
        """Return accepted invitations"""
        return self.exclude(accepted_at=None)

    def rejected(self):
        """Return rejected invitations"""
        return self.exclude(rejected_at=None)

    def invitations(self):
        """Return pending invitations (not requests)"""
        return self.pending().filter(request=False)

    def requests(self):
        """Return pending requests (not invitations)"""
        return self.pending().filter(request=True)

    def for_organization(self, organization):
        """Return invitations to or from the given organization"""
        return self.filter(
            Q(from_organization=organization) | Q(to_organization=organization)
        )


class ChargeQuerySet(models.QuerySet):
    def make_charge(
        self,
        organization,
        token,
        amount,
        fee_amount,
        description,
        metadata,
    ):
        """Make a charge on stripe and locally"""
        customer = organization.customer()
        if token:
            source = customer.add_source(token)
        else:
            source = customer.payment_method
            if source is None:
                raise ValueError("No payment method on file for this organization.")

        default_metadata = {
            "organization": organization.name,
            "organization id": str(organization.uuid),
            "fee amount": fee_amount,
            **metadata,
        }

        stripe_charge = (
            get_payment_provider()
            .get_charge_service()
            .create(
                amount=amount,
                currency="usd",
                customer=customer.stripe_customer,
                description=description,
                source=source,
                metadata=default_metadata,
                statement_descriptor_suffix=metadata.get("action", ""),
                idempotency_key=str(uuid4()),
            )
        )
        if token:
            get_payment_provider().get_customer_service().remove_source(source)

        # use get or create as there is a race condition from creating the charge on
        # stripe, to receiving the webhook and saving it to the database there,
        # and saving it here
        charge, _ = self.get_or_create(
            charge_id=stripe_charge.id,
            defaults={
                "amount": amount,
                "fee_amount": fee_amount,
                "organization": organization,
                "created_at": datetime.fromtimestamp(
                    stripe_charge.created, tz=get_current_timezone()
                ),
                "description": description,
                "metadata": default_metadata,
            },
        )
        return charge

    def confirm_payment_intent(
        self,
        payment_intent_id,
        organization,
        amount,
        fee_amount,
        description,
        metadata,
        save_card=False,
    ):
        """Create a local Charge after the client completes 3DS confirmation."""
        default_metadata = {
            "organization": organization.name,
            "organization id": str(organization.uuid),
            "fee amount": fee_amount,
            **metadata,
        }
        provider = get_payment_provider()
        stripe_charge, pm_id = provider.get_charge_service().confirm_payment_intent(
            payment_intent_id
        )
        if not save_card and pm_id:
            # Detach the temporary PM that was attached for this one-time charge
            provider.get_customer_service().remove_source(pm_id)

        charge, _ = self.get_or_create(
            charge_id=stripe_charge.id,
            defaults={
                "amount": amount,
                "fee_amount": fee_amount,
                "organization": organization,
                "created_at": datetime.fromtimestamp(
                    stripe_charge.created, tz=get_current_timezone()
                ),
                "description": description,
                "metadata": default_metadata,
            },
        )
        return charge


class SubscriptionItemQuerySet(models.QuerySet):
    @staticmethod
    def resolve_purchase(plan, nonprofit=False, interval=None, organization=None):
        """The `(plan, price)` a purchase of `plan` is recorded as.

        Annual and nonprofit are separate Plan rows today; both land on their
        canonical tier's price, as the migration lands existing lines.
        `interval` overrides the one the plan row implies.  A price staff have
        granted `organization` on the tier beats the nonprofit and list
        prices, and it is sold only at its deals' intervals.  `(plan, None)`
        when there is no price.
        """
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import PlanPrice, PriceGrant

        slug, plan_interval, label, code = resolve_target(plan.slug) or (
            plan.slug,
            "annual" if plan.annual else "monthly",
            "standard",
            "",
        )
        interval = interval or plan_interval
        if organization is not None:
            grants = PriceGrant.for_tier(organization, slug)
            if grants:
                grant = grants.get(interval)
                return (grant.price.plan, grant.price) if grant else (plan, None)
        if nonprofit and label == "standard":
            label = "nonprofit"
        price = (
            PlanPrice.objects.select_related("plan")
            .filter(
                plan__slug=slug,
                interval=interval,
                label=label,
                code=code,
                active=True,
            )
            .first()
        )
        if price is None:
            return plan, None
        return price.plan, price

    @staticmethod
    def granted_prices(plan, organization):
        """`{interval: price}` staff have granted `organization` on `plan`'s tier."""
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import PriceGrant

        target = resolve_target(plan.slug)
        grants = PriceGrant.for_tier(organization, target[0] if target else plan.slug)
        return {interval: grant.price for interval, grant in grants.items()}

    @staticmethod
    def plans_of_tier(plan):
        """Every plan row that holds the same tier as `plan`.

        The tier itself and each plan mapped to it, comped ones included: an
        organization holds a tier once, whatever its schedule, rate or comp.
        """
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import Plan

        tier = tier_of(plan.slug)
        slugs = {tier, plan.slug} | {
            slug for slug, _billing in LEGACY_PLAN_MAP if tier_of(slug) == tier
        }
        return set(Plan.objects.filter(slug__in=slugs))

    def paid_holders(self, plan, organizations):
        """The ids of `organizations` holding `plan`'s tier on a paid subscription."""
        return set(
            self.filter(
                plan__in=self.plans_of_tier(plan),
                subscription__organization__in=organizations,
            )
            .exclude(subscription__kind="free")
            .values_list("subscription__organization_id", flat=True)
        )

    def start(
        self,
        organization,
        plan,
        payment_method="card",
        quantity=None,
        nonprofit=False,
        interval=None,
    ):
        """Add a line for `plan` and make sure Stripe knows about it.

        A renewing paid plan joins the organization's live subscription of the
        same interval and collection method, a free plan joins its free one,
        and a one-off always starts its own.  Returns the line and its Stripe
        subscription, None when the subscription costs nothing.

        `quantity` None means one of the plan: one unit of a flat Price, or
        the minimum a legacy tiered Stripe Plan prices as its base.
        """
        # pylint: disable=too-many-locals
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import PriceGrant, Subscription

        canonical_plan, plan_price = self.resolve_purchase(
            plan, nonprofit, interval, organization
        )
        if plan_price is None:
            raise NotForSale(f"{plan} is not for sale: it has no price")
        # Before anything is saved: a plan's price is made on Stripe after
        # the plan commits, so a failure then leaves it without one.
        plan_price.ensure_stripe_price()
        if quantity is None:
            quantity = 1 if plan_price else plan.minimum_users
        if plan_price:
            # Not the tier's flag: an annual price is held under a monthly tier.
            interval = plan_price.interval
        else:
            interval = "annual" if plan.annual else "monthly"
        collection_method = (
            "send_invoice"
            if interval == "annual" and payment_method == "invoice"
            else "charge_automatically"
        )
        kind = Subscription.kind_for(canonical_plan, plan_price)
        if kind == "one_off":
            subscription = Subscription.objects.create(
                organization=organization,
                interval=interval,
                collection_method=collection_method,
                kind=kind,
            )
            created = True
        elif kind == "free":
            subscription, created = Subscription.objects.get_or_create(
                organization=organization,
                kind=kind,
                defaults={"interval": interval},
            )
        else:
            # A cancelling subscription is left to run out; this starts anew.
            subscription, created = Subscription.objects.get_or_create(
                organization=organization,
                interval=interval,
                collection_method=collection_method,
                kind=kind,
                cancelled=False,
            )
        # Inside the transaction on purpose: a Stripe failure must not leave
        # an organization holding a line nobody bills.
        with transaction.atomic():
            grant = PriceGrant.for_tier(organization, canonical_plan.slug).get(
                plan_price.interval
            )
            item = self.model.objects.create(
                subscription=subscription,
                plan=canonical_plan,
                plan_price=plan_price,
                quantity=quantity,
                granted_reason=grant.reason if grant else "",
                granted_by=grant.granted_by if grant else None,
                # A deal's end date only ever stops a free line.
                ends_on=grant.ends_on if grant and not plan_price.amount else None,
            )

            if created or not subscription.subscription_id:
                # Only a monthly plan renews on the billing day; anchored, an
                # annual plan or a one-off would bill a stub to the next one.
                anchored = kind == "renewing" and interval == "monthly"
                anchor = organization.billing_anchor if anchored else None
                stripe_subscription = subscription.start(
                    payment_method=payment_method,
                    anchor_day=anchor.day if anchor else None,
                )
            else:
                # The cached object was fetched before the line was added.
                stripe_subscription = subscription.stripe_modify()
                if stripe_subscription is not None:
                    subscription.settle_added_line(stripe_subscription)

        # `notify_started` gates on entitlement; gating on price here would
        # drop free signups that carry `organization`.
        item.notify_started()
        return item, stripe_subscription

    def paid(self):
        """Lines that cost something: the SQL form of `not is_free`."""
        return self.filter(plan_price__amount__gt=0)

    @staticmethod
    def joining_subscription(organization, plan_price, collection_method):
        """The live Stripe subscription `start` would add `plan_price` to, or None.

        None means `start` opens a new subscription on its own billing cycle.
        """
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import Subscription

        kind = Subscription.kind_for(plan_price.plan, plan_price)
        if kind != "renewing":
            return None
        return (
            Subscription.objects.filter(
                organization=organization,
                interval=plan_price.interval,
                collection_method=collection_method,
                kind=kind,
                cancelled=False,
            )
            .exclude(subscription_id="")
            .first()
        )

    def due_on_start(self, organization, plan_price):
        """What `start` charges a card for `plan_price` at once, in cents.

        Prorated when the line joins a live subscription or one anchored to
        the billing day.
        """
        # Lazy import to avoid a circular import (payment.py imports this module)
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import Subscription, _proration_for

        kind = Subscription.kind_for(plan_price.plan, plan_price)
        if kind == "free":
            return 0
        if kind != "renewing" or not plan_price.stripe_price_id:
            return plan_price.amount

        # Must pick the subscription `start` would.
        joining = self.joining_subscription(
            organization, plan_price, "charge_automatically"
        )
        anchor = None
        if (
            joining is None
            and plan_price.interval == "monthly"
            and organization.billing_anchor
        ):
            # Stripe's proration preview API requires a timestamp, not a
            # billing_cycle_anchor_config, so we convert the billing anchor
            # to a timestamp at the next billing day.
            anchor = int(
                next_billing_day(
                    organization.billing_anchor.day, timezone.now()
                ).timestamp()
            )
        if joining is None and anchor is None:
            return plan_price.amount

        customer_id = organization.customer().customer_id
        if not customer_id:
            return None
        try:
            preview = (
                get_payment_provider()
                .get_subscription_service()
                .preview_addition(
                    customer_id,
                    plan_price.stripe_price_id,
                    subscription_id=joining.subscription_id if joining else None,
                    anchor=anchor,
                )
            )
        except stripe.StripeError as exc:
            logger.warning("[SUBSCRIPTION-ITEM] Addition preview failed: %s", exc)
            return None
        lines = preview["lines"]["data"]
        # A live subscription's preview may carry its next period too.
        return sum(
            line["amount"] for line in lines if joining is None or _proration_for(line)
        )

    def sunlight_active_count(self):
        """Count active Sunlight subscriptions across all tiers"""
        return self.filter(
            plan__service__slug=SUNLIGHT_SERVICE_SLUG, plan__wix=True
        ).count()


class InvoiceQuerySet(models.QuerySet):
    def overdue(self, grace_period_days):
        """Get invoices that are past their due date plus grace period"""
        cutoff_date = timezone.now().date() - timedelta(days=grace_period_days)
        return self.filter(status="open", due_date__lte=cutoff_date)
