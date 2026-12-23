"""
Tests for the choice between sending a page to Smartling now and collecting it
into an order, offered on wagtail-localize's submit-for-translation form.
"""

import logging

from datetime import timedelta
from html import unescape

import pytest

from bs4 import BeautifulSoup
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.forms.utils import ErrorDict
from django.http import HttpResponse
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertRedirects
from wagtail.models import Page

from wagtail_localize_smartling import models as wls_models
from wagtail_localize_smartling.forms import JobForm

from testapp.factories import InfoPageFactory, InfoSnippetFactory, TranslationSourceFactory, UserFactory
from tests.factories import JobFactory, OrderFactory, OrderItemFactory
from tests.helpers import (
    COMPONENT_PREFIX,
    add_child_pages,
    build_submit_data,
    get_snippet_submit_url,
    get_submit_url,
)


pytestmark = pytest.mark.django_db


@pytest.fixture()
def page(root_page):
    return InfoPageFactory(parent=root_page, title="Component test page")


def get_response_text(response: HttpResponse) -> str:
    """The submit page's text, with escaped characters back as an editor reads them."""
    return unescape(response.content.decode())


def get_component_form(response: HttpResponse) -> JobForm:
    """The Smartling component's form, as the submit page rendered it."""
    _component, _component_instance, smartling_form = response.context["components"].components[0]
    return smartling_form


def get_component_form_errors(response: HttpResponse) -> ErrorDict:
    """The errors on the Smartling component's form, from a page re-rendered after a refusal."""
    return get_component_form(response).errors


def get_how_to_send_labels(response: HttpResponse) -> list[str]:
    """The labels of the "How to send this" radios, in the order they render."""
    soup = BeautifulSoup(response.content.decode(), "html.parser")
    labels = soup.select(f'label:has(> input[name="{COMPONENT_PREFIX}-how_to_send_choice"])')
    return [" ".join(label.get_text().split()) for label in labels]


def get_open_order_labels(response: HttpResponse) -> list[str]:
    """The orders offered in the submit page's "Open order" dropdown, as an editor reads them."""
    soup = BeautifulSoup(response.content.decode(), "html.parser")
    options = soup.select(f'select[name="{COMPONENT_PREFIX}-order"] option[value]:not([value=""])')
    return [" ".join(option.get_text().split()) for option in options]


def has_open_order_dropdown(response: HttpResponse) -> bool:
    """Whether the "Open order" dropdown is on the page at all."""
    soup = BeautifulSoup(response.content.decode(), "html.parser")
    return soup.select_one(f'select[name="{COMPONENT_PREFIX}-order"]') is not None


def get_order_name_in_the_form(response: HttpResponse) -> str:
    """The order name a browser would post back from the rendered submit page."""
    soup = BeautifulSoup(response.content.decode(), "html.parser")
    return soup.select_one(f'input[name="{COMPONENT_PREFIX}-new_order_name"]').get("value", "")


def get_submission_redirect_url(page: Page) -> str:
    """Where an accepted submission lands: the explorer for the page's parent."""
    return reverse("wagtailadmin_explore", kwargs={"parent_page_id": page.get_parent().pk})


def give_user_view_order_permission(user: User) -> None:
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="wagtail_localize_smartling", codename="view_order")
    )


def give_user_change_order_permission(user: User) -> None:
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="wagtail_localize_smartling", codename="change_order")
    )


def add_page_to_order(order: wls_models.Order, page: Page, user: User) -> None:
    OrderItemFactory(order=order, translation_source=TranslationSourceFactory(source_instance=page), added_by=user)


def get_warnings_logged_by_models(smartling_logs: pytest.LogCaptureFixture) -> list[str]:
    """The messages rather than the records, so a test can assert on the text."""
    return [
        record.getMessage()
        for record in smartling_logs.records
        if record.name == "wagtail_localize_smartling.models" and record.levelno == logging.WARNING
    ]


def test_send_now_is_the_default_and_creates_a_job(client, page, superuser, smartling_project):
    client.force_login(superuser)
    assert wls_models.Job.objects.count() == 0
    assert wls_models.Order.objects.count() == 0

    client.post(get_submit_url(page), build_submit_data(page))

    assert wls_models.Job.objects.count() == 1
    assert wls_models.Order.objects.count() == 1
    job = wls_models.Job.objects.get()
    # Every send-now job gets an order of its own holding one page, so the
    # order screens have nothing to special-case.
    assert job.order is not None
    assert not job.order.is_draft
    assert job.order.order_items.count() == 1
    assert wls_models.Order.objects.filter(submitted_at__isnull=True).count() == 0


def test_starting_a_new_order_creates_the_order_and_no_job(client, page, superuser):
    client.force_login(superuser)
    assert wls_models.Job.objects.count() == 0
    assert wls_models.Order.objects.count() == 0

    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 157", new_order_notes="Ship with 157."),
    )

    order = wls_models.Order.objects.get()
    assert order.name == "WNP 157"
    assert order.notes == "Ship with 157."
    assert order.submitted_at is None
    assert order.order_items.count() == 1
    assert wls_models.Job.objects.count() == 0


def test_adding_to_an_open_order_records_the_contributor(client, page, superuser, regular_user):
    order = OrderFactory(submitted_at=None, created_by=regular_user, name="WNP 157")
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 1

    client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk))

    assert wls_models.Order.objects.count() == 1
    order.refresh_from_db()
    assert [item.translation_source.object_id for item in order.order_items.all()] == [page.translation_key]
    assert superuser in order.contributors.all()
    assert wls_models.Job.objects.count() == 0


def test_add_to_an_open_order_is_offered_only_once_an_order_is_open(client, page, superuser, regular_user):
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    assert get_how_to_send_labels(response) == ["Send now as its own job", "Start a new order…"]
    assert not has_open_order_dropdown(response)

    # The same page, once an open order exists.
    OrderFactory(submitted_at=None, created_by=regular_user, name="WNP 157")
    response = client.get(get_submit_url(page))

    assert get_how_to_send_labels(response) == [
        "Send now as its own job",
        "Start a new order…",
        "Add to an open order…",
    ]
    assert has_open_order_dropdown(response)


def test_an_open_order_is_hidden_if_user_has_no_order_permission(client, page, submitter_user, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(submitter_user)
    assert wls_models.Order.objects.filter(submitted_at__isnull=True).count() == 1

    response = client.get(get_submit_url(page))

    assert get_how_to_send_labels(response) == ["Send now as its own job", "Start a new order…"]
    assert not has_open_order_dropdown(response)

    # Give the user permission to view orders
    give_user_view_order_permission(submitter_user)

    response = client.get(get_submit_url(page))

    assert "Add to an open order…" in get_how_to_send_labels(response)
    offered_orders = get_open_order_labels(response)
    assert len(offered_orders) == 1
    assert offered_orders[0].startswith("WNP 157 — 0 pages,")


def test_an_open_order_is_offered_to_a_user_who_may_only_change_orders(client, page, submitter_user, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    give_user_change_order_permission(submitter_user)
    client.force_login(submitter_user)

    response = client.get(get_submit_url(page))

    assert "Add to an open order…" in get_how_to_send_labels(response)
    assert get_open_order_labels(response)[0].startswith("WNP 157 — 0 pages,")


def test_posting_an_open_order_is_accepted_from_a_user_who_may_only_change_orders(
    client, page, submitter_user, superuser
):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    give_user_change_order_permission(submitter_user)
    client.force_login(submitter_user)

    response = client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk))

    assert response.status_code == 302
    assert order.order_items.count() == 1


def test_posting_an_open_order_is_refused_for_a_user_with_no_order_permission(client, page, submitter_user, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(submitter_user)

    response = client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk))

    assert response.status_code == 200
    assert get_component_form_errors(response)["order"] == [
        ("Select a valid choice. That choice is not one of the available choices.")
    ]
    assert order.order_items.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_a_user_with_no_order_permission_can_still_start_a_new_order(client, page, submitter_user):
    client.force_login(submitter_user)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 157")
    )

    assertRedirects(response, get_submission_redirect_url(page))
    order = wls_models.Order.objects.get()
    assert order.name == "WNP 157"
    assert order.order_items.count() == 1


def test_a_user_with_no_order_permission_can_still_start_a_new_order_for_a_subtree(client, page, submitter_user):
    add_child_pages(page, count=3)
    client.force_login(submitter_user)

    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 157", include_subtree=True),
    )

    order = wls_models.Order.objects.get()
    assert order.order_items.count() == 4
    assert wls_models.Job.objects.count() == 0


def test_the_due_date_help_text_names_open_orders_only_for_a_user_who_may_see_them(client, page, submitter_user):
    client.force_login(submitter_user)
    help_text_with_no_order_permission = get_component_form(client.get(get_submit_url(page)))["due_date"].help_text

    give_user_view_order_permission(submitter_user)
    help_text_once_orders_are_visible = get_component_form(client.get(get_submit_url(page)))["due_date"].help_text

    assert str(help_text_with_no_order_permission) == "Applies to this job, or to the new order."
    assert str(help_text_once_orders_are_visible) == (
        "Applies to this job, or to the new order. Adding to an open order "
        "leaves that order's due date alone. Change it on the order."
    )


def test_only_orders_still_open_are_offered(client, page, superuser):
    OrderFactory(name="Already sent", created_by=superuser, submitted_at=timezone.now())
    OrderFactory(name="Still open", created_by=superuser, submitted_at=None)
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    offered_orders = get_open_order_labels(response)
    assert len(offered_orders) == 1
    assert offered_orders[0].startswith("Still open — 0 pages,")


def test_open_orders_db_query_counts(client, page, superuser):
    """Every order's label names the user who opened it, which must not cost a query per order."""
    OrderFactory(submitted_at=None, created_by=UserFactory(username="first-opener"))
    client.force_login(superuser)

    # The first request warms caches that outlive it, such as content types, so
    # only a warm request's count is comparable.
    client.get(get_submit_url(page))
    with CaptureQueriesContext(connection) as one_order_offered:
        client.get(get_submit_url(page))
    for _ in range(4):
        OrderFactory(submitted_at=None)
    with CaptureQueriesContext(connection) as five_orders_offered:
        response = client.get(get_submit_url(page))

    offered_orders = get_open_order_labels(response)
    assert len(offered_orders) == 5
    assert any("opened by first-opener" in order for order in offered_orders)
    assert len(five_orders_offered) == len(one_order_offered)


def test_the_form_opens_when_an_open_order_has_no_creator(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=None, name="WNP 157")
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    assert response.status_code == 200
    assert "Add to an open order…" in get_how_to_send_labels(response)


def test_adding_to_an_open_order_does_not_change_its_due_date(client, page, superuser):
    due = timezone.now() + timedelta(days=7)
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157", due_date=due)
    client.force_login(superuser)

    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="existing", order=order.pk, due_date="2099-01-01"),
    )
    order.refresh_from_db()

    assert order.order_items.count() == 1
    assert order.due_date == due


def test_a_new_order_without_a_name_is_refused(client, page, superuser):
    client.force_login(superuser)

    response = client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name=""))

    assert "Give the order a name." in get_response_text(response)
    assert wls_models.Order.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_adding_to_an_order_without_choosing_one_is_refused(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)

    response = client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=""))

    assert "Choose an order, or start a new one." in get_response_text(response)
    assert wls_models.OrderItem.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_naming_a_new_order_while_sending_now_is_refused(client, page, superuser, smartling_project):
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page),
        build_submit_data(page, new_order_name="WNP 157", new_order_notes="Ship with 157."),
    )

    assert response.status_code == 200
    assert "The values of 'Order name', 'Notes for translators' are not valid" in get_response_text(response)
    assert "how_to_send_choice" in get_component_form_errors(response)
    assert wls_models.Order.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_picking_an_order_while_sending_now_is_refused(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)

    response = client.post(get_submit_url(page), build_submit_data(page, order=order.pk))

    assert "The value of 'Open order' is not valid" in get_response_text(response)
    assert wls_models.OrderItem.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_picking_an_order_while_starting_a_new_one_is_refused(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 158", order=order.pk),
    )

    assert "The value of 'Open order' is not valid" in get_response_text(response)
    assert list(wls_models.Order.objects.values_list("name", flat=True)) == [order.name]
    assert wls_models.Job.objects.count() == 0


def test_a_name_an_open_order_already_has_is_refused(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 1
    assert wls_models.Job.objects.count() == 0

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name="  wnp 157  ")
    )

    # Neither case nor the padding an editor pastes in makes a name different.
    assert "An order called 'wnp 157' is already open." in get_response_text(response)
    assert "new_order_name" in get_component_form_errors(response)
    assert wls_models.Order.objects.count() == 1
    assert wls_models.Job.objects.count() == 0


def test_a_name_taken_by_the_job_of_a_sent_order_is_refused(client, page, superuser, smartling_settings):
    smartling_settings.JOB_NAME_PREFIX = "www.firefox.com"
    sent_order = OrderFactory(name="WNP 157", created_by=superuser)
    JobFactory(source_instance=page, order=sent_order, name=sent_order.suggested_job_name())
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 1
    assert wls_models.Job.objects.count() == 1

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 157")
    )

    assert "already called 'www.firefox.com WNP 157'" in get_response_text(response)
    assert "new_order_name" in get_component_form_errors(response)
    assert wls_models.Order.objects.count() == 1
    assert wls_models.Order.objects.filter(submitted_at__isnull=True).count() == 0
    assert wls_models.Job.objects.count() == 1


def test_a_name_held_only_by_a_sent_order_is_free(client, root_page, page, superuser, smartling_project):
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 0
    assert wls_models.Job.objects.count() == 0

    # Sending a page now names its order after the page, while that order's job
    # carries a generated name, so nothing at the Smartling end holds the title.
    client.post(get_submit_url(page), build_submit_data(page))
    assert wls_models.Order.objects.get().name == page.title
    another_page = InfoPageFactory(parent=root_page, title="Another page")
    assert wls_models.Order.objects.count() == 1
    assert wls_models.Job.objects.count() == 1

    client.post(
        get_submit_url(another_page),
        build_submit_data(another_page, how_to_send_choice="new", new_order_name=page.title),
    )

    assert wls_models.Order.objects.filter(submitted_at__isnull=True, name=page.title).count() == 1
    assert wls_models.Order.objects.count() == 2
    assert wls_models.Job.objects.count() == 1


@pytest.mark.parametrize(
    "job_name_prefix,new_order_name,expected_error",
    [
        ("x" * 70, "W" * 100, "Keep this to 96 characters"),
        ("x" * 170, "WNP 157", "Ask an administrator"),
    ],
    ids=["the name and the prefix together are too long", "the prefix alone leaves no room for a name"],
)
def test_a_new_order_name_the_job_name_prefix_leaves_too_little_room_for_is_refused(
    client, page, superuser, smartling_settings, job_name_prefix, new_order_name, expected_error
):
    smartling_settings.JOB_NAME_PREFIX = job_name_prefix
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name=new_order_name)
    )

    assert expected_error in get_response_text(response)
    assert "new_order_name" in get_component_form_errors(response)
    assert wls_models.Order.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_a_name_over_the_length_limit_gets_only_the_length_error(client, page, superuser):
    client.force_login(superuser)

    response = client.post(
        get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name="W" * 150)
    )

    content = get_response_text(response)
    assert "at most 100 characters" in content
    assert "Give the order a name." not in content
    assert wls_models.Order.objects.count() == 0


def test_a_new_order_is_not_created_when_every_locale_is_excluded(client, page, superuser, smartling_settings):
    smartling_settings.EXCLUDE_LOCALES = ["fr", "de"]
    client.force_login(superuser)

    client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 157"))

    assert wls_models.Order.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_the_component_fields_render_in_the_order_the_form_sets(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    soup = BeautifulSoup(response.content.decode(), "html.parser")
    rendered_field_names = [field["name"] for field in soup.select(f'[name^="{COMPONENT_PREFIX}-"]')]
    assert list(dict.fromkeys(rendered_field_names)) == [
        f"{COMPONENT_PREFIX}-enabled",
        f"{COMPONENT_PREFIX}-how_to_send_choice",
        f"{COMPONENT_PREFIX}-new_order_name",
        f"{COMPONENT_PREFIX}-new_order_notes",
        f"{COMPONENT_PREFIX}-order",
        f"{COMPONENT_PREFIX}-due_date",
    ]


def test_a_subtree_goes_into_one_order(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 1
    assert order.order_items.count() == 0

    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True),
    )

    assert wls_models.Order.objects.count() == 1
    assert order.order_items.count() == 4
    assert wls_models.Job.objects.count() == 0


def test_a_subtree_starting_a_new_order_creates_only_one_order(client, page, superuser):
    add_child_pages(page, count=3)
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 0

    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="new", new_order_name="WNP 157", include_subtree=True),
    )

    order = wls_models.Order.objects.get()
    assert order.order_items.count() == 4
    assert wls_models.Job.objects.count() == 0


def test_a_subtree_whose_order_is_sent_midway_is_not_lost(
    client, page, superuser, smartling_project, held_subtree_tasks, smartling_logs
):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    client.force_login(superuser)

    assert wls_models.Order.objects.count() == 1

    # The user requests to add the subtree to the open order.
    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True),
    )
    # The order gets submitted before the background task can add the subtree to it.
    order.submit(user=superuser)
    assert len(held_subtree_tasks) == 1
    # The background task processes the subtree.
    held_subtree_tasks[0]()

    # The order went to Smartling holding only the page itself. Each stranded
    # descendant follows as its own job.
    assert order.order_items.count() == 1
    assert wls_models.Job.objects.exclude(order=order).count() == 3
    assert wls_models.Order.objects.count() == 4
    assert [job.order.order_items.count() for job in wls_models.Job.objects.exclude(order=order)] == [1, 1, 1]
    logged_warnings = get_warnings_logged_by_models(smartling_logs)
    assert len(logged_warnings) == 3
    assert all(f"Order {order.pk} has already been submitted" in message for message in logged_warnings), (
        logged_warnings
    )


def test_a_subtree_whose_order_is_deleted_midway_is_not_lost(
    client, page, superuser, smartling_project, held_subtree_tasks, smartling_logs
):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 1

    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True),
    )
    # The order gets deleted before the background task can add the subtree to it.
    wls_models.Order.objects.filter(pk=order.pk).delete()
    assert wls_models.Order.objects.count() == 0
    assert len(held_subtree_tasks) == 1
    # The background task processes the subtree.
    held_subtree_tasks[0]()

    # Each stranded descendant follows as its own job.
    assert wls_models.Job.objects.count() == 3
    assert wls_models.Order.objects.count() == 3
    assert wls_models.Order.objects.filter(name="WNP 157").count() == 0
    logged_warnings = get_warnings_logged_by_models(smartling_logs)
    assert len(logged_warnings) == 3
    assert all(f"Order {order.pk} is gone" in message for message in logged_warnings), logged_warnings


def test_the_form_states_the_subtree_size_and_the_page_count_of_each_open_order(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_page_to_order(order, page, superuser)
    add_child_pages(page, count=3)
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    assert "This page and its subtree are 4 pages." in get_response_text(response)
    offered_orders = get_open_order_labels(response)
    assert len(offered_orders) == 1
    assert offered_orders[0].startswith("WNP 157 — 1 page,")


def test_the_subtree_size_is_stated_even_with_no_order_to_join(client, page, superuser):
    add_child_pages(page, count=3)
    client.force_login(superuser)

    content = get_response_text(client.get(get_submit_url(page)))

    assert "This page and its subtree are 4 pages." in content


def test_nothing_is_said_about_a_subtree_for_a_page_with_no_descendants(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_page_to_order(order, page, superuser)
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    assert "its subtree" not in get_response_text(response)
    offered_orders = get_open_order_labels(response)
    assert len(offered_orders) == 1
    assert offered_orders[0].startswith("WNP 157 — 1 page,")


def test_sending_a_subtree_now_is_refused(client, page, superuser):
    add_child_pages(page, count=1)
    client.force_login(superuser)

    response = client.post(get_submit_url(page), build_submit_data(page, include_subtree=True))

    expected_error_text = (
        "A subtree can not be sent right now. To send the subtree with this "
        "page, either add the page and its subtree to an open order, or start "
        "a new order for the page and its subtree."
    )
    assert expected_error_text in get_response_text(response)
    assert "how_to_send_choice" in get_component_form_errors(response)
    assert wls_models.Job.objects.count() == 0
    assert wls_models.Order.objects.count() == 0


def test_sending_a_subtree_now_is_refused_with_only_a_new_order_for_a_user_with_no_order_permission(
    client, page, submitter_user
):
    add_child_pages(page, count=1)
    client.force_login(submitter_user)

    response = client.post(get_submit_url(page), build_submit_data(page, include_subtree=True))

    expected_error_text = (
        "A subtree can not be sent right now. To send the subtree with this "
        "page, start a new order for the page and its subtree."
    )
    assert expected_error_text in get_response_text(response)
    assert "how_to_send_choice" in get_component_form_errors(response)
    assert wls_models.Job.objects.count() == 0
    assert wls_models.Order.objects.count() == 0


def test_sending_now_is_allowed_when_the_suggested_order_name_is_taken_mid_edit(
    client, page, superuser, smartling_project
):
    add_child_pages(page, count=1)
    client.force_login(superuser)
    posted_order_name = get_order_name_in_the_form(client.get(get_submit_url(page)))
    assert wls_models.Job.objects.count() == 0

    # Someone else opens an order under the suggested name before this form is sent.
    OrderFactory(submitted_at=None, created_by=superuser, name=page.title)
    assert wls_models.Order.objects.count() == 1

    # Send the page now, as its own job.
    response = client.post(get_submit_url(page), build_submit_data(page, new_order_name=posted_order_name))

    assertRedirects(response, get_submission_redirect_url(page))
    assert wls_models.Job.objects.count() == 1
    # Sending now puts the page in an order of its own, beside the clashing one.
    assert wls_models.Order.objects.count() == 2


def test_adding_to_an_open_order_is_allowed_when_the_suggested_order_name_is_taken_mid_edit(client, page, superuser):
    open_order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=1)
    client.force_login(superuser)
    posted_order_name = get_order_name_in_the_form(client.get(get_submit_url(page)))

    # Someone else opens an order under the suggested name before this form is sent.
    OrderFactory(submitted_at=None, created_by=superuser, name=page.title)
    assert wls_models.Order.objects.count() == 2

    response = client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="existing", order=open_order.pk, new_order_name=posted_order_name),
    )

    assertRedirects(response, get_submission_redirect_url(page))
    assert open_order.order_items.count() == 1
    # The page joined an open order, so no new Orders were created.
    assert wls_models.Order.objects.count() == 2


def test_sending_now_is_refused_when_the_suggested_order_name_is_typed_in(client, page, superuser, smartling_project):
    add_child_pages(page, count=1)
    client.force_login(superuser)

    response = client.post(get_submit_url(page), build_submit_data(page, new_order_name=page.title))

    assert "The value of 'Order name' is not valid for this choice." in get_response_text(response)
    assert wls_models.Job.objects.count() == 0


def test_a_new_order_for_a_subtree_offers_the_name_of_its_root_page(client, page, superuser):
    add_child_pages(page, count=1)
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    order_name_field = get_component_form(response)["new_order_name"]
    assert order_name_field.help_text == f"Leave this empty to name the order '{page.title}'."
    assert not order_name_field.value()
    soup = BeautifulSoup(response.content.decode(), "html.parser")
    rendered_field = soup.select_one(f'input[name="{COMPONENT_PREFIX}-new_order_name"]')
    assert not rendered_field.get("value")


def test_a_new_order_for_a_subtree_left_unnamed_takes_the_name_of_its_root_page(client, page, superuser):
    add_child_pages(page, count=1)
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 0

    client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name=""))

    assert wls_models.Order.objects.get().name == page.title


def test_a_new_order_for_a_subtree_left_unnamed_is_refused_once_the_suggested_name_is_taken(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name=page.title)
    add_child_pages(page, count=1)
    client.force_login(superuser)
    assert wls_models.Order.objects.count() == 1

    response = client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name=""))

    assert "Give the order a name." in get_response_text(response)
    assert wls_models.Order.objects.count() == 1


def test_a_page_without_descendants_is_offered_no_order_name(client, page, superuser):
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    assert not get_component_form(response)["new_order_name"].help_text


def test_a_name_already_taken_is_not_offered_for_a_subtree(client, page, superuser):
    OrderFactory(submitted_at=None, created_by=superuser, name=page.title)
    add_child_pages(page, count=1)
    client.force_login(superuser)

    response = client.get(get_submit_url(page))

    assert not get_component_form(response)["new_order_name"].help_text


def test_an_order_sent_while_the_form_was_open_is_refused_with_a_choice(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    data = build_submit_data(page, how_to_send_choice="existing", order=order.pk)
    assert wls_models.Order.objects.count() == 1

    # Someone else sends the order between this form being rendered and submitted.
    order.submitted_at = timezone.now()
    order.save(update_fields=["submitted_at"])
    response = client.post(get_submit_url(page), data)

    content = get_response_text(response)
    assert "WNP 157 was sent to Smartling while you were on this page" in content
    # The message replaces the order field's "not one of the available choices" error.
    assert "not one of the available choices" not in content
    assert "Choose an order, or start a new one." not in content
    # The error sits on the order field, not on how_to_send_choice.
    assert list(get_component_form_errors(response)) == ["order"]
    assert order.order_items.count() == 0
    assert wls_models.Job.objects.count() == 0
    assert wls_models.Order.objects.count() == 1


def test_an_order_sent_mid_edit_is_not_named_to_a_user_with_no_order_permission(
    client, page, submitter_user, superuser
):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(submitter_user)
    data = build_submit_data(page, how_to_send_choice="existing", order=order.pk)

    # Someone else sends the order between this form being rendered and submitted.
    order.submitted_at = timezone.now()
    order.save(update_fields=["submitted_at"])
    assert wls_models.Order.objects.filter(submitted_at__isnull=False, name="WNP 157").count() == 1
    response = client.post(get_submit_url(page), data)

    assert "WNP 157" not in get_response_text(response)
    assert order.order_items.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_an_order_sent_mid_edit_is_refused_while_other_orders_stay_open(client, page, superuser):
    sent_order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 158")
    client.force_login(superuser)
    data = build_submit_data(page, how_to_send_choice="existing", order=sent_order.pk)

    sent_order.submitted_at = timezone.now()
    sent_order.save(update_fields=["submitted_at"])
    response = client.post(get_submit_url(page), data)

    assert "WNP 157 was sent to Smartling while you were on this page" in get_response_text(response)
    offered_orders = get_open_order_labels(response)
    assert len(offered_orders) == 1
    assert offered_orders[0].startswith("WNP 158 —")
    assert wls_models.OrderItem.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_sending_now_is_not_suggested_for_a_subtree_whose_order_was_sent_mid_edit(client, page, superuser):
    add_child_pages(page, count=3)
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    data = build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True)

    order.submitted_at = timezone.now()
    order.save(update_fields=["submitted_at"])
    response = client.post(get_submit_url(page), data)

    content = get_response_text(response)
    assert "WNP 157 was sent to Smartling while you were on this page" in content
    # Sending a subtree as its own job is refused, so it is not advised here.
    assert "send this page as its own job" not in content
    assert wls_models.OrderItem.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_an_order_deleted_mid_edit_does_not_leave_an_empty_dropdown(client, page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    data = build_submit_data(page, how_to_send_choice="existing", order=order.pk)

    wls_models.Order.objects.filter(pk=order.pk).delete()
    response = client.post(get_submit_url(page), data)

    # With no order left to join, the choice that needs one is not on offer.
    assert get_how_to_send_labels(response) == ["Send now as its own job", "Start a new order…"]
    assert wls_models.OrderItem.objects.count() == 0
    assert wls_models.Job.objects.count() == 0


def test_the_form_keeps_the_markup_the_order_choice_script_reaches_into(client, page, superuser):
    """Catch renaming of wagtail and wagtail-localize fields that the script expects."""
    OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=1)
    client.force_login(superuser)

    content = client.get(get_submit_url(page)).content.decode()
    # The order-choice.js is in the page content
    assert "order-choice.js" in content

    soup = BeautifulSoup(content, "html.parser")
    # Each field the choice governs sits in a row that can be hidden whole,
    # taking its label with it.
    for field_name in ("new_order_name", "new_order_notes", "order"):
        field_input = soup.select_one(f"#id_{COMPONENT_PREFIX}-{field_name}")
        assert field_input is not None, field_name
        assert field_input.find_parent("li") is not None, field_name

    # Every option of the choice is wrapped on its own, so that "Send now" can
    # be taken off screen without the other two.
    send_now = soup.select_one(f'input[name="{COMPONENT_PREFIX}-how_to_send_choice"][value="now"]')
    assert send_now is not None
    option_wrapper = send_now.find_parent("div")
    assert option_wrapper is not None, "The Send now radio is not in a wrapper of its own"
    assert len(option_wrapper.select(f'input[name="{COMPONENT_PREFIX}-how_to_send_choice"]')) == 1

    assert soup.select_one('input[name="include_subtree"]') is not None


def test_the_order_choice_script_stays_off_the_admin_dashboard(client, superuser):
    client.force_login(superuser)

    response = client.get(reverse("wagtailadmin_home"))
    content = response.content.decode()

    assert response.status_code == 200
    assert "wagtailadmin/js/core.js" in content  # Make sure we're looking at content with Wagtail's own admin script
    assert "order-choice.js" not in content


def test_a_refused_field_is_marked_the_way_the_order_choice_script_looks_for(client, page, superuser):
    """A row the form re-renders with an error stays on screen, so it has to be findable."""
    client.force_login(superuser)

    response = client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="new", new_order_name=""))

    soup = BeautifulSoup(response.content.decode(), "html.parser")
    refused_field = soup.select_one(f"#id_{COMPONENT_PREFIX}-new_order_name")
    assert refused_field is not None, "The order name field is not on the re-rendered form"
    refused_row = refused_field.find_parent("li")
    assert refused_row is not None, "The order name field is not in a row the script can hide"
    assert refused_row.select_one(".error-message") is not None


def test_a_page_with_descendants_joins_alone_when_the_subtree_is_not_ticked(client, page, superuser, smartling_project):
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    client.force_login(superuser)

    client.post(get_submit_url(page), build_submit_data(page, how_to_send_choice="existing", order=order.pk))

    assert order.order_items.count() == 1


def test_a_page_sent_to_an_order_twice_joins_it_once(client, page, superuser, smartling_project):
    """An order holds a page once however often it is sent there."""
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    first_child = page.get_children().first().specific
    client.force_login(superuser)

    # The child joins on its own, and is then carried in again by its parent.
    client.post(
        get_submit_url(first_child),
        build_submit_data(first_child, how_to_send_choice="existing", order=order.pk),
    )
    client.post(
        get_submit_url(page),
        build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True),
    )

    assert order.order_items.count() == 4

    # The child is added again, but the order's pages do not change.
    client.post(
        get_submit_url(first_child),
        build_submit_data(first_child, how_to_send_choice="existing", order=order.pk),
    )
    assert order.order_items.count() == 4


def test_a_subtree_sent_for_a_second_locale_adds_locales_not_pages(client, page, superuser, smartling_project):
    """A page already on the order gains the second send's locales instead of joining again."""
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    client.force_login(superuser)
    data = build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True)
    target_locales = data["locales"]
    assert len(target_locales) > 1, "this needs a locale left over for the second send"

    client.post(get_submit_url(page), {**data, "locales": target_locales[:1]})
    client.post(get_submit_url(page), {**data, "locales": target_locales[1:]})

    assert order.order_items.count() == 4
    page_item = order.order_items.get(translation_source__object_id=page.translation_key)
    assert set(page_item.translations.values_list("target_locale_id", flat=True)) == set(target_locales)


def test_a_submission_with_the_component_turned_off_leaves_the_order_alone(client, page, superuser, smartling_project):
    """Nothing joins an order when the component is disabled."""
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    add_child_pages(page, count=3)
    client.force_login(superuser)
    data = build_submit_data(page, how_to_send_choice="existing", order=order.pk, include_subtree=True)
    del data[f"{COMPONENT_PREFIX}-enabled"]

    client.post(get_submit_url(page), data)

    assert order.order_items.count() == 0


def test_a_snippet_with_the_subtree_box_forced_on_joins_the_order_alone(client, superuser, smartling_project):
    """A snippet has no descendants, so the subtree box changes nothing about what joins."""
    snippet = InfoSnippetFactory(content="Test snippet")
    order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 157")
    client.force_login(superuser)
    # Ticked by hand: the snippet form has no such box, and carrying a subtree
    # is gated on the object really having descendants.
    data = build_submit_data(snippet, include_subtree=True, how_to_send_choice="existing", order=order.pk)

    client.post(get_snippet_submit_url(snippet), data)

    assert order.order_items.count() == 1
