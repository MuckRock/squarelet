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
