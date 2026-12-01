# Third Party
import pytest

# Squarelet
from squarelet.organizations.plan_mapping import LEGACY_PLAN_MAP, resolve_target


class TestPrivatePlansHaveATarget:
    """Plans granted to particular organizations land on a canonical price."""

    @pytest.mark.parametrize(
        "slug, target",
        [
            ("organization-annual", ("organization", "annual", "standard", "")),
            (
                "sunlight-enterprise-annual",
                ("sunlight-enterprise", "annual", "standard", ""),
            ),
            ("custom-crp", ("organization", "monthly", "standard", "")),
            (
                "documentcloud-premium",
                ("documentcloud-premium", "monthly", "standard", ""),
            ),
            ("scoutpost-pro", ("scoutpost-pro", "monthly", "standard", "")),
            ("scoutpost-team", ("scoutpost-team", "monthly", "standard", "")),
        ],
    )
    def test_at_list_price(self, slug, target):
        assert resolve_target(slug) == target

    @pytest.mark.parametrize(
        "slug, tier, code",
        [
            ("election-accountability-cohort", "sunlight-essential", "election-cohort"),
            ("sunlight-basic-annual", "sunlight-essential", "legacy-basic"),
            ("sunlight-basic", "sunlight-essential", "legacy-basic"),
            ("sunlight-premium", "sunlight-enhanced", "legacy-premium"),
            ("sunlight-premium-annual", "sunlight-enhanced", "legacy-premium"),
        ],
    )
    def test_at_a_negotiated_rate(self, slug, tier, code):
        """Reaching one takes being granted its plan."""
        assert resolve_target(slug)[::3] == (tier, code)

    def test_flexible_users_migrates_comped(self):
        slug = "organization-flexible-users-annual"

        assert LEGACY_PLAN_MAP[(slug, False)] == (
            "organization",
            "monthly",
            "comped",
            "",
        )
