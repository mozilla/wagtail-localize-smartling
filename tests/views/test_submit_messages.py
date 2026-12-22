"""
Tests for the confirmation an editor sees after submitting a page for
translation, which has to say whether the page actually went to Smartling, and
for the submit URLs that lead to the views rendering it.
"""

from html import unescape

import pytest

from bs4 import BeautifulSoup
from django.contrib.auth.models import Group, Permission
from django.http import HttpResponse
from django.urls import resolve, reverse
from wagtail.models import GroupPagePermission, Locale

from wagtail_localize_smartling import models as wls_models
from wagtail_localize_smartling.views import (
    SmartlingSubmitPageTranslationView,
    SmartlingSubmitSnippetTranslationView,
)

from testapp.factories import InfoPageFactory, InfoSnippetFactory, UserFactory
from tests.factories import OrderFactory
from tests.helpers import COMPONENT_PREFIX, build_submit_data, get_submit_url


pytestmark = pytest.mark.django_db


@pytest.fixture()
def page(root_page):
    return InfoPageFactory(parent=root_page, title="Component test page")


@pytest.fixture()
def order_reader_user(root_page):
    """Someone who may read orders and join one, but may not send it."""
    user = UserFactory(is_superuser=False)
    user.user_permissions.clear()
    user.user_permissions.add(
        Permission.objects.get(codename="access_admin"),
        Permission.objects.get(codename="submit_translation"),
        Permission.objects.get(content_type__app_label="wagtail_localize_smartling", codename="view_order"),
    )
    group = Group.objects.create(name="Order readers")
    GroupPagePermission.objects.create(
        group=group,
        page=root_page,
        permission=Permission.objects.get(codename="change_page"),
    )
    user.groups.add(group)
    return user


def get_messages_markup(response: HttpResponse) -> str:
    """The admin's confirmation banner, exactly as it is served."""
    soup = BeautifulSoup(response.content.decode(), "html.parser")
    return "".join(str(item) for item in soup.select("div.messages li"))


def get_messages_text(response: HttpResponse) -> str:
    """The confirmation banner as an editor reads it, escaping undone."""
    return unescape(get_messages_markup(response))


def test_sending_now_keeps_the_wagtail_localize_message(client, page, superuser, smartling_project):
    client.force_login(superuser)
    assert wls_models.Job.objects.count() == 0

    response = client.post(get_submit_url(page), build_submit_data(page), follow=True)

    assert "was successfully submitted for translation" in get_messages_text(response)
    assert wls_models.Job.objects.count() == 1


def test_adding_to_an_open_order_says_it_has_not_been_sent(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk), follow=True
    )

    content = get_messages_text(response)
    assert "The page 'Component test page' was added to order 'WNP 157'" in content
    assert "has not been sent to Smartling yet" in content
    assert "was successfully submitted for translation" not in content
    assert reverse("wagtail_localize_smartling_jobs:edit", args=(order.pk,)) in content
    assert order.order_items.count() == 1
    assert wls_models.Job.objects.count() == 0


def test_starting_a_new_order_says_the_page_was_added_and_links_to_the_order(client, page, superuser):
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 158"), follow=True
    )

    order = wls_models.Order.objects.get()
    content = get_messages_text(response)
    assert "was added to order 'WNP 158'" in content
    # The user gets a link to edit the order.
    assert reverse("wagtail_localize_smartling_jobs:edit", args=(order.pk,)) in content


def test_a_user_who_cannot_send_an_order_is_told_someone_else_will_send_it(client, page, order_reader_user):
    order = OrderFactory(submitted_at=None, created_by=order_reader_user, name="WNP 157")
    client.force_login(order_reader_user)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk), follow=True
    )

    content = get_messages_text(response)
    assert "has not been sent to Smartling yet" in content
    assert "Review and send the order" not in content
    assert "Someone who manages Smartling orders will need to send it." in content
    assert reverse("wagtail_localize_smartling_jobs:edit", args=(order.pk,)) not in content
    assert order.order_items.count() == 1


def test_a_page_that_never_joined_the_order_is_not_reported_as_added(client, page, superuser, smartling_settings):
    # fr and de are the only locales there are to translate into, so excluding
    # both leaves the submission with nothing to do: the order is chosen, and
    # no page ever joins it.
    smartling_settings.EXCLUDE_LOCALES = ["fr", "de"]
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk), follow=True
    )

    assert order.order_items.count() == 0
    assert "was added to order" not in get_messages_text(response)


def test_turning_the_component_off_keeps_the_wagtail_localize_message(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    data = build_submit_data(page)
    del data[f"{COMPONENT_PREFIX}-enabled"]

    response = client.post(get_submit_url(page), data, follow=True)

    assert "was successfully submitted for translation" in get_messages_text(response)
    assert wls_models.OrderItem.objects.count() == 0


def test_an_order_name_cannot_smuggle_markup_into_the_banner(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="<script>alert(1)</script>")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk), follow=True
    )

    assert "<script>" not in get_messages_markup(response)
    assert order.name in get_messages_text(response)


def test_a_snippet_added_to_an_order_is_reported_with_its_model_name(client, superuser):
    snippet = InfoSnippetFactory(content="Test snippet")
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    url = reverse(
        "wagtail_localize:submit_snippet_translation",
        kwargs={"app_label": "testapp", "model_name": "infosnippet", "pk": snippet.pk},
    )

    response = client.post(url, build_submit_data(snippet, how_to_send_choice="existing", order=order.pk), follow=True)

    content = get_messages_text(response)
    # The message names the snippet's model through _meta.verbose_name.
    assert f"The info snippet '{snippet}' was added to order 'WNP 157'" in content
    assert "has not been sent to Smartling yet" in content
    assert order.order_items.count() == 1


@pytest.mark.parametrize(
    ("url_name", "kwargs", "view_class"),
    [
        ("submit_page_translation", {"page_id": 1}, SmartlingSubmitPageTranslationView),
        (
            "submit_snippet_translation",
            {"app_label": "testapp", "model_name": "infosnippet", "pk": 1},
            SmartlingSubmitSnippetTranslationView,
        ),
    ],
)
def test_the_submit_translation_urls_resolve_to_the_smartling_views(url_name, kwargs, view_class):
    # Editors reach these URLs from wagtail-localize's Translate buttons.
    match = resolve(reverse(f"wagtail_localize:{url_name}", kwargs=kwargs))

    assert match.func.view_class is view_class


def test_a_subtree_submission_says_the_rest_are_on_their_way(client, page, superuser, a_background_worker):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    for index in range(3):
        InfoPageFactory(parent=page, title=f"Child {index}")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page),
        {**build_submit_data(page, how_to_send_choice="existing", order=order.pk), "include_subtree": "on"},
        follow=True,
    )

    content = get_messages_text(response)
    assert "The pages in its subtree are being added in the background" in content
    assert reverse("wagtail_localize_smartling_jobs:edit", args=(order.pk,)) in content


def test_a_submitter_who_cannot_send_the_order_is_still_told_about_the_subtree(
    client, page, order_reader_user, a_background_worker
):
    order = OrderFactory(submitted_at=None, created_by=order_reader_user, name="WNP 157")
    for index in range(3):
        InfoPageFactory(parent=page, title=f"Child {index}")
    client.force_login(order_reader_user)

    response = client.post(
        get_submit_url(page),
        {**build_submit_data(page, how_to_send_choice="existing", order=order.pk), "include_subtree": "on"},
        follow=True,
    )

    content = get_messages_text(response)
    assert "The pages in its subtree are being added in the background" in content
    assert "Someone who manages Smartling orders will need to send it." in content


def test_a_single_page_submission_does_not_mention_a_subtree(client, page, superuser, a_background_worker):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    for index in range(3):
        InfoPageFactory(parent=page, title=f"Child {index}")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk), follow=True
    )

    assert "in its subtree" not in get_messages_text(response)


def test_a_subtree_whose_pages_have_already_arrived_is_not_announced(client, page, superuser):
    # Without a background worker the subtree is walked inside the request, so nothing is on its way.
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    for index in range(3):
        InfoPageFactory(parent=page, title=f"Child {index}")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page),
        {**build_submit_data(page, how_to_send_choice="existing", order=order.pk), "include_subtree": "on"},
        follow=True,
    )

    assert "in its subtree" not in get_messages_text(response)
    assert order.order_items.count() == 4


def test_a_snippet_is_never_told_about_a_subtree(client, superuser, a_background_worker):
    """A snippet has no descendants, so a forced include_subtree promises nothing."""
    snippet = InfoSnippetFactory(content="Test snippet")
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    url = reverse(
        "wagtail_localize:submit_snippet_translation",
        kwargs={"app_label": "testapp", "model_name": "infosnippet", "pk": snippet.pk},
    )

    response = client.post(
        url,
        {
            "locales": list(Locale.objects.exclude(pk=snippet.locale_id).values_list("pk", flat=True)),
            f"{COMPONENT_PREFIX}-enabled": True,
            f"{COMPONENT_PREFIX}-due_date": "",
            f"{COMPONENT_PREFIX}-how_to_send_choice": "existing",
            f"{COMPONENT_PREFIX}-order": order.pk,
            # Ticked by hand: the snippet form has no such box.
            "include_subtree": "on",
        },
        follow=True,
    )

    assert "in its subtree" not in get_messages_text(response)
