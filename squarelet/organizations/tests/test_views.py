# TODO: Refactor tests for each view file
# Django
from django.contrib import messages
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.http.response import Http404
from django.test import Client
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import urlencode

# Standard Library
import json
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, call

# Third Party
import pytest
import stripe
from actstream.models import Action
from allauth.account.models import EmailAddress
from freezegun import freeze_time

# Squarelet
from squarelet.core.exceptions import ContextHttp404
from squarelet.core.tests.mixins import ViewTestMixin
from squarelet.organizations.payments.base import PaymentActionRequired
from squarelet.organizations.payments.exceptions import NotForSale, SubscriptionError
from squarelet.organizations.plan_mapping import SUNLIGHT_SERVICE_SLUG
from squarelet.services.tests.factories import ServiceFactory

# Local
from .. import views
from ..choices import InvitationRole, RelationshipType
from ..models import Organization, OrganizationEmailDomain, Plan
from ..models.invitation import OrganizationInvitation

# pylint: disable=too-many-public-methods, too-many-lines, too-many-positional-arguments


def _assign_org_perm(user, codename):
    """Assign an Organization permission to a user via the DB."""
    ct = ContentType.objects.get_for_model(Organization)
    perm = Permission.objects.get(codename=codename, content_type=ct)
    user.user_permissions.add(perm)
    return type(user).objects.get(pk=user.pk)


def _rename_organization(factory, organization, new_slug, **kwargs):
    """Rename an organization through an accepted profile change request.
    Returns the change request, which records the previous slug.
    """
    change_request = factory(
        organization=organization, slug=new_slug, status="pending", **kwargs
    )
    change_request.accept("approved")
    organization.refresh_from_db()
    return change_request


@pytest.mark.django_db()
class TestDetail(ViewTestMixin):
    """Test the Organization Detail view"""

    view = views.Detail
    url = "/organizations/{slug}/"

    @pytest.fixture(autouse=True)
    def _setup_plan(self):
        Plan.objects.get_or_create(
            slug="organization", defaults={"name": "Organization"}
        )

    @pytest.fixture(autouse=True)
    def _mock_card(self, mocker):
        """Avoid hitting Stripe when the view fetches the customer's card."""
        mocker.patch("squarelet.organizations.models.Customer.card", None)

    def test_get_anonymous(self, rf, organization_factory, user_factory):
        user = user_factory()
        admin = user_factory()
        organization = organization_factory(users=[user], admins=[admin])
        response = self.call_view(rf, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["organization"] == organization
        users = response.context_data["users"]
        assert len(users) == 1
        assert admin in users

    def test_get_member(self, rf, organization_factory, user_factory):
        user = user_factory()
        admin = user_factory()
        organization = organization_factory(users=[user], admins=[admin])
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["organization"] == organization
        users = response.context_data["users"]
        assert len(users) == 2
        assert admin in users and user in users
        assert not response.context_data["is_admin"]
        assert response.context_data["is_member"]
        assert "requested_invite" in response.context_data
        assert "invite_count" not in response.context_data

    def test_get_admin(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["organization"] == organization
        assert response.context_data["is_admin"]
        assert response.context_data["is_member"]
        assert "requested_invite" in response.context_data
        assert "pending_requests" in response.context_data
        # Verify pending_requests is a queryset
        assert response.context_data["pending_requests"].count() == 0

    def test_own_subscription_benefits_are_consolidated(
        self, rf, organization_factory, plan_factory, user_factory
    ):
        """Every plan the org pays for is summarized into one benefits list"""
        plan_a = plan_factory(name="Plan A", benefits=["Shared", "A only"])
        plan_b = plan_factory(name="Plan B", benefits=["Shared", "B only"])
        organization = organization_factory(plans=[plan_a, plan_b])
        user = user_factory()

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        assert {sub.plan for sub in response.context_data["subscriptions"]} == {
            plan_a,
            plan_b,
        }
        assert response.context_data["subscription_benefits"] == [
            "Shared",
            "A only",
            "B only",
        ]

    def test_own_subscription_benefits_separate_from_inherited(
        self, rf, organization_factory, plan_factory, user_factory
    ):
        """Benefits the org pays for are not mixed in with inherited ones"""
        own_plan = plan_factory(name="Own Plan", benefits=["Own benefit"])
        shared_plan = plan_factory(
            name="Shared Plan", benefits=["Shared benefit"], base_price=100
        )
        parent = organization_factory(
            name="Parent Org", share_resources=True, plans=[shared_plan]
        )
        organization = organization_factory(plans=[own_plan], parent=parent)
        user = user_factory()

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        assert response.context_data["subscription_benefits"] == ["Own benefit"]
        assert response.context_data["inherited_orgs"] == [parent]
        assert response.context_data["inherited_benefits"] == ["Shared benefit"]

    def test_usage_shows_the_orgs_own_requests(
        self, rf, organization_factory, user_factory
    ):
        muckrock = ServiceFactory(slug="muckrock")
        organization = organization_factory(
            client_stats={
                "muckrock": {
                    "requests": {
                        "requests_per_month": 50,
                        "monthly_requests": 20,
                        "number_requests": 7,
                    }
                }
            },
        )

        response = self.call_view(rf, user_factory(), slug=organization.slug)

        assert response.context_data["usage_stats"] == {
            muckrock.name: {
                "request": {
                    "allowance_monthly": 50,
                    "used_monthly": 30,
                    "available_purchased": 7,
                    "available_inherited": 0,
                }
            }
        }
        response.render()
        content = " ".join(response.content.decode().split())
        assert 'id="usage"' in content
        assert "30 / 50 used" in content
        assert "additional requests" not in content

    def test_usage_includes_requests_shared_by_a_parent(
        self, rf, organization_factory, plan_factory, user_factory
    ):
        muckrock = ServiceFactory(slug="muckrock")
        shared_plan = plan_factory(base_price=100)
        parent = organization_factory(
            share_resources=True,
            plans=[shared_plan],
            client_stats={
                "muckrock": {"requests": {"monthly_requests": 40, "number_requests": 2}}
            },
        )
        organization = organization_factory(
            parent=parent,
            client_stats={
                "muckrock": {
                    "requests": {"requests_per_month": 10, "monthly_requests": 4}
                }
            },
        )

        response = self.call_view(rf, user_factory(), slug=organization.slug)

        assert response.context_data["usage_stats"] == {
            muckrock.name: {
                "request": {
                    "allowance_monthly": 10,
                    "used_monthly": 6,
                    "available_purchased": 0,
                    "available_inherited": 42,
                }
            }
        }
        response.render()
        assert 'id="usage"' in response.content.decode()

    def test_an_org_without_stats_has_no_usage_section(
        self, rf, organization_factory, user_factory
    ):
        organization = organization_factory(client_stats={})

        response = self.call_view(rf, user_factory(), slug=organization.slug)

        assert response.context_data["usage_stats"] == {}
        response.render()
        assert 'id="usage"' not in response.content.decode()

    @pytest.mark.parametrize(
        ("org", "viewer", "status", "sees_services"),
        [
            ("public", "admin", 200, True),
            ("public", "member", 200, False),
            ("public", "non_member", 200, False),
            ("public", "anonymous", 200, False),
            ("public", "staff_with_perm", 200, True),
            ("private", "admin", 200, True),
            ("private", "member", 200, False),
            ("private", "non_member", 404, False),
            ("private", "anonymous", 404, False),
            ("private", "staff_with_perm", 200, True),
            ("unverified", "admin", 200, True),
            ("unverified", "member", 200, False),
            ("unverified", "non_member", 404, False),
            ("unverified", "anonymous", 404, False),
            ("unverified", "staff_with_perm", 200, True),
        ],
    )
    # pylint: disable=too-many-locals
    def test_only_people_who_can_edit_the_org_see_its_service_lines(
        self, organization_factory, user_factory, org, viewer, status, sees_services
    ):
        muckrock = ServiceFactory(slug="muckrock")
        muckrock.organization_url = "https://muckrock.test/organization/uuid/{uuid}/"
        muckrock.save()
        admin, member = user_factory(), user_factory()
        visibility = {
            "public": {"private": False, "verified_journalist": True},
            "private": {"private": True, "verified_journalist": True},
            "unverified": {"private": False, "verified_journalist": False},
        }[org]
        organization = organization_factory(
            admins=[admin],
            users=[member],
            client_stats={"muckrock": {"total_requests": 3}},
            **visibility,
        )
        viewers = {
            "admin": admin,
            "member": member,
            "non_member": user_factory(),
            "anonymous": None,
            "staff_with_perm": _assign_org_perm(
                user_factory(is_staff=True), "change_organization"
            ),
        }
        client = Client()
        if viewers[viewer]:
            client.force_login(viewers[viewer])

        response = client.get(organization.get_absolute_url())

        assert response.status_code == status
        content = response.content.decode()
        link = f'href="https://muckrock.test/organization/uuid/{organization.uuid}/"'
        assert ('class="profile-services"' in content) is sees_services
        assert (link in content) is sees_services

    def test_no_subscription_benefits_without_subscriptions(
        self, rf, organization_factory, user_factory
    ):
        """An org with no plans of its own has no consolidated benefits"""
        organization = organization_factory()
        user = user_factory()

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        assert response.context_data["subscription_benefits"] == []

    def test_get_admin_with_pending_requests(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Test that pending_requests shows pending join requests"""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        # Create some pending join requests
        invitation_factory.create_batch(3, organization=organization, request=True)
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["is_admin"]
        # Verify pending_requests is a queryset with the correct count
        assert response.context_data["pending_requests"].count() == 3

    def test_a_priced_private_plan_is_offered_at_checkout(
        self, rf, organization_factory, user_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        deal = plan_price_factory(plan__name="Newsroom Deal", plan__public=False).plan
        plan_price_factory(plan=deal, interval="annual", amount=100_000)
        deal.private_organizations.add(organization)

        page = self.call_view(rf, admin, slug=organization.slug).render()

        checkout = f"/organizations/{organization.slug}/plans/{deal.slug}/"
        assert f'href="{checkout}"' in page.content.decode()

    def test_the_upgrade_goes_to_checkout_for_an_admin(
        self, rf, organization_factory, user_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        upgrade = Plan.objects.get(slug="organization")
        upgrade.public = True
        upgrade.save()
        upgrade.prices.all().delete()
        plan_price_factory(plan=upgrade, interval="monthly")

        page = self.call_view(rf, admin, slug=organization.slug).render()

        checkout = f"/organizations/{organization.slug}/plans/organization/"
        assert page.content.decode().count(f'href="{checkout}"') == 2

    def test_an_upgrade_the_org_may_not_buy_is_named_but_not_linked(
        self, rf, organization_factory, user_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        upgrade = Plan.objects.get(slug="organization")
        upgrade.public = False
        upgrade.save()
        upgrade.prices.all().delete()
        plan_price_factory(plan=upgrade, interval="annual", amount=100_000)

        page = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"/plans/organization/" not in page.content
        assert f'<span class="plan-name">{upgrade.name}</span>'.encode() in page.content

    def test_a_private_plan_already_held_is_not_offered(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        deal = plan_factory(name="Newsroom Deal", public=False)
        deal.private_organizations.add(organization)
        subscription_item_factory(subscription__organization=organization, plan=deal)

        page = self.call_view(rf, admin, slug=organization.slug).render()

        assert page.context_data["private_plans"] == []
        assert b"eligible to subscribe to a private plan" not in page.content

    def test_a_private_plan_held_only_as_a_comp_is_still_offered(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        deal = plan_factory(name="Newsroom Deal", public=False)
        deal.private_organizations.add(organization)
        subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="free",
            plan=deal,
        )

        page = self.call_view(rf, admin, slug=organization.slug).render()

        assert page.context_data["private_plans"] == [deal]

    def test_a_member_who_cannot_subscribe_sees_no_private_plan_banner(
        self, rf, organization_factory, user_factory, plan_factory
    ):
        member = user_factory()
        organization = organization_factory(users=[member])
        deal = plan_factory(name="Newsroom Deal", public=False)
        deal.private_organizations.add(organization)

        page = self.call_view(rf, member, slug=organization.slug).render()

        assert b"eligible to subscribe to a private plan" not in page.content

    def test_get_staff_with_perm_can_see_invite_count(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Test that staff with can_manage_members perm see pending_requests"""
        staff_user = user_factory(is_staff=True)
        staff_user = _assign_org_perm(staff_user, "can_manage_members")
        organization = organization_factory()  # Staff not a member
        # Create some pending join requests
        invitation_factory.create_batch(2, organization=organization, request=True)
        response = self.call_view(rf, staff_user, slug=organization.slug)
        assert response.status_code == 200
        assert not response.context_data["is_admin"]
        assert not response.context_data["is_member"]
        # Staff with perm should see pending_requests
        assert "pending_requests" in response.context_data
        assert response.context_data["pending_requests"].count() == 2

    def test_get_staff_without_perm_lacks_invite_count(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Staff without can_manage_members don't see pending_requests"""
        staff_user = user_factory(is_staff=True)
        organization = organization_factory()
        invitation_factory.create_batch(2, organization=organization, request=True)
        response = self.call_view(rf, staff_user, slug=organization.slug)
        assert response.status_code == 200
        assert "pending_requests" not in response.context_data

    def test_member_counts_in_context(self, rf, organization_factory, user_factory):
        """Test that member_count and admin_count are in context"""
        admin = user_factory()
        members = user_factory.create_batch(3)
        organization = organization_factory(admins=[admin], users=members)
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200
        assert "member_count" in response.context_data
        assert "admin_count" in response.context_data
        # 1 admin + 3 members = 4 total users
        assert response.context_data["member_count"] == 4
        assert response.context_data["admin_count"] == 1

    def test_users_have_org_membership_list(
        self, rf, organization_factory, user_factory
    ):
        """Test that users in context have org_membership_list for template access"""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200
        users = response.context_data["users"]
        # Check that each user has the org_membership_list attribute
        for user in users:
            assert hasattr(user, "org_membership_list")
            assert len(user.org_membership_list) > 0
            # Verify the membership has the admin attribute
            membership = user.org_membership_list[0]
            assert hasattr(membership, "admin")
            # The admin user should have admin=True
            if user == admin:
                assert membership.admin is True
            # The regular member should have admin=False
            elif user == member:
                assert membership.admin is False
        # Verify the current user (admin) is first in the list
        assert users[0] == admin

    def test_verification_context_for_unverified_org_admin(
        self, rf, organization_factory, user_factory
    ):
        """Test verification context for admin of unverified org"""
        admin = user_factory()
        organization = organization_factory(admins=[admin], verified_journalist=False)
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["show_verification_request"] is True

    def test_verification_context_for_verified_org_admin(
        self, rf, organization_factory, user_factory
    ):
        """Test verification context for admin of verified org"""
        admin = user_factory()
        organization = organization_factory(admins=[admin], verified_journalist=True)
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["show_verification_request"] is False

    def test_verification_context_for_member(
        self, rf, organization_factory, user_factory
    ):
        """Test that members (not just admins) see the verification request"""
        member = user_factory()
        organization = organization_factory(users=[member], verified_journalist=False)
        response = self.call_view(rf, member, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["show_verification_request"] is True

    def test_verification_context_for_non_member(
        self, rf, organization_factory, user_factory
    ):
        """Test that non-members don't see the verification request prompt.

        Use a staff user, since they can view an unverified org they don't
        belong to (regular non-members can only view verified orgs).
        """
        staff_user = user_factory(is_staff=True)
        organization = organization_factory(verified_journalist=False)
        response = self.call_view(rf, staff_user, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["show_verification_request"] is False

    def test_has_verified_email_context_true(
        self, rf, organization_factory, user_factory
    ):
        """Members with a confirmed email can request verification"""
        member = user_factory(email_verified=True)
        organization = organization_factory(users=[member], verified_journalist=False)
        response = self.call_view(rf, member, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["show_verification_request"] is True
        assert response.context_data["has_verified_email"] is True

    def test_has_verified_email_context_false(
        self, rf, organization_factory, user_factory
    ):
        """Members without a confirmed email cannot request verification"""
        member = user_factory(email_verified=False)
        organization = organization_factory(users=[member], verified_journalist=False)
        response = self.call_view(rf, member, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["show_verification_request"] is True
        assert response.context_data["has_verified_email"] is False

    def test_security_settings_context_for_admin(
        self, rf, organization_factory, user_factory
    ):
        """Test that admins see security settings in context"""
        admin = user_factory()
        organization = organization_factory(admins=[admin], allow_auto_join=True)
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200
        assert "security_settings" in response.context_data
        assert response.context_data["security_settings"]["allow_auto_join"] is True
        assert "has_email_domains" in response.context_data["security_settings"]

    def test_security_settings_context_for_member(
        self, rf, organization_factory, user_factory
    ):
        """Test that members don't see security settings"""
        member = user_factory()
        organization = organization_factory(users=[member])
        response = self.call_view(rf, member, slug=organization.slug)
        assert response.status_code == 200
        assert "security_settings" not in response.context_data

    def test_security_settings_context_for_staff_with_perm(
        self, rf, organization_factory, user_factory
    ):
        """Test that staff with can_manage_domains perm see security settings"""
        staff_user = user_factory(is_staff=True)
        staff_user = _assign_org_perm(staff_user, "can_manage_domains")
        organization = organization_factory(allow_auto_join=False)
        response = self.call_view(rf, staff_user, slug=organization.slug)
        assert response.status_code == 200
        assert "security_settings" in response.context_data
        assert response.context_data["security_settings"]["allow_auto_join"] is False

    def test_security_settings_context_for_staff_without_perm(
        self, rf, organization_factory, user_factory
    ):
        """Staff without can_manage_domains don't see security settings"""
        staff_user = user_factory(is_staff=True)
        organization = organization_factory(allow_auto_join=False)
        response = self.call_view(rf, staff_user, slug=organization.slug)
        assert response.status_code == 200
        assert "security_settings" not in response.context_data

    def test_get_individual(self, rf, individual_organization_factory):
        """Individual organizations should not have a detail page"""
        organization = individual_organization_factory()
        with pytest.raises(Http404):
            self.call_view(rf, slug=organization.slug)

    def test_get_member_private(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(users=[user], private=True)
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["organization"] == organization
        assert not response.context_data["is_admin"]
        assert response.context_data["is_member"]
        assert "requested_invite" in response.context_data
        assert "invite_count" not in response.context_data

    def test_get_non_member_private(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(private=True)
        with pytest.raises(Http404):
            self.call_view(rf, user, slug=organization.slug)

    def test_post_anonymous(self, rf, organization_factory):
        organization = organization_factory()
        response = self.call_view(rf, data={"action": "join"}, slug=organization.slug)
        assert response.status_code == 302

    def test_post_join(self, rf, mailoutbox, organization_factory, user_factory):
        admin, joiner = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin])
        response = self.call_view(
            rf, joiner, {"action": "join"}, slug=organization.slug
        )
        assert response.status_code == 302
        assert organization.invitations.filter(
            email=joiner.email, user=joiner, request=True
        ).exists()
        assert len(mailoutbox) == 1
        mail = mailoutbox[0]
        assert mail.subject == f"{joiner} has requested to join {organization}"
        assert mail.to == [admin.email]

    @override_settings(ORG_JOIN_REQUEST_LIMIT=2, ORG_JOIN_REQUEST_WINDOW=3600)
    def test_post_join_rate_limit_shows_educational_message(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Rate limit error should include educational messaging"""
        joiner = user_factory()
        organization = organization_factory()

        # Create requests up to the limit
        invitation_factory.create_batch(
            2, user=joiner, request=True, created_at=timezone.now()
        )

        response = self.call_view(
            rf, joiner, {"action": "join", "confirmed": "true"}, slug=organization.slug
        )

        assert response.status_code == 302
        # Check that error message was shown and contains educational content
        # pylint:disable=protected-access
        call_args = self.request._messages.add.call_args
        assert call_args is not None
        level, message, _ = call_args[0]
        assert level == messages.ERROR
        assert "should only be used when you work with or within" in message

    def test_post_member_join(self, rf, mailoutbox, organization_factory, user_factory):
        admin, joiner = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin], users=[joiner])
        response = self.call_view(
            rf, joiner, {"action": "join"}, slug=organization.slug
        )
        assert response.status_code == 302
        assert not organization.invitations.filter(
            email=joiner.email, user=joiner, request=True
        ).exists()
        assert not mailoutbox

    def test_post_member_leave(self, rf, organization_factory, user_factory):
        admin, leaver = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin], users=[leaver])
        response = self.call_view(
            rf, leaver, {"action": "leave"}, slug=organization.slug
        )
        assert response.status_code == 302
        assert not organization.has_member(leaver)

    def test_post_member_leave_private_org_redirects_to_profile(
        self, rf, organization_factory, user_factory
    ):
        """When a member leaves a private org, they should be redirected to
        their profile page instead of back to the org page (which they can
        no longer access)."""
        admin, leaver = user_factory.create_batch(2)
        organization = organization_factory(
            admins=[admin], users=[leaver], private=True
        )
        response = self.call_view(
            rf, leaver, {"action": "leave"}, slug=organization.slug
        )
        assert response.status_code == 302
        assert not organization.has_member(leaver)
        assert response.url == leaver.get_absolute_url()

    def test_post_sole_admin_leave_redirects_to_reassign(
        self, rf, organization_factory, user_factory
    ):
        """A sole admin trying to leave is redirected to the reassign form
        and remains a member of the organization."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])

        response = self.call_view(
            rf, admin, {"action": "leave"}, slug=organization.slug
        )
        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/leave/"
        # Admin should still be a member since they have not been reassigned yet
        assert organization.has_member(admin)
        assert organization.has_admin(admin)

    def test_post_admin_leave_with_other_admin(
        self, rf, organization_factory, user_factory
    ):
        """When there is more than one admin, an admin may leave directly
        without being redirected to the reassign form."""
        admin1, admin2 = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin1, admin2])

        response = self.call_view(
            rf, admin1, {"action": "leave"}, slug=organization.slug
        )
        assert response.status_code == 302
        assert response.url != f"/organizations/{organization.slug}/leave/"
        assert not organization.has_member(admin1)

    def test_post_leave_ignores_userid_for_other_users(
        self, rf, organization_factory, user_factory
    ):
        """The leave action only removes the requesting user. Passing another
        user's id no longer removes that user (removal of others now happens
        exclusively through the manage-members view)."""
        member = user_factory()
        target_user = user_factory()
        organization = organization_factory(users=[member, target_user])

        response = self.call_view(
            rf,
            member,
            {"action": "leave", "userid": target_user.pk},
            slug=organization.slug,
        )
        assert response.status_code == 302
        # The other user is untouched; only the requesting user leaves
        assert organization.has_member(target_user)
        assert not organization.has_member(member)

    def test_post_staff_remove_themselves_with_userid(
        self, rf, organization_factory, user_factory
    ):
        """Staff member can remove themselves using userid parameter"""
        staff_member = user_factory(is_staff=True)
        organization = organization_factory(users=[staff_member])

        response = self.call_view(
            rf,
            staff_member,
            {"action": "leave", "userid": staff_member.pk},
            slug=organization.slug,
        )
        assert response.status_code == 302
        assert not organization.has_member(staff_member)

    def test_post_staff_remove_nonexistent_user(
        self, rf, organization_factory, user_factory
    ):
        """Staff with perm trying to remove non-existent user gracefully"""
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_manage_members")
        organization = organization_factory()

        # Try to remove a user with an ID that doesn't exist
        response = self.call_view(
            rf,
            staff_member,
            {"action": "leave", "userid": 99999},
            slug=organization.slug,
        )
        # Should still redirect but show an error message
        assert response.status_code == 302

    def test_redirects_old_slug_after_accepted_rename(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        user = user_factory()
        organization = organization_factory(name="Old Newsroom", users=[user])
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "new-newsroom"
        )

        response = self.call_view(rf, user, slug=old_slug)

        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()
        assert response.url == "/organizations/new-newsroom/"

    def test_redirects_anonymous_user_for_public_org(
        self, rf, organization_factory, profile_change_request_factory
    ):
        """Anonymous users can view public orgs, so they get the redirect too"""
        organization = organization_factory(name="Public Newsroom", private=False)
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-public"
        )

        response = self.call_view(rf, slug=old_slug)

        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()

    def test_redirects_member_for_private_org(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        user = user_factory()
        organization = organization_factory(
            name="Private Newsroom", private=True, users=[user]
        )
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-private"
        )

        response = self.call_view(rf, user, slug=old_slug)

        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()

    def test_redirects_staff_for_private_org(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        """Staff can view private orgs they are not a member of, so a rename
        redirects."""
        staff_user = user_factory(is_staff=True)
        organization = organization_factory(name="Private Newsroom", private=True)
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-private"
        )

        response = self.call_view(rf, staff_user, slug=old_slug)

        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()

    def test_no_redirect_when_user_cannot_view_org(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        """A rename must not leak the new slug of a private org to a non member"""
        outsider = user_factory()
        organization = organization_factory(name="Secret Newsroom", private=True)
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-secret"
        )

        with pytest.raises(ContextHttp404):
            self.call_view(rf, outsider, slug=old_slug)

    def test_no_redirect_for_anonymous_user_on_private_org(
        self, rf, organization_factory, profile_change_request_factory
    ):
        organization = organization_factory(name="Secret Newsroom", private=True)
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-secret"
        )

        with pytest.raises(ContextHttp404):
            self.call_view(rf, slug=old_slug)

    def test_no_redirect_for_anonymous_user_on_public_unverified_org(
        self, rf, organization_factory, profile_change_request_factory
    ):
        """A public but unverified org with no charges or paid invoices is
        hidden from anonymous users, so a rename must not redirect."""
        organization = organization_factory(
            name="Unverified Newsroom", private=False, verified_journalist=False
        )
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-unverified"
        )

        with pytest.raises(ContextHttp404):
            self.call_view(rf, slug=old_slug)

    def test_no_redirect_for_non_member_on_public_unverified_org(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        """A public but unverified org with no charges or paid invoices is
        hidden from authenticated non-members, so a rename must not redirect."""
        outsider = user_factory()
        organization = organization_factory(
            name="Unverified Newsroom", private=False, verified_journalist=False
        )
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-unverified"
        )

        with pytest.raises(ContextHttp404):
            self.call_view(rf, outsider, slug=old_slug)

    def test_redirects_staff_for_public_unverified_org(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        """Staff can view any org, so a rename redirects even for an org
        that would be hidden from non-members."""
        staff_user = user_factory(is_staff=True)
        organization = organization_factory(
            name="Unverified Newsroom", private=False, verified_journalist=False
        )
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-unverified"
        )

        response = self.call_view(rf, staff_user, slug=old_slug)

        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()

    def test_redirects_member_for_public_unverified_org(
        self, rf, user_factory, organization_factory, profile_change_request_factory
    ):
        """Members can view their own org even if it is unverified, so a
        rename redirects."""
        user = user_factory()
        organization = organization_factory(
            name="Unverified Newsroom",
            private=False,
            verified_journalist=False,
            users=[user],
        )
        old_slug = organization.slug
        _rename_organization(
            profile_change_request_factory, organization, "renamed-unverified"
        )

        response = self.call_view(rf, user, slug=old_slug)

        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()

    @pytest.mark.parametrize("status", ["pending", "rejected"])
    def test_no_redirect_for_unaccepted_change_request(
        self,
        rf,
        status,
        user_factory,
        organization_factory,
        profile_change_request_factory,
    ):
        """Only accepted change requests should drive a redirect"""
        user = user_factory()
        organization = organization_factory(name="Old Newsroom", users=[user])
        profile_change_request_factory(
            organization=organization,
            slug="never-applied",
            status=status,
            previous={"slug": "never-renamed-newsroom"},
        )

        with pytest.raises(ContextHttp404):
            self.call_view(rf, user, slug="never-renamed-newsroom")

    def test_unknown_slug_raises_context_http404_with_user_orgs(
        self, rf, user_factory, organization_factory
    ):
        user = user_factory()
        organization = organization_factory(users=[user])

        with pytest.raises(ContextHttp404) as excinfo:
            self.call_view(rf, user, slug="no-such-org")

        assert list(excinfo.value.context["user_orgs"]) == [organization]


@pytest.mark.django_db()
class TestSyncWix(ViewTestMixin):
    """Tests for the Wix sync staff action on the Organization detail page."""

    view = views.Detail
    url = "/organizations/{slug}/"

    @pytest.fixture(autouse=True)
    def _setup_plan(self):
        Plan.objects.get_or_create(
            slug="organization", defaults={"name": "Organization"}
        )

    @pytest.fixture(autouse=True)
    def _mock_card(self, mocker):
        """Avoid hitting Stripe when the view fetches the customer's card."""
        mocker.patch("squarelet.organizations.models.Customer.card", None)

    def test_staff_can_sync_wix_for_org_with_direct_wix_plan(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """Staff can trigger Wix sync for an org that has a direct Wix plan."""
        mock_sync = mocker.patch("squarelet.organizations.tasks.sync_wix.delay")
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        member_user = user_factory()
        org = organization_factory(plans=[wix_plan], users=[member_user])

        response = self.call_view(
            rf, staff_user, data={"action": "sync_wix"}, slug=org.slug
        )

        assert response.status_code == 302
        mock_sync.assert_called_once_with(org.pk, wix_plan.pk, member_user.pk)

    def test_staff_can_sync_wix_for_child_org_with_inherited_wix_plan(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """Staff can trigger Wix sync for a ChildOrg that inherits a Wix plan."""
        mock_sync = mocker.patch("squarelet.organizations.tasks.sync_wix.delay")
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[wix_plan]
        )
        member_user = user_factory()
        member_org = organization_factory(users=[member_user])
        group.members.add(member_org)

        # member_org has no direct plan; it inherits from group
        response = self.call_view(
            rf, staff_user, data={"action": "sync_wix"}, slug=member_org.slug
        )

        assert response.status_code == 302
        # Should sync member_user under member_org via the group's plan
        mock_sync.assert_called_once_with(member_org.pk, wix_plan.pk, member_user.pk)

    def test_wix_sync_button_shown_in_context_for_org_with_inherited_plan(
        self, rf, organization_factory, plan_factory, user_factory
    ):
        """
        The view context should signal that the Wix sync button can be shown
        for a ChildOrg that inherits a Wix plan from its resource-sharing group.
        """
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        group = organization_factory(
            collective_enabled=True, share_resources=True, plans=[wix_plan]
        )
        member_org = organization_factory()
        group.members.add(member_org)

        response = self.call_view(rf, staff_user, slug=member_org.slug)

        assert response.status_code == 200
        # Context should indicate Wix sync is available even without a direct plan
        assert response.context_data.get("show_wix_sync") is True

    def test_wix_sync_button_shown_in_context_for_org_with_direct_plan(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """The view context should signal Wix sync button for org with direct plan."""
        mocker.patch("squarelet.organizations.models.Customer.payment_details", None)
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        org = organization_factory(plans=[wix_plan])

        response = self.call_view(rf, staff_user, slug=org.slug)

        assert response.status_code == 200
        assert response.context_data.get("show_wix_sync") is True

    def test_wix_sync_button_not_shown_when_no_wix_plan(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """The view context should NOT signal Wix sync button when no Wix plan."""
        mocker.patch("squarelet.organizations.models.Customer.payment_details", None)
        staff_user = user_factory(is_staff=True)
        non_wix_plan = plan_factory(wix=False)
        org = organization_factory(plans=[non_wix_plan])

        response = self.call_view(rf, staff_user, slug=org.slug)

        assert response.status_code == 200
        assert not response.context_data.get("show_wix_sync")

    def test_wix_sync_button_not_shown_when_no_plan_at_all(
        self, rf, organization_factory, user_factory
    ):
        """The view context should NOT signal Wix sync button when org has no plan."""
        staff_user = user_factory(is_staff=True)
        org = organization_factory()

        response = self.call_view(rf, staff_user, slug=org.slug)

        assert response.status_code == 200
        assert not response.context_data.get("show_wix_sync")

    def test_sync_wix_cascades_to_member_orgs(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """Syncing Wix on a group should also sync users in its member orgs."""
        mock_sync = mocker.patch("squarelet.organizations.tasks.sync_wix.delay")
        mocker.patch("squarelet.organizations.tasks.sync_wix_for_group_member.delay")
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        group_user = user_factory()
        group = organization_factory(
            collective_enabled=True,
            share_resources=True,
            plans=[wix_plan],
            users=[group_user],
        )
        member_user = user_factory()
        member_org = organization_factory(users=[member_user])
        group.members.add(member_org)

        response = self.call_view(
            rf, staff_user, data={"action": "sync_wix"}, slug=group.slug
        )

        assert response.status_code == 302
        calls = mock_sync.call_args_list
        # Should sync both the group's own user and the member org's user,
        # each associated with their own org
        assert call(group.pk, wix_plan.pk, group_user.pk) in calls
        assert call(member_org.pk, wix_plan.pk, member_user.pk) in calls

    def test_sync_wix_cascades_to_child_orgs(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """Syncing Wix on a parent should also sync users in its child orgs."""
        mock_sync = mocker.patch("squarelet.organizations.tasks.sync_wix.delay")
        mocker.patch("squarelet.organizations.tasks.sync_wix_for_group_member.delay")
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        parent_user = user_factory()
        parent = organization_factory(
            collective_enabled=True,
            share_resources=True,
            plans=[wix_plan],
            users=[parent_user],
        )
        child_user = user_factory()
        child_org = organization_factory(users=[child_user], parent=parent)

        response = self.call_view(
            rf, staff_user, data={"action": "sync_wix"}, slug=parent.slug
        )

        assert response.status_code == 302
        calls = mock_sync.call_args_list
        assert call(parent.pk, wix_plan.pk, parent_user.pk) in calls
        assert call(child_org.pk, wix_plan.pk, child_user.pk) in calls

    def test_sync_wix_no_cascade_when_share_resources_false(
        self, rf, organization_factory, plan_factory, user_factory, mocker
    ):
        """Syncing Wix should not cascade to member/child orgs when
        share_resources is False."""
        mock_sync = mocker.patch("squarelet.organizations.tasks.sync_wix.delay")
        mocker.patch("squarelet.organizations.tasks.sync_wix_for_group_member.delay")
        staff_user = user_factory(is_staff=True)
        wix_plan = plan_factory(wix=True)
        group_user = user_factory()
        group = organization_factory(
            collective_enabled=True,
            share_resources=False,
            plans=[wix_plan],
            users=[group_user],
        )
        member_user = user_factory()
        member_org = organization_factory(users=[member_user])
        group.members.add(member_org)

        response = self.call_view(
            rf, staff_user, data={"action": "sync_wix"}, slug=group.slug
        )

        assert response.status_code == 302
        # Should only sync the group's own user, not member org's user
        mock_sync.assert_called_once_with(group.pk, wix_plan.pk, group_user.pk)


@pytest.mark.django_db()
class TestJoinRequestModal(ViewTestMixin):
    """Test the join request modal context on organization detail page"""

    view = views.Detail
    url = "/organizations/{slug}/"

    @pytest.fixture(autouse=True)
    def _setup_plan(self):
        Plan.objects.get_or_create(
            slug="organization", defaults={"name": "Organization"}
        )

    @pytest.fixture(autouse=True)
    def _mock_card(self, mocker):
        """Avoid hitting Stripe when the view fetches the customer's card."""
        mocker.patch("squarelet.organizations.models.Customer.card", None)

    def test_join_button_shown_for_non_member(
        self, rf, organization_factory, user_factory
    ):
        """Non-members should be able to see the join button (via context)"""
        user = user_factory()
        organization = organization_factory()

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        # User is authenticated but not a member - should see join option
        assert response.context_data["is_member"] is False
        assert not response.context_data["requested_invite"]
        assert not response.context_data["rejected_invite"]

    def test_join_request_creates_invitation(
        self, rf, mailoutbox, organization_factory, user_factory
    ):
        """Submitting join request should create an invitation"""
        user = user_factory()
        admin = user_factory()
        organization = organization_factory(admins=[admin])

        response = self.call_view(
            rf,
            user,
            data={"action": "join"},
            slug=organization.slug,
        )

        # Should redirect back to org detail
        assert response.status_code == 302
        # Should create invitation
        assert organization.invitations.filter(
            email=user.email, user=user, request=True
        ).exists()
        # Should send email
        assert len(mailoutbox) == 1

    def test_join_button_not_shown_for_members(
        self, rf, organization_factory, user_factory
    ):
        """Members should not see the join button"""
        user = user_factory()
        organization = organization_factory(users=[user])

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        # User is a member - should not see join option
        assert response.context_data["is_member"] is True

    def test_join_button_not_shown_for_rejected_users(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """
        Users with rejected requests should see
        rejection message instead of join button
        """
        user = user_factory()
        organization = organization_factory()
        invitation_factory(
            organization=organization,
            user=user,
            request=True,
            rejected_at=timezone.now(),
        )

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        # Should have rejected invite in context
        assert response.context_data["rejected_invite"].exists()

    def test_pending_request_shown_in_context(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Users with pending requests should see that status"""
        user = user_factory()
        organization = organization_factory()
        invitation_factory(
            organization=organization,
            user=user,
            request=True,
        )

        response = self.call_view(rf, user, slug=organization.slug)

        assert response.status_code == 200
        # Should have pending request in context
        assert response.context_data["requested_invite"].exists()

    def test_join_request_no_duplicate_when_pending_exists(
        self, rf, mailoutbox, organization_factory, user_factory, invitation_factory
    ):
        """Submitting a join request when one is already pending should not
        create a duplicate request"""
        user = user_factory()
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        # An existing pending request for this user
        invitation_factory(
            organization=organization,
            email=user.email,
            user=user,
            request=True,
        )

        response = self.call_view(
            rf,
            user,
            data={"action": "join"},
            slug=organization.slug,
        )

        assert response.status_code == 302
        # Should still only have a single pending request
        assert (
            organization.invitations.get_pending_requests().filter(user=user).count()
            == 1
        )
        # Should not send a duplicate notification email
        assert len(mailoutbox) == 0


@pytest.mark.django_db()
def test_list(rf, organization_factory):
    organization_factory.create_batch(5)
    request = rf.get("/organizations/")
    request.user = AnonymousUser()
    response = views.List.as_view()(request)
    assert response.status_code == 200
    assert len(response.context_data["organization_list"]) == 5


@pytest.mark.django_db()
class TestUpdate(ViewTestMixin):
    """Test the Organization Update view (profile updates)"""

    view = views.Update
    url = "/organizations/{slug}/update/"

    def test_staff_update_profile_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff updating organization profile should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "change_organization")
        organization = organization_factory()

        response = self.call_view(
            rf,
            staff_member,
            {"about": "New about text", "private": "on"},
            slug=organization.slug,
        )
        assert response.status_code == 302

        # Verify data was actually updated
        organization.refresh_from_db()
        assert organization.about == "New about text"
        assert organization.private is True

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="updated the profile",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False
        assert "about" in action.description
        assert "private" in action.description

    def test_non_staff_update_profile_does_not_create_action(
        self, rf, organization_factory, user_factory
    ):
        """Non-staff updating organization profile should NOT create action"""
        regular_admin = user_factory(is_staff=False)
        organization = organization_factory(admins=[regular_admin])

        response = self.call_view(
            rf,
            regular_admin,
            {"about": "New about text", "private": "on"},
            slug=organization.slug,
        )
        assert response.status_code == 302

        # Verify no activity stream action was created
        action = Action.objects.filter(
            verb="updated the profile",
        ).first()
        assert action is None


@pytest.mark.django_db()
class TestRequestProfileChange(ViewTestMixin):
    """Test RequestProfileChange view for submitting profile change requests"""

    view = views.RequestProfileChange
    url = "/organizations/{slug}/request-profile-change/"

    def test_staff_submit_profile_change_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff submitting profile change should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "change_organization")
        organization = organization_factory()

        response = self.call_view(
            rf,
            staff_member,
            {"name": "New Organization Name", "explanation": "Testing"},
            slug=organization.slug,
        )
        assert response.status_code == 302

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="submitted profile change request",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False
        assert "name" in action.description

    def test_a_reviewers_change_is_applied_without_a_ticket(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Reviewers skip review and Zendesk but leave an accepted record"""
        mock_ticket = mocker.patch(
            "squarelet.organizations.models.profile_change_request"
            ".create_zendesk_ticket"
        )
        reviewer = user_factory(is_staff=False)
        reviewer = _assign_org_perm(reviewer, "can_review_profile_changes")
        organization = organization_factory(name="Old Name", admins=[reviewer])

        response = self.call_view(
            rf,
            reviewer,
            {"name": "New Name", "explanation": "Rebrand"},
            slug=organization.slug,
        )
        assert response.status_code == 302

        organization.refresh_from_db()
        assert organization.name == "New Name"
        change = organization.profile_change_requests.get()
        assert change.status == "accepted"
        assert change.previous["name"] == "Old Name"
        assert change.ticket_id is None
        mock_ticket.assert_not_called()
        assert Action.objects.filter(
            actor_object_id=str(reviewer.pk),
            verb="accepted profile change request",
        ).exists()

    def test_a_staff_change_without_review_permission_waits(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Staff without the review permission open a ticket and wait"""
        mock_ticket = mocker.patch(
            "squarelet.organizations.models.profile_change_request"
            ".create_zendesk_ticket",
            return_value=None,
        )
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "change_organization")
        organization = organization_factory(name="Old Name")

        self.call_view(rf, staff_member, {"name": "New Name"}, slug=organization.slug)

        organization.refresh_from_db()
        assert organization.name == "Old Name"
        assert organization.profile_change_requests.get().status == "pending"
        mock_ticket.assert_called_once()

    def test_a_non_staff_change_waits_for_review(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Non-staff changes stay pending and open a Zendesk ticket"""
        mock_ticket = mocker.patch(
            "squarelet.organizations.models.profile_change_request"
            ".create_zendesk_ticket",
            return_value=None,
        )
        regular_admin = user_factory(is_staff=False)
        organization = organization_factory(name="Old Name", admins=[regular_admin])

        self.call_view(
            rf,
            regular_admin,
            {"name": "New Name", "explanation": "Rebrand"},
            slug=organization.slug,
        )

        organization.refresh_from_db()
        assert organization.name == "Old Name"
        assert organization.profile_change_requests.get().status == "pending"
        mock_ticket.assert_called_once()

    def test_non_staff_submit_profile_change_does_not_create_action(
        self, rf, organization_factory, user_factory
    ):
        """Non-staff submitting profile change should NOT create action"""
        regular_admin = user_factory(is_staff=False)
        organization = organization_factory(admins=[regular_admin])

        response = self.call_view(
            rf,
            regular_admin,
            {"name": "New Organization Name", "explanation": "Testing changes"},
            slug=organization.slug,
        )
        assert response.status_code == 302

        # Verify no activity stream action was created
        action = Action.objects.filter(
            verb="submitted profile change request",
        ).first()
        assert action is None


@pytest.mark.django_db()
class TestReviewProfileChange(ViewTestMixin):
    """Test ReviewProfileChange view for staff accepting/rejecting changes"""

    view = views.ReviewProfileChange
    url = "/organizations/{slug}/review-profile-change/{pk}/"

    def test_staff_accept_profile_change_creates_action(
        self, rf, organization_factory, user_factory, profile_change_request_factory
    ):
        """Staff accepting profile change should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_review_profile_changes")
        organization = organization_factory()
        profile_change = profile_change_request_factory(
            organization=organization,
            status="pending",
            name="New Organization Name",
        )

        response = self.call_view(
            rf,
            staff_member,
            {"action": "accept", "internal_note": "Approved by staff"},
            slug=organization.slug,
            pk=profile_change.pk,
        )
        assert response.status_code == 302

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="accepted profile change request",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.action_object == profile_change
        assert action.target == organization
        assert action.public is False

    def test_staff_reject_profile_change_creates_action(
        self, rf, organization_factory, user_factory, profile_change_request_factory
    ):
        """Staff rejecting profile change should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_review_profile_changes")
        organization = organization_factory()
        profile_change = profile_change_request_factory(
            organization=organization,
            status="pending",
            name="New Organization Name",
        )

        response = self.call_view(
            rf,
            staff_member,
            {"action": "reject", "internal_note": "Rejected due to policy mismatch"},
            slug=organization.slug,
            pk=profile_change.pk,
        )
        assert response.status_code == 302

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="rejected profile change request",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.action_object == profile_change
        assert action.target == organization
        assert action.public is False

    def test_non_staff_cannot_review_profile_change(
        self, rf, organization_factory, user_factory, profile_change_request_factory
    ):
        """Non-staff user should not be able to review and should not create action"""
        regular_user = user_factory(is_staff=False)
        organization = organization_factory()
        profile_change = profile_change_request_factory(
            organization=organization,
            status="pending",
            name="New Organization Name",
        )

        with pytest.raises(PermissionDenied):
            self.call_view(
                rf,
                regular_user,
                {"action": "accept"},
                slug=organization.slug,
                pk=profile_change.pk,
            )

        # Verify no activity stream action was created
        action = Action.objects.filter(
            verb__in=[
                "accepted profile change request",
                "rejected profile change request",
            ],
        ).first()
        assert action is None


@pytest.mark.django_db()
class TestAutocomplete:
    def call_view(self, rf, data):
        request = rf.get("/organizations/autocomplete/", data)
        request.user = AnonymousUser()
        return views.autocomplete(request)

    def test_simple(self, rf, organization_factory):
        orgs = sorted(organization_factory.create_batch(5), key=lambda x: x.slug)
        response = self.call_view(rf, {})
        assert response.status_code == 200
        content = json.loads(response.content)
        assert content["data"] == [
            {"name": o.name, "slug": o.slug, "avatar": o.avatar_url} for o in orgs
        ]

    def test_query(self, rf, organization_factory):
        organization_factory.create_batch(5)
        org = organization_factory.create(name="example")
        response = self.call_view(rf, {"q": "exam"})
        assert response.status_code == 200
        content = json.loads(response.content)
        assert content["data"] == [
            {"name": org.name, "slug": org.slug, "avatar": org.avatar_url}
        ]

    def test_page(self, rf, organization_factory):
        organization_factory.create_batch(101)
        response = self.call_view(rf, {"page": "2"})
        assert response.status_code == 200
        content = json.loads(response.content)
        assert len(content["data"]) == 1


@pytest.mark.django_db()
class TestRemoveCard(ViewTestMixin):
    """Test the Organization Remove Card view"""

    view = views.RemoveCard
    url = "/organizations/{slug}/card/remove/"

    @staticmethod
    def _mock_card_on_file(mocker, present=True):
        """Patch the customer's card-on-file state."""
        mocker.patch(
            "squarelet.organizations.models.Customer.payment_details",
            new_callable=mocker.PropertyMock,
            return_value=mocker.Mock() if present else None,
        )

    def test_post_remove_card(self, rf, organization_factory, user_factory, mocker):
        """Removes the card and redirects when there is no active subscription"""
        self._mock_card_on_file(mocker)
        mocked_remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self.call_view(rf, user, {}, slug=organization.slug)
        assert response.status_code == 302
        mocked_remove.assert_called_once()
        self.assert_message(messages.SUCCESS, "Credit card removed")

    def test_post_remove_card_stripe_error(
        self, rf, organization_factory, user_factory, mocker
    ):
        """A Stripe error while removing surfaces an error message"""
        self._mock_card_on_file(mocker)
        mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method",
            side_effect=stripe.StripeError("boom"),
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self.call_view(rf, user, {}, slug=organization.slug)
        assert response.status_code == 302
        # pylint: disable=protected-access
        level, message, _extra = self.request._messages.add.call_args.args
        assert level == messages.ERROR
        assert message.startswith("Payment error:")

    def test_no_card_on_file(self, rf, organization_factory, user_factory, mocker):
        """Removal with no card on file errors and never calls remove"""
        self._mock_card_on_file(mocker, present=False)
        mocked_remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self.call_view(rf, user, {}, slug=organization.slug)
        assert response.status_code == 302
        mocked_remove.assert_not_called()
        self.assert_message(messages.ERROR, "You do not have a card on file to remove.")

    def test_blocked_by_active_subscription(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """A non-cancelled subscription blocks removal"""
        self._mock_card_on_file(mocker)
        mocked_remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(),
            subscription__cancelled=False,
        )
        response = self.call_view(rf, user, {}, slug=organization.slug)
        assert response.status_code == 302
        mocked_remove.assert_not_called()
        self.assert_message(
            messages.ERROR,
            "You must cancel your active subscriptions before "
            "removing your payment method.",
        )

    def test_a_free_subscription_does_not_block_removal(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """Nothing free is billed to the card."""
        self._mock_card_on_file(mocker)
        mocked_remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="free",
            plan=plan_factory(name="Free", base_price=0, price_per_user=0),
        )

        response = self.call_view(rf, user, {}, slug=organization.slug)

        assert response.status_code == 302
        mocked_remove.assert_called_once()

    def test_allowed_when_all_subscriptions_cancelled(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """Removal is allowed when every subscription is cancelled"""
        self._mock_card_on_file(mocker)
        mocked_remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(),
            subscription__cancelled=True,
        )
        response = self.call_view(rf, user, {}, slug=organization.slug)
        assert response.status_code == 302
        mocked_remove.assert_called_once()
        self.assert_message(messages.SUCCESS, "Credit card removed")

    @staticmethod
    def _ajax_post(rf, user, slug):
        """Build an AJAX POST request to the remove-card route."""
        request = rf.post(
            f"/organizations/{slug}/card/remove/",
            {},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        request.user = user
        # pylint: disable=protected-access
        request._messages = MagicMock()
        request.session = MagicMock()
        return views.RemoveCard.as_view()(request, slug=slug)

    def test_ajax_remove_card(self, rf, organization_factory, user_factory, mocker):
        """AJAX removal returns JSON with the redirect target and message"""
        self._mock_card_on_file(mocker)
        mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self._ajax_post(rf, user, organization.slug)
        assert response.status_code == 200
        assert json.loads(response.content)["message"] == "Credit card removed"

    def test_ajax_blocked_by_active_subscription(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """AJAX removal returns a 400 with the error when blocked"""
        self._mock_card_on_file(mocker)
        mocked_remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        user = user_factory()
        organization = organization_factory(admins=[user])
        subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(),
            subscription__cancelled=False,
        )
        response = self._ajax_post(rf, user, organization.slug)
        assert response.status_code == 400
        mocked_remove.assert_not_called()
        assert (
            "cancel your active subscriptions" in json.loads(response.content)["error"]
        )

    def test_get_not_allowed(self, rf, organization_factory, user_factory):
        """Removal is POST-only"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 405

    def test_staff_remove_card_creates_action(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Staff removing a card on someone's behalf is logged for accountability"""
        self._mock_card_on_file(mocker)
        mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_edit_subscription")
        organization = organization_factory()
        response = self.call_view(rf, staff_member, {}, slug=organization.slug)
        assert response.status_code == 302

        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="removed the payment method",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False

    def test_non_staff_remove_card_no_action(
        self, rf, organization_factory, user_factory, mocker
    ):
        """A regular admin removing their own card is not logged"""
        self._mock_card_on_file(mocker)
        mocker.patch(
            "squarelet.organizations.models.Organization.remove_payment_method"
        )
        admin = user_factory(is_staff=False)
        organization = organization_factory(admins=[admin])
        response = self.call_view(rf, admin, {}, slug=organization.slug)
        assert response.status_code == 302

        assert not Action.objects.filter(verb="removed the payment method").exists()


@pytest.mark.django_db()
class TestUpdateCard(ViewTestMixin):
    """Test staff-action logging on the Organization Update Card view"""

    view = views.UpdateCard
    url = "/organizations/{slug}/card/"

    def test_staff_update_card_creates_action(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Staff updating a card on someone's behalf is logged for accountability"""
        mocker.patch("squarelet.organizations.models.Customer.payment_details", None)
        mocker.patch("squarelet.organizations.models.Organization.save_card")
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_edit_subscription")
        organization = organization_factory()
        data = {"stripe_token": "token", "stripe_pk": "key"}
        response = self.call_view(rf, staff_member, data, slug=organization.slug)
        assert response.status_code == 302

        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="updated the payment method",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False

    def test_non_staff_update_card_no_action(
        self, rf, organization_factory, user_factory, mocker
    ):
        """A regular admin updating their own card is not logged"""
        mocker.patch("squarelet.organizations.models.Customer.payment_details", None)
        mocker.patch("squarelet.organizations.models.Organization.save_card")
        admin = user_factory(is_staff=False)
        organization = organization_factory(admins=[admin])
        data = {"stripe_token": "token", "stripe_pk": "key"}
        response = self.call_view(rf, admin, data, slug=organization.slug)
        assert response.status_code == 302

        assert not Action.objects.filter(verb="updated the payment method").exists()


@pytest.mark.django_db()
class TestManageSubscriptions(ViewTestMixin):
    """The subscriptions page, rendered with a real line on it.

    Nothing exercised `get_context_data` with one, so the page could 500 for
    every subscriber with a full suite passing.  It did: the view assigned
    to `next_date`, which became a read-only property on the line.
    """

    view = views.ManageSubscriptions
    url = "/organizations/{slug}/subscriptions/"

    def test_it_renders_for_an_organization_with_a_subscription(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        item = subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="Renders Plan", base_price=30),
            subscription__current_period_end=datetime(
                2026, 10, 20, 12, tzinfo=dt_timezone.utc
            ),
        )

        response = self.call_view(rf, admin, slug=organization.slug)

        assert response.status_code == 200
        (block,) = response.context_data["subscriptions"]
        assert block["lines"] == [item]
        assert block["subscription"].next_date == date(2026, 10, 20)

    def test_a_fixed_term_shows_when_it_ends(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
    ):
        """Billed monthly, it ends months after the current period does."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="Term Plan", base_price=30),
            subscription__cancelled=True,
            subscription__cancel_at=date(2027, 8, 9),
            subscription__current_period_end=datetime(
                2026, 11, 9, 18, tzinfo=dt_timezone.utc
            ),
        )

        response = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"Aug. 9, 2027" in response.content
        assert b"Nov. 9, 2026" not in response.content

    @pytest.mark.parametrize(
        ("cancel_at", "offered"),
        [(date(2027, 2, 28), True), (date(2027, 3, 31), False)],
        ids=["in its term", "already extended"],
    )
    def test_a_one_time_purchase_offers_another_term_once(
        self,
        rf,
        user_factory,
        organization_factory,
        subscription_item_factory,
        cancel_at,
        offered,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="one_off",
            subscription__stripe_status="active",
            subscription__cancelled=True,
            subscription__cancel_at=cancel_at,
            subscription__current_period_end=datetime(
                2027, 2, 28, 12, tzinfo=dt_timezone.utc
            ),
        )

        response = self.call_view(rf, admin, slug=organization.slug).render()

        assert (b"Extend for another term" in response.content) is offered

    def test_an_unpaid_purchase_is_not_offered_another_term(
        self,
        rf,
        user_factory,
        organization_factory,
        subscription_item_factory,
        invoice_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="one_off",
            subscription__collection_method="send_invoice",
            subscription__stripe_status="active",
            subscription__cancelled=True,
            subscription__cancel_at=date(2027, 2, 28),
            subscription__current_period_end=datetime(
                2027, 2, 28, 12, tzinfo=dt_timezone.utc
            ),
        )
        invoice_factory(
            organization=organization, subscription=line.subscription, status="open"
        )

        response = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"Extend for another term" not in response.content

    def test_a_priced_line_shows_its_own_price(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        """Not the tier's monthly base labelled per year."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        price = plan_price_factory(
            plan__name="Tier Plan",
            plan__base_price=1380,
            interval="annual",
            label="nonprofit",
            amount=800_000,
        )
        subscription_item_factory(
            subscription__organization=organization,
            subscription__interval="annual",
            plan=price.plan,
            plan_price=price,
        )

        response = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"$8,000.00" in response.content
        assert b"$1,380.00" not in response.content

    @pytest.mark.parametrize(
        "ends_on, shown", [(date(2027, 1, 31), True), (None, False)]
    )
    def test_a_comp_says_when_it_ends(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
        ends_on,
        shown,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="free",
            plan=plan_factory(name="Comp", base_price=0, price_per_user=0),
            ends_on=ends_on,
        )

        response = self.call_view(rf, admin, slug=organization.slug).render()

        # "Ends on", not "Free until": the comp is gone from 00:05 that day.
        assert (b"Ends on" in response.content) is shown
        assert (b"Jan. 31, 2027" in response.content) is shown

    def test_a_paid_line_shows_no_comp_end(
        self,
        rf,
        user_factory,
        organization_factory,
        organization_plan_factory,
        subscription_item_factory,
    ):
        """A paid line keeps billing past its end date, so don't announce one."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        subscription_item_factory(
            subscription__organization=organization,
            plan=organization_plan_factory(),
            ends_on=date(2027, 1, 31),
        )

        response = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"Jan. 31, 2027" not in response.content

    def test_more_plans_do_not_mean_more_queries(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
    ):
        """Whether each plan can come off now is read from the lines loaded."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        first = subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="First", base_price=30),
        )
        subscription_item_factory(
            subscription=first.subscription,
            plan=plan_factory(name="Second", base_price=30),
        )

        def render_queries():
            with CaptureQueriesContext(connection) as queries:
                self.call_view(rf, admin, slug=organization.slug).render()
            return len(queries)

        two = render_queries()
        for name in ("Third", "Fourth"):
            subscription_item_factory(
                subscription=first.subscription,
                plan=plan_factory(name=name, base_price=30),
            )

        assert render_queries() == two

    def test_remove_is_offered_only_beside_another_paid_plan(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
    ):
        """A lone paid plan only offers cancelling the subscription."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        first = subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="First", base_price=30),
        )

        page = self.call_view(rf, admin, slug=organization.slug).render()
        assert b"/end" in page.content
        assert page.content.count(b"/cancel") == 0

        subscription_item_factory(
            subscription=first.subscription,
            plan=plan_factory(name="Second", base_price=30),
        )
        page = self.call_view(rf, admin, slug=organization.slug).render()
        assert page.content.count(b"/cancel") == 2


@pytest.mark.django_db()
class TestPlans(ViewTestMixin):
    """The plans page, one group of plan cards per service."""

    view = views.Plans
    url = "/organizations/{slug}/plans/"

    def test_plans_are_grouped_under_their_service_cheapest_first(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        muckrock = ServiceFactory(name="MuckRock")
        documentcloud = ServiceFactory(name="DocumentCloud")
        pro = plan_price_factory(
            plan__name="Pro", plan__service=muckrock, amount=4000
        ).plan
        basic = plan_price_factory(
            plan__name="Basic", plan__service=muckrock, amount=1000
        ).plan
        premium = plan_price_factory(
            plan__name="Premium", plan__service=documentcloud
        ).plan

        response = self.call_view(rf, admin, slug=organization.slug)

        assert [
            (group["service"], group["plans"])
            for group in response.context_data["services"]
        ] == [(documentcloud, [premium]), (muckrock, [basic, pro])]

    @pytest.mark.parametrize("label", ["comped", "nonprofit"])
    def test_a_plan_with_no_price_for_the_org_is_left_out(
        self, rf, user_factory, organization_factory, plan_price_factory, label
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        service = ServiceFactory()
        sold = plan_price_factory(plan__name="Sold", plan__service=service).plan
        plan_price_factory(
            plan__name="Unsold", plan__service=service, label=label, amount=0
        )

        response = self.call_view(rf, admin, slug=organization.slug)

        assert response.context_data["services"] == [
            {"service": service, "plans": [sold]}
        ]

    def test_plans_are_ranked_by_their_monthly_price(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        service = ServiceFactory()
        dear = plan_price_factory(
            plan__name="Dear", plan__service=service, amount=5000
        ).plan
        plan_price_factory(plan=dear, interval="annual", amount=10000)
        cheap = plan_price_factory(
            plan__name="Cheap", plan__service=service, amount=1000
        ).plan
        plan_price_factory(plan=cheap, interval="annual", amount=60000)
        annual_only = plan_price_factory(
            plan__name="Annual Only",
            plan__service=service,
            interval="annual",
            amount=36000,
        ).plan

        response = self.call_view(rf, admin, slug=organization.slug)

        (group,) = response.context_data["services"]
        assert group["plans"] == [cheap, annual_only, dear]

    def test_a_plan_with_no_service_or_no_list_price_is_left_out(
        self, rf, user_factory, organization_factory, plan_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        service = ServiceFactory()
        plan_factory(name="Unpriced", service=service)
        plan_price_factory(plan__name="Negotiated", plan__service=service, code="deal")
        plan_price_factory(plan__name="Superseded", plan__service=service, active=False)
        plan_price_factory(plan__name="Unmarketed")

        response = self.call_view(rf, admin, slug=organization.slug)

        assert response.context_data["services"] == []

    def test_a_private_plan_is_not_displayed(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        service = ServiceFactory()
        public = plan_price_factory(plan__name="Public", plan__service=service).plan
        plan_price_factory(
            plan__name="Private", plan__service=service, plan__public=False
        )

        response = self.call_view(rf, admin, slug=organization.slug)

        (group,) = response.context_data["services"]
        assert group["plans"] == [public]

    def test_a_private_plan_is_shown_only_to_an_organization_granted_it(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        granted_admin = user_factory()
        granted = organization_factory(admins=[granted_admin])
        service = ServiceFactory()
        public = plan_price_factory(plan__name="Public", plan__service=service).plan
        private = plan_price_factory(
            plan__name="Private", plan__service=service, plan__public=False
        ).plan
        private.private_organizations.add(granted)

        response = self.call_view(rf, admin, slug=organization.slug)
        (group,) = response.context_data["services"]
        assert group["plans"] == [public]

        response = self.call_view(rf, granted_admin, slug=granted.slug)
        (group,) = response.context_data["services"]
        assert set(group["plans"]) == {public, private}

    def test_a_nonprofit_sees_the_nonprofit_rate_where_there_is_one(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin], nonprofit=True)
        monthly = plan_price_factory(plan__name="Tier", plan__service=ServiceFactory())
        nonprofit_monthly = plan_price_factory(
            plan=monthly.plan, label="nonprofit", amount=5000
        )
        annual = plan_price_factory(plan=monthly.plan, interval="annual", amount=100000)

        response = self.call_view(rf, admin, slug=organization.slug)

        (group,) = response.context_data["services"]
        assert group["plans"][0].display_prices == [annual, nonprofit_monthly]
        assert group["plans"][0].nonprofit

    def test_a_standard_organization_never_sees_the_nonprofit_rate(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        monthly = plan_price_factory(plan__name="Tier", plan__service=ServiceFactory())
        plan_price_factory(plan=monthly.plan, label="nonprofit", amount=5000)

        response = self.call_view(rf, admin, slug=organization.slug)

        (group,) = response.context_data["services"]
        assert group["plans"][0].display_prices == [monthly]
        assert not group["plans"][0].nonprofit

    def test_a_held_plan_offers_to_manage_it_instead_of_subscribing(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        service = ServiceFactory()
        held = plan_price_factory(plan__name="Held", plan__service=service).plan
        other = plan_price_factory(plan__name="Other", plan__service=service).plan
        subscription_item_factory(subscription__organization=organization, plan=held)

        page = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"/subscriptions/" in page.content
        assert f"/plans/{held.slug}/".encode() not in page.content
        assert f"/plans/{other.slug}/".encode() in page.content

    def test_a_comp_does_not_hold_its_plan(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        """A comp can end, so the org may still subscribe, as at checkout."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        comped = plan_price_factory(plan__name="Comped", plan__service=ServiceFactory())
        subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="free",
            plan=comped.plan,
        )

        page = self.call_view(rf, admin, slug=organization.slug).render()

        (group,) = page.context_data["services"]
        assert group["plans"][0].held_subscription is None
        assert f"/plans/{comped.plan.slug}/".encode() in page.content

    @pytest.mark.parametrize(
        ("cancel_at", "offered"),
        [(date(2027, 2, 28), True), (date(2027, 3, 31), False)],
        ids=["in its term", "already extended"],
    )
    def test_a_held_one_time_purchase_shows_when_it_ends_and_offers_extend_over_manage(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
        cancel_at,
        offered,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        plan = plan_price_factory(plan__service=ServiceFactory()).plan
        line = subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="one_off",
            subscription__stripe_status="active",
            subscription__cancelled=True,
            subscription__cancel_at=cancel_at,
            subscription__current_period_end=datetime(
                2027, 2, 28, 12, tzinfo=dt_timezone.utc
            ),
            plan=plan,
        )

        page = self.call_view(rf, admin, slug=organization.slug).render()

        extend_url = (
            f"/organizations/{organization.slug}"
            f"/subscriptions/{line.subscription.pk}/extend"
        )
        assert f"Ends on <strong>{date_format(cancel_at)}</strong>".encode() in (
            page.content
        )
        assert (extend_url.encode() in page.content) is offered
        assert (b"Manage subscription" in page.content) is not offered

    def test_a_held_renewing_plan_shows_when_it_renews_and_offers_no_extension(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        plan = plan_price_factory(plan__service=ServiceFactory()).plan
        subscription_item_factory(
            subscription__organization=organization,
            subscription__stripe_status="active",
            subscription__current_period_end=datetime(
                2027, 2, 28, 12, tzinfo=dt_timezone.utc
            ),
            plan=plan,
        )

        page = self.call_view(rf, admin, slug=organization.slug).render()

        assert b"Renews on <strong>Feb. 28, 2027</strong>" in page.content
        assert b"Extend subscription" not in page.content

    def test_subscribing_goes_to_the_plans_checkout(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        plan = plan_price_factory(plan__name="Tier", plan__service=ServiceFactory())

        page = self.call_view(rf, admin, slug=organization.slug).render()

        checkout = f"/organizations/{organization.slug}/plans/{plan.plan.slug}/"
        assert f'href="{checkout}"'.encode() in page.content

    def test_a_line_on_a_legacy_plan_row_holds_its_tier(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        # Keyed on slug: the migrations seed these rows on a fresh database.
        groups_only = {"public": True, "for_individuals": False, "for_groups": True}
        tier, _ = Plan.objects.update_or_create(
            slug="organization",
            defaults={
                "name": "Organization",
                "service": ServiceFactory(),
                **groups_only,
            },
        )
        plan_price_factory(plan=tier)
        legacy, _ = Plan.objects.update_or_create(
            slug="organization-annual",
            defaults={"name": "Organization Annual", "service": None, **groups_only},
        )
        subscription_item_factory(subscription__organization=organization, plan=legacy)

        response = self.call_view(rf, admin, slug=organization.slug)

        (group,) = response.context_data["services"]
        assert group["plans"] == [tier]
        assert group["plans"][0].held_subscription is not None

    def test_a_member_who_is_not_an_admin_is_denied(
        self, rf, user_factory, organization_factory
    ):
        member = user_factory()
        organization = organization_factory(users=[member])

        with pytest.raises(PermissionDenied):
            self.call_view(rf, member, slug=organization.slug)


def sunlight_enterprise(**fields):
    """The enterprise plan, keyed on slug as the migrations seed it on a fresh db."""
    plan, _ = Plan.objects.update_or_create(
        slug="sunlight-enterprise",
        defaults={
            "name": "Sunlight Enterprise",
            "public": True,
            "wix": True,
            "for_individuals": False,
            "for_groups": True,
            **fields,
        },
    )
    return plan


@pytest.mark.django_db()
class TestPlanCheckout(ViewTestMixin):
    """Buying one plan at one interval with the card on file."""

    view = views.PlanCheckout
    url = "/organizations/{slug}/plans/{plan_slug}/{interval}/"

    @pytest.fixture
    def admin(self, user_factory):
        return user_factory()

    @pytest.fixture
    def organization(self, organization_factory, admin, payment_method_factory):
        organization = organization_factory(admins=[admin])
        payment_method_factory(customer=organization.customer())
        return organization

    @pytest.fixture
    def add_subscription(self, mocker):
        return mocker.patch.object(Organization, "add_subscription")

    def view_page(self, rf, admin, organization, plan, interval="monthly"):
        return self.call_view(
            rf,
            admin,
            slug=organization.slug,
            plan_slug=plan.slug,
            interval=interval,
        )

    def subscribe(
        self,
        rf,
        admin,
        organization,
        plan,
        interval="monthly",
        params=None,
        data=None,
    ):
        return self.call_view(
            rf,
            admin,
            data or {},
            params,
            slug=organization.slug,
            plan_slug=plan.slug,
            interval=interval,
        )

    def test_an_annual_plan_is_paid_by_invoice_without_a_card(
        self, rf, admin, organization_factory, plan_price_factory, add_subscription
    ):
        organization = organization_factory(admins=[admin])
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        response = self.subscribe(
            rf,
            admin,
            organization,
            plan,
            "annual",
            data={"payment_method": "invoice"},
        )

        assert response.status_code == 302
        add_subscription.assert_called_once_with(
            plan,
            None,
            admin,
            payment_method="invoice",
            nonprofit=False,
            interval="annual",
        )

    @pytest.mark.parametrize("payment_method", ["invoice", "cheque"])
    def test_a_monthly_plan_is_paid_only_by_card(
        self,
        rf,
        admin,
        organization,
        plan_price_factory,
        add_subscription,
        payment_method,
    ):
        plan = plan_price_factory(plan__name="Tier").plan

        response = self.subscribe(
            rf, admin, organization, plan, data={"payment_method": payment_method}
        )

        assert response.status_code == 302
        add_subscription.assert_not_called()

    def test_invoicing_is_offered_only_on_an_annual_plan(
        self, rf, admin, organization, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        annual = self.view_page(rf, admin, organization, plan, "annual").render()
        monthly = self.view_page(rf, admin, organization, plan, "monthly").render()

        assert b'value="invoice"' in annual.content
        assert b'value="invoice"' not in monthly.content

    @pytest.mark.parametrize("verified", [True, False])
    def test_invoicing_is_offered_only_to_a_verified_organization(
        self, rf, admin, organization_factory, plan_price_factory, verified
    ):
        organization = organization_factory(
            admins=[admin], verified_journalist=verified
        )
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        page = self.view_page(rf, admin, organization, plan, "annual").render()

        assert (b'value="invoice"' in page.content) == verified

    def test_an_unverified_organization_cannot_pay_by_invoice(
        self, rf, admin, organization_factory, plan_price_factory, add_subscription
    ):
        organization = organization_factory(admins=[admin], verified_journalist=False)
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        response = self.subscribe(
            rf,
            admin,
            organization,
            plan,
            "annual",
            data={"payment_method": "invoice"},
        )

        assert response.status_code == 302
        add_subscription.assert_not_called()
        self.assert_message(
            messages.ERROR, "Only verified organizations can pay by invoice."
        )

    def test_an_enterprise_plan_offers_contact_in_place_of_checkout(
        self, rf, admin, organization, plan_price_factory
    ):
        plan = sunlight_enterprise()
        plan_price_factory(plan=plan, interval="annual", amount=1_000_000)

        page = self.view_page(rf, admin, organization, plan, "annual").render()

        content = page.content.decode()
        assert 'id="subscribe-form"' not in content
        assert 'id="card-form"' not in content
        assert 'href="https://calendar.app.google/fAWZF635MY89Sp5J9"' in content
        assert 'href="https://sunlightresearch.net/launch"' in content

    def test_an_enterprise_plan_shows_its_description_as_markdown(
        self, rf, admin, organization
    ):
        plan = sunlight_enterprise(description="Built for **newsrooms**.")

        page = self.view_page(rf, admin, organization, plan, "annual").render()

        assert b"Built for <strong>newsrooms</strong>." in page.content

    def test_an_unpriced_enterprise_plan_still_has_a_page(
        self, rf, admin, organization
    ):
        plan = sunlight_enterprise()

        response = self.view_page(rf, admin, organization, plan, "annual")

        assert response.status_code == 200

    def test_an_enterprise_plan_cannot_be_bought_here(
        self, rf, admin, organization, plan_price_factory, add_subscription
    ):
        plan = sunlight_enterprise()
        plan_price_factory(plan=plan, interval="annual", amount=1_000_000)

        response = self.subscribe(rf, admin, organization, plan, "annual")

        assert response.status_code == 302
        add_subscription.assert_not_called()

    def test_subscribing_returns_the_buyer_to_the_app_that_sent_them(
        self, rf, admin, organization, plan_price_factory, add_subscription
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        back = "https://dev.muckrock.com/accounts/"

        response = self.subscribe(
            rf, admin, organization, plan, params={"purchase_redirect": back}
        )

        add_subscription.assert_called_once()
        assert response.url == back

    def test_a_purchase_redirect_to_an_unknown_host_is_ignored(
        self, rf, admin, organization, plan_price_factory, add_subscription
    ):
        plan = plan_price_factory(plan__name="Tier").plan

        response = self.subscribe(
            rf,
            admin,
            organization,
            plan,
            params={"purchase_redirect": "https://evil.example.com/"},
        )

        add_subscription.assert_called_once()
        assert response.url == f"/organizations/{organization.slug}/subscriptions/"

    def test_a_plan_not_for_sale_is_refused_and_logged(
        self, rf, admin, organization, plan_price_factory, add_subscription, caplog
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        add_subscription.side_effect = NotForSale(
            "Tier is not for sale: it has no price"
        )

        response = self.subscribe(rf, admin, organization, plan)

        assert response.status_code == 302
        self.assert_message(
            messages.ERROR, "This plan isn't available to buy right now."
        )
        assert "Tier is not for sale" in caplog.text

    def test_a_card_needing_authentication_returns_to_the_app_afterwards(
        self, rf, admin, organization, plan_price_factory, add_subscription
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        add_subscription.side_effect = PaymentActionRequired("pi_1_secret_2", "pi_1")
        back = "https://dev.muckrock.com/accounts/"
        url = self.url.format(
            slug=organization.slug, plan_slug=plan.slug, interval="monthly"
        )
        request = rf.post(
            f"{url}?{urlencode({'purchase_redirect': back})}",
            {},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        request.user = admin
        # pylint: disable=protected-access
        request._messages = MagicMock()
        request.session = MagicMock()

        response = self.view.as_view()(
            request, slug=organization.slug, plan_slug=plan.slug, interval="monthly"
        )

        assert response.status_code == 402
        assert json.loads(response.content)["redirect"] == back

    def test_switching_interval_or_organization_keeps_the_purchase_redirect(
        self, rf, admin, organization, organization_factory, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)
        organization_factory(admins=[admin], name="Other")
        query = urlencode({"purchase_redirect": "https://dev.muckrock.com/accounts/"})

        response = self.call_view(
            rf,
            admin,
            params={"purchase_redirect": "https://dev.muckrock.com/accounts/"},
            slug=organization.slug,
            plan_slug=plan.slug,
            interval="monthly",
        )

        assert response.context_data["other_interval_url"].endswith(f"?{query}")
        urls = [url for _org, url in response.context_data["organization_choices"]]
        assert len(urls) > 1
        assert all(url.endswith(f"?{query}") for url in urls)

    def test_a_nonprofit_is_quoted_its_rate_beside_the_struck_list_price(
        self, rf, admin, organization, plan_price_factory
    ):
        organization.nonprofit = True
        organization.save()
        standard = plan_price_factory(plan__name="Tier", amount=10_000)
        nonprofit = plan_price_factory(
            plan=standard.plan, label="nonprofit", amount=5_000
        )

        response = self.view_page(rf, admin, organization, standard.plan)

        assert response.context_data["price"] == nonprofit
        assert response.context_data["list_price"] == standard
        assert b"<s>$100</s>" in response.render().content

    def test_a_standard_organization_is_quoted_the_list_price_alone(
        self, rf, admin, organization, plan_price_factory
    ):
        standard = plan_price_factory(plan__name="Tier", amount=10_000)
        plan_price_factory(plan=standard.plan, label="nonprofit", amount=5_000)

        response = self.view_page(rf, admin, organization, standard.plan)

        assert response.context_data["price"] == standard
        assert response.context_data["list_price"] is None
        assert b"<s>" not in response.render().content

    def test_the_interval_switch_appears_only_when_the_other_is_sold(
        self, rf, admin, organization, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan

        response = self.view_page(rf, admin, organization, plan)
        assert "other_interval_url" not in response.context_data

        plan_price_factory(plan=plan, interval="annual", amount=100_000)
        response = self.view_page(rf, admin, organization, plan)
        assert response.context_data["other_interval_url"] == (
            f"/organizations/{organization.slug}/plans/{plan.slug}/annual/"
        )

    @pytest.mark.parametrize("interval", ["annual", "weekly"])
    def test_an_interval_the_plan_is_not_sold_at_is_not_found(
        self, rf, admin, organization, plan_price_factory, interval
    ):
        plan = plan_price_factory(plan__name="Tier").plan

        with pytest.raises(Http404):
            self.view_page(rf, admin, organization, plan, interval)

    def test_a_private_plan_is_not_found_by_an_organization_not_granted_it(
        self, rf, admin, organization, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Private", plan__public=False).plan

        with pytest.raises(Http404):
            self.view_page(rf, admin, organization, plan)

    def test_subscribing_buys_the_plan_at_the_pages_interval_and_rate(
        self, rf, admin, organization, plan_price_factory, add_subscription
    ):
        organization.nonprofit = True
        organization.save()
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)
        plan_price_factory(
            plan=plan, interval="annual", label="nonprofit", amount=50_000
        )

        response = self.subscribe(rf, admin, organization, plan, "annual")

        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/subscriptions/"
        add_subscription.assert_called_once_with(
            plan,
            None,
            admin,
            payment_method="card",
            nonprofit=True,
            interval="annual",
        )

    def test_subscribing_without_a_payment_method_is_refused(
        self,
        rf,
        admin,
        organization_factory,
        plan_price_factory,
        add_subscription,
    ):
        organization = organization_factory(admins=[admin])
        plan = plan_price_factory(plan__name="Tier").plan

        response = self.subscribe(rf, admin, organization, plan)

        assert response.status_code == 302
        add_subscription.assert_not_called()

    def test_a_full_sunlight_plan_puts_the_buyer_on_its_waitlist(
        self,
        rf,
        admin,
        organization_factory,
        plan_price_factory,
        add_subscription,
        mocker,
        settings,
        django_capture_on_commit_callbacks,
    ):
        settings.MAX_SUNLIGHT_SUBSCRIPTIONS = 0
        add_to_waitlist = mocker.patch("squarelet.payments.views.add_to_waitlist")
        # No card on file: joining a waitlist charges nothing.
        organization = organization_factory(admins=[admin])
        plan = plan_price_factory(
            plan__name="Sunlight Tier",
            plan__service=ServiceFactory(slug=SUNLIGHT_SERVICE_SLUG),
            plan__wix=True,
        ).plan

        with django_capture_on_commit_callbacks(execute=True):
            response = self.subscribe(rf, admin, organization, plan)

        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/plans/"
        add_subscription.assert_not_called()
        add_to_waitlist.delay.assert_called_once_with(
            organization.pk, plan.pk, admin.pk
        )

    def test_a_waitlist_click_never_purchases_once_a_place_opens(
        self,
        rf,
        admin,
        organization,
        plan_price_factory,
        add_subscription,
        mocker,
        settings,
        django_capture_on_commit_callbacks,
    ):
        settings.MAX_SUNLIGHT_SUBSCRIPTIONS = 100
        add_to_waitlist = mocker.patch("squarelet.payments.views.add_to_waitlist")
        plan = plan_price_factory(
            plan__name="Sunlight Tier",
            plan__service=ServiceFactory(slug=SUNLIGHT_SERVICE_SLUG),
            plan__wix=True,
        ).plan

        with django_capture_on_commit_callbacks(execute=True):
            response = self.subscribe(
                rf, admin, organization, plan, data={"action": "waitlist"}
            )

        assert response.status_code == 302
        add_subscription.assert_not_called()
        add_to_waitlist.delay.assert_called_once_with(
            organization.pk, plan.pk, admin.pk
        )

    def test_a_waitlist_click_on_a_plan_without_one_is_refused(
        self, rf, admin, organization, plan_price_factory, add_subscription, mocker
    ):
        add_to_waitlist = mocker.patch("squarelet.payments.views.add_to_waitlist")
        plan = plan_price_factory(plan__name="Tier").plan

        response = self.subscribe(
            rf, admin, organization, plan, data={"action": "waitlist"}
        )

        assert response.status_code == 302
        add_subscription.assert_not_called()
        add_to_waitlist.delay.assert_not_called()

    def test_a_full_sunlight_plan_offers_its_waitlist(
        self, rf, admin, organization, plan_price_factory, settings
    ):
        settings.MAX_SUNLIGHT_SUBSCRIPTIONS = 0
        plan = plan_price_factory(
            plan__name="Sunlight Tier",
            plan__service=ServiceFactory(slug=SUNLIGHT_SERVICE_SLUG),
            plan__wix=True,
            interval="annual",
            amount=100_000,
        ).plan

        content = (
            self.view_page(rf, admin, organization, plan, "annual").render().content
        )

        assert b"Join the waitlist" in content
        assert b'name="action" value="waitlist"' in content
        assert b'name="payment_method"' not in content
        assert b'id="card-form"' not in content
        assert b"data-payment-label" not in content
        assert b"Subscribe to this plan" not in content

    def test_a_held_plan_is_not_bought_again(
        self,
        rf,
        admin,
        organization,
        plan_price_factory,
        subscription_item_factory,
        add_subscription,
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        subscription_item_factory(subscription__organization=organization, plan=plan)

        response = self.subscribe(rf, admin, organization, plan)

        assert response.status_code == 302
        add_subscription.assert_not_called()

    def test_a_held_plan_is_not_priced_on_stripe(
        self,
        rf,
        admin,
        organization,
        plan_price_factory,
        subscription_item_factory,
        mocker,
    ):
        """Stripe refuses to preview adding a Price the subscription already has."""
        due_on_start = mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.objects.due_on_start"
        )
        plan = plan_price_factory(plan__name="Tier").plan
        subscription_item_factory(subscription__organization=organization, plan=plan)

        response = self.view_page(rf, admin, organization, plan)

        assert response.context_data["held_subscription"] is not None
        due_on_start.assert_not_called()

    @pytest.mark.parametrize(
        ("cancel_at", "offered"),
        [(date(2027, 2, 28), True), (date(2027, 3, 31), False)],
        ids=["in its term", "already extended"],
    )
    def test_a_held_one_time_purchase_shows_when_it_ends_and_offers_extend_over_manage(
        self,
        rf,
        admin,
        organization,
        plan_price_factory,
        subscription_item_factory,
        cancel_at,
        offered,
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        line = subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="one_off",
            subscription__stripe_status="active",
            subscription__cancelled=True,
            subscription__cancel_at=cancel_at,
            subscription__current_period_end=datetime(
                2027, 2, 28, 12, tzinfo=dt_timezone.utc
            ),
            plan=plan,
        )

        page = self.view_page(rf, admin, organization, plan).render()

        extend_url = (
            f"/organizations/{organization.slug}"
            f"/subscriptions/{line.subscription.pk}/extend"
        )
        assert f"Ends on <strong>{date_format(cancel_at)}</strong>".encode() in (
            page.content
        )
        assert (extend_url.encode() in page.content) is offered
        assert (b"Manage subscription" in page.content) is not offered

    @pytest.mark.parametrize(
        "due, prorated", [(10_000, False), (4_000, True), (None, False)]
    )
    def test_the_proration_caption_shows_only_when_less_than_the_price_is_due(
        self, rf, admin, organization, plan_price_factory, mocker, due, prorated
    ):
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.objects.due_on_start",
            return_value=due,
        )
        plan = plan_price_factory(plan__name="Tier", amount=10_000).plan

        page = self.view_page(rf, admin, organization, plan).render()

        assert page.context_data["prorated"] is prorated
        assert (b"Prorated to your current billing period" in page.content) is prorated

    def test_an_invoice_starts_its_own_year_at_the_full_price(
        self, rf, admin, organization, plan_price_factory, subscription_factory, mocker
    ):
        # The card quote is prorated into the live annual card subscription.
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.objects.due_on_start",
            return_value=40_000,
        )
        subscription_factory(
            organization=organization, interval="annual", subscription_id="sub_card"
        )
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        page = self.view_page(rf, admin, organization, plan, "annual").render()

        assert page.context_data["invoice_joining"] is None
        assert b"$400.00" in page.content
        assert b"$1,000.00" in page.content

    def test_an_invoice_joining_a_live_invoiced_year_waits_for_its_renewal(
        self, rf, admin, organization, plan_price_factory, subscription_factory, mocker
    ):
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.objects.due_on_start",
            return_value=100_000,
        )
        invoiced = subscription_factory(
            organization=organization,
            interval="annual",
            collection_method="send_invoice",
            subscription_id="sub_invoiced",
            current_period_end=datetime(2027, 3, 1, 12, tzinfo=dt_timezone.utc),
        )
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        page = self.view_page(rf, admin, organization, plan, "annual").render()

        assert page.context_data["invoice_joining"] == invoiced
        assert b"March 1, 2027" in page.content

    def test_a_card_needing_authentication_hands_back_its_secret(
        self, rf, admin, organization, plan_price_factory, add_subscription
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        add_subscription.side_effect = PaymentActionRequired("pi_1_secret_2", "pi_1")
        request = rf.post(
            self.url.format(
                slug=organization.slug, plan_slug=plan.slug, interval="monthly"
            ),
            {},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        request.user = admin
        # pylint: disable=protected-access
        request._messages = MagicMock()
        request.session = MagicMock()

        response = self.view.as_view()(
            request, slug=organization.slug, plan_slug=plan.slug, interval="monthly"
        )

        assert response.status_code == 402
        assert json.loads(response.content)["client_secret"] == "pi_1_secret_2"

    def test_the_admin_can_switch_to_another_account_that_may_buy_the_plan(
        self,
        rf,
        admin,
        organization,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        plan = plan_price_factory(
            plan__name="Tier", plan__for_individuals=True, plan__for_groups=True
        ).plan
        other = organization_factory(admins=[admin], name="Other")
        holding = organization_factory(admins=[admin], name="Holding")
        subscription_item_factory(subscription__organization=holding, plan=plan)
        organization_factory(users=[admin], name="Member only")

        response = self.view_page(rf, admin, organization, plan)

        assert response.context_data["organization_choices"] == [
            (
                organization,
                f"/organizations/{organization.slug}/plans/{plan.slug}/monthly/",
            ),
            (
                admin.individual_organization,
                f"/users/{admin.username}/plans/{plan.slug}/monthly/",
            ),
            (other, f"/organizations/{other.slug}/plans/{plan.slug}/monthly/"),
        ]

    def test_the_query_count_does_not_grow_with_the_admins_organizations(
        self,
        rf,
        admin,
        organization,
        organization_factory,
        plan_price_factory,
        subscription_item_factory,
    ):
        plan = plan_price_factory(
            plan__name="Tier", plan__for_individuals=False, plan__for_groups=True
        ).plan
        holding = organization_factory(admins=[admin], name="Holding")
        subscription_item_factory(subscription__organization=holding, plan=plan)
        organization_factory(admins=[admin], name="Alpha")

        with CaptureQueriesContext(connection) as few:
            self.view_page(rf, admin, organization, plan)
        for name in ("Beta", "Charlie", "Delta", "Echo"):
            organization_factory(admins=[admin], name=name)
        with CaptureQueriesContext(connection) as many:
            response = self.view_page(rf, admin, organization, plan)

        assert len(response.context_data["organization_choices"]) == 6
        assert len(many) == len(few)

    def test_an_account_not_granted_a_private_plan_is_not_offered(
        self, rf, admin, organization, organization_factory, plan_price_factory
    ):
        plan = plan_price_factory(
            plan__name="Private", plan__public=False, plan__for_groups=True
        ).plan
        plan.private_organizations.add(organization)
        organization_factory(admins=[admin], name="Other")

        response = self.view_page(rf, admin, organization, plan)

        assert [org for org, _url in response.context_data["organization_choices"]] == [
            organization
        ]
        assert b'id="organization-select"' not in response.render().content


@pytest.mark.django_db()
class TestPlanCheckoutRedirect(ViewTestMixin):
    """A plan's checkout link picks the interval."""

    view = views.PlanCheckoutRedirect
    url = "/organizations/{slug}/plans/{plan_slug}/"

    def visit(self, rf, user_factory, organization_factory, plan, **org_kwargs):
        admin = user_factory()
        organization = organization_factory(admins=[admin], **org_kwargs)
        response = self.call_view(
            rf, admin, slug=organization.slug, plan_slug=plan.slug
        )
        return organization, response

    def test_it_goes_to_annual_where_the_plan_is_sold_annually(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(plan=plan, interval="annual", amount=100_000)

        organization, response = self.visit(
            rf, user_factory, organization_factory, plan
        )

        assert response.status_code == 302
        assert response.url == (
            f"/organizations/{organization.slug}/plans/{plan.slug}/annual/"
        )

    def test_it_carries_the_purchase_redirect_to_checkout(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        params = {"purchase_redirect": "https://dev.muckrock.com/accounts/"}

        response = self.call_view(
            rf, admin, params=params, slug=organization.slug, plan_slug=plan.slug
        )

        assert response.url == (
            f"/organizations/{organization.slug}/plans/{plan.slug}/monthly/"
            f"?{urlencode(params)}"
        )

    def test_an_unpriced_enterprise_plan_goes_to_its_page(
        self, rf, user_factory, organization_factory
    ):
        plan = sunlight_enterprise()

        _organization, response = self.visit(
            rf, user_factory, organization_factory, plan
        )

        assert response.url.endswith("/plans/sunlight-enterprise/annual/")

    def test_it_goes_to_monthly_otherwise(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan

        organization, response = self.visit(
            rf, user_factory, organization_factory, plan
        )

        assert response.url == (
            f"/organizations/{organization.slug}/plans/{plan.slug}/monthly/"
        )

    def test_a_nonprofit_only_annual_rate_counts_for_a_nonprofit(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        plan = plan_price_factory(plan__name="Tier").plan
        plan_price_factory(
            plan=plan, interval="annual", label="nonprofit", amount=50_000
        )

        _organization, response = self.visit(
            rf, user_factory, organization_factory, plan, nonprofit=True
        )

        assert response.url.endswith(f"/plans/{plan.slug}/annual/")

    def test_a_plan_sold_at_neither_interval_is_not_found(
        self, rf, user_factory, organization_factory, plan_factory
    ):
        with pytest.raises(Http404):
            self.visit(rf, user_factory, organization_factory, plan_factory())

    def test_a_member_who_cannot_subscribe_is_refused(
        self, rf, user_factory, organization_factory, plan_price_factory
    ):
        member = user_factory()
        organization = organization_factory(users=[member])
        plan = plan_price_factory(plan__name="Tier").plan

        with pytest.raises(PermissionDenied):
            self.call_view(rf, member, slug=organization.slug, plan_slug=plan.slug)


@pytest.mark.django_db()
class TestRemovingAPlan(ViewTestMixin):
    """The confirm page prices the credit at one moment and removes at it."""

    view = views.CancelSubscription
    url = "/organizations/{slug}/subscriptions/{pk}/cancel"

    @pytest.fixture
    def line(
        self,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        leaving = subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="Leaving", base_price=30),
        )
        subscription_item_factory(
            subscription=leaving.subscription,
            plan=plan_factory(name="Staying", base_price=30),
        )
        leaving.admin = admin
        return leaving

    def test_the_page_shows_the_credit(self, rf, line, mocker):
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.removal_credit",
            return_value=1240,
        )

        page = self.call_view(
            rf, line.admin, slug=line.subscription.organization.slug, pk=line.pk
        ).render()

        assert b"$12.40" in page.content
        assert b'name="proration_date"' in page.content

    def test_the_plans_are_read_once(self, rf, line, mocker):
        """Whether the plan comes off now is asked once."""
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.removal_credit",
            return_value=1240,
        )

        with CaptureQueriesContext(connection) as queries:
            self.call_view(
                rf, line.admin, slug=line.subscription.organization.slug, pk=line.pk
            ).render()

        reads = [
            query
            for query in queries.captured_queries
            if 'FROM "organizations_subscriptionitem"' in query["sql"]
        ]
        # The plan itself, then the plans beside it.
        assert len(reads) == 2

    def test_the_credit_reuses_the_page_s_answer(self, rf, line, mocker):
        """`removes_now` queries the other lines; the credit must not ask again."""
        removes_now = mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.removes_now",
            new_callable=mocker.PropertyMock,
            return_value=True,
        )

        self.call_view(
            rf, line.admin, slug=line.subscription.organization.slug, pk=line.pk
        ).render()

        assert removes_now.call_count == 1

    def test_the_price_comes_with_the_plan(self, rf, line, mocker):
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.removal_credit",
            return_value=1240,
        )

        with CaptureQueriesContext(connection) as queries:
            self.call_view(
                rf, line.admin, slug=line.subscription.organization.slug, pk=line.pk
            ).render()

        assert not [
            query
            for query in queries.captured_queries
            if query["sql"].startswith("SELECT")
            and 'FROM "organizations_planprice"' in query["sql"]
        ]

    def test_a_fresh_stamp_reaches_the_removal(self, rf, line, mocker):
        remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription",
            return_value=True,
        )
        stamp = int(time.time()) - 60

        self.call_view(
            rf,
            line.admin,
            {"proration_date": self.view.proration_signer.sign(str(stamp))},
            slug=line.subscription.organization.slug,
            pk=line.pk,
        )

        assert remove.call_args.kwargs["proration_date"] == stamp

    def test_a_stamp_over_an_hour_old_is_dropped(self, rf, line, mocker):
        """Stripe then prices the credit at the moment of removal."""
        remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription",
            return_value=True,
        )
        with freeze_time(timezone.now() - timedelta(hours=2)):
            token = self.view.proration_signer.sign(str(int(time.time())))

        self.call_view(
            rf,
            line.admin,
            {"proration_date": token},
            slug=line.subscription.organization.slug,
            pk=line.pk,
        )

        assert remove.call_args.kwargs["proration_date"] is None

    def test_an_edited_stamp_is_ignored(self, rf, line, mocker):
        """An earlier moment would mean a larger credit."""
        remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription",
            return_value=True,
        )

        self.call_view(
            rf,
            line.admin,
            {"proration_date": str(int(time.time()) - 1800)},
            slug=line.subscription.organization.slug,
            pk=line.pk,
        )

        assert remove.call_args.kwargs["proration_date"] is None

    def test_a_stripe_failure_is_shown_not_raised(self, rf, line, mocker):
        mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription",
            side_effect=stripe.APIConnectionError("down"),
        )

        response = self.call_view(
            rf, line.admin, {}, slug=line.subscription.organization.slug, pk=line.pk
        )

        assert response.status_code == 302
        # pylint:disable=protected-access
        assert self.request._messages.add.call_args.args[0] == messages.ERROR


@pytest.mark.django_db()
class TestEndSubscription(ViewTestMixin):
    """Cancel subscription ends every plan on it at period end."""

    view = views.EndSubscription
    url = "/organizations/{slug}/subscriptions/{pk}/end"

    def test_every_plan_ends_with_the_subscription(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        cancel = mocker.patch("squarelet.organizations.models.Subscription.cancel")
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        first = subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="First", base_price=30),
        )
        subscription_item_factory(
            subscription=first.subscription,
            plan=plan_factory(name="Second", base_price=30),
        )

        response = self.call_view(
            rf, admin, {}, slug=organization.slug, pk=first.subscription.pk
        )

        assert response.status_code == 302
        cancel.assert_called_once_with()
        assert first.subscription.items.count() == 2
        assert organization.change_logs.filter(user=admin).count() == 2


@pytest.mark.django_db()
class TestExtendSubscription(ViewTestMixin):
    """A customer runs a one-time purchase for one more term."""

    view = views.ExtendSubscription
    url = "/organizations/{slug}/subscriptions/{pk}/extend"

    @staticmethod
    def one_off(user_factory, organization_factory, subscription_item_factory):
        """An admin and their organization's one-time purchase."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(
            subscription__organization=organization,
            subscription__kind="one_off",
            subscription__subscription_id="sub_once",
            subscription__cancelled=True,
            subscription__cancel_at=date(2027, 2, 28),
            subscription__current_period_end=datetime(
                2027, 2, 28, 12, tzinfo=dt_timezone.utc
            ),
        )
        return admin, organization, line.subscription

    def test_the_confirmation_shows_the_charge_and_the_new_end(
        self, rf, user_factory, organization_factory, subscription_item_factory, mocker
    ):
        admin, organization, subscription = self.one_off(
            user_factory, organization_factory, subscription_item_factory
        )
        mocker.patch(
            "squarelet.organizations.models.Subscription.stripe_subscription",
            MagicMock(status="active"),
        )
        mocker.patch(
            "squarelet.organizations.models.Subscription.next_term_end",
            datetime(2027, 3, 31, 12, tzinfo=dt_timezone.utc),
        )

        response = self.call_view(rf, admin, slug=organization.slug, pk=subscription.pk)

        assert response.status_code == 200
        assert response.context_data["renews_on"] == date(2027, 2, 28)
        assert response.context_data["ends_on"] == date(2027, 3, 31)

    @pytest.mark.parametrize(
        ("stripe_subscription", "message"),
        [
            (None, "This purchase has ended."),
            (
                MagicMock(status="incomplete"),
                "This purchase can be extended once its payment has gone through.",
            ),
        ],
        ids=["gone from Stripe", "not yet paid"],
    )
    def test_the_confirmation_is_not_shown_for_a_purchase_it_cannot_extend(
        self,
        rf,
        user_factory,
        organization_factory,
        subscription_item_factory,
        mocker,
        stripe_subscription,
        message,
    ):
        admin, organization, subscription = self.one_off(
            user_factory, organization_factory, subscription_item_factory
        )
        mocker.patch(
            "squarelet.organizations.models.Subscription.stripe_subscription",
            stripe_subscription,
        )

        response = self.call_view(rf, admin, slug=organization.slug, pk=subscription.pk)

        assert response.status_code == 302
        self.assert_message(messages.ERROR, message)

    def test_a_stripe_outage_on_the_confirmation_is_shown_not_raised(
        self, rf, user_factory, organization_factory, subscription_item_factory, mocker
    ):
        admin, organization, subscription = self.one_off(
            user_factory, organization_factory, subscription_item_factory
        )
        mocker.patch(
            "squarelet.organizations.models.Subscription.stripe_subscription",
            new_callable=mocker.PropertyMock,
            side_effect=stripe.APIConnectionError("Stripe is down"),
        )
        mocker.patch(
            "squarelet.payments.views.format_stripe_error", return_value="try later"
        )

        response = self.call_view(rf, admin, slug=organization.slug, pk=subscription.pk)

        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Stripe error: try later")

    def test_it_extends_and_logs(
        self, rf, user_factory, organization_factory, subscription_item_factory, mocker
    ):
        extend = mocker.patch(
            "squarelet.organizations.models.Subscription.extend",
            return_value=date(2027, 12, 8),
        )
        admin, organization, subscription = self.one_off(
            user_factory, organization_factory, subscription_item_factory
        )

        response = self.call_view(
            rf, admin, {}, slug=organization.slug, pk=subscription.pk
        )

        assert response.status_code == 302
        extend.assert_called_once_with()
        assert organization.change_logs.filter(user=admin).count() == 1
        self.assert_message(messages.SUCCESS, "Extended. It now ends on Dec. 8, 2027.")

    def test_a_renewing_subscription_is_not_extended(
        self, rf, user_factory, organization_factory, subscription_item_factory, mocker
    ):
        extend = mocker.patch("squarelet.organizations.models.Subscription.extend")
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(subscription__organization=organization)

        response = self.call_view(
            rf, admin, {}, slug=organization.slug, pk=line.subscription.pk
        )

        assert response.status_code == 302
        extend.assert_not_called()

    def test_a_refusal_is_shown_not_raised(
        self, rf, user_factory, organization_factory, subscription_item_factory, mocker
    ):
        mocker.patch(
            "squarelet.organizations.models.Subscription.extend",
            side_effect=SubscriptionError("This already runs until 2027-03-31."),
        )
        admin, organization, subscription = self.one_off(
            user_factory, organization_factory, subscription_item_factory
        )

        response = self.call_view(
            rf, admin, {}, slug=organization.slug, pk=subscription.pk
        )

        assert response.status_code == 302
        self.assert_message(messages.ERROR, "This already runs until 2027-03-31.")


@pytest.mark.django_db()
class TestResubscribe(ViewTestMixin):
    view = views.Resubscribe
    url = "/organizations/{slug}/resubscribe/{pk}/"

    def test_a_refusal_is_shown_not_raised(
        self, rf, user_factory, organization_factory, subscription_item_factory, mocker
    ):
        """Resubscribing beside a live replacement is refused with a message."""
        mocker.patch(
            "squarelet.organizations.models.SubscriptionItem.uncancel",
            side_effect=SubscriptionError("already has a live subscription"),
        )
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(subscription__organization=organization)

        response = self.call_view(rf, admin, {}, slug=organization.slug, pk=line.pk)

        assert response.status_code == 302
        self.assert_message(messages.ERROR, "already has a live subscription")

    def test_a_line_the_org_does_not_hold_is_not_found(
        self, rf, user_factory, organization_factory, subscription_item_factory
    ):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        elsewhere = subscription_item_factory()

        with pytest.raises(Http404):
            self.call_view(rf, admin, {}, slug=organization.slug, pk=elsewhere.pk)


@pytest.mark.django_db()
class TestCancelSubscription(ViewTestMixin):
    """Test staff-action logging on the Organization Cancel SubscriptionItem view"""

    view = views.CancelSubscription
    url = "/organizations/{slug}/subscriptions/{pk}/cancel"

    def test_the_change_log_names_who_did_it(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription",
            return_value=True,
        )
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(
            subscription__organization=organization,
            plan=plan_factory(name="Leaving", base_price=30),
        )

        self.call_view(rf, admin, {}, slug=organization.slug, pk=line.pk)

        assert remove.call_args.kwargs["user"] == admin

    def test_a_plan_already_ending_is_left_alone(
        self,
        rf,
        user_factory,
        organization_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """No removal, no change log, no 'cancelled' in the audit trail."""
        remove = mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription"
        )
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(
            subscription__organization=organization,
            subscription__cancelled=True,
            plan=plan_factory(name="Ending", base_price=30),
        )

        response = self.call_view(rf, admin, {}, slug=organization.slug, pk=line.pk)

        assert response.status_code == 302
        remove.assert_not_called()
        assert not Action.objects.filter(verb="cancelled a subscription").exists()

    def test_a_fixed_term_says_when_it_really_ends(
        self, rf, user_factory, organization_factory, subscription_item_factory
    ):
        """Its own date, not the end of the month it is billed for."""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        line = subscription_item_factory(
            subscription__organization=organization,
            subscription__cancelled=True,
            subscription__cancel_at=date(2027, 8, 9),
            subscription__current_period_end=datetime(
                2026, 11, 9, 18, tzinfo=dt_timezone.utc
            ),
        )

        self.call_view(rf, admin, {}, slug=organization.slug, pk=line.pk)

        self.assert_message(messages.INFO, "This already ends on 2027-08-09.")

    def test_staff_cancel_subscription_creates_action(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """Staff cancelling a subscription on someone's behalf is logged"""
        mocker.patch(
            "squarelet.organizations.models.Organization.remove_subscription",
            return_value=False,
        )
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_edit_subscription")
        organization = organization_factory()
        plan = plan_factory(name="Professional")
        subscription = subscription_item_factory(
            subscription__organization=organization, plan=plan
        )

        response = self.call_view(
            rf, staff_member, {}, slug=organization.slug, pk=subscription.pk
        )
        assert response.status_code == 302

        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="cancelled a subscription",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False
        assert action.description == "Professional"

    def test_non_staff_cancel_subscription_no_action(
        self,
        rf,
        organization_factory,
        user_factory,
        plan_factory,
        subscription_item_factory,
        mocker,
    ):
        """A regular admin cancelling their own subscription is not logged"""
        mocker.patch("squarelet.organizations.models.Organization.remove_subscription")
        admin = user_factory(is_staff=False)
        organization = organization_factory(admins=[admin])
        subscription = subscription_item_factory(
            subscription__organization=organization, plan=plan_factory()
        )

        response = self.call_view(
            rf, admin, {}, slug=organization.slug, pk=subscription.pk
        )
        assert response.status_code == 302

        assert not Action.objects.filter(verb="cancelled a subscription").exists()


@pytest.mark.django_db()
class TestUpdateReceiptEmail(ViewTestMixin):
    """Test staff-action logging on the Organization Update Receipt Email view"""

    view = views.UpdateReceiptEmail
    url = "/organizations/{slug}/receipt-email/"

    @pytest.fixture(autouse=True)
    def _mock_payment_provider(self, mocker):
        """Avoid syncing the billing email to Stripe"""
        mocker.patch("squarelet.organizations.models.organization.get_payment_provider")

    def test_staff_update_receipt_email_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff updating receipt emails on someone's behalf is logged"""
        staff_member = user_factory(is_staff=True)
        staff_member = _assign_org_perm(staff_member, "can_edit_subscription")
        organization = organization_factory()
        data = {"receipt_email": "receipts@example.com"}
        response = self.call_view(rf, staff_member, data, slug=organization.slug)
        assert response.status_code == 302
        assert organization.receipt_email.email == "receipts@example.com"

        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="updated the receipt email",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False

    def test_non_staff_update_receipt_email_no_action(
        self, rf, organization_factory, user_factory
    ):
        """A regular admin updating their own receipt emails is not logged"""
        admin = user_factory(is_staff=False)
        organization = organization_factory(admins=[admin])
        data = {"receipt_email": "receipts@example.com"}
        response = self.call_view(rf, admin, data, slug=organization.slug)
        assert response.status_code == 302
        assert organization.receipt_email.email == "receipts@example.com"

        assert not Action.objects.filter(verb="updated the receipt email").exists()

    def test_staff_admin_of_own_org_no_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff managing an org they administer is not logged — it's their
        own account, not an action taken on someone else's behalf"""
        staff_admin = user_factory(is_staff=True)
        organization = organization_factory(admins=[staff_admin])
        data = {"receipt_email": "receipts@example.com"}
        response = self.call_view(rf, staff_admin, data, slug=organization.slug)
        assert response.status_code == 302
        assert organization.receipt_email.email == "receipts@example.com"

        assert not Action.objects.filter(verb="updated the receipt email").exists()


@pytest.mark.django_db()
class TestCreate(ViewTestMixin):
    """Test the Organization Create view"""

    view = views.Create
    url = "/organizations/~create/"

    def test_post_creates_org(self, rf, user_factory):
        user = user_factory(email_verified=True)
        self.call_view(rf, user, {"name": "test"})
        organization = user.organizations.get(individual=False)
        assert not organization.subscription_items.exists()
        assert organization.has_admin(user)
        assert organization.receipt_email.email == user.email

    def test_get_unverified_email(self, rf, user_factory):
        """User without verified email can still access the page"""
        user = user_factory(email_verified=False)
        response = self.call_view(rf, user)
        assert response.status_code == 200

    def test_an_unverified_user_cannot_post_an_organization_into_being(
        self, rf, user_factory
    ):
        user = user_factory(email_verified=False)
        response = self.call_view(rf, user, {"name": "test", "next": "/plans/1-pro/"})
        assert response.status_code == 200
        assert not user.organizations.filter(individual=False).exists()

    def test_an_unverified_user_returns_here_after_verifying(self, rf, user_factory):
        user = user_factory(email_verified=False)
        self.call_view(rf, user, params={"next": "/plans/1-pro/?purchase_redirect=x"})
        self.request.session.__setitem__.assert_called_once_with(
            "next_url", self.request.get_full_path()
        )
        assert "next=" in self.request.get_full_path()

    def test_a_verified_user_leaves_the_session_next_url_alone(self, rf, user_factory):
        user = user_factory(email_verified=True)
        self.call_view(rf, user, params={"next": "/plans/1-pro/"})
        self.request.session.__setitem__.assert_not_called()

    def test_get_verified_email(self, rf, user_factory):
        """User with verified email sees the creation form"""
        user = user_factory(email_verified=True)
        response = self.call_view(rf, user)
        assert response.status_code == 200
        assert "form" in response.context_data

    def test_post_creates_org_despite_matching_name(
        self, rf, user_factory, organization_factory
    ):
        """POST creates org even when an org with a similar name exists"""
        user = user_factory(email_verified=True)
        organization_factory(name="Test Organization", individual=False)
        self.call_view(rf, user, {"name": "Test Organization"})
        assert user.organizations.filter(individual=False).exists()

    def test_post_returns_to_a_local_next_url(self, rf, user_factory):
        user = user_factory(email_verified=True)
        response = self.call_view(rf, user, {"name": "test", "next": "/plans/1-pro/"})
        assert response.status_code == 302
        assert response.url == "/plans/1-pro/"

    def test_post_ignores_an_offsite_next_url(self, rf, user_factory):
        user = user_factory(email_verified=True)
        response = self.call_view(
            rf, user, {"name": "test", "next": "https://evil.example.com/"}
        )
        organization = user.organizations.get(individual=False)
        assert response.url == organization.get_absolute_url()

    def test_get_carries_next_into_the_form(self, rf, user_factory):
        user = user_factory(email_verified=True)
        response = self.call_view(rf, user, params={"next": "/plans/1-pro/"})
        assert response.context_data["next_url"] == "/plans/1-pro/"


@pytest.mark.django_db()
class TestManageMembers(ViewTestMixin):  # pylint: disable=too-many-public-methods
    """Test the ManageMembers Create view"""

    view = views.ManageMembers
    url = "/organizations/{slug}/manage-members/"

    def _assign_perm(self, user):
        """Assign the can_manage_members permission to a user via the DB."""
        ct = ContentType.objects.get_for_model(Organization)
        perm = Permission.objects.get(codename="can_manage_members", content_type=ct)
        user.user_permissions.add(perm)
        # Refresh to clear cached permissions
        return type(user).objects.get(pk=user.pk)

    def test_get(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["admin"] == user

    def test_get_denied_for_member(self, rf, organization_factory, user_factory):
        """Regular members cannot access the manage members page"""
        member = user_factory()
        organization = organization_factory(users=[member])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, member, slug=organization.slug)

    def test_get_denied_for_staff_without_perm(
        self, rf, organization_factory, user_factory
    ):
        """Staff without the assigned permission cannot access manage members"""
        staff = user_factory(is_staff=True)
        organization = organization_factory()
        with pytest.raises(PermissionDenied):
            self.call_view(rf, staff, slug=organization.slug)

    def test_get_allowed_for_staff_with_perm(
        self, rf, organization_factory, user_factory
    ):
        """Staff with the DB-assigned permission can access manage members"""
        staff = user_factory(is_staff=True)
        organization = organization_factory()
        staff = self._assign_perm(staff)
        response = self.call_view(rf, staff, slug=organization.slug)
        assert response.status_code == 200

    def test_add_member_good(self, rf, mailoutbox, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        email = "invite@example.com"
        data = {"action": "addmember", "emails": email}
        self.call_view(rf, user, data, slug=organization.slug)
        assert organization.invitations.filter(email=email).exists()
        mail = mailoutbox[0]
        assert mail.subject == f"Invitation to join {organization.name}"
        assert mail.to == [email]
        self.assert_message(messages.SUCCESS, "1 invitation sent")

    def test_add_member_bad_email(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        email = "not an email"
        data = {"action": "addmember", "emails": email}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(messages.ERROR, "Enter a valid email address.")

    def test_add_member_good_user_limit(self, rf, organization_factory, user_factory):
        """Test having more users than max_users"""
        user = user_factory()
        members = user_factory.create_batch(4)
        organization = organization_factory(admins=[user], users=members, max_users=5)
        email = "invite@example.com"
        data = {"action": "addmember", "emails": email}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(messages.SUCCESS, "1 invitation sent")
        organization.refresh_from_db()
        assert organization.max_users == 5

    def test_add_member_by_user_id_associates_user(
        self, rf, mailoutbox, organization_factory, user_factory
    ):
        """Inviting via user_ids should attach the invited user to the invitation"""
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        invitee = user_factory(email="invitee@example.com")
        data = {"action": "addmember", "user_ids": str(invitee.pk)}
        self.call_view(rf, admin, data, slug=organization.slug)
        invitation = organization.invitations.get()
        assert invitation.user == invitee
        assert invitation.email == invitee.email
        mail = mailoutbox[0]
        assert mail.to == [invitee.email]
        self.assert_message(messages.SUCCESS, "1 invitation sent")

    def test_add_member_by_user_id_skips_existing_member(
        self, rf, organization_factory, user_factory
    ):
        """Inviting a user who is already a member should not create an invitation"""
        admin = user_factory()
        member = user_factory(email="member@example.com")
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "addmember", "user_ids": str(member.pk)}
        self.call_view(rf, admin, data, slug=organization.slug)
        assert not organization.invitations.exists()
        self.assert_message(
            messages.INFO,
            f"{member.email} is already a member of this organization.",
        )

    def test_revoke_invite(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation = invitation_factory(organization=organization)
        data = {"action": "revokeinvite", "inviteid": invitation.pk}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation.refresh_from_db()
        assert invitation.withdrawn_at is not None
        self.assert_message(
            messages.SUCCESS, f"Invitation to {invitation.email} withdrawn"
        )

    def test_accept_invite(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation = invitation_factory(
            organization=organization, user=user_factory(), request=True
        )
        data = {"action": "acceptinvite", "inviteid": invitation.pk}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation.refresh_from_db()
        assert invitation.accepted_at is not None
        self.assert_message(
            messages.SUCCESS, f"Invitation from {invitation.email} accepted"
        )

    def test_accept_invite_not_a_request(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Admins cannot accept an invitation on behalf of the invitee"""
        user = user_factory()
        invitee = user_factory()
        organization = organization_factory(admins=[user])
        invitation = invitation_factory(organization=organization, user=invitee)
        data = {"action": "acceptinvite", "inviteid": invitation.pk}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None
        assert not organization.has_member(invitee)

    def test_reject_invite(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation = invitation_factory(organization=organization)
        data = {"action": "rejectinvite", "inviteid": invitation.pk}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation.refresh_from_db()
        assert invitation.rejected_at is not None
        self.assert_message(
            messages.SUCCESS, f"Invitation from {invitation.email} rejected"
        )

    def test_revoke_invite_missing(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        data = {"action": "revokeinvite", "inviteid": 1}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(messages.ERROR, "An unexpected error occurred")

    def test_revoke_invite_closed(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        user = user_factory()
        organization = organization_factory(admins=[user])
        now = timezone.now()
        invitation = invitation_factory(organization=organization, rejected_at=now)
        data = {"action": "revokeinvite", "inviteid": invitation.pk}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation.refresh_from_db()
        assert invitation.rejected_at == now
        self.assert_message(messages.ERROR, "An unexpected error occurred")

    def test_make_admin(self, rf, organization_factory, user_factory):
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "makeadmin", "userid": member.pk, "admin": "true"}
        self.call_view(rf, admin, data, slug=organization.slug)
        assert organization.has_admin(member)
        self.assert_message(messages.SUCCESS, f"{member.username} promoted to admin")

    def test_remove_admin(self, rf, organization_factory, user_factory):
        admins = user_factory.create_batch(2)
        organization = organization_factory(admins=admins)
        data = {"action": "makeadmin", "userid": admins[1].pk, "admin": "false"}
        self.call_view(rf, admins[0], data, slug=organization.slug)
        assert not organization.has_admin(admins[1])
        self.assert_message(messages.SUCCESS, f"{admins[1].username} demoted to member")

    def test_make_admin_bad_bool(self, rf, organization_factory, user_factory):
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "makeadmin", "userid": member.pk, "admin": "foo"}
        self.call_view(rf, admin, data, slug=organization.slug)
        assert not organization.has_admin(member)
        self.assert_message(messages.ERROR, "An unexpected error occurred")

    def test_make_admin_bad_member(self, rf, organization_factory, user_factory):
        admin = user_factory()
        user = user_factory()
        organization = organization_factory(admins=[admin])
        data = {"action": "makeadmin", "userid": user.pk, "admin": "true"}
        self.call_view(rf, admin, data, slug=organization.slug)
        assert not organization.has_admin(user)
        self.assert_message(messages.ERROR, "An unexpected error occurred")

    def test_remove_user(self, rf, organization_factory, user_factory):
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "removeuser", "userid": member.pk}
        self.call_view(rf, admin, data, slug=organization.slug)
        assert not organization.has_member(member)
        self.assert_message(messages.SUCCESS, f"{member.username} removed")

    def test_remove_self_sole_admin_redirects_to_reassign(
        self, rf, organization_factory, user_factory
    ):
        """A sole admin removing themselves is redirected to the reassign
        admin form instead of being removed immediately."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "removeuser", "userid": admin.pk}
        response = self.call_view(rf, admin, data, slug=organization.slug)
        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/leave/"
        # Admin remains until they reassign or confirm on the leave page
        assert organization.has_admin(admin)

    def test_remove_self_with_other_admin_removes_immediately(
        self, rf, organization_factory, user_factory
    ):
        """An admin who is not the sole admin can remove themselves directly."""
        admin1, admin2 = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin1, admin2])
        data = {"action": "removeuser", "userid": admin1.pk}
        response = self.call_view(rf, admin1, data, slug=organization.slug)
        assert response.status_code == 302
        assert response.url != f"/organizations/{organization.slug}/leave/"
        assert not organization.has_member(admin1)

    def test_admin_remove_other_member_not_redirected(
        self, rf, organization_factory, user_factory
    ):
        """A sole admin removing a different member is not redirected; the
        reassign flow only applies when removing oneself."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "removeuser", "userid": member.pk}
        response = self.call_view(rf, admin, data, slug=organization.slug)
        assert response.status_code == 302
        assert response.url != f"/organizations/{organization.slug}/leave/"
        assert not organization.has_member(member)
        assert organization.has_admin(admin)

    def test_demote_self_sole_admin_redirects_to_demote(
        self, rf, organization_factory, user_factory
    ):
        """A sole admin demoting themselves is redirected to the demote version
        of the reassign admin form instead of being demoted immediately."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        data = {"action": "makeadmin", "userid": admin.pk, "admin": "false"}
        response = self.call_view(rf, admin, data, slug=organization.slug)
        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/demote/"
        # Admin remains until they reassign or confirm on the demote page
        assert organization.has_admin(admin)

    def test_demote_self_with_other_admin_demotes_immediately(
        self, rf, organization_factory, user_factory
    ):
        """An admin who is not the sole admin can demote themselves directly."""
        admin1, admin2 = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin1, admin2])
        data = {"action": "makeadmin", "userid": admin1.pk, "admin": "false"}
        response = self.call_view(rf, admin1, data, slug=organization.slug)
        assert response.status_code == 302
        assert response.url != f"/organizations/{organization.slug}/demote/"
        assert not organization.has_admin(admin1)
        assert organization.has_member(admin1)
        self.assert_message(messages.SUCCESS, f"{admin1.username} demoted to member")

    def test_demote_other_admin_not_redirected(
        self, rf, organization_factory, user_factory
    ):
        """Demoting a different admin is not redirected; the demote flow only
        applies when demoting oneself."""
        admin1, admin2 = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin1, admin2])
        data = {"action": "makeadmin", "userid": admin2.pk, "admin": "false"}
        response = self.call_view(rf, admin1, data, slug=organization.slug)
        assert response.status_code == 302
        assert response.url != f"/organizations/{organization.slug}/demote/"
        assert not organization.has_admin(admin2)
        assert organization.has_admin(admin1)
        self.assert_message(messages.SUCCESS, f"{admin2.username} demoted to member")

    def test_bad_action(self, rf, organization_factory, user_factory):
        admin = user_factory()
        organization = organization_factory(admins=[admin])
        data = {"action": "fakeaction"}
        self.call_view(rf, admin, data, slug=organization.slug)
        self.assert_message(messages.ERROR, "An unexpected error occurred")

    def test_staff_make_admin_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff promoting user to admin should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = self._assign_perm(staff_member)
        member = user_factory()
        organization = organization_factory(users=[member])
        data = {"action": "makeadmin", "userid": member.pk, "admin": "true"}
        self.call_view(rf, staff_member, data, slug=organization.slug)

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="promoted member to admin",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.action_object == member
        assert action.target == organization
        assert action.public is False

    def test_staff_demote_admin_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff demoting admin to member should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = self._assign_perm(staff_member)
        admin_user = user_factory()
        organization = organization_factory(admins=[admin_user])
        data = {"action": "makeadmin", "userid": admin_user.pk, "admin": "false"}
        self.call_view(rf, staff_member, data, slug=organization.slug)

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="demoted admin to member",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.action_object == admin_user
        assert action.target == organization
        assert action.public is False

    def test_non_staff_admin_makeadmin_no_action(
        self, rf, organization_factory, user_factory
    ):
        """Non-staff admin promoting user should not create action"""
        regular_admin = user_factory(is_staff=False)
        member = user_factory()
        organization = organization_factory(admins=[regular_admin], users=[member])
        data = {"action": "makeadmin", "userid": member.pk, "admin": "true"}
        self.call_view(rf, regular_admin, data, slug=organization.slug)

        # Verify no activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(regular_admin.pk),
            verb="promoted member to admin",
        ).first()
        assert action is None

    def test_staff_remove_user_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff removing user should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = self._assign_perm(staff_member)
        member = user_factory()
        organization = organization_factory(users=[member])
        data = {"action": "removeuser", "userid": member.pk}
        self.call_view(rf, staff_member, data, slug=organization.slug)

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="removed member",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.action_object == member
        assert action.target == organization
        assert action.public is False

    def test_staff_add_member_creates_action(
        self, rf, organization_factory, user_factory
    ):
        """Staff sending invitation should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = self._assign_perm(staff_member)
        organization = organization_factory()
        email = "invite@example.com"
        data = {"action": "addmember", "emails": email}
        self.call_view(rf, staff_member, data, slug=organization.slug)

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="sent organization invitation",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.target == organization
        assert action.public is False

    def test_staff_revoke_invite_creates_action(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Staff revoking invitation should create activity stream action"""
        staff_member = user_factory(is_staff=True)
        staff_member = self._assign_perm(staff_member)
        organization = organization_factory()
        invitation = invitation_factory(organization=organization)
        data = {"action": "revokeinvite", "inviteid": invitation.pk}
        self.call_view(rf, staff_member, data, slug=organization.slug)

        # Verify activity stream action was created
        action = Action.objects.filter(
            actor_object_id=str(staff_member.pk),
            verb="withdrew organization invitation",
        ).first()
        assert action is not None
        assert action.actor == staff_member
        assert action.action_object == invitation
        assert action.target == organization
        assert action.public is False

    def test_add_member_as_admin_role(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        email = "admin@example.com"
        data = {
            "action": "addmember",
            "emails": email,
            "role": str(InvitationRole.admin),
        }
        self.call_view(rf, user, data, slug=organization.slug)
        invitation = organization.invitations.get(email=email)
        assert invitation.role == InvitationRole.admin
        self.assert_message(messages.SUCCESS, "1 invitation sent")

    def test_add_member_defaults_to_member_role(
        self, rf, organization_factory, user_factory
    ):
        user = user_factory()
        organization = organization_factory(admins=[user])
        email = "member@example.com"
        data = {"action": "addmember", "emails": email}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation = organization.invitations.get(email=email)
        assert invitation.role == InvitationRole.member
        self.assert_message(messages.SUCCESS, "1 invitation sent")

    def test_add_member_link_defaults_to_member(
        self, rf, organization_factory, user_factory
    ):
        user = user_factory()
        organization = organization_factory(admins=[user])
        data = {"action": "addmember_link"}
        self.call_view(rf, user, data, slug=organization.slug)
        invitation = organization.invitations.latest("created_at")
        assert invitation.role == InvitationRole.member
        assert invitation.email == ""


@pytest.mark.django_db()
class TestReassignAdmin(ViewTestMixin):
    """Test the ReassignAdmin view (outgoing sole-admin leave flow)"""

    view = views.ReassignAdmin
    url = "/organizations/{slug}/leave/"

    def call_demote_view(self, rf, user, data=None, slug=None):
        """Call the demote variant of the view (action="demote")."""
        # pylint: disable=protected-access
        url = self.url.format(slug=slug)
        if data is None:
            self.request = rf.get(url)
        else:
            self.request = rf.post(url, data)
        self.request.user = user
        self.request._messages = MagicMock()
        self.request.session = MagicMock()
        return views.ReassignAdmin.as_view(action="demote")(self.request, slug=slug)

    def test_get_sole_admin(self, rf, organization_factory, user_factory):
        """The sole admin can view the reassign form"""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.status_code == 200

    def test_get_context_leave_flag_true_for_leave_action(
        self, rf, organization_factory, user_factory
    ):
        """The leave action exposes leave=True in the template context."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        response = self.call_view(rf, admin, slug=organization.slug)
        assert response.context_data["leave"] is True

    def test_get_context_leave_flag_false_for_demote_action(
        self, rf, organization_factory, user_factory
    ):
        """The demote action exposes leave=False in the template context."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        response = self.call_demote_view(rf, admin, slug=organization.slug)
        assert response.context_data["leave"] is False

    def test_get_denied_for_non_sole_admin(
        self, rf, organization_factory, user_factory
    ):
        """A regular member cannot view the reassign form"""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, member, slug=organization.slug)

    def test_get_denied_when_multiple_admins(
        self, rf, organization_factory, user_factory
    ):
        """An admin who is not the sole admin cannot view the reassign form"""
        admin1, admin2 = user_factory.create_batch(2)
        organization = organization_factory(admins=[admin1, admin2])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, admin1, slug=organization.slug)

    def test_post_promotes_replacement_and_leaves(
        self, rf, organization_factory, user_factory
    ):
        """Selecting a replacement promotes them to admin and removes the
        outgoing admin from the organization."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])

        response = self.call_view(
            rf, admin, {"userid": member.pk}, slug=organization.slug
        )
        assert response.status_code == 302
        # Outgoing admin has left
        assert not organization.has_member(admin)
        # Replacement is now an admin
        assert organization.has_admin(member)
        # The final flash message confirms the outgoing admin left
        self.assert_message(messages.INFO, "You left the organization")

    def test_post_no_replacement_creates_zendesk_ticket(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Leaving without a replacement creates a Zendesk ticket and removes
        the outgoing admin."""
        mock_ticket = mocker.patch(
            "squarelet.organizations.views.members.create_zendesk_ticket"
        )
        admin = user_factory()
        organization = organization_factory(admins=[admin])

        response = self.call_view(rf, admin, {}, slug=organization.slug)
        assert response.status_code == 302
        assert not organization.has_member(admin)
        mock_ticket.assert_called_once()

    def test_post_invalid_replacement_does_not_leave(
        self, rf, organization_factory, user_factory
    ):
        """A userid that is not a member of the org shows an error and does
        not remove the outgoing admin."""
        admin = user_factory()
        non_member = user_factory()
        organization = organization_factory(admins=[admin])

        response = self.call_view(
            rf, admin, {"userid": non_member.pk}, slug=organization.slug
        )
        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/leave/"
        # Admin has not left since reassignment failed
        assert organization.has_admin(admin)
        self.assert_message(messages.ERROR, "User is not a member of this organization")

    def test_post_private_org_redirects_to_user(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Leaving a private org redirects to the user's profile page."""
        mocker.patch("squarelet.organizations.views.members.create_zendesk_ticket")
        admin = user_factory()
        organization = organization_factory(admins=[admin], private=True)

        response = self.call_view(rf, admin, {}, slug=organization.slug)
        assert response.status_code == 302
        assert response.url == admin.get_absolute_url()

    def test_post_public_org_redirects_to_org(
        self, rf, organization_factory, user_factory
    ):
        """Leaving a public org after reassigning redirects to the org page."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])

        response = self.call_view(
            rf, admin, {"userid": member.pk}, slug=organization.slug
        )
        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()

    def test_demote_promotes_replacement_and_demotes_self(
        self, rf, organization_factory, user_factory
    ):
        """Demoting with a replacement promotes them and demotes the outgoing
        admin to a member (they remain in the organization)."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])

        response = self.call_demote_view(
            rf, admin, {"userid": member.pk}, slug=organization.slug
        )
        assert response.status_code == 302
        # Replacement is now an admin
        assert organization.has_admin(member)
        # Outgoing admin is demoted but still a member
        assert not organization.has_admin(admin)
        assert organization.has_member(admin)
        self.assert_message(messages.INFO, "You are no longer an admin")

    def test_demote_no_replacement_creates_zendesk_ticket(
        self, rf, organization_factory, user_factory, mocker
    ):
        """Demoting without a replacement creates a Zendesk ticket and demotes
        the outgoing admin while keeping them as a member."""
        mock_ticket = mocker.patch(
            "squarelet.organizations.views.members.create_zendesk_ticket"
        )
        admin = user_factory()
        organization = organization_factory(admins=[admin])

        response = self.call_demote_view(rf, admin, {}, slug=organization.slug)
        assert response.status_code == 302
        assert not organization.has_admin(admin)
        assert organization.has_member(admin)
        mock_ticket.assert_called_once()

    def test_demote_invalid_replacement_does_not_demote(
        self, rf, organization_factory, user_factory
    ):
        """A userid that is not a member shows an error and does not demote the
        outgoing admin."""
        admin = user_factory()
        non_member = user_factory()
        organization = organization_factory(admins=[admin])

        response = self.call_demote_view(
            rf, admin, {"userid": non_member.pk}, slug=organization.slug
        )
        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/demote/"
        assert organization.has_admin(admin)
        self.assert_message(messages.ERROR, "User is not a member of this organization")

    def test_demote_self_assignment_rejected(
        self, rf, organization_factory, user_factory
    ):
        """Assigning oneself as the replacement is rejected."""
        admin = user_factory()
        member = user_factory()
        organization = organization_factory(admins=[admin], users=[member])

        response = self.call_demote_view(
            rf, admin, {"userid": admin.pk}, slug=organization.slug
        )
        assert response.status_code == 302
        assert response.url == f"/organizations/{organization.slug}/demote/"
        assert organization.has_admin(admin)
        self.assert_message(
            messages.WARNING, "You must assign a user other than yourself"
        )

    def test_demote_redirects_to_org_even_when_private(
        self, rf, organization_factory, user_factory, mocker
    ):
        """The demote action always redirects to the org page, even for a
        private org (unlike the leave action)."""
        mocker.patch("squarelet.organizations.views.members.create_zendesk_ticket")
        admin = user_factory()
        organization = organization_factory(admins=[admin], private=True)

        response = self.call_demote_view(rf, admin, {}, slug=organization.slug)
        assert response.status_code == 302
        assert response.url == organization.get_absolute_url()


@pytest.mark.django_db()
class TestInvitationAccept(ViewTestMixin):
    """Test the Organization InvitationAccept view"""

    view = views.InvitationAccept
    url = "/organizations/{uuid}/invitation/"

    def test_accept(self, rf, invitation_factory, user_factory):
        user = user_factory(email_verified=True)
        invitation = invitation_factory(email=user.email)
        self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is not None
        assert invitation.organization.has_member(user)

    def test_accept_admin_requires_verified_email(
        self, rf, invitation_factory, user_factory
    ):
        """Users without a verified email cannot accept admin invitations"""
        invitation = invitation_factory(role=InvitationRole.admin)
        user = user_factory()
        response = self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None
        assert not invitation.organization.has_member(user)
        assert response.status_code == 302

    def test_accept_admin_with_verified_email(
        self, rf, invitation_factory, user_factory
    ):
        """Users with a verified email can accept admin invitations"""
        user = user_factory(email_verified=True)
        invitation = invitation_factory(email=user.email, role=InvitationRole.admin)
        self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is not None
        assert invitation.organization.has_member(user)

    def test_accept_own_join_request(self, rf, invitation_factory, user_factory):
        """Users cannot accept their own join request"""
        user = user_factory()
        invitation = invitation_factory(user=user, email=user.email, request=True)
        self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None
        assert not invitation.organization.has_member(user)
        self.assert_message(
            messages.ERROR, "Only an organization admin can accept a join request"
        )

    def test_withdraw_own_join_request(self, rf, invitation_factory, user_factory):
        """Users can still withdraw their own join request"""
        user = user_factory()
        invitation = invitation_factory(user=user, email=user.email, request=True)
        self.call_view(rf, user, {"action": "withdraw"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.withdrawn_at is not None

    def test_reject(self, rf, invitation_factory, user_factory):
        invitation = invitation_factory()
        user = user_factory()
        self.call_view(rf, user, {"action": "reject"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.rejected_at is not None
        assert not invitation.organization.has_member(user)

    def test_accept_for_another_user(self, rf, invitation_factory, user_factory):
        """Users cannot accept an invitation for somebody else"""
        invitee = user_factory()
        invitation = invitation_factory(user=invitee, email=invitee.email)
        self.call_view(rf, user_factory(), {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None
        assert not invitation.organization.has_member(invitee)

    def test_accept_unverified_email(self, rf, invitation_factory, user_factory):
        """Users must verify the invited address before accepting"""
        user = user_factory()
        invitation = invitation_factory(email=user.email)
        self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None

    def test_accept_different_email(self, rf, invitation_factory, user_factory):
        """Verifying some other address is not enough"""
        user = user_factory(email_verified=True)
        invitation = invitation_factory(
            email="invited@example.com", role=InvitationRole.admin
        )
        self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None

    def test_accept_open_link(self, rf, invitation_factory, user_factory):
        """Links not sent to an address work for anyone"""
        user = user_factory()
        invitation = invitation_factory(email="")
        self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)
        assert invitation.organization.has_member(user)

    def test_other(self, rf, invitation_factory, user_factory):
        invitation = invitation_factory()
        user = user_factory()
        self.call_view(rf, user, {"action": "invalid"}, uuid=invitation.uuid)
        invitation.refresh_from_db()
        assert invitation.accepted_at is None
        assert invitation.rejected_at is None

    def test_accept_with_referer(self, rf, invitation_factory, user_factory):
        """Test that accept redirects to HTTP_REFERER when present"""
        user = user_factory(email_verified=True)
        invitation = invitation_factory(email=user.email)

        # Create request with HTTP_REFERER
        url = self.url.format(uuid=invitation.uuid)
        request = rf.post(url, {"action": "accept"})
        request.user = user
        # pylint: disable=protected-access
        request._messages = MagicMock()
        request.session = MagicMock()
        request.META["HTTP_REFERER"] = "/some/previous/page/"

        response = self.view.as_view()(request, uuid=invitation.uuid)

        assert response.status_code == 302
        assert response.url == "/some/previous/page/"

    def test_reject_with_referer(self, rf, invitation_factory, user_factory):
        """Test that reject redirects to HTTP_REFERER when present"""
        invitation = invitation_factory()
        user = user_factory()

        # Create request with HTTP_REFERER
        url = self.url.format(uuid=invitation.uuid)
        request = rf.post(url, {"action": "reject"})
        request.user = user
        # pylint: disable=protected-access
        request._messages = MagicMock()
        request.session = MagicMock()
        request.META["HTTP_REFERER"] = "/another/page/"

        response = self.view.as_view()(request, uuid=invitation.uuid)

        assert response.status_code == 302
        assert response.url == "/another/page/"

    def test_accept_without_referer(self, rf, invitation_factory, user_factory):
        """Test that accept falls back to default redirect when no HTTP_REFERER"""
        user = user_factory(email_verified=True)
        invitation = invitation_factory(email=user.email)

        response = self.call_view(rf, user, {"action": "accept"}, uuid=invitation.uuid)

        assert response.status_code == 302
        # Should redirect to the organization (default fallback)
        assert f"/organizations/{invitation.organization.slug}/" in response.url

    def test_reject_without_referer(self, rf, invitation_factory, user_factory):
        """Test that reject falls back to default redirect when no HTTP_REFERER"""
        invitation = invitation_factory()
        user = user_factory()

        response = self.call_view(rf, user, {"action": "reject"}, uuid=invitation.uuid)

        assert response.status_code == 302
        # Should redirect to the user (default fallback)
        assert f"/users/{user.username}/" in response.url


@pytest.mark.django_db()
class TestChargeDetail(ViewTestMixin):
    """Test the Organization Receipts view"""

    view = views.ChargeDetail
    url = "/organizations/~charges/{pk}/"

    def test_get_member(self, rf, organization_factory, user_factory, charge_factory):
        user = user_factory()
        organization = organization_factory(users=[user])
        charge = charge_factory(organization=organization)
        with pytest.raises(PermissionDenied):
            self.call_view(rf, user, pk=charge.pk)

    def test_get_admin(self, rf, organization_factory, user_factory, charge_factory):
        user = user_factory()
        organization = organization_factory(admins=[user])
        charge = charge_factory(organization=organization)
        response = self.call_view(rf, user, pk=charge.pk)
        assert response.status_code == 200
        assert response.context_data["subject"] == "Receipt"

    def test_context_shows_receipt_emails_not_viewer(
        self, rf, organization_factory, user_factory, charge_factory
    ):
        """The receipt should show who it was sent to, not the viewer's email"""
        viewer = user_factory()
        organization = organization_factory(admins=[viewer])
        receipt_emails = ["billing@example.com", "finance@example.com"]
        charge = charge_factory(
            organization=organization,
            metadata={"receipt_emails": receipt_emails},
        )
        response = self.call_view(rf, viewer, pk=charge.pk)
        assert response.context_data["receipt_emails"] == receipt_emails
        # The viewer's email should NOT be used as the "sent to" address
        assert response.context_data.get("user") is None

    def test_context_falls_back_to_current_billing_email(
        self,
        rf,
        organization_factory,
        user_factory,
        charge_factory,
        mocker,
    ):
        """Older charges without stored receipt_emails fall back to the
        organization's current billing email."""
        mocker.patch("squarelet.organizations.models.organization.get_payment_provider")
        viewer = user_factory()
        organization = organization_factory(admins=[viewer])
        organization.set_billing_email("billing@example.com")
        # Charge has no receipt_emails in metadata (simulates older charge)
        charge = charge_factory(organization=organization)
        response = self.call_view(rf, viewer, pk=charge.pk)
        assert response.context_data["receipt_emails"] == ["billing@example.com"]
        assert response.context_data.get("user") is None

    def test_get_staff_with_perm(
        self, rf, organization_factory, user_factory, charge_factory
    ):
        """Staff with can_view_charge DB permission can view the charge detail"""
        staff_user = user_factory(is_staff=True)
        staff_user = _assign_org_perm(staff_user, "can_view_charge")
        organization = organization_factory()
        charge = charge_factory(organization=organization)
        response = self.call_view(rf, staff_user, pk=charge.pk)
        assert response.status_code == 200
        assert response.context_data["subject"] == "Receipt"

    def test_redirects_to_receipt_pdf_when_set(
        self, rf, organization_factory, user_factory, charge_factory, mocker
    ):
        """When receipt_pdf is set, GET redirects to the PDF URL."""
        user = user_factory()
        organization = organization_factory(admins=[user])
        charge = charge_factory(organization=organization)

        mock_pdf = MagicMock()
        mock_pdf.url = "https://s3.example.com/receipts/ch_test.pdf"
        mocker.patch.object(
            type(charge),
            "receipt_pdf",
            new_callable=mocker.PropertyMock,
            return_value=mock_pdf,
        )
        mocker.patch.object(views.ChargeDetail, "get_object", return_value=charge)

        response = self.call_view(rf, user, pk=charge.pk)
        assert response.status_code == 302
        assert response["Location"] == "https://s3.example.com/receipts/ch_test.pdf"


class TestStripeWebhook:
    def call_view(self, rf, data):
        request = rf.post(
            "/organizations/~stripe_webhook/",
            json.dumps(data),
            content_type="application/json",
        )
        return views.stripe_webhook(request)

    def test_simple(self, rf):
        """Succesful request"""
        event = {"type": "test", "data": {"object": {}}}
        response = self.call_view(rf, event)
        assert response.status_code == 200

    def test_get(self, rf):
        """GET requests should fail"""
        request = rf.get("/organizations/~stripe_webhook/")
        response = views.stripe_webhook(request)
        assert response.status_code == 405

    def test_bad_json(self, rf):
        """Malformed JSON should fail"""
        request = rf.post(
            "/organizations/~stripe_webhook/",
            "{'malformed json'",
            content_type="application/json",
        )
        response = views.stripe_webhook(request)
        assert response.status_code == 400

    def test_missing_key(self, rf):
        """Missing event type should fail"""
        event = {"foo": "bar"}
        response = self.call_view(rf, event)
        assert response.status_code == 400

    @override_settings(STRIPE_WEBHOOK_SECRET=["123"])
    def test_signature_verification(self, rf):
        """Signature verification error should fail"""
        event = {"type": "test"}
        response = self.call_view(rf, event)
        assert response.status_code == 400

    def test_invoice_event_logging_with_id(self, rf, mocker):
        """Test invoice events log with Stripe dashboard link"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_invoice_created.delay"
        )
        event = {
            "type": "invoice.created",
            "data": {"object": {"id": "in_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_invoice_event_logging_without_id(self, rf, mocker):
        """Test invoice events log without ID"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_invoice_created.delay"
        )
        event = {
            "type": "invoice.created",
            "data": {"object": {}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_charge_succeeded_handler_dispatch(self, rf, mocker):
        """Test charge.succeeded event dispatches handler"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_charge_succeeded.delay"
        )
        event = {
            "type": "charge.succeeded",
            "data": {"object": {"id": "ch_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_invoice_payment_failed_handler_dispatch(self, rf, mocker):
        """Test invoice.payment_failed event dispatches handler"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_invoice_failed.delay"
        )
        event = {
            "type": "invoice.payment_failed",
            "data": {"object": {"id": "in_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_invoice_finalized_handler_dispatch(self, rf, mocker):
        """Test invoice.finalized event dispatches handler"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_invoice_finalized.delay"
        )
        event = {
            "type": "invoice.finalized",
            "data": {"object": {"id": "in_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_invoice_paid_handler_dispatch(self, rf, mocker):
        """Test invoice.paid event dispatches handler"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_invoice_paid.delay"
        )
        event = {
            "type": "invoice.paid",
            "data": {"object": {"id": "in_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_invoice_marked_uncollectible_handler_dispatch(self, rf, mocker):
        """Test invoice.marked_uncollectible event dispatches handler"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription."
            "handle_invoice_marked_uncollectible.delay"
        )
        event = {
            "type": "invoice.marked_uncollectible",
            "data": {"object": {"id": "in_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])

    def test_invoice_voided_handler_dispatch(self, rf, mocker):
        """Test invoice.voided event dispatches handler"""
        mocked_handler = mocker.patch(
            "squarelet.organizations.views.subscription.handle_invoice_voided.delay"
        )
        event = {
            "type": "invoice.voided",
            "data": {"object": {"id": "in_test123"}},
        }
        response = self.call_view(rf, event)
        assert response.status_code == 200
        mocked_handler.assert_called_once_with(event["data"]["object"])


@pytest.mark.django_db()
class TestManageDomains(ViewTestMixin):
    """Test the ManageDomains View"""

    view = views.ManageDomains
    url = "/organizations/{slug}/manage-domains/"

    def test_get(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert response.context_data["admin"] == user

    def test_add_domain_good(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        domain = "newdomain.com"
        # User must have a verified email matching the domain
        EmailAddress.objects.create(
            user=user, email=f"admin@{domain}", verified=True, primary=False
        )
        data = {"action": "adddomain", "domain": domain}
        self.call_view(rf, user, data, slug=organization.slug)
        assert OrganizationEmailDomain.objects.filter(
            organization=organization, domain=domain
        ).exists()
        self.assert_message(
            messages.SUCCESS, f"The domain {domain} was added successfully."
        )

    def test_add_domain_not_in_verified_emails(
        self, rf, organization_factory, user_factory
    ):
        """Domain not matching any verified email is rejected"""
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        domain = "unknown.com"
        data = {"action": "adddomain", "domain": domain}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(
            messages.ERROR,
            "Invalid domain. Please select a domain from your verified emails.",
        )

    def test_add_domain_blacklisted(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        domain = "gmail.com"
        # Even with a verified email, denylist blocks it
        EmailAddress.objects.create(
            user=user, email=f"user@{domain}", verified=True, primary=False
        )
        data = {"action": "adddomain", "domain": domain}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(
            messages.ERROR,
            "Invalid domain. Please select a domain from your verified emails.",
        )

    def test_add_domain_duplicate(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        domain = "existingdomain.com"
        EmailAddress.objects.create(
            user=user, email=f"admin@{domain}", verified=True, primary=False
        )
        # Adding the domain once
        OrganizationEmailDomain.objects.create(organization=organization, domain=domain)
        data = {"action": "adddomain", "domain": domain}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(
            messages.ERROR,
            "Invalid domain. Please select a domain from your verified emails.",
        )

    def test_remove_domain(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        domain = "removabledomain.com"
        # Adding the domain first
        OrganizationEmailDomain.objects.create(organization=organization, domain=domain)
        data = {"action": "removedomain", "domain": domain}
        self.call_view(rf, user, data, slug=organization.slug)
        assert not OrganizationEmailDomain.objects.filter(
            organization=organization, domain=domain
        ).exists()
        self.assert_message(
            messages.SUCCESS, f"The domain {domain} was removed successfully."
        )

    def test_bad_action(self, rf, organization_factory, user_factory):
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=True)
        data = {"action": "fakeaction", "domain": "example.com"}
        self.call_view(rf, user, data, slug=organization.slug)
        self.assert_message(
            messages.ERROR,
            "Select a valid choice. fakeaction is not one of the available choices.",
        )

    def test_add_domain_non_admin(self, rf, organization_factory, user_factory):
        # Create a regular user and a non-admin organization
        user = user_factory()
        organization = organization_factory(admins=[])  # No admins
        data = {"action": "adddomain", "domain": "example.com"}

        # Call the view with the non-admin user and ensure PermissionDenied is raised
        with pytest.raises(PermissionDenied):
            self.call_view(rf, user, data, slug=organization.slug)

    def test_add_domain_non_verified_org(self, rf, organization_factory, user_factory):
        """Admins of non-verified orgs can still access manage-domains"""
        user = user_factory()
        organization = organization_factory(admins=[user], verified_journalist=False)
        domain = "example.com"
        EmailAddress.objects.create(
            user=user, email=f"admin@{domain}", verified=True, primary=False
        )
        data = {"action": "adddomain", "domain": domain}
        self.call_view(rf, user, data, slug=organization.slug)
        assert OrganizationEmailDomain.objects.filter(
            organization=organization, domain=domain
        ).exists()


@pytest.mark.django_db()
class TestOrgInvitationsView(ViewTestMixin):
    """Test the Organization Invitations History view"""

    view = views.OrgInvitationsView
    url = "/organizations/{slug}/invitations/"

    def test_get_admin(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Admin can view org invitation history"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation_factory.create_batch(3, organization=organization, request=False)
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert len(response.context_data["invitations"]) == 3
        assert response.context_data["organization"] == organization

    def test_get_filters_request_false(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """View only shows invitations (request=False), not requests"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation_factory.create_batch(2, organization=organization, request=False)
        invitation_factory.create_batch(3, organization=organization, request=True)
        response = self.call_view(rf, user, slug=organization.slug)
        assert len(response.context_data["invitations"]) == 2

    def test_get_shows_all_statuses(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """View shows pending, accepted, and rejected invitations"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation_factory(organization=organization, request=False)
        invitation_factory(
            organization=organization, request=False, accepted_at=timezone.now()
        )
        invitation_factory(
            organization=organization, request=False, rejected_at=timezone.now()
        )
        invitation_factory(
            organization=organization, request=False, withdrawn_at=timezone.now()
        )
        response = self.call_view(rf, user, slug=organization.slug)
        assert len(response.context_data["invitations"]) == 4

    def test_get_non_admin_denied(self, rf, organization_factory, user_factory):
        """Non-admin members cannot access"""
        user = user_factory()
        organization = organization_factory(users=[user])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, user, slug=organization.slug)

    def test_get_staff_without_perm_denied(
        self, rf, organization_factory, user_factory
    ):
        """Staff without DB-assigned permission cannot access"""
        staff = user_factory(is_staff=True)
        organization = organization_factory()
        with pytest.raises(PermissionDenied):
            self.call_view(rf, staff, slug=organization.slug)

    def test_get_staff_with_db_perm(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Staff with DB-assigned can_manage_members can view invitation history"""
        staff = _assign_org_perm(user_factory(is_staff=True), "can_manage_members")
        organization = organization_factory()
        invitation_factory.create_batch(2, organization=organization, request=False)
        response = self.call_view(rf, staff, slug=organization.slug)
        assert response.status_code == 200
        assert len(response.context_data["invitations"]) == 2

    def test_get_anonymous_redirect(self, rf, organization_factory):
        """Anonymous user gets redirected to login"""
        organization = organization_factory()
        response = self.call_view(rf, slug=organization.slug)
        assert response.status_code == 302


@pytest.mark.django_db()
class TestOrgRequestsView(ViewTestMixin):
    """Test the Organization Requests History view"""

    view = views.OrgRequestsView
    url = "/organizations/{slug}/requests/"

    def test_get_admin(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Admin can view org request history"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation_factory.create_batch(3, organization=organization, request=True)
        response = self.call_view(rf, user, slug=organization.slug)
        assert response.status_code == 200
        assert len(response.context_data["requests"]) == 3
        assert response.context_data["organization"] == organization

    def test_get_filters_request_true(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """View only shows requests (request=True), not invitations"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation_factory.create_batch(2, organization=organization, request=True)
        invitation_factory.create_batch(3, organization=organization, request=False)
        response = self.call_view(rf, user, slug=organization.slug)
        assert len(response.context_data["requests"]) == 2

    def test_get_shows_all_statuses(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """View shows pending, accepted, and rejected requests"""
        user = user_factory()
        organization = organization_factory(admins=[user])
        invitation_factory(organization=organization, request=True)
        invitation_factory(
            organization=organization, request=True, accepted_at=timezone.now()
        )
        invitation_factory(
            organization=organization, request=True, rejected_at=timezone.now()
        )
        invitation_factory(
            organization=organization, request=True, withdrawn_at=timezone.now()
        )
        response = self.call_view(rf, user, slug=organization.slug)
        assert len(response.context_data["requests"]) == 4

    def test_get_non_admin_denied(self, rf, organization_factory, user_factory):
        """Non-admin members cannot access"""
        user = user_factory()
        organization = organization_factory(users=[user])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, user, slug=organization.slug)

    def test_get_staff_without_perm_denied(
        self, rf, organization_factory, user_factory
    ):
        """Staff without DB-assigned permission cannot access"""
        staff = user_factory(is_staff=True)
        organization = organization_factory()
        with pytest.raises(PermissionDenied):
            self.call_view(rf, staff, slug=organization.slug)

    def test_get_staff_with_db_perm(
        self, rf, organization_factory, user_factory, invitation_factory
    ):
        """Staff with DB-assigned can_manage_members can view request history"""
        staff = _assign_org_perm(user_factory(is_staff=True), "can_manage_members")
        organization = organization_factory()
        invitation_factory.create_batch(2, organization=organization, request=True)
        response = self.call_view(rf, staff, slug=organization.slug)
        assert response.status_code == 200
        assert len(response.context_data["requests"]) == 2

    def test_get_anonymous_redirect(self, rf, organization_factory):
        """Anonymous user gets redirected to login"""
        organization = organization_factory()
        response = self.call_view(rf, slug=organization.slug)
        assert response.status_code == 302


@pytest.mark.django_db()
class TestDetailMemberOrgActions(ViewTestMixin):
    """Tests for the member-org / group-invitation POST handlers on Detail."""

    view = views.Detail
    url = "/organizations/{slug}/"

    @pytest.fixture(autouse=True)
    def _setup_plan(self):
        Plan.objects.get_or_create(
            slug="organization", defaults={"name": "Organization"}
        )

    def test_group_admin_removes_member_org(
        self, rf, organization_factory, user_factory
    ):
        """A group admin can remove a member org from the group."""
        group_admin = user_factory()
        group = organization_factory(collective_enabled=True, admins=[group_admin])
        member_org = organization_factory()
        group.members.add(member_org)

        response = self.call_view(
            rf,
            group_admin,
            {"action": "remove_member_org", "member_org": member_org.slug},
            slug=group.slug,
        )
        assert response.status_code == 302
        assert not group.has_member_org(member_org)

        action = Action.objects.filter(
            actor_object_id=str(group_admin.pk),
            verb="removed group member",
        ).first()
        assert action is not None
        assert action.actor == group_admin
        assert action.action_object == member_org
        assert action.target == group

    def test_member_admin_leaves_group(self, rf, organization_factory, user_factory):
        """An admin of the member org can remove their own org from the group."""
        member_admin = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(admins=[member_admin])
        group.members.add(member_org)

        response = self.call_view(
            rf,
            member_admin,
            {"action": "remove_member_org", "member_org": member_org.slug},
            slug=group.slug,
        )
        assert response.status_code == 302
        assert not group.has_member_org(member_org)

        action = Action.objects.filter(
            actor_object_id=str(member_admin.pk),
            verb="left group",
        ).first()
        assert action is not None
        assert action.actor == member_admin
        assert action.action_object == group
        assert action.target == member_org

    def test_remove_member_org_denied_without_admin(
        self, rf, organization_factory, user_factory
    ):
        """A user who administers neither org cannot remove the membership."""
        outsider = user_factory()
        group = organization_factory(collective_enabled=True, users=[outsider])
        member_org = organization_factory()
        group.members.add(member_org)

        response = self.call_view(
            rf,
            outsider,
            {"action": "remove_member_org", "member_org": member_org.slug},
            slug=group.slug,
        )
        assert response.status_code == 302
        assert group.has_member_org(member_org)
        self.assert_message(
            messages.ERROR,
            "You do not have permission to remove this membership",
        )

    def test_remove_member_org_not_found(self, rf, organization_factory, user_factory):
        """Removing a non-member org shows an error and does nothing."""
        group_admin = user_factory()
        group = organization_factory(collective_enabled=True, admins=[group_admin])

        response = self.call_view(
            rf,
            group_admin,
            {"action": "remove_member_org", "member_org": "does-not-exist"},
            slug=group.slug,
        )
        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Organization not found")

    def test_accept_group_invitation(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """An admin of the invited org accepts, joining the group."""
        member_admin = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(admins=[member_admin])
        invitation = organization_invitation_factory(
            from_organization=group,
            to_organization=member_org,
            relationship_type=RelationshipType.member,
        )

        response = self.call_view(
            rf,
            member_admin,
            {"action": "accept_group_invitation", "invitation": str(invitation.uuid)},
            slug=member_org.slug,
        )
        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.is_accepted
        assert group.has_member_org(member_org)

        action = Action.objects.filter(
            actor_object_id=str(member_admin.pk),
            verb="joined group",
        ).first()
        assert action is not None
        assert action.actor == member_admin
        assert action.action_object == group
        assert action.target == member_org

    def test_accept_group_invitation_denied_for_non_admin(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """A non-admin of the invited org cannot accept the invitation."""
        member = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(users=[member])
        invitation = organization_invitation_factory(
            from_organization=group, to_organization=member_org
        )

        response = self.call_view(
            rf,
            member,
            {"action": "accept_group_invitation", "invitation": str(invitation.uuid)},
            slug=member_org.slug,
        )
        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.is_pending
        assert not group.has_member_org(member_org)
        self.assert_message(
            messages.ERROR,
            "You do not have permission to accept this invitation",
        )

    def test_accept_group_invitation_not_found(
        self, rf, organization_factory, user_factory
    ):
        """Accepting with an unknown invitation uuid shows an error."""
        member_admin = user_factory()
        member_org = organization_factory(admins=[member_admin])

        response = self.call_view(
            rf,
            member_admin,
            {
                "action": "accept_group_invitation",
                "invitation": "00000000-0000-0000-0000-000000000000",
            },
            slug=member_org.slug,
        )
        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Invitation not found")

    def test_reject_group_invitation(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """An admin of the invited org rejects the invitation."""
        member_admin = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(admins=[member_admin])
        invitation = organization_invitation_factory(
            from_organization=group, to_organization=member_org
        )

        response = self.call_view(
            rf,
            member_admin,
            {"action": "reject_group_invitation", "invitation": str(invitation.uuid)},
            slug=member_org.slug,
        )
        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.is_rejected
        assert not group.has_member_org(member_org)

        action = Action.objects.filter(
            actor_object_id=str(member_admin.pk),
            verb="rejected group invitation",
        ).first()
        assert action is not None
        assert action.actor == member_admin
        assert action.action_object == group
        assert action.target == member_org

    def test_reject_group_invitation_denied_for_non_admin(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """A non-admin of the invited org cannot reject the invitation."""
        member = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(users=[member])
        invitation = organization_invitation_factory(
            from_organization=group, to_organization=member_org
        )

        response = self.call_view(
            rf,
            member,
            {"action": "reject_group_invitation", "invitation": str(invitation.uuid)},
            slug=member_org.slug,
        )
        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.is_pending
        self.assert_message(
            messages.ERROR,
            "You do not have permission to accept this invitation",
        )

    def test_member_org_invitations_in_context_for_group_admin(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """A group admin sees pending invitations the group has sent out."""
        group_admin = user_factory()
        group = organization_factory(collective_enabled=True, admins=[group_admin])
        organization_invitation_factory.create_batch(
            3, from_organization=group, request=False
        )
        # A received request and an accepted invitation should be excluded
        organization_invitation_factory(from_organization=group, request=True)
        organization_invitation_factory(
            from_organization=group, request=False, accepted_at=timezone.now()
        )

        response = self.call_view(rf, group_admin, slug=group.slug)
        assert response.status_code == 200
        assert response.context_data["member_org_invitations"].count() == 3

    def test_member_org_invitations_not_in_context_for_non_admin(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """A non-admin member doesn't get the member_org_invitations context."""
        member = user_factory()
        group = organization_factory(collective_enabled=True, users=[member])
        organization_invitation_factory(from_organization=group, request=False)

        response = self.call_view(rf, member, slug=group.slug)
        assert response.status_code == 200
        assert "member_org_invitations" not in response.context_data


@pytest.mark.django_db()
class TestManageMemberOrgs(ViewTestMixin):
    """Tests for the ManageMemberOrgs view."""

    view = views.ManageMemberOrgs
    url = "/organizations/{slug}/manage-member-orgs/"

    def test_get_collective_admin(self, rf, organization_factory, user_factory):
        """Admin of a collective-enabled org can access the view."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        response = self.call_view(rf, admin, slug=org.slug)
        assert response.status_code == 200
        assert response.context_data["organization"] == org

    def test_get_denied_for_non_collective_admin(
        self, rf, organization_factory, user_factory
    ):
        """Admin of a non-collective org is denied."""
        admin = user_factory()
        org = organization_factory(collective_enabled=False, admins=[admin])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, admin, slug=org.slug)

    def test_get_denied_for_member(self, rf, organization_factory, user_factory):
        """A non-admin member is denied."""
        member = user_factory()
        org = organization_factory(collective_enabled=True, users=[member])
        with pytest.raises(PermissionDenied):
            self.call_view(rf, member, slug=org.slug)

    def test_get_anonymous_redirect(self, rf, organization_factory):
        """Anonymous user gets redirected to login."""
        org = organization_factory(collective_enabled=True)
        response = self.call_view(rf, slug=org.slug)
        assert response.status_code == 302

    def test_context_has_members_and_pending_invitations(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """Context exposes members and pending outgoing invitations."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        member_org = organization_factory()
        org.members.add(member_org)

        # A pending invitation (should appear)
        organization_invitation_factory(from_organization=org)
        # A withdrawn invitation (should NOT appear)
        organization_invitation_factory(
            from_organization=org, withdrawn_at=timezone.now()
        )
        # An invitation from a different org (should NOT appear)
        organization_invitation_factory()

        response = self.call_view(rf, admin, slug=org.slug)
        assert response.status_code == 200
        assert member_org in response.context_data["members"]
        assert response.context_data["pending_invitations"].count() == 1

    def test_post_send_invite(self, rf, mailoutbox, organization_factory, user_factory):
        """Sending an invite creates a pending invitation and emails the target."""
        admin = user_factory()
        target_admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        to_org = organization_factory(admins=[target_admin])

        response = self.call_view(
            rf,
            admin,
            {"action": "send_invite", "to_organization": to_org.id},
            slug=org.slug,
        )
        assert response.status_code == 302
        invitation = OrganizationInvitation.objects.get(
            from_organization=org, to_organization=to_org
        )
        assert invitation.relationship_type == RelationshipType.member
        assert invitation.is_pending
        assert len(mailoutbox) == 1
        assert target_admin.email in mailoutbox[0].to

    def test_post_send_invite_already_member(
        self, rf, organization_factory, user_factory
    ):
        """Inviting an existing member org shows an info message, no invitation."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        to_org = organization_factory()
        org.members.add(to_org)

        response = self.call_view(
            rf,
            admin,
            {"action": "send_invite", "to_organization": to_org.id},
            slug=org.slug,
        )
        assert response.status_code == 302
        assert not OrganizationInvitation.objects.filter(
            from_organization=org, to_organization=to_org
        ).exists()

    def test_post_send_invite_to_self(self, rf, organization_factory, user_factory):
        """An org cannot invite itself."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])

        response = self.call_view(
            rf,
            admin,
            {"action": "send_invite", "to_organization": org.id},
            slug=org.slug,
        )
        assert response.status_code == 302
        assert not OrganizationInvitation.objects.filter(
            from_organization=org, to_organization=org
        ).exists()

    def test_post_send_invite_nonexistent_org(
        self, rf, organization_factory, user_factory
    ):
        """Inviting a non-existent org shows an error."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])

        response = self.call_view(
            rf,
            admin,
            {"action": "send_invite", "to_organization": 99999},
            slug=org.slug,
        )
        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Organization not found")

    def test_post_send_invite_individual_org_rejected(
        self, rf, organization_factory, individual_organization_factory, user_factory
    ):
        """Individual orgs cannot be invited as member orgs."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        individual = individual_organization_factory()

        response = self.call_view(
            rf,
            admin,
            {"action": "send_invite", "to_organization": individual.id},
            slug=org.slug,
        )
        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Organization not found")

    def test_post_resend_invite(
        self,
        rf,
        mailoutbox,
        organization_factory,
        user_factory,
        organization_invitation_factory,
    ):
        """Resending a pending invitation re-sends the email."""
        admin = user_factory()
        target_admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        to_org = organization_factory(admins=[target_admin])
        invitation = organization_invitation_factory(
            from_organization=org, to_organization=to_org
        )

        response = self.call_view(
            rf,
            admin,
            {"action": "resend_invite", "invitation": str(invitation.uuid)},
            slug=org.slug,
        )
        assert response.status_code == 302
        assert len(mailoutbox) == 1

    def test_post_resend_invite_not_pending(
        self,
        rf,
        mailoutbox,
        organization_factory,
        user_factory,
        organization_invitation_factory,
    ):
        """Resending a non-pending invitation does nothing."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        invitation = organization_invitation_factory(
            from_organization=org, withdrawn_at=timezone.now()
        )

        response = self.call_view(
            rf,
            admin,
            {"action": "resend_invite", "invitation": str(invitation.uuid)},
            slug=org.slug,
        )
        assert response.status_code == 302
        assert not mailoutbox

    def test_post_resend_invite_not_found(self, rf, organization_factory, user_factory):
        """Resending an unknown invitation shows an error."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])

        response = self.call_view(
            rf,
            admin,
            {
                "action": "resend_invite",
                "invitation": "00000000-0000-0000-0000-000000000000",
            },
            slug=org.slug,
        )
        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Invitation not found")

    def test_post_withdraw_invite(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """Withdrawing a pending invitation marks it withdrawn."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])
        invitation = organization_invitation_factory(from_organization=org)

        response = self.call_view(
            rf,
            admin,
            {"action": "withdraw_invite", "invitation": str(invitation.uuid)},
            slug=org.slug,
        )
        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.is_withdrawn

    def test_post_withdraw_invite_not_found(
        self, rf, organization_factory, user_factory
    ):
        """Withdrawing an unknown invitation shows an error."""
        admin = user_factory()
        org = organization_factory(collective_enabled=True, admins=[admin])

        response = self.call_view(
            rf,
            admin,
            {
                "action": "withdraw_invite",
                "invitation": "00000000-0000-0000-0000-000000000000",
            },
            slug=org.slug,
        )
        assert response.status_code == 302
        self.assert_message(messages.ERROR, "Invitation not found")

    def test_post_unauthenticated_redirects(self, rf, organization_factory):
        """An unauthenticated POST redirects to the organization."""
        org = organization_factory(collective_enabled=True)
        response = self.call_view(rf, data={"action": "withdraw_invite"}, slug=org.slug)
        assert response.status_code == 302


@pytest.mark.django_db()
class TestAcceptMemberOrgInvitation(ViewTestMixin):
    """Tests for the AcceptMemberOrgInvitation view."""

    view = views.AcceptMemberOrgInvitation
    url = "/organizations/{uuid}/member-org-invitation/"

    def test_get_admin_of_invited_org(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """An admin of the invited (to) org can view the invitation."""
        member_admin = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(admins=[member_admin])
        invitation = organization_invitation_factory(
            from_organization=group, to_organization=member_org
        )

        response = self.call_view(rf, member_admin, uuid=str(invitation.uuid))
        assert response.status_code == 200
        assert response.context_data["object"] == invitation

    def test_get_denied_for_non_admin(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """A non-admin of the invited org is denied."""
        member = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(users=[member])
        invitation = organization_invitation_factory(
            from_organization=group, to_organization=member_org
        )

        with pytest.raises(PermissionDenied):
            self.call_view(rf, member, uuid=str(invitation.uuid))

    def test_get_anonymous_redirect(
        self, rf, organization_factory, organization_invitation_factory
    ):
        """Anonymous user gets redirected to login."""
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory()
        invitation = organization_invitation_factory(
            from_organization=group, to_organization=member_org
        )

        response = self.call_view(rf, uuid=str(invitation.uuid))
        assert response.status_code == 302

    def test_get_non_pending_invitation_404(
        self, rf, organization_factory, user_factory, organization_invitation_factory
    ):
        """A non-pending invitation is not found (queryset is pending only)."""
        member_admin = user_factory()
        group = organization_factory(collective_enabled=True)
        member_org = organization_factory(admins=[member_admin])
        invitation = organization_invitation_factory(
            from_organization=group,
            to_organization=member_org,
            accepted_at=timezone.now(),
        )

        with pytest.raises(Http404):
            self.call_view(rf, member_admin, uuid=str(invitation.uuid))
