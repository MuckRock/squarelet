"""Test which parts of a URL the nginx access log redacts"""

# Django
from django.conf import settings

# Standard Library
import re

# Third Party
import pytest

CONFIG = settings.ROOT_DIR.path("config")("nginx.conf.erb")


def redact(url):
    """Apply the patterns from the nginx config the way its maps do"""
    with open(CONFIG, encoding="utf-8") as config:
        source = config.read()
    path = re.search(r"secret_path = '(.*)'", source).group(1)
    param = "".join(
        re.findall(r"'(.*?)'", re.search(r"secret_param = (.*?)#", source, re.S)[1])
    )
    for secret, value in [(path, "[^/?]+")] + [(param, "[^&]+")] * 3:
        url = re.sub(
            f"^(.*{secret})(?!REDACTED){value}(.*)$", r"\1REDACTED\2", url, flags=re.I
        )
    return url


@pytest.mark.parametrize(
    "url",
    [
        "/accounts/login/?next=/foi/&url_auth_token=SECRET",
        "/accounts/login/?url_auth_token=SECRET&next=/foi/",
        "/callback?code=SECRET&state=1&token=SECRET&id_token=SECRET",
        "/accounts/login/?next=%2Fa%3Furl_auth_token%3DSECRET",
        "/accounts/login/?next=%252Fa%253Fb%253D1%2526code%253DSECRET",
        "/accounts/password/reset/key/SECRET/",
        "/accounts/confirm-email/SECRET/?next=/",
        "https://accounts.muckrock.com/accounts/password/reset/key/SECRET/",
    ],
)
def test_secrets_are_redacted(url):
    redacted = redact(url)
    assert "SECRET" not in redacted
    assert redacted.startswith(url.split("SECRET", maxsplit=1)[0] + "REDACTED")


@pytest.mark.parametrize(
    "url",
    [
        "/organizations/?search=police+dept&page=3",
        "/users/?postcode=02139&page=2",
        "/accounts/login/?intent=muckrock&next=%2Ffoi%2F%3Fpage%3D2",
        "/accounts/password/reset/",
    ],
)
def test_other_parameters_are_kept(url):
    assert redact(url) == url


def test_access_log_only_uses_redacted_urls():
    with open(CONFIG, encoding="utf-8") as config:
        log_format = re.search(r"log_format compression(.*?);", config.read(), re.S)[1]
    assert "$safe_uri" in log_format
    assert "$safe_referer" in log_format
    assert not re.search(r"\$(request|request_uri|args|http_referer)\b", log_format)
