# Django
from django.db import models, transaction
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

# Standard Library
import logging
import sys
import uuid
from datetime import datetime, timezone as dt_timezone
from functools import cached_property

# Third Party
import stripe
from autoslug import AutoSlugField
from sorl.thumbnail import ImageField

# Squarelet
from squarelet.core.fields import AutoCreatedField, AutoLastModifiedField
from squarelet.core.mixins import AvatarMixin
from squarelet.core.utils import file_path, mailchimp_journey
from squarelet.oidc.middleware import send_cache_invalidations
from squarelet.organizations.choices import (
    COUNTRY_CHOICES,
    STATE_CHOICES,
    ChangeLogReason,
)
from squarelet.organizations.models.invitation import Invitation
from squarelet.organizations.models.membership import Membership
from squarelet.organizations.models.payment import (
    Charge,
    ReceiptEmail,
    consolidate_plan_benefits,
)
from squarelet.organizations.payments.exceptions import SubscriptionError
from squarelet.organizations.payments.factory import get_payment_provider
from squarelet.organizations.querysets import OrganizationQuerySet

logger = logging.getLogger(__name__)

# pylint:disable=too-many-positional-arguments,too-many-lines


def organization_file_path(instance, filename):
    return file_path("org_avatars", instance, filename)


class Organization(AvatarMixin, models.Model):
    """Organizations allow collaboration and resource sharing"""

    # pylint: disable=too-many-public-methods

    objects = OrganizationQuerySet.as_manager()

    uuid = models.UUIDField(
        _("UUID"),
        default=uuid.uuid4,
        editable=False,
        unique=True,
        help_text=_("Uniquely identify the organization across services"),
    )

    name = models.CharField(
        _("name"), max_length=255, help_text=_("The name of the organization")
    )
    slug = AutoSlugField(
        _("slug"),
        populate_from="name",
        unique=True,
        help_text=_("A unique slug for use in URLs"),
    )
    created_at = AutoCreatedField(
        _("created at"), help_text=_("When this organization was created")
    )
    updated_at = AutoLastModifiedField(
        _("updated at"), help_text=_("When this organization was last updated")
    )

    avatar = ImageField(
        _("avatar"),
        upload_to=organization_file_path,
        blank=True,
        help_text=_("An image to represent the organization"),
    )

    about = models.TextField(
        _("about"), blank=True, help_text="A short description of this organization"
    )

    users = models.ManyToManyField(
        verbose_name=_("users"),
        to="users.User",
        through="organizations.Membership",
        related_name="organizations",
        help_text=_("The users in this organization"),
    )

    subtypes = models.ManyToManyField(
        verbose_name=_("subtypes"),
        to="organizations.OrganizationSubtype",
        related_name="organizations",
        help_text=_("The subtypes of this organization"),
        blank=True,
    )

    # parent/child relationships
    members = models.ManyToManyField(
        verbose_name=_("members"),
        to="self",
        related_name="groups",
        help_text=_(
            "Organizations which are members of this organization "
            "(useful for trade associations or other member groups)"
        ),
        limit_choices_to={"individual": False},
        blank=True,
        symmetrical=False,
    )
    parent = models.ForeignKey(
        verbose_name=_("parent"),
        to="self",
        on_delete=models.PROTECT,
        related_name="children",
        help_text=_("The parent organization"),
        limit_choices_to={"individual": False},
        blank=True,
        null=True,
    )

    wikidata_id = models.CharField(
        _("wikidata id"),
        max_length=255,
        blank=True,
        help_text=_("The wikidata identifier"),
    )

    # location
    city = models.CharField(
        _("city"),
        max_length=100,
        blank=True,
    )
    state = models.CharField(
        _("state"),
        max_length=2,
        blank=True,
        choices=STATE_CHOICES,
    )
    country = models.CharField(
        _("country"),
        max_length=2,
        blank=True,
        choices=COUNTRY_CHOICES,
    )

    # originally for the Election Resources hub, now keeping for posterity
    hub_eligible = models.BooleanField(
        _("hub eligible"),
        blank=True,
        default=False,
        help_text=_(
            "This org and its members and children may access the resource hub"
        ),
    )

    @property
    def subscription_items(self):
        """Every subscription line belonging to this organization.

        A queryset, not a related manager: reads behave the same, but
        creating an item needs a parent subscription - use
        `add_subscription()`.  Does not participate in `prefetch_related`;
        prefetch `subscriptions__items` and walk that instead.
        """
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import SubscriptionItem

        return SubscriptionItem.objects.filter(subscription__organization=self)

    def get_plans(self):
        """Plans this organization is subscribed to.

        Callers that need this for many organizations want `prefetched_plans()`;
        this must return a queryset, because callers filter and slice it.
        """
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import Plan

        return Plan.objects.filter(subscriptions__organization=self).distinct()

    def prefetched_plans(self):
        """The distinct plans on this organization's subscriptions.

        Companion to `get_plans()` for callers looping over organizations.
        `get_plans()` builds a fresh queryset every call, so a
        `subscriptions__plans` prefetch cannot be used by it - the prefetch
        is paid for and then ignored, and the query it was meant to save
        still runs, once per organization.  This walks the prefetch.

        Returns a list rather than a queryset, because there is no queryset
        to return.  Correct without a prefetch too, just not cheaper.
        """
        plans = {}
        for subscription in self.subscriptions.all():
            for plan in subscription.plans.all():
                plans.setdefault(plan.pk, plan)
        return list(plans.values())

    # Every user has an individual organization
    # created when creating an account. Its UUID
    # is used to identify the user across services.
    individual = models.BooleanField(
        _("individual organization"),
        default=False,
        help_text=_("This organization is solely for the use of one user"),
    )
    hidden = models.BooleanField(
        _("hidden"),
        default=True,
        help_text=_(
            "Individual accounts are hidden until the user has verified their "
            "email, made a payment, or been verified by association. Hidden "
            "accounts do not appear in search results."
        ),
    )
    private = models.BooleanField(
        _("private organization"),
        default=False,
        help_text=_(
            "This organization's information and membership is not made public"
        ),
    )
    verified_journalist = models.BooleanField(
        _("verified journalist"),
        default=False,
        help_text=_("This organization is a verified journalistic organization"),
    )

    # Book keeping
    max_users = models.IntegerField(
        _("resource blocks"),
        default=5,
        help_text=_("The number of resource blocks this organization receives monthly"),
    )

    payment_failed = models.BooleanField(
        _("payment failed"),
        default=False,
        help_text=_(
            "A payment for this organization has failed - they should update their "
            "payment information"
        ),
    )

    merged = models.ForeignKey(
        verbose_name=_("merged into"),
        to="self",
        on_delete=models.PROTECT,
        related_name="+",
        help_text=_("The organization this organization was merged in to"),
        blank=True,
        null=True,
    )
    merged_at = models.DateTimeField(
        _("merged at"),
        blank=True,
        null=True,
        help_text=_("When this organization was merged"),
    )
    merged_by = models.ForeignKey(
        verbose_name=_("merged by"),
        to="users.User",
        on_delete=models.PROTECT,
        related_name="+",
        blank=True,
        null=True,
    )

    # TODO: Remove default avatar
    default_avatar = static("images/avatars/organization.png")

    update_on = models.DateField(
        _("date update"),
        null=True,
        blank=True,
        help_text=_(
            "Anchor date for monthly resource refreshes across all subscriptions"
        ),
    )

    billing_anchor = models.DateField(
        _("billing anchor"),
        null=True,
        blank=True,
        help_text=_(
            "Stable Stripe billing_cycle_anchor for new subscriptions. "
            "Set from first subscription period_end. Does not advance monthly."
        ),
    )

    allow_auto_join = models.BooleanField(
        default=False,
        help_text=(
            "Allow users to join automatically if one "
            "of their verified emails matches the email domain for this organization."
        ),
    )

    collective_enabled = models.BooleanField(
        _("collective enabled"),
        default=False,
        help_text=_(
            "Enable this organization to participate in the collective feature as a "
            "parent or membership group. Only staff can enable this via admin."
        ),
    )

    share_resources = models.BooleanField(
        _("share resources"),
        default=True,
        help_text=_(
            "Share resources (subscriptions, credits) with all children and member "
            "organizations. Global toggle that applies to all relationships."
        ),
    )

    nonprofit = models.BooleanField(
        _("non-profit"),
        default=False,
        help_text=_("This organization is eligible for non-profit plan pricing."),
    )

    client_stats = models.JSONField(
        _("client stats"),
        default=dict,
        blank=True,
        help_text=_("Stats synced nightly from client services, keyed by client name"),
    )

    class Meta:
        ordering = ("slug",)
        permissions = (
            ("merge_organization", "Can merge organizations"),
            ("can_manage_members", "Can manage organization members"),
            ("can_view_members", "Can view organization members"),
            ("can_review_profile_changes", "Can review profile change requests"),
            ("can_view_subscription", "Can view organization subscription"),
            ("can_edit_subscription", "Can edit organization subscription"),
            ("can_view_charge", "Can view charge receipts"),
            ("can_manage_domains", "Can manage organization email domains"),
            ("can_manage_member_orgs", "Can manage member organizations"),
            ("can_manage_groups", "Can manage group memberships"),
        )

    def __str__(self):
        if self.individual:
            return f"{self.name} (Individual)"
        else:
            return self.name

    def save(self, *args, **kwargs):
        # Importing here to avoid a dependency loop
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.tasks import sync_wix_for_group_member

        # Track if share_resources is being toggled ON
        share_resources_toggled_on = False
        if self.pk:
            try:
                old_instance = Organization.objects.get(pk=self.pk)
                if self.share_resources and not old_instance.share_resources:
                    share_resources_toggled_on = True
            except Organization.DoesNotExist:
                pass

        with transaction.atomic():
            super().save(*args, **kwargs)
            transaction.on_commit(
                lambda: send_cache_invalidations("organization", self.uuid)
            )

            # If share_resources was toggled ON, sync all wix-enabled plans to members
            if share_resources_toggled_on and self.collective_enabled:
                wix_plan_pks = list(
                    self.get_plans().filter(wix=True).values_list("pk", flat=True)
                )
                if wix_plan_pks:
                    org_pk = self.pk
                    member_pks = list(self.members.values_list("pk", flat=True))
                    child_pks = list(self.children.values_list("pk", flat=True))

                    def trigger_syncs():
                        for plan_pk in wix_plan_pks:
                            for member_pk in member_pks:
                                sync_wix_for_group_member.delay(
                                    member_pk, org_pk, plan_pk
                                )
                            for child_pk in child_pks:
                                sync_wix_for_group_member.delay(
                                    child_pk, org_pk, plan_pk
                                )

                    transaction.on_commit(trigger_syncs)

    def get_absolute_url(self):
        """The url for this object"""
        if self.individual:
            # individual orgs do not have a detail page, use the user's page
            return self.user.get_absolute_url()
        else:
            return reverse("organizations:detail", kwargs={"slug": self.slug})

    @property
    def email(self):
        """Get an email for this organization"""
        if self.individual:
            return self.user.email

        try:
            return self.receipt_email.email
        except ReceiptEmail.DoesNotExist:
            pass

        # Fall back to the first admin's email (ordered by membership
        # creation date so the result is deterministic)
        admin = (
            self.users.filter(memberships__admin=True)
            .order_by("memberships__created_at")
            .first()
        )
        if admin:
            return admin.email

        return None

    @property
    def user_full_name(self):
        """Get a name for this organization"""
        if self.individual:
            return self.user.name

        user = self.users.filter(memberships__admin=True).first()
        if user:
            return user.name

        return ""

    # User Management
    def has_admin(self, user):
        """Is the given user an admin of this organization"""
        return self.users.filter(pk=user.pk, memberships__admin=True).exists()

    def has_sole_admin(self, user):
        """Is the given user the only admin of this organization?"""
        admin_count = self.users.filter(memberships__admin=True).count()
        return self.has_admin(user) and admin_count == 1

    def has_member(self, user):
        """Is the user a member?"""
        return self.users.filter(pk=user.pk).exists()

    def user_count(self):
        """Count the number of users, including pending invitations"""
        return self.users.count() + self.invitations.get_pending_invitations().count()

    def add_creator(self, user):
        """Add user as the creator of the organization"""
        # add creator to the organization as an admin by default
        self.memberships.create(user=user, admin=True)
        # set the creator's email as the billing email by default
        # Skip Stripe sync here — the email will be picked up
        # when the Stripe customer is created
        if user.email:
            ReceiptEmail.objects.update_or_create(
                organization=self,
                defaults={"email": user.email, "failed": False},
            )

    @cached_property
    def reference_name(self):
        if self.individual:
            return _("Your account")
        return self.name

    # Payment Management

    def customer(self):
        """Retrieve the customer from Stripe or create one if it doesn't exist"""
        customer, _ = self.customers.get_or_create()
        return customer

    def save_card(self, token, user):
        self.payment_failed = False
        self.save()
        self.customer().save_card(token)
        send_cache_invalidations("organization", self.uuid)

        self.change_logs.create(
            user=user,
            reason=ChangeLogReason.credit_card,
            credit_card=self.customer().payment_method_display,
            to_max_users=self.max_users,
        )

    def remove_payment_method(self):
        self.customer().remove_payment_method()
        send_cache_invalidations("organization", self.uuid)

    def member_users(self, request=None):
        """Get all member users for this organization.

        Args:
            request: Optional request object. If provided and the user is authenticated,
                    the current user will be moved to the front of the list.

        Returns:
            List of users sorted by admin status, then username, with the current
            user at the front if request is provided.
        """

        org_memberships = Membership.objects.filter(organization=self)
        users_list = list(
            # We need to filter by organization to avoid
            # duplicate results from other memberships
            self.users.filter(memberships__organization=self)
            # Prefetch memberships for this organization only to preserve
            # the membership.admin attribute needed for displaying badges
            .prefetch_related(
                models.Prefetch(
                    "memberships",
                    queryset=org_memberships,
                    to_attr="org_membership_list",
                )
            )
            .order_by("-memberships__admin", "username")
            .distinct()
        )
        # Move current user to the front if they're in the list
        if request and request.user.is_authenticated:
            for i, user in enumerate(users_list):
                if user.id == request.user.id:
                    users_list.insert(0, users_list.pop(i))
                    break
        return users_list

    @transaction.atomic
    def add_subscription(  # pylint: disable=too-many-positional-arguments
        self,
        plan,
        max_users,
        user,
        token=None,
        payment_method=None,
        nonprofit=False,
        interval=None,
    ):
        """Add a new subscription to a plan, at `interval` if given.

        Raises SubscriptionError if the org already pays for this plan's tier,
        cancelled or not.  A cancelled line still occupies it: `unique_together`
        is (subscription, plan), so a second line for the same plan on the
        same subscription cannot exist.  Reviving one is `uncancel`'s job,
        reached through Resubscribe.  A free line holding the tier, such as a
        comp, is replaced by the paid one.
        """
        # Lock this org row to serialize concurrent subscription attempts
        # (e.g. double form submit), preventing a race between the exists()
        # check and the INSERT.
        Organization.objects.select_for_update().filter(pk=self.pk).get()

        held = self.line_holding(plan)
        if held is not None and (
            held.subscription.kind != "free"
            # A comp it was granted would only be bought again.
            or held.plan_price
            == self.subscription_items.resolve_purchase(
                plan, nonprofit, interval, self
            )[1]
        ):
            raise SubscriptionError(
                f"Organization already has an active subscription to {plan}"
            )

        is_first = not self.subscription_items.exists()

        payment_method = self._resolve_payment_method(payment_method, token)

        if token:
            self.save_card(token, user)

        customer = self.customer().stripe_customer
        if not customer.email:
            customer.email = self.email
            customer.save()

        # update_on must be None when start() is called so the first subscription
        # receives no billing_cycle_anchor (Stripe sets its own anchor). Only after
        # the subscription exists do we record the anchor for subsequent subscriptions
        # to align to.
        # `max_users` None lets `start` decide what one of the plan is.
        item, stripe_subscription = self.subscription_items.start(
            organization=self,
            plan=plan,
            payment_method=payment_method,
            quantity=max_users,
            nonprofit=nonprofit,
            interval=interval,
        )

        if is_first and stripe_subscription:
            period_end = (
                get_payment_provider()
                .get_subscription_service()
                .get_current_period_end(stripe_subscription)
            )
            anchor_date = datetime.fromtimestamp(
                period_end,
                tz=dt_timezone.utc,
            ).date()
            self.update_on = anchor_date
            self.billing_anchor = anchor_date
            self.save(update_fields=["update_on", "billing_anchor"])

        if held is not None:
            # Free, so it comes off now with no credit to give.
            held.cancel()

        self.change_logs.create(
            user=user,
            reason=ChangeLogReason.updated,
            from_plan=held.plan if held else None,
            to_plan=item.plan,
            to_max_users=item.quantity,
        )

        if held is not None and held.plan.wix and not item.plan.wix:
            self._dispatch_wix_unsync(held.plan)
        if item.plan.wix:
            self._dispatch_wix_sync(item.plan)

    def _resolve_payment_method(self, payment_method, token):
        """Normalize the payment_method value for a subscription."""
        if payment_method is None:
            if token:
                return "card"
            customer = self.customer()
            if customer.card:
                return "card"
            if customer.payment_details is not None:
                return "us_bank_account"
            return "invoice"
        if payment_method in ("new-card", "existing-card"):
            return "card"
        return payment_method

    def _dispatch_wix_sync(self, plan):
        """Dispatch Wix sync tasks for this org's users and, if this org is a
        resource-sharing group, its member/child orgs."""
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.tasks import sync_wix, sync_wix_for_group_member

        for wix_user in self.users.all():
            sync_wix.delay(self.pk, plan.pk, wix_user.pk)
        if self.collective_enabled and self.share_resources:
            for member_org in self.members.all():
                sync_wix_for_group_member.delay(member_org.pk, self.pk, plan.pk)
            for child_org in self.children.all():
                sync_wix_for_group_member.delay(child_org.pk, self.pk, plan.pk)

    def remove_subscription(self, plan_or_subscription, user=None, proration_date=None):
        """Stop the given plan or SubscriptionItem.  Returns True if it came off now."""
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.models.payment import SubscriptionItem as Sub

        if isinstance(plan_or_subscription, Sub):
            sub = plan_or_subscription
        else:
            sub = self.subscription_items.get(plan=plan_or_subscription)

        wix_unsync_plan = sub.plan if sub.plan and sub.plan.wix else None

        self.change_logs.create(
            user=user,
            reason=ChangeLogReason.updated,
            from_plan=sub.plan,
            from_max_users=self.max_users,
            to_max_users=self.max_users,
        )
        removed = sub.cancel(proration_date)
        if removed:
            # Its entitlements are gone now; the other apps must hear about it.
            transaction.on_commit(
                lambda: send_cache_invalidations("organization", self.uuid)
            )

        if wix_unsync_plan:
            self._dispatch_wix_unsync(wix_unsync_plan)
        return removed

    def end_subscription(self, subscription, user=None):
        """Cancel every plan on `subscription` at period end.

        Logged and unsynced per plan, as `remove_subscription` does for one.
        """
        plans = [line.plan for line in subscription.items.select_related("plan")]
        for plan in plans:
            self.change_logs.create(
                user=user,
                reason=ChangeLogReason.updated,
                from_plan=plan,
                from_max_users=self.max_users,
                to_max_users=self.max_users,
            )
        subscription.cancel()
        for plan in plans:
            if plan.wix:
                self._dispatch_wix_unsync(plan)
        return plans

    @transaction.atomic
    def extend_subscription(self, subscription, user=None):
        """Run a one-time purchase for one more term, logged per plan.

        Returns the new end date.
        """
        for line in subscription.items.select_related("plan"):
            self.change_logs.create(
                user=user,
                reason=ChangeLogReason.updated,
                from_plan=line.plan,
                from_max_users=line.quantity,
                to_plan=line.plan,
                to_max_users=line.quantity,
            )
        return subscription.extend()

    def modify_subscription(self, old_plan, new_plan, user, quantity=None):
        """Upgrade or downgrade from `old_plan` to `new_plan`, in place.

        For a move to a strict superset or subset of the plan held, such as
        Pro to a bundle containing it, or a new `quantity` of a pack (the same
        plan in and out): the customer holds one at a time and Stripe
        prorates the difference.  Anything else is an add plus a remove.
        Deciding which a change is falls to the caller.  `quantity` None keeps
        the line's.
        """
        sub = self.line_holding(old_plan)
        if sub is None:
            raise ValueError(
                f"Organization does not have an active subscription to {old_plan}"
            )

        from_plan, from_quantity = sub.plan, sub.quantity
        sub.modify(new_plan, quantity)
        self.change_logs.create(
            user=user,
            reason=ChangeLogReason.updated,
            from_plan=from_plan,
            from_max_users=from_quantity,
            to_plan=sub.plan,
            to_max_users=sub.quantity,
        )

    def _dispatch_wix_unsync(self, plan):
        """Dispatch Wix unsync tasks for this org's users and, if this org is a
        resource-sharing group, its member/child orgs.

        Tasks are deferred until after the current transaction commits so that
        workers see the post-change state when computing which labels a user
        still qualifies for.
        """
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.organizations.tasks import (
            unsync_wix,
            unsync_wix_for_group_member,
        )

        org_pk, plan_pk = self.pk, plan.pk
        user_pks = list(self.users.values_list("pk", flat=True))
        member_pks = child_pks = []
        if self.collective_enabled and self.share_resources:
            member_pks = list(self.members.values_list("pk", flat=True))
            child_pks = list(self.children.values_list("pk", flat=True))

        def _dispatch():
            for user_pk in user_pks:
                unsync_wix.delay(org_pk, plan_pk, user_pk)
            for member_pk in member_pks:
                unsync_wix_for_group_member.delay(member_pk, org_pk, plan_pk)
            for child_pk in child_pks:
                unsync_wix_for_group_member.delay(child_pk, org_pk, plan_pk)

        transaction.on_commit(_dispatch)

    def subscription_cancelled(self, subscription):
        """The subscription was cancelled due to payment failure

        Every line on `subscription` goes with it - they all bill on the one
        invoice that failed.
        """
        if subscription is None:
            logger.error(
                "subscription_cancelled called with no subscription for "
                "organization %s — aborting to avoid cancelling unrelated subscription",
                self.uuid,
            )
            return

        # One log entry per line, since each names its own plan
        cancelled_plans = [
            item.plan for item in subscription.items.select_related("plan") if item.plan
        ]
        for plan in cancelled_plans:
            self.change_logs.create(
                reason=ChangeLogReason.failed,
                from_plan=plan,
                from_max_users=self.max_users,
                to_max_users=self.max_users,
            )

        # Capture the plans before the delete cascades the lines away
        wix_plans = [plan for plan in cancelled_plans if plan.wix]

        # Cancel subscription in Stripe if it exists
        if subscription.subscription_id:
            try:
                stripe_sub = subscription.stripe_subscription
                if stripe_sub:
                    stripe_sub.delete()
                    logger.info(
                        "Cancelled Stripe subscription %s for organization %s",
                        subscription.subscription_id,
                        self.uuid,
                    )
                else:
                    logger.warning(
                        "Stripe subscription %s not found for organization %s",
                        subscription.subscription_id,
                        self.uuid,
                    )
            except stripe.StripeError as exc:
                logger.error(
                    "Failed to cancel Stripe subscription %s for organization %s: %s",
                    subscription.subscription_id,
                    self.uuid,
                    exc,
                    exc_info=sys.exc_info(),
                )

        # Delete local subscription record
        subscription.delete()

        # Remove Wix labels now that subscription is gone
        for plan in wix_plans:
            self._dispatch_wix_unsync(plan)

    def has_active_subscription(self, plan=None):
        """Check if the organization has an active subscription"""
        if plan is not None:
            return self.line_holding(plan) is not None
        return self.subscription_items.exists()

    def line_holding(self, plan):
        """The line holding this plan's tier, if any.

        The tier itself or any plan that maps to it, comped included.
        """
        return self.subscription_items.filter(
            plan__in=self.subscription_items.plans_of_tier(plan)
        ).first()

    def charge(
        self,
        amount,
        description,
        user,
        fee_amount=0,
        token=None,
        save_card=False,
        metadata=None,
    ):
        """Charge the organization and optionally save their credit card"""
        if save_card:
            self.save_card(token, user)
            token = None
        if metadata is None:
            metadata = {}
        charge = Charge.objects.make_charge(
            self, token, amount, fee_amount, description, metadata
        )
        return charge

    def set_billing_email(self, email):
        """Set the billing email, clearing any previous failure."""
        if email:
            ReceiptEmail.objects.update_or_create(
                organization=self,
                defaults={"email": email, "failed": False},
            )
        else:
            ReceiptEmail.objects.filter(organization=self).delete()
        # Sync to Stripe so receipts go to this address
        if self.customers.exists():
            customer = self.customer()
            if customer.customer_id:
                provider = get_payment_provider()
                provider.get_customer_service().modify(
                    customer.customer_id,
                    email=email or None,
                )

    def subscribe(self):
        """
        When an organization is first verified, subscribe all previous unverified
        members to the DocumentCloud onboarding journey via MailChimp
        """
        # pylint: disable=import-outside-toplevel
        # Squarelet
        from squarelet.users.models import User

        users = User.objects.filter(organizations=self).exclude(
            organizations__verified_journalist=True
        )
        subscribe_emails = [u.email for u in users]
        for email in subscribe_emails:
            mailchimp_journey(email, "verified")

    def is_hub_eligible(self):
        return bool(
            self.hub_eligible
            or self.groups.filter(hub_eligible=True).exists()
            or (self.parent and self.parent.is_hub_eligible)
        )

    # Organization Collective Methods

    def get_effective_verification(self):
        """
        Check if this org is verified, either directly or through inheritance.

        Returns True if:
        - Org has verified_journalist=True, OR
        - Any group the org belongs to is verified (automatic inheritance), OR
        - Org's parent is verified (recursive)
        """
        # Direct verification
        if self.verified_journalist:
            return True

        # Check membership groups (automatic inheritance)
        if self.groups.filter(verified_journalist=True).exists():
            return True

        # Check parent (recursive)
        if self.parent:
            return self.parent.get_effective_verification()

        return False

    def can_invite_org_members(self, user):
        """
        Check if the given user can invite orgs to be members of this org.
        User must be an admin, org must have collective enabled, and org cannot be
        individual.
        """
        return not self.individual and self.collective_enabled and self.has_admin(user)

    def get_wix_plans_from_groups(self):
        """
        Get Wix plans from groups this organization belongs to that share resources.

        Returns a list of (group, plan) tuples for groups/parents that:
        - Have share_resources=True
        - Have a plan with plan.wix=True
        """
        wix_plans = []

        # Filtered in Python so a prefetch can serve it; a fresh queryset
        # cannot, and this recurses up the whole hierarchy.
        for group in self.groups.filter(share_resources=True).prefetch_related(
            "subscriptions__plans"
        ):
            for plan in group.prefetched_plans():
                if plan.wix:
                    wix_plans.append((group, plan))

        # Check parent hierarchy (recursive)
        if self.parent and self.parent.share_resources:
            for plan in self.parent.prefetched_plans():
                if plan.wix:
                    wix_plans.append((self.parent, plan))
            # Also get parent's groups recursively
            wix_plans.extend(self.parent.get_wix_plans_from_groups())

        return wix_plans

    def get_inherited_plans(self, _seen=None):
        """
        Return [(source_org, plan), ...] for plans inherited from membership groups
        or parent orgs that have share_resources=True.

        Unlike get_wix_plans_from_groups, this is not filtered to Wix plans -- any
        paid plan from a sharing source is included.
        """
        # Set up variables for recursive traversal
        if _seen is None:
            _seen = set()
        inherited = []

        def _add(source):
            if source.pk in _seen:
                return
            _seen.add(source.pk)
            # `get_plans` builds a fresh queryset that cannot read the prefetch.
            for plan in source.prefetched_plans():
                if not plan.free:
                    inherited.append((source, plan))

        # Membership groups that share resources
        for group in self.groups.filter(share_resources=True).prefetch_related(
            "subscriptions__plans"
        ):
            _add(group)

        # Parent hierarchy (recursive)
        if self.parent and self.parent.share_resources:
            _add(self.parent)
            inherited.extend(self.parent.get_inherited_plans(_seen))

        return inherited

    def has_member_by_email(self, email):
        """Check if a user with an email is already a member of the organization."""
        return Membership.objects.filter(
            organization=self, user__email__iexact=email
        ).exists()

    def get_existing_open_invite(self, email):
        """Retrieve an open invitation (if any) for the given email."""
        return Invitation.objects.filter(
            organization=self,
            email__iexact=email,
            accepted_at__isnull=True,
            rejected_at__isnull=True,
            withdrawn_at__isnull=True,
            request=False,
        ).first()

    def has_member_org(self, org):
        """Is the org a member?"""
        return self.members.filter(pk=org.pk).exists()

    @transaction.atomic
    def merge(self, org, user):
        """Merge another organization into this one"""

        if org.subscription_items.exists():
            raise ValueError(f"{org} has active subscriptions and may not be merged")
        if org.merged is not None:
            raise ValueError(
                f"{org} has already been merged, and may not be merged again"
            )
        if self.merged is not None:
            raise ValueError(
                f"{self} has already been merged, and may not be merged again"
            )
        if org.individual:
            raise ValueError(
                f"{org} is an individual organization and may not be merged"
            )
        if self.individual:
            raise ValueError(
                f"{self} is an individual organization and may not be merged"
            )

        org.charges.update(organization=self)

        org.memberships.exclude(user__in=self.users.all()).update(organization=self)
        org.memberships.all().delete()

        org.invitations.exclude(user__in=self.invitations.values("user")).update(
            organization=self
        )
        org.invitations.all().delete()

        org.outgoing_org_invitations.update(from_organization=self)
        org.incoming_org_invitations.update(to_organization=self)

        # Keep the merged org's billing email if we don't have one
        has_own = ReceiptEmail.objects.filter(organization=self).exists()
        if not has_own:
            ReceiptEmail.objects.filter(organization=org).update(organization=self)
        else:
            ReceiptEmail.objects.filter(organization=org).delete()

        org.urls.exclude(url__in=self.urls.values("url")).update(organization=self)
        org.urls.all().delete()

        org.domains.exclude(domain__in=self.domains.values("domain")).update(
            organization=self
        )
        org.domains.all().delete()

        # A deal this org already has on the plan and interval stands.
        held = set(
            self.price_grants.values_list("plan_price__plan", "plan_price__interval")
        )
        for grant in org.price_grants.select_related("plan_price"):
            if (grant.plan_price.plan_id, grant.plan_price.interval) in held:
                grant.delete()
            else:
                grant.organization = self
                grant.save(update_fields=["organization"])

        # only take other orgs parent if we do not have one
        if self.parent is None:
            self.parent = org.parent

        m2m_relations = [
            "private_plans",
            "children",
            "groups",
            "members",
            "subtypes",
            "entitlement_grants",
        ]
        for m2m in m2m_relations:
            getattr(self, m2m).add(*getattr(org, m2m).all())
            getattr(org, m2m).clear()

        org.merged = self
        org.merged_at = timezone.now()
        org.merged_by = user
        org.private = True

        org.save()
        self.save()


def consolidate_inherited_benefits(inherited_plans):
    """Consolidate ``[(source_org, plan), ...]`` for display.

    Returns ``(orgs, benefits)``: a deduplicated, order-preserving list of the
    source organizations and the deduplicated union of their plans' effective
    benefits. Used to render a single inherited benefits card instead of one
    card per inherited plan.

    Benefits are consolidated by :func:`consolidate_plan_benefits`, the same way
    a subject's own plans are, so two plans that each grant 50 requests produce a
    single benefit reading 100 rather than two identical entries.
    """
    orgs = []
    plans = []
    for org, plan in inherited_plans:
        if org not in orgs:
            orgs.append(org)
        plans.append(plan)
    return orgs, consolidate_plan_benefits(plans)
