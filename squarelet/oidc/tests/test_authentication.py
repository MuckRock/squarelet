# Third Party
import pytest
from oidc_provider.lib.utils.token import create_token
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory

# Squarelet
from squarelet.oidc.authentication import OidcOauth2Authentication
from squarelet.oidc.tests.factories import ClientFactory


def bearer_request(token):
    return APIRequestFactory().get(
        "/", HTTP_AUTHORIZATION=f"Bearer {token.access_token}"
    )


@pytest.mark.django_db()
class TestOidcOauth2Authentication:
    def test_loads_client_with_token(self, django_assert_num_queries):
        token = create_token(user=None, client=ClientFactory(), scope=["read_user"])
        token.save()
        request = bearer_request(token)
        with django_assert_num_queries(1):
            _, auth = OidcOauth2Authentication().authenticate(request)
            assert auth.client.scope == []

    def test_refuses_client_credentials_token_from_public_client(self):
        client = ClientFactory(client_type="public", _scope="read_user")
        token = create_token(user=None, client=client, scope=["read_user"])
        token.save()
        with pytest.raises(AuthenticationFailed):
            OidcOauth2Authentication().authenticate(bearer_request(token))

    def test_accepts_user_token_from_public_client(self, user_factory):
        user = user_factory()
        client = ClientFactory(client_type="public", _scope="read_user")
        token = create_token(user=user, client=client, scope=["read_user"])
        token.save()
        assert OidcOauth2Authentication().authenticate(bearer_request(token)) == (
            user,
            token,
        )
