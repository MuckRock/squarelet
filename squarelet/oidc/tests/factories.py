# Standard Library
from hashlib import sha224
from random import randint
from uuid import uuid4

# Third Party
import factory
from oidc_provider.lib.utils.token import create_token


class ClientFactory(factory.django.DjangoModelFactory):
    name = factory.Sequence(lambda n: f"Client {n}")
    owner = factory.SubFactory(
        "squarelet.users.tests.factories.UserFactory", is_staff=True
    )
    client_type = "confidential"
    client_id = factory.LazyFunction(lambda: str(randint(1, 999999)).zfill(6))
    client_secret = factory.LazyFunction(
        lambda: sha224(uuid4().hex.encode()).hexdigest()
    )
    website_url = factory.Faker("url")
    terms_url = factory.Faker("url")
    contact_email = factory.Faker("email")
    _scope = ""

    class Meta:
        model = "oidc_provider.Client"


class ClientProfileFactory(factory.django.DjangoModelFactory):
    client = factory.SubFactory(ClientFactory)
    webhook_url = factory.Faker("url")
    source = "muckrock"

    class Meta:
        model = "oidc.ClientProfile"


def service_token(scope):
    """Create a token for a confidential client acting as itself"""
    client = ClientFactory(_scope=scope, require_consent=False)
    return create_token(user=None, client=client, scope=[scope])
