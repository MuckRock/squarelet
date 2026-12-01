# Django
from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse

# Third Party
import pytest
from lxml import html

pytestmark = pytest.mark.django_db()


def _account_nav(content):
    return html.fromstring(content).xpath(
        "//nav[contains(@class, '_cls-accountItems')]"
    )[0]


def _nav_for(user):
    client = Client()
    client.force_login(user)
    return _account_nav(client.get(reverse("organizations:list")).content)


def _top_level_links(nav):
    return {a.text_content().strip(): a.get("href") for a in nav.xpath("./a")}


def _domain_nav(content):
    return html.fromstring(content).xpath(
        "//nav[contains(@class, '_cls-domainItems')]"
    )[0]


def _toggle(nav):
    return nav.xpath(".//button[contains(@class, '_cls-accountToggle')]")[0]


def _menu(nav):
    return nav.xpath(".//div[contains(@class, '_cls-accountMenu')]")[0]


def _menu_links(nav):
    return {a.text_content().strip(): a.get("href") for a in _menu(nav).xpath(".//a")}


def test_sign_out_and_admin_are_nested_in_the_account_dropdown(user_factory):
    nav = _nav_for(user_factory(is_staff=True))

    assert "Admin" in _menu_links(nav)
    assert [b.text_content().strip() for b in _menu(nav).xpath(".//button")] == [
        "Sign Out"
    ]
    assert not nav.xpath("./form")
    assert not _top_level_links(nav)


def test_the_avatar_and_name_toggle_the_dropdown_instead_of_linking(user_factory):
    user = user_factory()
    toggle = _toggle(_nav_for(user))

    assert user.username in toggle.text_content()
    assert not toggle.xpath(".//a")


def test_the_account_dropdown_links_to_the_profile(user_factory):
    nav = _nav_for(user_factory())

    assert _menu_links(nav)["Profile"] == reverse("users:redirect")


def test_staff_get_a_stats_link_in_the_account_dropdown_before_admin(user_factory):
    nav = _nav_for(user_factory(is_staff=True))

    assert _menu_links(nav)["Stats"] == reverse("statistics:users")
    assert list(_menu_links(nav)) == ["Profile", "Stats", "Admin"]


def test_members_see_neither_stats_nor_admin(user_factory):
    nav = _nav_for(user_factory(is_staff=False))

    assert set(_menu_links(nav)) == {"Profile"}
    assert not _top_level_links(nav)


def test_organizations_is_grouped_with_the_account_dropdown_not_products(user_factory):
    client = Client()
    client.force_login(user_factory())
    content = client.get(reverse("organizations:list")).content

    orgs = "_cls-orgsDropdown"
    assert _account_nav(content).xpath(f".//div[contains(@class, '{orgs}')]")
    assert not _domain_nav(content).xpath(f".//div[contains(@class, '{orgs}')]")
    assert _domain_nav(content).xpath(
        ".//button[contains(@class, '_cls-servicesToggle')]"
    )


def test_signed_out_visitors_find_their_org_beside_sign_up_and_sign_in():
    content = Client().get(reverse("organizations:list")).content
    links = _top_level_links(_account_nav(content))

    assert list(links) == ["Find your org", "Sign up", "Sign in"]
    assert links["Find your org"] == reverse("organizations:list")
    assert not _top_level_links(_domain_nav(content))


def test_a_page_can_point_the_admin_link_at_its_own_object(rf, user_factory):
    request = rf.get("/")
    request.user = user_factory(is_staff=True)

    def admin_href(**context):
        content = render_to_string(
            "core/component/navigation.html", {"request": request, **context}, request
        )
        return _menu_links(_account_nav(content))["Admin"]

    assert admin_href(admin_link="/admin/users/user/42/change/") == (
        "/admin/users/user/42/change/"
    )
    assert admin_href() == reverse("admin:index")
