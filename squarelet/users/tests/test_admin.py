# Django
from django.contrib.admin.sites import AdminSite

# Third Party
import pytest

# Squarelet
from squarelet.users.admin import MyUserAdmin
from squarelet.users.models import User


@pytest.mark.django_db()
class TestUserAdmin:
    """Test who may edit users in the admin"""

    def test_staff_cannot_change_superuser(self, rf, user_factory):
        """Staff may edit users, but not superusers"""
        user_admin = MyUserAdmin(User, AdminSite())
        request = rf.get("/")
        request.user = user_factory(is_staff=True)
        superuser = user_factory(is_staff=True, is_superuser=True)
        assert user_admin.has_change_permission(request, user_factory())
        assert not user_admin.has_change_permission(request, superuser)
        assert not user_admin.has_delete_permission(request, superuser)

    def test_superuser_can_change_superuser(self, rf, user_factory):
        """Superusers may edit other superusers"""
        user_admin = MyUserAdmin(User, AdminSite())
        request = rf.get("/")
        request.user = user_factory(is_staff=True, is_superuser=True)
        superuser = user_factory(is_staff=True, is_superuser=True)
        assert user_admin.has_change_permission(request, superuser)
