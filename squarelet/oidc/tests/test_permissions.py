# Third Party
import pytest
from oidc_provider.lib.utils.token import create_token
from rest_framework import status

# Squarelet
from squarelet.oidc.tests.factories import ClientFactory


def url_auth_token_url(user):
    return f"/api/url_auth_tokens/{user.individual_organization_id}/"


def refresh_token_url(user):
    return f"/api/refresh_tokens/{user.individual_organization_id}/"


@pytest.mark.django_db()
class TestScopePermission:
    def test_rejects_scope_the_client_is_not_registered_for(
        self, user_factory, api_client
    ):
        client = ClientFactory(_scope="")
        api_client.force_authenticate(
            token=create_token(user=None, client=client, scope=["read_user"])
        )
        user = user_factory()
        response = api_client.get(f"/api/users/{user.individual_organization_id}/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_login_link_refused_for_unregistered_scope(self, user_factory, api_client):
        client = ClientFactory(_scope="")
        api_client.force_authenticate(
            token=create_token(user=None, client=client, scope=["read_auth_token"])
        )
        response = api_client.get(url_auth_token_url(user_factory()))
        assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db()
class TestServiceAccountPermission:
    def test_confidential_client_acting_as_itself_gets_login_link(
        self, user_factory, api_client
    ):
        client = ClientFactory(_scope="read_auth_token")
        api_client.force_authenticate(
            token=create_token(user=None, client=client, scope=["read_auth_token"])
        )
        response = api_client.get(url_auth_token_url(user_factory()))
        assert response.status_code == status.HTTP_200_OK

    def test_user_token_cannot_get_login_link_for_another_user(
        self, user_factory, api_client
    ):
        client = ClientFactory(_scope="read_auth_token")
        api_client.force_authenticate(
            token=create_token(
                user=user_factory(), client=client, scope=["read_auth_token"]
            )
        )
        response = api_client.get(url_auth_token_url(user_factory()))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_public_client_cannot_get_login_link(self, user_factory, api_client):
        client = ClientFactory(client_type="public", _scope="read_auth_token")
        api_client.force_authenticate(
            token=create_token(user=None, client=client, scope=["read_auth_token"])
        )
        response = api_client.get(url_auth_token_url(user_factory()))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_user_token_cannot_get_jwt_for_another_user(self, user_factory, api_client):
        client = ClientFactory(_scope="read_auth_token")
        api_client.force_authenticate(
            token=create_token(
                user=user_factory(), client=client, scope=["read_auth_token"]
            )
        )
        response = api_client.get(refresh_token_url(user_factory()))
        assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db()
class TestUserTokensCannotUseServiceAPIs:
    """These APIs are for apps acting as themselves, never for a user's token"""

    @pytest.mark.parametrize("is_staff", [False, True])
    @pytest.mark.parametrize(
        ("path", "scope"),
        [
            ("/api/users/", "read_user"),
            ("/api/organizations/", "read_organization"),
            ("/api/charges/", "read_charge"),
        ],
    )
    def test_read_refused(self, user_factory, api_client, path, scope, is_staff):
        user = user_factory(is_staff=is_staff)
        client = ClientFactory(_scope=scope, require_consent=False)
        token = create_token(user=user, client=client, scope=[scope])
        api_client.force_authenticate(user=user, token=token)
        response = api_client.get(path)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_charge_update_refused(self, user_factory, charge_factory, api_client):
        user = user_factory()
        charge = charge_factory(description="Original")
        client = ClientFactory(_scope="write_charge")
        token = create_token(user=user, client=client, scope=["write_charge"])
        api_client.force_authenticate(user=user, token=token)
        response = api_client.patch(
            f"/api/charges/{charge.pk}/", {"description": "Changed"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        charge.refresh_from_db()
        assert charge.description == "Original"
