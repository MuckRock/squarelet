# Third Party
import pytest
from oidc_provider.lib.utils.token import create_token
from rest_framework import status

# Squarelet
from squarelet.oidc.tests.factories import ClientFactory

NEW_URI = "https://review-app.example.com/callback"


def add_redirect_uri(api_client, target):
    return api_client.patch(
        f"/api/clients/{target.id}/redirect_uris/",
        {"action": "add", "redirect_uris": [NEW_URI]},
        format="json",
    )


@pytest.mark.django_db()
class TestOIDCRedirectURIUpdater:
    def test_client_acting_as_itself_adds_redirect_uri(self, api_client):
        caller = ClientFactory(_scope="write_client_redirect_uris")
        target = ClientFactory()
        api_client.force_authenticate(
            token=create_token(
                user=None, client=caller, scope=["write_client_redirect_uris"]
            )
        )
        response = add_redirect_uri(api_client, target)
        assert response.status_code == status.HTTP_200_OK
        target.refresh_from_db()
        assert NEW_URI in target.redirect_uris

    def test_user_token_cannot_change_another_clients_redirect_uris(
        self, api_client, user_factory
    ):
        caller = ClientFactory(_scope="write_client_redirect_uris")
        target = ClientFactory()
        api_client.force_authenticate(
            token=create_token(
                user=user_factory(),
                client=caller,
                scope=["write_client_redirect_uris"],
            )
        )
        response = add_redirect_uri(api_client, target)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        target.refresh_from_db()
        assert NEW_URI not in target.redirect_uris

    def test_staff_user_cannot_change_redirect_uris(self, api_client, user_factory):
        target = ClientFactory()
        api_client.force_authenticate(user=user_factory(is_staff=True))
        response = add_redirect_uri(api_client, target)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        target.refresh_from_db()
        assert NEW_URI not in target.redirect_uris
