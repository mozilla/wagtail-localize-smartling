from typing import NamedTuple

import pytest

from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.http import Http404
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from wagtail.admin.views.bulk_action.registry import bulk_action_registry
from wagtail.admin.views.pages.bulk_actions.unpublish import UnpublishBulkAction
from wagtail.models import GroupPagePermission, Page
from wagtail_factories import PageFactory
from wagtail_localize.models import Translation

from wagtail_localize_smartling.bulk_actions import (
    PendingTranslationBulkActionMixin,
    PendingTranslationUnpublishBulkAction,
)
from wagtail_localize_smartling.locks import PendingTranslationLockMixin

from testapp.factories import InfoPageFactory


pytestmark = pytest.mark.django_db


BULK_UNPUBLISH_URL = reverse("wagtail_bulk_action", args=("wagtailcore", "page", "unpublish"))


@pytest.fixture()
def page_editor_and_locker(regular_user, root_page):
    """A non-superuser who may edit and publish pages, as a real editor would be."""
    group = Group.objects.create(name="Smartling bulk action tests")
    group.permissions.add(Permission.objects.get(codename="access_admin"))
    for codename in ["add_page", "change_page", "publish_page", "lock_page", "unlock_page"]:
        GroupPagePermission.objects.create(
            group=group,
            page=root_page,
            permission=Permission.objects.get(codename=codename),
        )
    regular_user.groups.add(group)
    return regular_user


@pytest.fixture()
def source_page_of_smartling_job(smartling_job):
    """The source page of `smartling_job`: live, and awaiting translation."""
    return smartling_job.files.get().translation_source.get_source_instance()


def get_bulk_unpublish_url(pages, **params):
    query = "&".join([*(f"id={page.pk}" for page in pages), *(f"{key}={value}" for key, value in params.items())])
    return f"{BULK_UNPUBLISH_URL}?{query}"


def is_live_in_db(page):
    return Page.objects.get(pk=page.pk).live


def get_item_pks(context_items):
    return {entry["item"].pk for entry in context_items}


def get_message_strings(response):
    # Wagtail renders its messages through a template that pads them with newlines.
    return [str(message).strip() for message in response.context["messages"]]


def create_published_target_page(translation: Translation) -> Page:
    # save_target() leaves the translation as a draft while its job is still
    # outstanding, and can_unpublish() refuses a page that is not live.
    translation.save_target(publish=False)
    target = translation.get_target_instance()
    target.save_revision().publish()
    return target


class UnpublishQueryCounts(NamedTuple):
    lock_queries: int
    child_table_updates: int


def test_bulk_unpublish_does_not_unpublish_a_page_awaiting_translation(
    client, page_editor_and_locker, source_page_of_smartling_job
):
    """
    An editor who is refused in the page editor can not unpublish the same page
    through the bulk action.
    """
    page = source_page_of_smartling_job
    assert is_live_in_db(page) is True
    client.force_login(page_editor_and_locker)

    response = client.post(get_bulk_unpublish_url([page]), {})

    assert response.status_code == 302
    assert is_live_in_db(page) is True


def test_the_confirmation_screen_offers_nothing_to_act_on(client, page_editor_and_locker, source_page_of_smartling_job):
    page = source_page_of_smartling_job
    client.force_login(page_editor_and_locker)

    response = client.get(get_bulk_unpublish_url([page]))

    assert response.status_code == 200
    assert response.context["items"] == []
    assert get_item_pks(response.context["items_with_no_access"]) == {page.pk}


def test_the_screen_says_smartling_is_the_reason(client, page_editor_and_locker, source_page_of_smartling_job):
    page = source_page_of_smartling_job
    client.force_login(page_editor_and_locker)
    expected_warning = (
        "Smartling: this page can't be unpublished while its content is being translated: Component test page"
    )

    confirmation_screen = client.get(get_bulk_unpublish_url([page]))

    assert get_message_strings(confirmation_screen) == [expected_warning]

    response = client.post(get_bulk_unpublish_url([page], next=reverse("wagtailadmin_home")), {}, follow=True)

    assert get_message_strings(response) == [expected_warning, "0 pages have been unpublished"]


def test_a_bypassing_user_still_unpublishes(client, superuser, source_page_of_smartling_job):
    page = source_page_of_smartling_job
    assert is_live_in_db(page) is True
    client.force_login(superuser)

    response = client.post(get_bulk_unpublish_url([page]), {})

    assert response.status_code == 302
    assert is_live_in_db(page) is False


def test_a_page_with_no_smartling_history_still_unpublishes(client, page_editor_and_locker, root_page, locales):
    page = InfoPageFactory(parent=root_page, title="Never translated")
    assert is_live_in_db(page) is True
    client.force_login(page_editor_and_locker)

    response = client.post(get_bulk_unpublish_url([page]), {})

    assert response.status_code == 302
    assert is_live_in_db(page) is False


def test_the_rest_of_a_batch_is_unpublished(client, page_editor_and_locker, root_page, source_page_of_smartling_job):
    locked = source_page_of_smartling_job
    unlocked = InfoPageFactory(parent=root_page, title="Not at Smartling")
    assert is_live_in_db(unlocked) is True
    client.force_login(page_editor_and_locker)

    response = client.post(get_bulk_unpublish_url([locked, unlocked]), {})

    assert response.status_code == 302
    assert is_live_in_db(locked) is True
    assert is_live_in_db(unlocked) is False


def test_a_translated_page_is_blocked(client, page_editor_and_locker, smartling_job):
    target = create_published_target_page(smartling_job.translations.get())
    assert is_live_in_db(target) is True
    client.force_login(page_editor_and_locker)

    response = client.post(get_bulk_unpublish_url([target]), {})

    assert response.status_code == 302
    assert is_live_in_db(target) is True


def test_pages_without_the_mixin_are_left_alone(
    client, page_editor_and_locker, root_page, source_page_of_smartling_job
):
    plain = PageFactory(parent=root_page, title="A plain page")
    assert not isinstance(plain.specific_deferred, PendingTranslationLockMixin)
    assert not isinstance(root_page.specific_deferred, PendingTranslationLockMixin)
    assert is_live_in_db(plain) is True

    client.force_login(page_editor_and_locker)

    response = client.post(get_bulk_unpublish_url([source_page_of_smartling_job, plain, root_page]), {})

    assert response.status_code == 302
    assert is_live_in_db(source_page_of_smartling_job) is True
    # The plain page has no Smartling lock to find, so it is unpublished.
    assert is_live_in_db(plain) is False
    # can_unpublish() refuses the root page before any lock is consulted, so
    # this only shows that a bare Page does not raise.
    assert is_live_in_db(root_page) is True


def test_a_page_without_the_mixin_is_not_blamed_on_smartling(client, page_editor_and_locker, root_page):
    client.force_login(page_editor_and_locker)

    response = client.get(get_bulk_unpublish_url([root_page]))

    assert get_item_pks(response.context["items_with_no_access"]) == {root_page.pk}
    assert get_message_strings(response) == []


def test_a_page_at_smartling_refused_for_another_reason_is_not_blamed_on_smartling(
    client, regular_user, root_page, source_page_of_smartling_job, monkeypatch
):
    page = source_page_of_smartling_job
    monkeypatch.setattr(type(page), "can_bypass_pending_translation_lock", lambda self, user: True)
    group = Group.objects.create(name="Editors who cannot publish")
    GroupPagePermission.objects.create(
        group=group,
        page=root_page,
        permission=Permission.objects.get(codename="change_page"),
    )
    regular_user.groups.add(group)
    client.force_login(regular_user)

    response = client.get(get_bulk_unpublish_url([page]))

    assert get_item_pks(response.context["items_with_no_access"]) == {page.pk}
    assert get_message_strings(response) == []


def test_a_page_and_its_translations_are_named_once(client, page_editor_and_locker, smartling_job_multi_locale):
    source = smartling_job_multi_locale.files.get().translation_source.get_source_instance()
    targets = [
        create_published_target_page(translation) for translation in smartling_job_multi_locale.translations.all()
    ]
    client.force_login(page_editor_and_locker)

    response = client.get(get_bulk_unpublish_url([source, *targets]))

    assert get_item_pks(response.context["items_with_no_access"]) == {source.pk, *(target.pk for target in targets)}
    assert get_message_strings(response) == [
        "Smartling: these pages can't be unpublished while their content is being translated: Multi-locale test page"
    ]


def test_selecting_the_whole_listing_works(client, page_editor_and_locker, root_page, source_page_of_smartling_job):
    """
    `?id=all` hands get_queryset() a values-list queryset rather than id
    strings, which is a different input from every other test here.
    """
    client.force_login(page_editor_and_locker)

    whole_listing = client.get(f"{BULK_UNPUBLISH_URL}?id=all")

    assert whole_listing.status_code == 200
    assert source_page_of_smartling_job.pk in get_item_pks(whole_listing.context["items_with_no_access"])

    listing_under_one_parent = client.get(f"{BULK_UNPUBLISH_URL}?id=all&childOf={root_page.pk}")

    assert listing_under_one_parent.status_code == 200
    assert source_page_of_smartling_job.pk in get_item_pks(listing_under_one_parent.context["items_with_no_access"])


def test_descendants_are_still_checked_individually(
    client, page_editor_and_locker, root_page, source_page_of_smartling_job
):
    parent = InfoPageFactory(parent=root_page, title="Parent")
    Page.objects.get(pk=source_page_of_smartling_job.pk).move(parent, pos="last-child")
    assert is_live_in_db(parent) is True
    client.force_login(page_editor_and_locker)

    response = client.post(get_bulk_unpublish_url([parent], include_descendants="on"), {})

    assert response.status_code == 302
    assert is_live_in_db(parent) is False
    assert is_live_in_db(source_page_of_smartling_job) is True


def test_a_missing_or_empty_selection_is_refused(client, superuser):
    missing_pk = Page.objects.order_by("-pk").first().pk + 1  # pyright: ignore[reportOptionalMemberAccess]

    with pytest.raises(Http404):
        UnpublishBulkAction.get_queryset(Page, [missing_pk])
    with pytest.raises(Http404):
        UnpublishBulkAction.get_queryset(Page, [])
    with pytest.raises(Http404):
        PendingTranslationUnpublishBulkAction.get_queryset(Page, [missing_pk])
    with pytest.raises(Http404):
        PendingTranslationUnpublishBulkAction.get_queryset(Page, [])

    client.force_login(superuser)
    assert client.get(f"{BULK_UNPUBLISH_URL}?id={missing_pk}", follow=True).status_code == 404
    assert client.get(BULK_UNPUBLISH_URL, follow=True).status_code == 404


def test_this_package_owns_the_page_unpublish_bulk_action():
    """
    Wagtail registers its own page actions at order=0, and this app may be
    listed ahead of wagtail.admin, so the registration needs an explicit order
    to win. Losing it would put the stock action back silently.
    """
    assert (
        bulk_action_registry.get_bulk_action_class("wagtailcore", "page", "unpublish")
        is PendingTranslationUnpublishBulkAction
    )
    for action_type in ["publish", "delete", "move"]:
        action = bulk_action_registry.get_bulk_action_class("wagtailcore", "page", action_type)
        assert action is not None
        assert not issubclass(action, PendingTranslationBulkActionMixin)


def test_the_lock_costs_one_db_query_however_many_pages_are_selected(
    client, page_editor_and_locker, root_page, source_page_of_smartling_job
):
    locked_page = source_page_of_smartling_job
    unlocked_pages = [InfoPageFactory(parent=root_page, title=f"Page {index}") for index in range(5)]
    client.force_login(page_editor_and_locker)

    def count_lock_queries(selection):
        url = get_bulk_unpublish_url(selection)
        # The first request warms caches that outlive it, such as content types
        # and the user's permissions.
        client.get(url)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
        assert response.status_code == 200
        return len([query for query in queries.captured_queries if "smartling_jobtranslation" in query["sql"]])

    assert count_lock_queries([locked_page, unlocked_pages[0]]) == 1
    assert count_lock_queries([locked_page, *unlocked_pages]) == 1


def test_submitting_costs_one_lock_query_and_writes_no_child_tables(client, page_editor_and_locker, root_page, locales):
    client.force_login(page_editor_and_locker)

    def unpublish_a_batch_and_count_queries(page_count: int) -> UnpublishQueryCounts:
        pages = [
            InfoPageFactory(parent=root_page, title=f"Batch of {page_count} #{index}") for index in range(page_count)
        ]
        url = get_bulk_unpublish_url(pages)
        assert all(is_live_in_db(page) is True for page in pages)
        client.get(url)  # warm the caches that outlive a request
        with CaptureQueriesContext(connection) as queries:
            response = client.post(url, {})
        assert response.status_code == 302
        assert all(is_live_in_db(page) is False for page in pages)
        statements = [query["sql"] for query in queries.captured_queries]
        return UnpublishQueryCounts(
            lock_queries=len([sql for sql in statements if "smartling_jobtranslation" in sql]),
            child_table_updates=len([sql for sql in statements if sql.startswith('UPDATE "testapp_infopage"')]),
        )

    assert unpublish_a_batch_and_count_queries(2) == UnpublishQueryCounts(lock_queries=1, child_table_updates=0)
    assert unpublish_a_batch_and_count_queries(6) == UnpublishQueryCounts(lock_queries=1, child_table_updates=0)
