# Django
from django.db.models.expressions import F

# Third Party
import stripe
from rest_framework import serializers, status
from rest_framework.exceptions import APIException

# Squarelet
from squarelet.organizations.models import Invitation, Membership, Organization
from squarelet.users.models import User


class OrganizationSerializer(serializers.ModelSerializer):
    uuid = serializers.UUIDField(required=False)
    merged = serializers.SlugRelatedField(read_only=True, slug_field="uuid")
    member_count = serializers.IntegerField(read_only=True)
    users = serializers.PrimaryKeyRelatedField(
        many=True,
        read_only=True,
    )
    admins = serializers.SerializerMethodField()

    # DEPRECATED: max_users reflects the org's creation-time default and is not
    # updated when subscriptions are purchased or modified. Use subscription
    # quantity from the Squarelet API entitlements payload instead.
    max_users = serializers.IntegerField(read_only=True)

    class Meta:
        model = Organization
        fields = (
            "id",
            "uuid",
            "admins",
            "member_count",
            "users",
            "name",
            "slug",
            "max_users",
            "individual",
            "private",
            "verified_journalist",
            "updated_at",
            "payment_failed",
            "avatar_url",
            "merged",
        )

    def get_admins(self, obj):
        return [
            user.pk
            for user in obj.users.all()
            if any(
                m.admin and m.organization_id == obj.pk for m in user.memberships.all()
            )
        ]

    def to_representation(self, instance):
        rep = super().to_representation(instance)

        request = self.context.get("request", None)
        user = getattr(request, "user", None)

        # Remove admins and member_count if organization is individual
        if instance.individual:
            rep.pop("admins", None)
            rep.pop("member_count", None)

        # Only keep members if user is authenticated AND member of org
        if not user or not user.is_authenticated:
            rep.pop("users", None)
        else:
            is_member = user in instance.users.all()
            if not is_member:
                rep.pop("users", None)

        return rep


class InvitationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Invitation
        fields = "__all__"
        read_only_fields = (
            "id",
            "uuid",
            "request",
            "accepted_at",
            "rejected_at",
            "withdrawn_at",
            "created_at",
        )
        extra_kwargs = {
            "email": {"required": False, "allow_blank": True},
            "user": {"required": False},
        }
