"""Report tokens, consents and codes holding API scopes their client lacks.

Run against production before deploying the client scope check in
`ScopePermission`: every client listed will start getting 403s.  Claim scopes
such as ``openid`` and ``email`` are ignored, since `ScopePermission` never
checks them.
"""

# Django
from django.core.management.base import BaseCommand
from django.urls import get_resolver

# Standard Library
from collections import defaultdict

# Third Party
from oidc_provider.models import Code, Token, UserConsent


def api_scopes(patterns=None):
    """Every scope a URL-routed view asks `ScopePermission` to check."""
    scopes = set()
    for pattern in get_resolver().url_patterns if patterns is None else patterns:
        if hasattr(pattern, "url_patterns"):
            scopes |= api_scopes(pattern.url_patterns)
            continue
        view = getattr(pattern.callback, "cls", None)
        for attr in ("scopes", "read_scopes", "write_scopes"):
            scopes.update(getattr(view, attr, ()))
    return scopes


class Command(BaseCommand):
    help = "Report tokens and consents carrying API scopes their client lacks"

    models = (Token, UserConsent, Code)

    def handle(self, *args, **kwargs):
        # client -> scope -> {model name -> count}
        extras = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        checked = api_scopes()

        for model in self.models:
            name = model.__name__
            for record in model.objects.select_related("client").iterator():
                registered = set(record.client.scope)
                for scope in (set(record.scope) & checked) - registered:
                    extras[record.client][scope][name] += 1

        if not extras:
            self.stdout.write(
                self.style.SUCCESS(
                    "No client holds API scopes beyond its registration."
                )
            )
            return

        for client, scopes in sorted(extras.items(), key=lambda i: str(i[0])):
            self.stdout.write(self.style.WARNING(f"{client} ({client.client_id})"))
            self.stdout.write(f"    registered: {' '.join(client.scope) or '(none)'}")
            for scope, counts in sorted(scopes.items()):
                seen = ", ".join(f"{n}={c}" for n, c in sorted(counts.items()))
                self.stdout.write(f"    unregistered: {scope}  [{seen}]")

        self.stdout.write("")
        self.stdout.write(
            f"{len(extras)} client(s) would be rejected by the scope check."
        )
