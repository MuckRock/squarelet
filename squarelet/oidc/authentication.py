# Third Party
from oidc_provider.lib.utils.oauth2 import extract_access_token
from oidc_provider.models import Token
from rest_framework import authentication, exceptions


class OidcOauth2Authentication(authentication.BaseAuthentication):
    """Authentcation backend for django rest framework for checking against OIDC
    provider's oAuth2 access token"""

    def authenticate(self, request):
        access_token = extract_access_token(request)

        if not access_token:
            # not this kind of auth
            return None

        try:
            oauth2_token = Token.objects.select_related("client").get(
                access_token=access_token
            )
        except Token.DoesNotExist:
            raise exceptions.AuthenticationFailed("The oauth2 token is invalid")

        if oauth2_token.has_expired():
            raise exceptions.AuthenticationFailed("The oauth2 token has expired")

        if (
            oauth2_token.user_id is None
            and oauth2_token.client.client_type != "confidential"
        ):
            # The token endpoint never checks a public client's secret, so its
            # client ID alone is enough to get a client credentials token.
            raise exceptions.AuthenticationFailed(
                "Client credentials tokens require a confidential client"
            )

        return oauth2_token.user, oauth2_token
