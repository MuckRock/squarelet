# Third Party
import pytest
from oidc_provider.lib.utils.token import create_token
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
    def test_client_credentials_token_authenticates_as_anonymous_user(self):
        token = create_token(user=None, client=ClientFactory(), scope=[])
        token.save()
        user, auth = OidcOauth2Authentication().authenticate(bearer_request(token))
        assert user.is_anonymous
        assert auth == token

    def test_loads_client_with_token(self, django_assert_num_queries):
        token = create_token(user=None, client=ClientFactory(), scope=["read_user"])
        token.save()
        request = bearer_request(token)
        with django_assert_num_queries(1):
            _, auth = OidcOauth2Authentication().authenticate(request)
            assert auth.client.scope == []
