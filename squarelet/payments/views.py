# Django
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.core.signing import BadSignature, TimestampSigner
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.http import urlencode
from django.utils.timezone import localtime
from django.utils.translation import gettext_lazy as _
from django.views.generic import (
    DetailView,
    ListView,
    RedirectView,
    TemplateView,
    UpdateView,
    View,
)

# Standard Library
import logging
import sys
import time

# Third Party
import stripe
from allauth.account.adapter import get_adapter

# Squarelet
from squarelet.core.mixins import AdminLinkMixin
from squarelet.core.utils import format_stripe_error, new_action
from squarelet.organizations.models import Charge, Organization, Plan, PlanPrice
from squarelet.organizations.models.payment import ReceiptEmail, SubscriptionItem
from squarelet.organizations.payments.base import PaymentActionRequired
from squarelet.organizations.payments.exceptions import NotForSale, SubscriptionError
from squarelet.organizations.plan_mapping import resolve_target, tier_of
from squarelet.organizations.tasks import add_to_waitlist
from squarelet.payments.forms import (
    CancelSubscriptionForm,
    CardForm,
    UpdateReceiptEmailForm,
)

# pylint: disable=too-many-lines

logger = logging.getLogger(__name__)


def legacy_alias_url(plan, query):
    """Where an old entry row's page now lives, or None.

    Rows like `sunlight-essential-annual` are their tier at an interval, and
    the Sunlight site links to their old URLs.  A negotiated (`code`) row
    keeps its own page, for the organizations it names.
    """
    target = resolve_target(plan.slug)
    if target is None:
        return None
    slug, _interval, _label, code = target
    if code or slug == plan.slug:
        return None
    canonical = Plan.objects.filter(slug=slug).first()
    if canonical is None:
        return None
    url = canonical.get_absolute_url()
    return f"{url}?{query.urlencode()}" if query else url


def protect_private_plan(plan, user):
    """404 a private plan to anyone who doesn't administer an organization it
    is offered to or held by. Enterprise pages stay open: they sell by contact.
    """
    if plan.public or plan.is_enterprise:
        return
    if not user.is_authenticated:
        raise Http404("Plan not found")
    offered = (
        Organization.objects.filter(memberships__user=user, memberships__admin=True)
        .filter(Q(private_plans=plan) | Q(subscriptions__plans=plan))
        .exists()
    )
    if not offered:
        raise Http404("Plan not found")


class PlanDetailView(AdminLinkMixin, DetailView):
    """A plan's benefits and prices, and the accounts the user may buy it for.

    Redirects to checkout when exactly one account of the user's may buy it.
    """

    model = Plan
    template_name = "payments/plan_detail.html"

    def dispatch(self, request, *args, **kwargs):
        plan = get_object_or_404(Plan, pk=kwargs["pk"])
        alias = legacy_alias_url(plan, request.GET)
        # Reads only: a POST is answered below, not silently turned into a GET.
        if alias is not None and request.method in ("GET", "HEAD"):
            return redirect(alias, permanent=True)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return Plan.objects.not_archived()

    def get_object(self, queryset=None):
        plan = super().get_object(queryset)
        protect_private_plan(plan, self.request.user)
        return plan

    def post(self, request, *args, **kwargs):
        # The old plan page took purchases here, and an open tab still posts.
        messages.info(
            request,
            _(
                "This page has changed since you opened it, and nothing was "
                "charged. Please choose your plan again."
            ),
        )
        return redirect(request.get_full_path())

    def with_query(self, url):
        """`url` carrying this request's query, so `purchase_redirect` survives."""
        query = self.request.META.get("QUERY_STRING")
        return f"{url}?{query}" if query else url

    def get_accounts(self, plan):
        """`{organization, checkout_url, manage_url, held}` for each account of
        the user's that may buy `plan`, those not yet subscribed first."""
        user = self.request.user
        if not user.is_authenticated or plan.is_enterprise:
            return []
        urls = plan.checkout_urls(user)
        held = SubscriptionItem.objects.paid_holders(
            plan, [organization for organization, _url in urls]
        )
        accounts = [
            {
                "organization": organization,
                "checkout_url": self.with_query(url),
                "manage_url": reverse(
                    "organizations:subscriptions",
                    kwargs={"slug": organization.slug},
                ),
                "held": organization.pk in held,
            }
            for organization, url in urls
        ]
        return sorted(accounts, key=lambda account: account["held"])

    def get_prices(self, plan, nonprofit=False):
        """The price at each interval `plan` is sold at, annual first."""
        prices = []
        discounted = False
        for interval in Plan.CHECKOUT_INTERVALS:
            price, list_price = plan.checkout_prices(interval, nonprofit=nonprofit)
            if price is not None:
                prices.append(price)
                discounted = discounted or price.amount < list_price.amount
        return prices if discounted or not nonprofit else []

    def get(self, request, *args, **kwargs):
        self.object = plan = self.get_object()
        accounts = self.get_accounts(plan)
        buyers = [account for account in accounts if not account["held"]]
        if len(buyers) == 1:
            return redirect(buyers[0]["checkout_url"])
        nonprofit_prices = (
            self.get_prices(plan, nonprofit=True)
            if any(buyer["organization"].nonprofit for buyer in buyers)
            else []
        )
        context = self.get_context_data(
            object=plan, accounts=accounts, nonprofit_prices=nonprofit_prices
        )
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        plan = self.object
        context.update(
            benefits=plan.get_benefits(),
            prices=[] if plan.is_enterprise else self.get_prices(plan),
        )
        return context


class PlanRedirectView(RedirectView):
    """
    Redirects ID-only or slug-only plan URLs to the canonical ID+slug format
    """

    permanent = True

    def get_redirect_url(self, *args, **kwargs):
        # Get the plan using ID or slug
        pk = kwargs.get("pk")
        slug = kwargs.get("slug")

        try:
            if pk:
                # ID provided, need to get the slug
                plan = Plan.objects.get(pk=pk)
            elif slug:
                # Slug provided, need to get the ID
                plan = Plan.objects.get(slug=slug)
            else:
                raise Http404("Invalid plan URL")

            protect_private_plan(plan, self.request.user)

            url = reverse("plan_detail", kwargs={"pk": plan.pk, "slug": plan.slug})
            if self.request.META.get("QUERY_STRING"):
                url = f"{url}?{self.request.META['QUERY_STRING']}"
            return url

        except Plan.DoesNotExist:
            raise Http404("No Plan found matching the query")


class PaymentsHubView(LoginRequiredMixin, TemplateView):
    """Cross-organization payments hub.

    Shows the most recent payments for every account whose charges the user
    can view — their personal account and any organization they administer
    (``can_view_charge`` is admin-only). Each account links out to its full
    payment history so the user can dig deeper.
    """

    template_name = "payments/payments_hub.html"
    recent_limit = 5

    def _subject_url(self, organization, name):
        """Reverse a subject-scoped URL for the account.

        Organization pages are keyed on the org slug; the personal account's
        pages live under the ``users`` namespace and are keyed on the
        member's username.
        """
        if organization.individual:
            return reverse(
                f"users:{name}", kwargs={"username": self.request.user.username}
            )
        return reverse(f"organizations:{name}", kwargs={"slug": organization.slug})

    def get_accounts(self):
        """Build per-account context: the organization, its most recent
        charges, the card on file, and the URLs used to manage it."""
        user = self.request.user
        organizations = [user.individual_organization]
        organizations += list(
            user.organizations.filter(individual=False, memberships__admin=True)
            .distinct()
            .order_by("name")
        )

        accounts = []
        for organization in organizations:
            customer = organization.customer()
            accounts.append(
                {
                    "organization": organization,
                    "payments": list(
                        organization.charges.order_by("-created_at")[
                            : self.recent_limit
                        ]
                    ),
                    "card_brand": customer.payment_brand,
                    "card_last4": customer.payment_last4,
                    "history_url": self._subject_url(organization, "payments"),
                    "manage_url": self._subject_url(organization, "subscriptions"),
                    "update_card_url": self._subject_url(organization, "update-card"),
                }
            )
        return accounts

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["accounts"] = self.get_accounts()
        return context


class SubscriptionObjectMixin:
    """Resolve the organization for a subscription view and build the
    subject-scoped URLs used to move between its pages.

    Organization views key these URLs on the organization slug. User
    views key them on the member's username — the individual organization
    is an implementation detail that is never exposed in the URL — by
    setting ``subject_url_kwarg = "username"`` and overriding
    ``get_organization``.
    """

    subject = None
    subject_url_kwarg = "slug"
    individual = False

    def get_organization(self):
        return get_object_or_404(
            Organization,
            individual=self.individual,
            slug=self.kwargs[self.subject_url_kwarg],
        )

    def get_object(self, queryset=None):
        # pylint: disable=unused-argument
        return self.get_organization()

    def get_subject_url_kwargs(self):
        return {self.subject_url_kwarg: self.kwargs[self.subject_url_kwarg]}

    def reverse_subject(self, name, **kwargs):
        """Reverse a subject-scoped URL (e.g. ``users:subscriptions``)."""
        return reverse(
            f"{self.subject}:{name}",
            kwargs={**self.get_subject_url_kwargs(), **kwargs},
        )

    def log_staff_action(self, verb, description=None):
        """Record staff member actions for an accountability trail of changes
        made on someone else's behalf."""
        user = self.request.user
        organization = self.get_organization()
        if user.is_staff and not organization.has_admin(user):
            new_action(
                actor=user,
                verb=verb,
                target=organization,
                description=description,
            )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["subject"] = self.subject
        context["subject_slug"] = self.kwargs[self.subject_url_kwarg]
        return context


class BaseManageSubscriptions(SubscriptionObjectMixin, DetailView):
    template_name = "subscriptions/manage_subscriptions.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # One block per subscription, since cancellation is per subscription.
        subscriptions = []
        for subscription in self.object.subscriptions.prefetch_related(
            "items__plan", "items__plan_price"
        ).order_by("pk"):
            lines = list(subscription.items.all())
            if not lines:
                continue
            for line in lines:
                line.cost = (
                    line.price * line.quantity
                    if line.plan_price_id
                    else line.plan.cost(self.object.max_users)
                )
            subscriptions.append({"subscription": subscription, "lines": lines})
        context["subscriptions"] = subscriptions

        # Get card on file
        customer = self.object.customer()
        context["card_brand"] = customer.payment_brand
        context["card_last4"] = customer.payment_last4

        # Get receipt email — an organization may not have one set yet
        try:
            context["receipt_email"] = self.object.receipt_email
        except ReceiptEmail.DoesNotExist:
            context["receipt_email"] = None

        # Get five most recent payments
        payments = self.object.charges.order_by("-created_at").all()[:5]
        context["payments"] = payments

        return context


class BasePlans(SubscriptionObjectMixin, DetailView):
    """Browse plans page."""

    template_name = "subscriptions/browse_plans.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        organization = self.object
        list_prices = PlanPrice.objects.filter(active=True, code="")
        plans = (
            Plan.objects.choices(organization)
            .filter(service__isnull=False, prices__in=list_prices)
            .distinct()
            .select_related("service")
            .prefetch_related(Prefetch("prices", queryset=list_prices), "entitlements")
        )

        held_tiers = {
            tier_of(line.plan.slug): line.subscription
            for line in organization.subscription_items.exclude(
                subscription__kind="free"
            ).select_related("plan", "subscription")
        }

        services = {}
        for plan in plans:
            plan.display_prices = self.get_display_prices(plan, organization.nonprofit)
            if not plan.display_prices:
                continue
            plan.nonprofit = any(
                price.label == "nonprofit" for price in plan.display_prices
            )
            plan.held_subscription = held_tiers.get(tier_of(plan.slug))
            plan.checkout_url = self.reverse_subject("plan", plan_slug=plan.slug)
            services.setdefault(plan.service, []).append(plan)
        for service_plans in services.values():
            service_plans.sort(
                key=lambda p: (self.monthly_cost(p.display_prices), p.name)
            )
        context["services"] = [
            {"service": service, "plans": services[service]}
            for service in sorted(services, key=lambda s: s.name)
        ]
        return context

    def get_display_prices(self, plan, nonprofit):
        """Get a plan's prices based on its nonprofit status."""

        by_variant = {
            (price.interval, price.label): price for price in plan.prices.all()
        }
        labels = ("nonprofit", "standard") if nonprofit else ("standard",)
        prices = []
        for interval in ("annual", "monthly"):
            for label in labels:
                if (interval, label) in by_variant:
                    prices.append(by_variant[interval, label])
                    break
        return prices

    def monthly_cost(self, prices):
        for price in prices:
            if price.interval == "monthly":
                return price.amount
        return prices[0].amount / 12


class BaseUpdateCard(SubscriptionObjectMixin, UpdateView):
    """Update the credit card on file for an organization."""

    form_class = CardForm
    template_name = "subscriptions/update_card.html"

    def _is_ajax(self):
        return self.request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def form_valid(self, form):
        organization = self.object
        user = self.request.user
        redirect_url = self.reverse_subject("subscriptions")
        token = form.cleaned_data["stripe_token"]
        try:
            organization.save_card(token, user)
        except stripe.StripeError as exc:
            user_message = format_stripe_error(exc)
            if self._is_ajax():
                return JsonResponse({"error": user_message}, status=400)
            messages.error(self.request, f"Payment error: {user_message}")
            return redirect(redirect_url)
        else:
            self.log_staff_action("updated the payment method")
            success_msg = _("Credit card updated")
            if self._is_ajax():
                return JsonResponse(
                    {"redirect": redirect_url, "message": str(success_msg)}
                )
            messages.success(self.request, success_msg)
        return redirect(redirect_url)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        customer = self.object.customer()
        context["card_brand"] = customer.payment_brand
        context["card_last4"] = customer.payment_last4

        return context


class BaseRemoveCard(SubscriptionObjectMixin, View):
    """Remove the credit card on file for an organization."""

    def _is_ajax(self):
        return self.request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def _error(self, message):
        """Return the error as JSON for AJAX callers, else flash and redirect."""
        if self._is_ajax():
            return JsonResponse({"error": str(message)}, status=400)
        messages.error(self.request, message)
        return redirect(self.reverse_subject("subscriptions"))

    def post(self, request, *args, **kwargs):
        organization = self.get_object()
        redirect_url = self.reverse_subject("subscriptions")

        if organization.customer().payment_details is None:
            return self._error(_("You do not have a card on file to remove."))

        # A non-cancelled subscription still bills the card on file, so removing
        # it would set up a failed renewal.  A free one never reaches Stripe.
        if (
            organization.subscriptions.filter(cancelled=False)
            .exclude(kind="free")
            .exists()
        ):
            return self._error(
                _(
                    "You must cancel your active subscriptions before "
                    "removing your payment method."
                )
            )

        try:
            organization.remove_payment_method()
        except stripe.StripeError as exc:
            return self._error(f"Payment error: {format_stripe_error(exc)}")

        self.log_staff_action("removed the payment method")
        success_msg = _("Credit card removed")
        if self._is_ajax():
            return JsonResponse({"redirect": redirect_url, "message": str(success_msg)})
        messages.success(request, success_msg)
        return redirect(redirect_url)


class BaseUpdateReceiptEmail(SubscriptionObjectMixin, UpdateView):
    form_class = UpdateReceiptEmailForm
    template_name = "subscriptions/update_receipt_email.html"

    def form_valid(self, form):
        try:
            self.object.set_billing_email(form.cleaned_data["receipt_email"])
            self.log_staff_action("updated the receipt email")
            return redirect(self.reverse_subject("subscriptions"))
        except stripe.StripeError as exc:
            # We can use Stripe's email validation here
            # pylint:disable=protected-access
            messages.error(self.request, exc._message)
            return redirect(self.reverse_subject("update-receipt-email"))

    def get_initial(self):
        try:
            return {"receipt_email": self.object.receipt_email.email}
        except ReceiptEmail.DoesNotExist:
            return {"receipt_email": ""}


class BaseCancelSubscription(SubscriptionObjectMixin, UpdateView):
    """Stop one plan: now with a credit while others bill, else at period end."""

    form_class = CancelSubscriptionForm
    template_name = "subscriptions/cancel_subscription.html"

    def get_line(self):
        return (
            self.object.subscription_items.filter(id=self.kwargs["pk"])
            .select_related("plan", "plan_price", "subscription")
            .first()
        )

    proration_signer = TimestampSigner(salt="squarelet.payments.removal-proration")

    def get_proration_date(self):
        """The moment the confirm page priced the credit at, if still usable.

        Signed, so it can't be backdated for a larger credit, and good for an
        hour.  Removing at the same moment makes the credit match what was shown.
        """
        try:
            return int(
                self.proration_signer.unsign(
                    self.request.POST.get("proration_date", ""), max_age=3600
                )
            )
        except (BadSignature, ValueError):
            return None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        line = self.get_line()
        if line:
            # A property that queries the db for other lines, so read it once.
            removes_now = line.removes_now
            free = line.is_free
            context.update(
                plans=[line.plan.name],
                removes_now=removes_now,
                free=free,
                next_date=line.subscription.next_date,
            )
            if removes_now and not free:
                stamp = int(time.time())
                context["proration_date"] = self.proration_signer.sign(str(stamp))
                credit = line.removal_credit(stamp, removes_now)
                if credit:
                    context["credit"] = f"{credit / 100:,.2f}"
        return context

    def form_valid(self, form):
        line = self.get_line()
        if line is None:
            return redirect(self.reverse_subject("subscriptions"))
        next_date = line.subscription.next_date
        if line.subscription.cancelled:
            ends = line.subscription.end_date
            messages.info(self.request, _(f"This already ends on {ends}."))
            return redirect(self.reverse_subject("subscriptions"))
        try:
            with transaction.atomic():
                removed = self.object.remove_subscription(
                    line,
                    user=self.request.user,
                    proration_date=self.get_proration_date(),
                )
        except stripe.StripeError as exc:
            messages.error(self.request, f"Stripe error: {format_stripe_error(exc)}")
            return redirect(self.reverse_subject("subscriptions"))
        if removed:
            self.log_staff_action("removed a plan", description=line.plan.name)
            messages.success(self.request, _(f"{line.plan.name} removed."))
        else:
            self.log_staff_action(
                "cancelled a subscription", description=line.plan.name
            )
            messages.success(
                self.request, _(f"Subscription cancelled.  It ends on {next_date}.")
            )
        return redirect(self.reverse_subject("subscriptions"))


class BaseEndSubscription(SubscriptionObjectMixin, UpdateView):
    """Cancel every plan on one subscription at period end."""

    form_class = CancelSubscriptionForm
    template_name = "subscriptions/cancel_subscription.html"

    def get_subscription(self):
        return self.object.subscriptions.filter(
            id=self.kwargs["pk"], kind="renewing"
        ).first()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        subscription = self.get_subscription()
        if subscription:
            context["plans"] = [
                line.plan.name for line in subscription.items.select_related("plan")
            ]
            context["removes_now"] = False
            context["next_date"] = subscription.next_date
        return context

    def form_valid(self, form):
        subscription = self.get_subscription()
        if subscription and not subscription.cancelled:
            plans = self.object.end_subscription(subscription, user=self.request.user)
            self.log_staff_action(
                "cancelled a subscription",
                description=", ".join(plan.name for plan in plans),
            )
            messages.success(
                self.request,
                _(f"Subscription cancelled.  It ends on {subscription.next_date}."),
            )
        return redirect(self.reverse_subject("subscriptions"))


class BaseExtendSubscription(SubscriptionObjectMixin, UpdateView):
    """Run a one-time purchase for one more term, charged when it renews."""

    form_class = CancelSubscriptionForm
    template_name = "subscriptions/extend_subscription.html"

    def get_subscription(self):
        return self.object.subscriptions.filter(
            id=self.kwargs["pk"], kind="one_off"
        ).first()

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        subscription = self.get_subscription()
        redirect_url = self.reverse_subject("subscriptions")
        if subscription is None:
            return redirect(redirect_url)
        try:
            subscription.check_extendable()
            ends_on = localtime(subscription.next_term_end).date()
        except SubscriptionError as exc:
            messages.error(request, str(exc))
            return redirect(redirect_url)
        except stripe.StripeError as exc:
            messages.error(request, f"Stripe error: {format_stripe_error(exc)}")
            return redirect(redirect_url)
        lines = list(subscription.items.select_related("plan", "plan_price"))
        return self.render_to_response(
            self.get_context_data(
                plans=[line.plan.name for line in lines],
                cost=sum(line.price * line.quantity for line in lines),
                renews_on=subscription.next_date,
                ends_on=ends_on,
            )
        )

    def form_valid(self, form):
        subscription = self.get_subscription()
        if subscription is None:
            return redirect(self.reverse_subject("subscriptions"))
        try:
            with transaction.atomic():
                ends = self.object.extend_subscription(
                    subscription, user=self.request.user
                )
        except ValidationError as exc:
            messages.error(self.request, exc.message)
            return redirect(self.reverse_subject("update-card"))
        except SubscriptionError as exc:
            messages.error(self.request, str(exc))
        except stripe.StripeError as exc:
            messages.error(self.request, f"Stripe error: {format_stripe_error(exc)}")
        else:
            self.log_staff_action(
                "extended a purchase",
                description=", ".join(
                    line.plan.name for line in subscription.items.select_related("plan")
                ),
            )
            messages.success(
                self.request, _(f"Extended. It now ends on {date_format(ends)}.")
            )
        return redirect(self.reverse_subject("subscriptions"))


class BasePaymentsList(SubscriptionObjectMixin, ListView):
    template_name = "subscriptions/payments.html"
    paginate_by = 20

    def get_queryset(self):
        return Charge.objects.filter(organization=self.get_organization())

    def _payments_url(self, organization):
        """Reverse the payment history URL for an account the user can view.

        The personal account's pages live under the ``users`` namespace and
        are keyed on the member's username; organization pages are keyed on
        the org slug.
        """
        if organization.individual:
            return reverse(
                "users:payments", kwargs={"username": self.request.user.username}
            )
        return reverse("organizations:payments", kwargs={"slug": organization.slug})

    def get_nav_accounts(self, organization):
        """Build the sidebar nav across every account whose payments the user
        can view — their personal account and any organization they
        administer — flagging the one currently being viewed as active."""
        user = self.request.user
        organizations = [user.individual_organization]
        organizations += list(
            user.organizations.filter(individual=False, memberships__admin=True)
            .distinct()
            .order_by("name")
        )
        return [
            {
                "organization": org,
                "url": self._payments_url(org),
                "active": org.pk == organization.pk,
            }
            for org in organizations
        ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        organization = self.get_organization()
        context["organization"] = organization
        context["nav_accounts"] = self.get_nav_accounts(organization)
        return context


class BaseResubscribe(SubscriptionObjectMixin, View):
    """Resubscribe to a cancelled subscription."""

    def _is_ajax(self):
        return self.request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def _error(self, message, redirect_url="subscriptions"):
        """Return the error as JSON for AJAX callers, else flash and redirect."""
        if self._is_ajax():
            return JsonResponse({"error": str(message)}, status=400)
        messages.error(self.request, message)
        return redirect(self.reverse_subject(redirect_url))

    def post(self, request, *args, **kwargs):
        organization = self.get_object()
        redirect_url = self.reverse_subject("subscriptions")
        subscription = get_object_or_404(
            organization.subscription_items, id=self.kwargs["pk"]
        )
        try:
            subscription.uncancel()
        except ValidationError as exc:
            return self._error(exc.message, "update-card")
        except SubscriptionError as exc:
            return self._error(str(exc))
        except stripe.StripeError as exc:
            return self._error(f"Stripe error: {format_stripe_error(exc)}")

        self.log_staff_action("uncancelled subscription")
        success_msg = _(f"Resubscribed to {subscription.plan.name}")
        if self._is_ajax():
            return JsonResponse({"redirect": redirect_url, "message": str(success_msg)})
        messages.success(request, success_msg)
        return redirect(redirect_url)


def get_checkout_plan(organization, slug):
    """The plan `organization` may buy at `slug`, or 404."""
    return get_object_or_404(
        Plan.objects.choices(organization).select_related("service"), slug=slug
    )


class BasePlanCheckoutRedirect(SubscriptionObjectMixin, RedirectView):
    """Send a plan's checkout link on to its annual checkout, else monthly."""

    def get_redirect_url(self, *args, **kwargs):
        organization = self.get_organization()
        plan = get_checkout_plan(organization, self.kwargs["plan_slug"])
        interval = plan.default_interval(organization.nonprofit)
        if interval is None and plan.is_enterprise:
            interval = "annual"
        if interval is None:
            raise Http404("This plan is not available")
        url = self.reverse_subject(
            "plan-checkout", plan_slug=plan.slug, interval=interval
        )
        # Checkout reads purchase_redirect from its own URL.
        if self.request.META.get("QUERY_STRING"):
            url = f"{url}?{self.request.META['QUERY_STRING']}"
        return url


class BasePlanCheckout(SubscriptionObjectMixin, DetailView):
    """Buy one plan at one interval with the payment method on file."""

    template_name = "subscriptions/plan_checkout.html"

    def _is_ajax(self):
        return self.request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def get_plan(self):
        return get_checkout_plan(self.object, self.kwargs["plan_slug"])

    def get_prices(self, plan, interval):
        return plan.checkout_prices(interval, self.object.nonprofit)

    def get_interval(self):
        interval = self.kwargs["interval"]
        if interval not in Plan.CHECKOUT_INTERVALS:
            raise Http404("No such billing interval")
        return interval

    def get_price(self, plan):
        """The price this page sells, or 404."""
        interval = self.get_interval()
        price, list_price = self.get_prices(plan, interval)
        if price is None:
            raise Http404("This plan is not sold at that interval")
        return price, list_price

    def get_purchase_redirect(self):
        """The URL another app asked to send the buyer back to, or "" if unsafe."""
        url = self.request.GET.get("purchase_redirect", "").strip()
        return url if url and get_adapter(self.request).is_safe_url(url) else ""

    def purchase_query(self):
        """The query string carrying `purchase_redirect` to another checkout link."""
        url = self.get_purchase_redirect()
        return f"?{urlencode({'purchase_redirect': url})}" if url else ""

    def held_subscription(self, plan):
        """The paid subscription holding this plan's tier, or None."""
        items = self.object.subscription_items
        line = (
            items.filter(plan__in=items.plans_of_tier(plan))
            .exclude(subscription__kind="free")
            .select_related("subscription")
            .first()
        )
        return line.subscription if line else None

    def is_held(self, plan):
        return self.held_subscription(plan) is not None

    def get_organization_choices(self, plan, interval):
        """`(organization, checkout url)` for each account the user may switch to.

        The page's own organization comes first, so staff acting on someone
        else's account still see it selected.
        """
        user = self.request.user
        query = self.purchase_query()
        choices = [(self.object, self.request.path + query)]
        orgs = [
            organization
            for organization in plan.eligible_accounts(user)
            if organization != self.object
        ]
        held = SubscriptionItem.objects.paid_holders(plan, orgs)
        for organization in orgs:
            if organization.pk in held:
                continue
            if organization.individual:
                url = reverse(
                    "users:plan-checkout",
                    kwargs={
                        "username": user.username,
                        "plan_slug": plan.slug,
                        "interval": interval,
                    },
                )
            else:
                url = reverse(
                    "organizations:plan-checkout",
                    kwargs={
                        "slug": organization.slug,
                        "plan_slug": plan.slug,
                        "interval": interval,
                    },
                )
            choices.append((organization, url + query))
        return choices

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        organization = self.object
        plan = self.get_plan()
        if plan.is_enterprise:
            self.get_interval()
            context.update(
                plan=plan,
                benefits=plan.get_benefits(),
                held_subscription=self.held_subscription(plan),
            )
            return context
        price, list_price = self.get_price(plan)
        context["organization_choices"] = self.get_organization_choices(
            plan, price.interval
        )

        other_interval = next(i for i in Plan.CHECKOUT_INTERVALS if i != price.interval)
        if self.get_prices(plan, other_interval)[0] is not None:
            context["other_interval_url"] = (
                self.reverse_subject(
                    "plan-checkout", plan_slug=plan.slug, interval=other_interval
                )
                + self.purchase_query()
            )

        held_subscription = self.held_subscription(plan)
        # None when held, or when Stripe could not preview the charge.
        due_cents = (
            None
            if held_subscription
            else SubscriptionItem.objects.due_on_start(organization, price)
        )
        due_today = None if due_cents is None else due_cents / 100
        customer = organization.customer()
        context.update(
            plan=plan,
            benefits=plan.get_benefits(),
            price=price,
            # Struck through beside a nonprofit rate.
            list_price=(
                list_price if list_price and list_price.amount > price.amount else None
            ),
            due_today=due_today,
            prorated=due_today is not None and due_today != price.amount_dollars,
            held_subscription=held_subscription,
            available=plan.has_available_slots(),
            invoice_available=self.can_pay_by_invoice(price),
            invoice_joining=(
                None
                if held_subscription
                else SubscriptionItem.objects.joining_subscription(
                    organization, price, "send_invoice"
                )
            ),
            card_brand=customer.payment_brand,
            card_last4=customer.payment_last4,
            card_form=CardForm(),
        )
        return context

    def can_pay_by_invoice(self, price):
        """May the organization start this price unpaid, on invoiced billing?"""
        return price.interval == "annual" and self.object.verified_journalist

    def _error(self, message):
        """Return the error as JSON for AJAX callers, else flash and redirect."""
        if self._is_ajax():
            return JsonResponse({"error": str(message)}, status=400)
        messages.error(self.request, message)
        return redirect(self.request.path)

    def join_waitlist(self, plan):
        """Put the organization on a full plan's waitlist and return to its plans."""
        organization, user = self.object, self.request.user
        redirect_url = self.reverse_subject("plans")
        # Wix must not hear of a waitlist entry the request then rolls back.
        transaction.on_commit(
            lambda: add_to_waitlist.delay(organization.pk, plan.pk, user.pk)
        )
        message = _("This plan is full. You have been added to its waitlist.")
        messages.success(self.request, message)
        if self._is_ajax():
            return JsonResponse({"redirect": redirect_url, "message": str(message)})
        return redirect(redirect_url)

    def post(self, request, *args, **kwargs):
        # pylint: disable=too-many-return-statements,too-many-branches
        self.object = organization = self.get_object()
        plan = self.get_plan()
        if plan.is_enterprise:
            return self._error(_("Contact us to subscribe to this plan."))
        price, _list_price = self.get_price(plan)
        redirect_url = self.get_purchase_redirect() or self.reverse_subject(
            "subscriptions"
        )

        if self.is_held(plan):
            return self._error(_("You are already subscribed to this plan."))
        has_waitlist = plan.is_sunlight_plan and plan.wix
        if request.POST.get("action") == "waitlist":
            if not has_waitlist:
                return self._error(_("This plan has no waitlist."))
            return self.join_waitlist(plan)
        # Locked so two purchases cannot both take the last slot.
        if (
            has_waitlist
            and SubscriptionItem.objects.select_for_update().sunlight_active_count()
            >= settings.MAX_SUNLIGHT_SUBSCRIPTIONS
        ):
            return self.join_waitlist(plan)
        payment_method = request.POST.get("payment_method", "card")
        if payment_method == "invoice":
            if price.interval != "annual":
                return self._error(_("Only annual plans can be paid by invoice."))
            if not organization.verified_journalist:
                if organization.individual:
                    return self._error(_("Only verified users can pay by invoice."))
                return self._error(_("Only verified organizations can pay by invoice."))
        elif payment_method != "card":
            return self._error(_("Choose a card or invoice to pay with."))
        elif organization.customer().default_payment_method_obj() is None:
            return self._error(_("Add a payment method before subscribing."))

        try:
            organization.add_subscription(
                plan,
                None,
                request.user,
                payment_method=payment_method,
                nonprofit=price.label == "nonprofit",
                interval=price.interval,
            )
        except PaymentActionRequired as exc:
            if self._is_ajax():
                return JsonResponse(
                    {
                        "client_secret": exc.client_secret,
                        "payment_intent_id": exc.payment_intent_id,
                        "redirect": redirect_url,
                    },
                    status=402,
                )
            return self._error(
                _("Your card requires additional authentication. Please try again.")
            )
        except NotForSale as exc:
            logger.error("Checkout refused a plan not for sale: %s", exc)
            return self._error(_("This plan isn't available to buy right now."))
        except SubscriptionError as exc:
            return self._error(str(exc))
        except stripe.StripeError as exc:
            logger.error(
                "Stripe error during checkout: %s", exc, exc_info=sys.exc_info()
            )
            return self._error(f"Payment error: {format_stripe_error(exc)}")

        self.log_staff_action("subscribed to a plan", description=plan.name)
        success_msg = _(f"Subscribed to {plan.name}")
        messages.success(request, success_msg)
        if self._is_ajax():
            return JsonResponse({"redirect": redirect_url, "message": str(success_msg)})
        return redirect(redirect_url)
