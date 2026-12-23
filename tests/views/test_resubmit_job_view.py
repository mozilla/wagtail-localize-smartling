import pytest

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from pytest_django.asserts import assertRedirects
from wagtail.models import Locale
from wagtail_localize.models import Translation

from wagtail_localize_smartling.api.types import JobStatus
from wagtail_localize_smartling.models import Job, NothingToTranslateError, Order, OrderState
from wagtail_localize_smartling.page_locale_table import CellState, build_coverage_table
from wagtail_localize_smartling.send_history import build_send_history
from wagtail_localize_smartling.templatetags.wagtail_localize_smartling_admin_tags import (
    smartling_job_url,
)
from wagtail_localize_smartling.utils import get_max_job_name_length
from wagtail_localize_smartling.views import COULD_NOT_RESEND_MESSAGE, NOTHING_LEFT_TO_SEND_MESSAGE

from tests.factories import (
    OrderFactory,
    block_job_mid_push,
    cancel_at_smartling,
    submit_order_of_existing_pages,
    submit_order_of_pages,
)
from tests.views.helpers import get_form_errors, reported_message_levels, reported_messages, resubmit_url


pytestmark = pytest.mark.django_db


WAGTAIL_ADMIN_HOME = reverse("wagtailadmin_home")
ORDERS_INDEX = reverse("wagtail_localize_smartling_jobs:index")


@pytest.fixture
def cancelled_smartling_job(smartling_job):
    smartling_job.status = JobStatus.CANCELLED
    smartling_job.save(update_fields=["status"])
    return smartling_job


def test_get_resubmit_job_view_denied_if_job_not_in_untranslated_status(client, superuser, smartling_job):
    client.force_login(superuser)
    url = reverse("wagtail_localize_smartling_retry_job", args=[smartling_job.id])
    response = client.get(url)
    assertRedirects(response, WAGTAIL_ADMIN_HOME)


def test_get_resubmit_job_denied_without_appropriate_user_permission(client, regular_user, cancelled_smartling_job):
    client.force_login(regular_user)
    url = reverse("wagtail_localize_smartling_retry_job", args=[cancelled_smartling_job.id])
    response = client.get(url)
    assertRedirects(response, WAGTAIL_ADMIN_HOME)


def test_a_send_with_nothing_left_still_refuses_a_user_without_the_job_permission(
    client, editor_user, superuser, root_page, smartling_project
):
    order = submit_order_of_pages(root_page, superuser)
    cancelled_job = order.jobs.get()
    cancel_at_smartling(cancelled_job)
    # The replacement carries the whole order, which is what leaves the
    # cancelled send with nothing of its own.
    order.submit(user=superuser, job_name="Second attempt")
    client.force_login(editor_user)

    response = client.get(resubmit_url(cancelled_job))

    assertRedirects(response, WAGTAIL_ADMIN_HOME)
    assert order.name not in reported_messages(response)


def test_get_resubmit_job_with_allowed_user_permission_succeeds(client, smartling_reporter, cancelled_smartling_job):
    client.force_login(smartling_reporter)
    url = reverse("wagtail_localize_smartling_retry_job", args=[cancelled_smartling_job.id])
    response = client.get(url)
    assert response.status_code == 200

    assert cancelled_smartling_job.order.name in response.content.decode()


def test_get_resubmit_job_view(client, superuser, cancelled_smartling_job):
    client.force_login(superuser)
    url = reverse("wagtail_localize_smartling_retry_job", args=[cancelled_smartling_job.id])
    response = client.get(url)
    assert response.status_code == 200

    content = response.content.decode()
    assert cancelled_smartling_job.order.name in content
    assert smartling_job_url(cancelled_smartling_job) in content


def test_post_resubmit_job_view_creates_a_new_job(client, superuser, cancelled_smartling_job):
    assert Job.objects.count() == 1

    client.force_login(superuser)
    url = reverse("wagtail_localize_smartling_retry_job", args=[cancelled_smartling_job.id])
    response = client.post(url, {"job_name": "Second attempt"})
    assert response.status_code == 302

    cancelled_smartling_job.refresh_from_db()
    assert cancelled_smartling_job.status == JobStatus.CANCELLED.name

    assert Job.objects.count() == 2
    assert Job.objects.order_by("pk").last().status == JobStatus.UNSYNCED.name  # pyright: ignore[reportOptionalMemberAccess]


def test_resubmit_non_existent_job_404s(client, superuser):
    client.force_login(superuser)
    url = reverse("wagtail_localize_smartling_retry_job", args=[999999])
    response = client.get(url)
    assert response.status_code == 302
    # bit of a hack, but in this case, we raise a 404
    # but the i18n setup tries with the default language prefixed
    assert response.url == f"/en{url}"


def test_resubmitting_sends_only_the_locales_that_never_landed(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    landed_job_translation = job.job_translations.first()
    landed_job_translation.imported_at = timezone.now()
    landed_job_translation.save(update_fields=["imported_at"])
    still_pending = job.job_translations.filter(imported_at__isnull=True)
    assert still_pending.exists(), "The order has to have something left to send for this to mean anything"
    client.force_login(superuser)

    client.post(resubmit_url(job), {"job_name": order.suggested_job_name()})

    new_job = order.jobs.exclude(pk=job.pk).get()
    new_job_translations_locale_ids = new_job.translations.values_list("target_locale_id", flat=True)
    still_pending_translations_locale_ids = still_pending.values_list("translation__target_locale_id", flat=True)
    assert list(new_job_translations_locale_ids) == list(still_pending_translations_locale_ids)
    assert landed_job_translation.translation not in new_job.translations.all()


def test_resubmitting_carries_every_page_of_the_order(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=3)
    job = order.jobs.get()
    cancel_at_smartling(job)
    assert not job.job_translations.filter(imported_at__isnull=False).exists(), (
        "Nothing has landed, so every page has to be carried over"
    )
    client.force_login(superuser)

    client.post(resubmit_url(job), {"job_name": order.suggested_job_name()})

    new_job = order.jobs.exclude(pk=job.pk).get()
    assert new_job.files.count() == 3


def test_a_page_whose_locales_all_landed_is_left_out_of_the_resend(client, superuser, root_page, smartling_project):
    """A file with no strings to authorize leaves the whole job stuck at Smartling."""
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    cancel_at_smartling(job)
    finished_source = order.order_items.first().translation_source
    job.job_translations.filter(translation__source=finished_source).update(imported_at=timezone.now())
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": order.suggested_job_name()})

    new_job = order.jobs.exclude(pk=job.pk).get()
    assert new_job.files.count() == 1
    assert finished_source.pk not in set(new_job.files.values_list("translation_source_id", flat=True))
    assert finished_source.object_repr in reported_messages(response)


def test_a_page_already_at_smartling_is_not_sent_a_second_time(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    uploaded, stranded = block_job_mid_push(job)
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    expected_message = (
        "1 page is still with Smartling from the previous send and was not sent again: "
        f"{uploaded.translation_source.object_repr}."
    )
    new_job = order.jobs.exclude(pk=job.pk).get()
    assert set(new_job.files.values_list("translation_source_id", flat=True)) == {stranded.translation_source_id}
    assert expected_message in reported_messages(response)
    assert "had already been translated" not in reported_messages(response)


def test_a_page_that_came_back_is_not_called_still_with_smartling(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    uploaded = block_job_mid_push(job).uploaded
    job.job_translations.filter(translation__source=uploaded.translation_source).update(imported_at=timezone.now())
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    assert job.get_resend_scope().still_with_translators == []
    assert "still with Smartling" not in reported_messages(response)
    assert uploaded.translation_source.object_repr in reported_messages(response)
    assert "had already been translated" in reported_messages(response)


def test_the_confirmation_screen_counts_only_what_will_be_sent(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    uploaded, stranded = block_job_mid_push(job)
    client.force_login(superuser)

    response = client.get(resubmit_url(job))

    assert response.context["page_count"] == 1
    assert str(stranded.translation_source) not in response.context["locale_names"]
    assert uploaded.translation_source.object_repr not in response.content.decode()


def test_a_send_whose_only_outstanding_pages_are_at_smartling_offers_no_resend(
    client, superuser, root_page, smartling_project
):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    stranded = block_job_mid_push(job).stranded
    Translation.objects.filter(source=stranded.translation_source).update(enabled=False)
    client.force_login(superuser)

    response = client.get(resubmit_url(job))

    assert "nothing left to send" in reported_messages(response)
    assert "already been translated" not in reported_messages(response)
    assert order.jobs.count() == 1


def test_the_screens_agree_once_a_half_pushed_send_has_been_replaced(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    uploaded, stranded = block_job_mid_push(job)
    client.force_login(superuser)
    client.post(resubmit_url(job), {"job_name": "Second attempt"})

    cells = {row.order_item.translation_source_id: set(row.cells.values()) for row in build_coverage_table(order).rows}
    history = build_send_history(order, superuser)

    job.refresh_from_db()
    assert job.sync_blocked is True, "Nothing pushes a blocked job again, so nothing clears it"
    assert cells[uploaded.translation_source_id] == {CellState.WITH_SMARTLING}
    assert cells[stranded.translation_source_id] == {CellState.WITH_SMARTLING}
    assert order.state == OrderState.AWAITING_AUTHORIZATION
    # Newest send first: the replaced one keeps reporting its failure, which is
    # what happened, and neither offers an action that would send it again.
    assert [row.push_is_blocked for row in history] == [False, True]
    assert [row.reader_may_resubmit for row in history] == [False, False]


def test_a_replaced_send_stops_colouring_the_order_once_its_pages_land(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    uploaded, stranded = block_job_mid_push(job)
    client.force_login(superuser)
    client.post(resubmit_url(job), {"job_name": "Second attempt"})

    job.job_translations.filter(translation__source=uploaded.translation_source).update(imported_at=timezone.now())

    job.refresh_from_db()
    cells = {row.order_item.translation_source_id: set(row.cells.values()) for row in build_coverage_table(order).rows}

    assert job.sync_blocked is True, "Nothing pushes a blocked job again, so nothing clears it"
    assert cells[uploaded.translation_source_id] == {CellState.LANDED}
    assert cells[stranded.translation_source_id] == {CellState.WITH_SMARTLING}
    assert order.state == OrderState.PARTIALLY_LANDED


def test_a_page_no_later_send_carries_can_still_be_sent_again(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    blocked_job = order.jobs.get()
    uploaded = block_job_mid_push(blocked_job).uploaded
    client.force_login(superuser)
    client.post(resubmit_url(blocked_job), {"job_name": "Second attempt"})
    cancel_at_smartling(blocked_job)

    client.post(resubmit_url(blocked_job), {"job_name": "Third attempt"})

    third_job = order.jobs.order_by("pk").last()
    assert order.jobs.count() == 3
    assert set(third_job.files.values_list("translation_source_id", flat=True)) == {uploaded.translation_source_id}


def test_a_locale_the_later_send_left_behind_can_still_be_sent(client, superuser, root_page, smartling_project):
    """
    A later send can take some of a page's locales and not others. Treating
    the page as that send's would strand the locales it left behind, which no
    send would then be carrying.
    """
    order = submit_order_of_pages(root_page, superuser)
    first_job = order.jobs.get()
    cancel_at_smartling(first_job)
    source = order.order_items.get().translation_source
    stopped_locale = Locale.objects.exclude(pk=source.locale_id).first()
    Translation.objects.filter(source=source, target_locale=stopped_locale).update(enabled=False)
    client.force_login(superuser)
    client.post(resubmit_url(first_job), {"job_name": "Second attempt"})
    Translation.objects.filter(source=source, target_locale=stopped_locale).update(enabled=True)

    client.post(resubmit_url(first_job), {"job_name": "Third attempt"})

    third_job = order.jobs.order_by("pk").last()
    assert order.jobs.count() == 3
    assert set(third_job.translations.values_list("target_locale", flat=True)) == {stopped_locale.pk}


def test_a_cancelled_job_is_sent_again_in_full_however_much_of_it_got_out(
    client, superuser, root_page, smartling_project
):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    cancel_at_smartling(job)
    job.files.update(file_uri="uploaded.po")
    client.force_login(superuser)

    client.post(resubmit_url(job), {"job_name": "Second attempt"})

    new_job = order.jobs.exclude(pk=job.pk).get()
    assert new_job.files.count() == 2


def test_a_half_pushed_job_cannot_be_resubmitted_once_its_replacement_covers_all_pages(
    client, superuser, root_page, smartling_project
):
    """Between the blocked send and its replacement, every page is covered."""
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    block_job_mid_push(job)
    client.force_login(superuser)
    client.post(resubmit_url(job), {"job_name": "Second attempt"})

    response_third_attempt = client.post(resubmit_url(job), {"job_name": "Third attempt"})

    assertRedirects(response_third_attempt, ORDERS_INDEX)
    assert "nothing left to send" in reported_messages(response_third_attempt)
    assert job.get_resend_scope().to_send_again == []
    assert order.jobs.count() == 2


def test_a_submission_blocked_before_it_reached_smartling_can_be_resubmitted(
    client, superuser, root_page, smartling_project
):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    job.record_sync_failure(ValueError("duplicate name"), permanent=True, pushing=True)
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    assert response.status_code == 302
    assert order.jobs.count() == 2


def test_a_send_whose_pages_the_replacement_took_over_cannot_be_sent_again(
    client, superuser, root_page, smartling_project
):
    """The replacement carried the whole order, so the send it replaced holds nothing of its own."""
    order = submit_order_of_pages(root_page, superuser)
    old_job = order.jobs.get()
    cancel_at_smartling(old_job)
    order.submit(user=superuser, job_name="Second attempt")
    client.force_login(superuser)
    assert order.jobs.count() == 2

    response = client.post(resubmit_url(old_job), {"job_name": "Third attempt"})

    assertRedirects(response, ORDERS_INDEX)
    assert "nothing left to send" in reported_messages(response)
    assert old_job.get_resend_scope().to_send_again == []
    assert order.jobs.count() == 2


def test_a_send_whose_page_another_order_took_over_cannot_be_sent_again(
    client, superuser, root_page, smartling_project
):
    """A second order already carries this page, so resending would pay Smartling to translate it twice."""
    order = submit_order_of_pages(root_page, superuser)
    cancelled_job = order.jobs.get()
    cancel_at_smartling(cancelled_job)
    submit_order_of_existing_pages([order.order_items.get().translation_source], superuser)
    client.force_login(superuser)

    response = client.post(resubmit_url(cancelled_job), {"job_name": "Third attempt"})

    assertRedirects(response, ORDERS_INDEX)
    assert "nothing left to send" in reported_messages(response)
    assert order.jobs.count() == 1


def test_a_resend_leaves_behind_only_the_pages_the_later_send_took(client, superuser, root_page, smartling_project):
    """A later send can take one page of an order and leave another, which this send still owes."""
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    first_job = order.jobs.get()
    cancel_at_smartling(first_job)
    taken_page, stranded_page = (item.translation_source for item in order.order_items.order_by("pk"))
    order.submit(
        user=superuser,
        job_name="Second attempt",
        items=order.order_items.filter(translation_source=taken_page),
        translations=Translation.objects.filter(source=taken_page),
    )
    client.force_login(superuser)

    response = client.post(resubmit_url(first_job), {"job_name": "Third attempt"})

    assert taken_page.object_repr in reported_messages(response)
    assert stranded_page.object_repr not in reported_messages(response)
    third_job = order.jobs.order_by("pk").last()
    assert set(third_job.files.values_list("translation_source_id", flat=True)) == {stranded_page.pk}


def test_the_confirmation_screen_costs_the_same_however_many_pages_the_order_holds(
    client, superuser, root_page, smartling_project
):
    client.force_login(superuser)

    def query_count_for(page_count: int) -> int:
        order = submit_order_of_pages(root_page, superuser, page_count=page_count)
        job = order.jobs.get()
        cancel_at_smartling(job)
        client.get(resubmit_url(job))
        with CaptureQueriesContext(connection) as queries:
            client.get(resubmit_url(job))
        return len(queries)

    assert query_count_for(page_count=2) == query_count_for(page_count=5)


def test_send_history_db_query_count_consistent_regardless_of_send_count(
    smartling_reporter, superuser, root_page, smartling_project
):
    def query_count_for(send_count: int) -> int:
        order = submit_order_of_pages(root_page, superuser)
        cancel_at_smartling(order.jobs.get())
        for send_number in range(2, send_count + 1):
            order.submit(user=superuser, job_name=f"{order.name} send {send_number}")
            cancel_at_smartling(order.jobs.order_by("pk").last())
        # Read fresh: Django caches a user's permissions on the instance it
        # first looked them up for.
        reader = get_user_model().objects.get(pk=smartling_reporter.pk)

        with CaptureQueriesContext(connection) as queries:
            links = [row.resubmit_url for row in build_send_history(order, reader)]

        assert [bool(link) for link in links] == [True] + [False] * (send_count - 1), (
            "Every send but the newest was taken over by a later one"
        )
        return len(queries)

    assert query_count_for(send_count=2) == query_count_for(send_count=5)


def test_a_job_that_belongs_to_no_order_cannot_be_resubmitted(client, superuser, cancelled_smartling_job):
    cancelled_smartling_job.order = None
    cancelled_smartling_job.save(update_fields=["order"])
    client.force_login(superuser)
    assert Order.objects.count() == 1
    assert Job.objects.count() == 1

    response = client.post(resubmit_url(cancelled_smartling_job), {"job_name": "Second attempt"})

    assertRedirects(response, WAGTAIL_ADMIN_HOME)
    assert Order.objects.count() == 1
    assert Job.objects.count() == 1


def test_the_resend_name_is_suggested_from_the_order(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    content = client.get(resubmit_url(job)).content.decode()

    assert f"{order.name}-2" in content


def test_the_resend_name_can_be_edited(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    client.post(resubmit_url(job), {"job_name": "WNP 157-rerun"})

    assert order.jobs.exclude(pk=job.pk).get().name == "WNP 157-rerun"


def test_a_name_longer_than_smartling_allows_is_refused(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": "y" * (get_max_job_name_length() + 1)})

    assert [error.code for error in get_form_errors(response, "job_name")] == ["max_length"]
    assert order.jobs.count() == 1


def test_a_name_as_long_as_smartling_allows_is_accepted(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    client.post(resubmit_url(job), {"job_name": "y" * get_max_job_name_length()})

    assert order.jobs.exclude(pk=job.pk).get().name == "y" * get_max_job_name_length()


def test_a_name_another_job_already_has_is_refused(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": job.name})

    assert response.status_code == 200
    errors = get_form_errors(response, "job_name")
    assert [error.code for error in errors] == ["job_name_taken"]
    assert escape(errors[0].message) in response.content.decode()
    assert order.jobs.count() == 1


def test_a_resend_with_nothing_left_to_send_says_so_instead_of_failing(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    job.job_translations.update(imported_at=timezone.now())
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    assert order.jobs.count() == 1
    assert "nothing left to send" in reported_messages(response)


def test_a_page_that_lands_while_the_screen_is_open_leaves_nothing_to_send(
    client, superuser, root_page, smartling_project, mocker
):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)
    mocker.patch.object(Order, "submit", side_effect=NothingToTranslateError("nothing to translate"))

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    assert reported_message_levels(response) == ["info"]
    assert NOTHING_LEFT_TO_SEND_MESSAGE % {"name": order.name} in reported_messages(response)


def test_a_name_taken_since_the_form_checked_it_is_reported_as_a_failure(
    client, superuser, root_page, smartling_project, mocker
):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)
    mocker.patch.object(Order, "submit", side_effect=ValueError("A Smartling job is already called 'Second attempt'"))

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    assert reported_message_levels(response) == ["error"]
    assert COULD_NOT_RESEND_MESSAGE % {"name": order.name} in reported_messages(response)


def test_the_confirmation_screen_names_the_order_its_pages_and_its_locales(
    client, superuser, root_page, smartling_project
):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    content = client.get(resubmit_url(job)).content.decode()

    assert order.name in content
    assert "2 pages" in content
    assert "French" in content
    assert "German" in content


def test_a_locale_the_editor_has_stopped_is_not_sent_again(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    stopped_translation = job.translations.first()
    stopped_translation.enabled = False
    stopped_translation.save(update_fields=["enabled"])
    client.force_login(superuser)

    client.post(resubmit_url(job), {"job_name": "Second attempt"})

    new_job = order.jobs.exclude(pk=job.pk).get()
    assert stopped_translation not in new_job.translations.all()
    assert new_job.translations.count() == job.translations.count() - 1


def test_the_confirmation_screen_is_not_shown_when_nothing_is_left_to_send(
    client, superuser, root_page, smartling_project
):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    job.job_translations.update(imported_at=timezone.now())
    client.force_login(superuser)

    response = client.get(resubmit_url(job))

    assert "nothing left to send" in reported_messages(response)
    assertRedirects(response, ORDERS_INDEX)


def test_the_suggested_resend_name_carries_the_configured_prefix(
    client, superuser, root_page, smartling_project, smartling_settings
):
    smartling_settings.JOB_NAME_PREFIX = "WWW"
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    content = client.get(resubmit_url(job)).content.decode()

    assert f"WWW {order.name}-2" in content


def test_a_resend_name_without_the_configured_prefix_is_refused(
    client, superuser, root_page, smartling_project, smartling_settings
):
    smartling_settings.JOB_NAME_PREFIX = "WWW"
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    refused_response = client.post(resubmit_url(job), {"job_name": "Rerun by hand"})

    assert refused_response.status_code == 200
    errors = get_form_errors(refused_response, "job_name")
    assert [error.code for error in errors] == ["missing_prefix"]
    assert escape(errors[0].message) in refused_response.content.decode()
    assert order.jobs.count() == 1


def test_a_resend_name_that_carries_the_configured_prefix_is_accepted(
    client, superuser, root_page, smartling_project, smartling_settings
):
    smartling_settings.JOB_NAME_PREFIX = "WWW"
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)
    # Submitted first, so that a refusal leaving a job behind would show up as a
    # second job below.
    client.post(resubmit_url(job), {"job_name": "Rerun by hand"})

    client.post(resubmit_url(job), {"job_name": "WWW Rerun by hand"})

    assert order.jobs.exclude(pk=job.pk).get().name == "WWW Rerun by hand"


def test_a_resend_under_the_name_of_another_order_is_refused(
    client, superuser, root_page, smartling_project, smartling_settings
):
    smartling_settings.JOB_NAME_PREFIX = "WWW"
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    waiting_order = OrderFactory(submitted_at=None, created_by=superuser, name="WNP 158")
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": f"WWW {waiting_order.name}"})

    assert response.status_code == 200
    errors = get_form_errors(response, "job_name")
    assert [error.code for error in errors] == ["order_name_taken"]
    assert escape(errors[0].message) in response.content.decode()
    assert order.jobs.count() == 1


def test_a_successful_resend_says_the_order_went_to_smartling(client, superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    job = order.jobs.get()
    cancel_at_smartling(job)
    client.force_login(superuser)

    response = client.post(resubmit_url(job), {"job_name": "Second attempt"})

    assert "was resent to Smartling" in reported_messages(response)
