# Django
from django.core.management import call_command

# Standard Library
from io import StringIO

# Third Party
import pytest
from oidc_provider.lib.utils.token import create_token

# Squarelet
from squarelet.oidc.tests.factories import ClientFactory


def audit():
    out = StringIO()
    call_command("audit_token_scopes", stdout=out)
    return out.getvalue()


@pytest.mark.django_db()
class TestAuditTokenScopes:
    def test_reports_client_holding_unregistered_scope(self):
        client = ClientFactory(name="Leaky", _scope="read_user")
        create_token(
            user=None, client=client, scope=["read_user", "read_auth_token"]
        ).save()
        output = audit()
        assert "Leaky" in output
        assert "unregistered: read_auth_token" in output
        assert "unregistered: read_user" not in output

    def test_ignores_claim_scopes_scope_permission_never_checks(self):
        client = ClientFactory(_scope="read_user")
        create_token(
            user=None, client=client, scope=["read_user", "openid", "email"]
        ).save()
        assert "No client holds API scopes" in audit()

    def test_reports_nothing_when_scopes_are_registered(self):
        client = ClientFactory(_scope="read_user")
        create_token(user=None, client=client, scope=["read_user"]).save()
        assert "No client holds API scopes" in audit()
