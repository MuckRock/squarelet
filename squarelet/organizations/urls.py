# Django
from django.urls import path
from django.views.generic.base import RedirectView

# Local
from . import views

app_name = "organizations"
urlpatterns = [
    path("", view=views.List.as_view(), name="list"),
    path("autocomplete", views.autocomplete, name="autocomplete"),
    path("~create", view=views.Create.as_view(), name="create"),
    path("~merge", view=views.Merge.as_view(), name="merge"),
    path("~stripe_webhook/", view=views.stripe_webhook, name="stripe-webhook"),
    path("~charge/<int:pk>/", view=views.ChargeDetail.as_view(), name="charge"),
    path(
        "~charge-pdf/<int:pk>/", view=views.PDFChargeDetail.as_view(), name="charge-pdf"
    ),
    path(
        "<slug:slug>/subscriptions/",
        view=views.ManageSubscriptions.as_view(),
        name="subscriptions",
    ),
    path("<slug:slug>/plans/", view=views.Plans.as_view(), name="plans"),
    path(
        "<slug:slug>/plans/<slug:plan_slug>/",
        view=views.PlanCheckoutRedirect.as_view(),
        name="plan",
    ),
    path(
        "<slug:slug>/plans/<slug:plan_slug>/<str:interval>/",
        view=views.PlanCheckout.as_view(),
        name="plan-checkout",
    ),
    path(
        "<slug:slug>/subscriptions/<int:pk>/cancel",
        view=views.CancelSubscription.as_view(),
        name="cancel-subscription",
    ),
    path(
        "<slug:slug>/subscriptions/<int:pk>/end",
        view=views.EndSubscription.as_view(),
        name="end-subscription",
    ),
    path(
        "<slug:slug>/subscriptions/<int:pk>/extend",
        view=views.ExtendSubscription.as_view(),
        name="extend-subscription",
    ),
    path("<slug:slug>/card/", view=views.UpdateCard.as_view(), name="update-card"),
    path(
        "<slug:slug>/card/remove/",
        view=views.RemoveCard.as_view(),
        name="remove-card",
    ),
    path(
        "<slug:slug>/receipt-email/",
        view=views.UpdateReceiptEmail.as_view(),
        name="update-receipt-email",
    ),
    path("<slug:slug>/payments/", view=views.PaymentsList.as_view(), name="payments"),
    path(
        "<slug:slug>/payment/",
        view=RedirectView.as_view(pattern_name="organizations:subscriptions"),
        name="payment",
    ),
    path(
        "<slug:slug>/resubscribe/<int:pk>/",
        view=views.Resubscribe.as_view(),
        name="resubscribe",
    ),
    path("<slug:slug>/update/", view=views.Update.as_view(), name="update"),
    path(
        "<slug:slug>/request-profile-change/",
        view=views.RequestProfileChange.as_view(),
        name="request-profile-change",
    ),
    path(
        "<slug:slug>/review-profile-change/<int:pk>/",
        view=views.ReviewProfileChange.as_view(),
        name="review-profile-change",
    ),
    path(
        "<slug:slug>/manage-members/",
        view=views.ManageMembers.as_view(),
        name="manage-members",
    ),
    path(
        "<slug:slug>/manage-domains/",
        view=views.ManageDomains.as_view(),
        name="manage-domains",
    ),
    path(
        "<slug:slug>/invitations/",
        view=views.OrgInvitationsView.as_view(),
        name="org-invitations",
    ),
    path(
        "<slug:slug>/requests/",
        view=views.OrgRequestsView.as_view(),
        name="org-requests",
    ),
    path("<slug:slug>/", view=views.Detail.as_view(), name="detail"),
    path(
        "<uuid:uuid>/invitation/",
        view=views.InvitationAccept.as_view(),
        name="invitation",
    ),
    path(
        "<slug:slug>/manage-member-orgs/",
        view=views.ManageMemberOrgs.as_view(),
        name="manage-member-orgs",
    ),
    path(
        "<uuid:uuid>/member-org-invitation/",
        view=views.AcceptMemberOrgInvitation.as_view(),
        name="member-org-invitation",
    ),
    path(
        "<slug:slug>/leave/",
        view=views.ReassignAdmin.as_view(),
        name="reassign-admin",
    ),
    path(
        "<slug:slug>/demote/",
        view=views.ReassignAdmin.as_view(action="demote"),
        name="reassign-admin-demote",
    ),
]
