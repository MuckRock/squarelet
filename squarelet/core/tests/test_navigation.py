# Django
from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse

# Third Party
import pytest
from lxml import html

pytestmark = pytest.mark.django_db()


HEADER = "//header[contains(@class, '_cls-heading')]"


def _header(content):
    return html.fromstring(content).xpath(HEADER)[0]


def _links(content):
    anchors = _header(content).xpath(".//a")
    return {a.text_content().strip(): a.get("href") for a in anchors}


def _has_sign_out(content):
    action = reverse("account_logout")
    return bool(_header(content).xpath(f".//form[@action='{action}']//button"))


def _page_for(user=None):
    client = Client()
    if user:
        client.force_login(user)
    return client.get(reverse("organizations:list")).content


def test_members_get_profile_and_sign_out_links(user_factory):
    content = _page_for(user_factory())

    assert _links(content)["Your Account"] == reverse("users:redirect")
    assert _has_sign_out(content)


def test_members_get_no_stats_or_admin_links(user_factory):
    links = _links(_page_for(user_factory(is_staff=False)))

    assert "Statistics" not in links
    assert "Admin panel" not in links


def test_staff_also_get_stats_and_admin_links(user_factory):
    content = _page_for(user_factory(is_staff=True))

    assert _links(content)["Your Account"] == reverse("users:redirect")
    assert _links(content)["Statistics"] == reverse("statistics:users")
    assert _links(content)["Admin panel"] == reverse("admin:index")
    assert _has_sign_out(content)


def test_signed_out_visitors_get_find_your_org_sign_up_and_sign_in_links():
    content = _page_for()

    assert _links(content)["Find your org"] == reverse("organizations:list")
    assert _links(content)["Sign up"].startswith(reverse("account_signup"))
    assert _links(content)["Sign in"].startswith(reverse("account_login"))
    assert not _has_sign_out(content)


def test_a_page_can_point_the_admin_link_at_its_own_object(rf, user_factory):
    request = rf.get("/")
    request.user = user_factory(is_staff=True)

    def admin_href(**context):
        content = render_to_string(
            "core/component/navigation.html", {"request": request, **context}, request
        )
        return _links(content)["Admin panel"]

    assert admin_href(admin_link="/admin/users/user/42/change/") == (
        "/admin/users/user/42/change/"
    )
    assert admin_href() == reverse("admin:index")
