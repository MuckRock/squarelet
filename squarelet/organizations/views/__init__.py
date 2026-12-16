# Import all views to maintain backward compatibility with existing imports
# Local
from .admin import Merge
from .create import Create
from .detail import Detail, List, autocomplete
from .domains import ManageDomains
from .member_orgs import AcceptMemberOrgInvitation, ManageMemberOrgs
from .members import (
    InvitationAccept,
    ManageMembers,
    OrgInvitationsView,
    OrgRequestsView,
    ReassignAdmin,
)
from .profile import RequestProfileChange, ReviewProfileChange, Update
from .subscription import (
    CancelSubscription,
    ChargeDetail,
    EndSubscription,
    ExtendSubscription,
    ManageSubscriptions,
    PaymentsList,
    PDFChargeDetail,
    PlanCheckout,
    PlanCheckoutRedirect,
    Plans,
    RemoveCard,
    Resubscribe,
    UpdateCard,
    UpdateReceiptEmail,
    stripe_webhook,
)

__all__ = [
    # Detail views
    "Detail",
    "List",
    "autocomplete",
    # Subscription views
    "ManageSubscriptions",
    "Plans",
    "PlanCheckout",
    "PlanCheckoutRedirect",
    "Resubscribe",
    "UpdateCard",
    "RemoveCard",
    "UpdateReceiptEmail",
    "CancelSubscription",
    "EndSubscription",
    "ExtendSubscription",
    "PaymentsList",
    "ChargeDetail",
    "PDFChargeDetail",
    "stripe_webhook",
    # Profile views
    "Update",
    "RequestProfileChange",
    "ReviewProfileChange",
    # Member views
    "ManageMembers",
    "InvitationAccept",
    "OrgInvitationsView",
    "OrgRequestsView",
    # Member org views
    "AcceptMemberOrgInvitation",
    "ManageMemberOrgs",
    "ReassignAdmin",
    # Domain views
    "ManageDomains",
    # Admin views
    "Create",
    "Merge",
]
