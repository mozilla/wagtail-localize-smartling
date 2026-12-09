import pytest

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from wagtail.models import Locale
from wagtail_localize.models import Translation, TranslationSource

from wagtail_localize_smartling import models as wls_models
from wagtail_localize_smartling.api.types import JobStatus
from wagtail_localize_smartling.models import OrderState
from wagtail_localize_smartling.page_locale_table import (
    CellState,
    CoverageTable,
    build_coverage_table,
)

from testapp.factories import InfoPageFactory
from tests.factories import JobFactory, OrderFactory


def target_locales():
    return list(Locale.objects.exclude(pk=Locale.get_default().pk))


def _ordered_translations(source):
    return [Translation.objects.get_or_create(source=source, target_locale=locale)[0] for locale in target_locales()]


def _draft_order_with_one_page(page, user) -> wls_models.Order:
    source, _ = TranslationSource.get_or_create_from_instance(page)
    order = OrderFactory(submitted_at=None, created_by=user)
    order_item = wls_models.OrderItem.objects.create(order=order, translation_source=source, added_by=user)
    order_item.translations.set(_ordered_translations(source))
    return order


def _set_job_state(job, *, status, blocked=False):
    """Put a job in the state, sync dates and file URIs included."""
    synced = status != JobStatus.UNSYNCED
    job.status = status
    job.sync_blocked = blocked
    job.translation_job_uid = f"smartling-job-{job.pk}" if synced else ""
    job.first_synced_at = job.last_synced_at = timezone.now() if synced else None
    job.save(update_fields=["status", "sync_blocked", "translation_job_uid", "first_synced_at", "last_synced_at"])
    # A file carries a URI from the moment Smartling accepts it, so a job that
    # reached Smartling has sent its pages and one that did not has sent none.
    # A job holding a uid and no URIs is one whose push stopped part-way, which
    # is a third state no caller here is asking for.
    for job_file in job.files.all():
        job_file.file_uri = f"job_{job.pk}_ts_{job_file.translation_source_id}.po" if synced else ""
        job_file.save(update_fields=["file_uri"])
    return job


def _submitted_order_with_one_page(page, user):
    order = _draft_order_with_one_page(page, user)
    job = _set_job_state(order.submit(user=user), status=JobStatus.AWAITING_AUTHORIZATION)
    order.refresh_from_db()
    return order, job, order.order_items.get().translation_source


def _submitted_order_with_pages(page, user, *, page_count: int) -> wls_models.Order:
    order = OrderFactory(submitted_at=None, created_by=user)
    for index in range(page_count):
        child = InfoPageFactory(parent=page, title=f"{order.name} page {index}")
        source, _ = TranslationSource.get_or_create_from_instance(child)
        order_item = wls_models.OrderItem.objects.create(order=order, translation_source=source, added_by=user)
        order_item.translations.set(_ordered_translations(source))

    order.submit(user=user)
    order.refresh_from_db()
    return order


def _get_annotated_state(order) -> str:
    return wls_models.Order.annotate_state(wls_models.Order.objects.filter(pk=order.pk)).get().annotated_state


def _read_as_a_template_would(table: CoverageTable) -> None:
    """
    Read every value a rendered screen reads, so that none is left lazy.

    The purpose of this helper function is to assert db queries for reading all
    values on the page, so we want to avoid lazy calls, and instead to read all
    values.
    """
    assert table.rows, "An empty table reads nothing, so it measures nothing"
    str(table.states_present)
    for row in table.rows:
        str(row.title)
        str(row.edit_url)
        str(row.path)
        str(row.order_item.added_by)
        str(row.order_item.added_at)
        for cell in row.ordered_cells:
            str(cell.accessible_name)


def _get_orders_in_every_state(page, user) -> list:
    """One Order per case."""
    cases = [
        (OrderState.NOT_SENT, OrderFactory(submitted_at=None, created_by=user)),
        # Sent and jobless: the factory sets submitted_at and makes no job.
        (OrderState.RECORD_LOST, OrderFactory(created_by=user)),
    ]

    for state, status, blocked, sent_pairs, landed_pairs in [
        (OrderState.FAILED, JobStatus.UNSYNCED, True, 2, 0),
        (OrderState.AWAITING_AUTHORIZATION, JobStatus.AWAITING_AUTHORIZATION, False, 2, 0),
        (OrderState.IN_TRANSLATION, JobStatus.IN_PROGRESS, False, 2, 0),
        (OrderState.IN_TRANSLATION, JobStatus.IN_PROGRESS, False, 0, 0),
        (OrderState.PARTIALLY_LANDED, JobStatus.IN_PROGRESS, False, 2, 1),
        (OrderState.COMPLETE, JobStatus.COMPLETED, False, 2, 2),
        (OrderState.CANCELLED, JobStatus.CANCELLED, False, 2, 0),
    ]:
        order = OrderFactory(created_by=user)
        child = InfoPageFactory(parent=page, title=f"{order.name} page")
        job = JobFactory(
            source_instance=child,
            order=order,
            synced=status != JobStatus.UNSYNCED,
            unsynced=status == JobStatus.UNSYNCED,
            status=status,
            sync_blocked=blocked,
            # None asks the factory for every locale; a job with nothing to
            # deliver is the one case that cannot be built that way.
            translations=None if sent_pairs else [],
        )
        for job_translation in job.job_translations.all()[:landed_pairs]:
            job_translation.imported_at = timezone.now()
            job_translation.save(update_fields=["imported_at"])
        cases.append((state, order))

    return cases


@pytest.mark.django_db
def test_a_draft_order_shows_what_will_be_sent(root_page, superuser):
    order = OrderFactory(submitted_at=None, created_by=superuser)
    source, _ = TranslationSource.get_or_create_from_instance(root_page)
    item = wls_models.OrderItem.objects.create(order=order, translation_source=source, added_by=superuser)
    french, german = target_locales()[:2]
    # German exists as a translation of this page but was not ordered.
    Translation.objects.create(source=source, target_locale=german)
    item.translations.set([Translation.objects.create(source=source, target_locale=french)])

    table = build_coverage_table(order)

    # The columns are every target locale, so the one nobody ordered still has
    # a column — that hole is what the table is meant to show.
    assert set(table.locales) == set(target_locales())
    assert table.rows[0].source_instance == root_page
    assert table.rows[0].cells[french.pk] == CellState.WILL_BE_SENT
    assert table.rows[0].cells[german.pk] == CellState.NOT_REQUESTED


@pytest.mark.django_db
def test_a_sent_order_whose_jobs_are_gone_promises_nothing(smartling_project, root_page, superuser):
    """
    A sent order can lose every job: Job.user cascades, so deleting the account
    that sent the order takes its jobs with it.
    """
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    job.delete()

    table = build_coverage_table(order)

    assert set(table.rows[0].cells.values()) == {CellState.NOT_REQUESTED}
    assert table.page_locale_pair_count == 0
    assert table.landed_count == 0


@pytest.mark.django_db
def test_a_landed_locale_and_a_pending_one(smartling_project, root_page, superuser):
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    french, german = target_locales()[:2]
    landed = job.job_translations.get(translation__target_locale=french)
    landed.imported_at = timezone.now()
    landed.save(update_fields=["imported_at"])

    table = build_coverage_table(order)

    assert table.rows[0].cells[french.pk] == CellState.LANDED
    assert table.rows[0].cells[german.pk] == CellState.WITH_SMARTLING


@pytest.mark.django_db
@pytest.mark.parametrize("status", [JobStatus.COMPLETED, JobStatus.CLOSED])
def test_a_locale_a_finished_job_never_delivered_stops_waiting(smartling_project, root_page, superuser, status):
    """
    Translations are imported as a job's status leaves the pending ones, and a
    later sweep of the same job finds no change to act on. A locale missing
    from that one import is missing for good, however healthy the job looks.
    """
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    french, german = target_locales()[:2]
    landed = job.job_translations.get(translation__target_locale=french)
    landed.imported_at = timezone.now()
    landed.save(update_fields=["imported_at"])
    _set_job_state(job, status=status)

    table = build_coverage_table(order)

    assert table.rows[0].cells[french.pk] == CellState.LANDED
    assert table.rows[0].cells[german.pk] == CellState.NOT_TRANSLATED


@pytest.mark.django_db
@pytest.mark.parametrize("status,blocked", [(JobStatus.CANCELLED, False), (JobStatus.UNSYNCED, True)])
def test_a_blocked_job_turns_pending_cells_into_alerts(smartling_project, root_page, superuser, status, blocked):
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    _set_job_state(job, status=status, blocked=blocked)

    table = build_coverage_table(order)

    assert set(table.rows[0].cells.values()) == {CellState.NOT_TRANSLATED}


@pytest.mark.django_db
def test_a_blocked_job_keeps_the_pages_it_did_send_with_smartling(smartling_project, root_page, superuser):
    """
    A push that stopped part-way leaves pages on both sides of the line: the
    ones already uploaded are with translators and will come back, and only
    the rest are waiting on a send that will never happen.
    """
    order = _submitted_order_with_pages(root_page, superuser, page_count=2)
    job = _set_job_state(order.get_latest_job(), status=JobStatus.AWAITING_AUTHORIZATION, blocked=True)
    uploaded_file, stranded_file = job.files.order_by("pk")
    stranded_file.file_uri = ""
    stranded_file.save(update_fields=["file_uri"])

    table = build_coverage_table(order)

    rows = {row.order_item.translation_source_id: row for row in table.rows}
    assert set(rows[uploaded_file.translation_source_id].cells.values()) == {CellState.WITH_SMARTLING}
    assert set(rows[stranded_file.translation_source_id].cells.values()) == {CellState.NOT_TRANSLATED}


@pytest.mark.django_db
def test_a_page_the_cancelled_send_uploaded_is_not_in_flight_because_of_it(smartling_project, root_page, superuser):
    """
    Only the send a page is on now decides what its cell says. An earlier send
    that uploaded the page and was then cancelled left nothing with a
    translator, so it cannot keep the cell waiting.
    """
    order = _submitted_order_with_pages(root_page, superuser, page_count=2)
    _set_job_state(order.get_latest_job(), status=JobStatus.CANCELLED)
    resend = _set_job_state(
        order.submit(user=superuser, job_name="Resend"),
        status=JobStatus.AWAITING_AUTHORIZATION,
        blocked=True,
    )
    uploaded_file, stranded_file = resend.files.order_by("pk")
    stranded_file.file_uri = ""
    stranded_file.save(update_fields=["file_uri"])

    table = build_coverage_table(order)

    rows = {row.order_item.translation_source_id: row for row in table.rows}
    assert set(rows[uploaded_file.translation_source_id].cells.values()) == {CellState.WITH_SMARTLING}
    assert set(rows[stranded_file.translation_source_id].cells.values()) == {CellState.NOT_TRANSLATED}


@pytest.mark.django_db
def test_a_locale_that_landed_before_a_resend_still_reads_as_landed(smartling_project, root_page, superuser):
    order, first_job, source = _submitted_order_with_one_page(root_page, superuser)
    french, german = target_locales()[:2]
    landed = first_job.job_translations.get(translation__target_locale=french)
    landed.imported_at = timezone.now()
    landed.save(update_fields=["imported_at"])
    _set_job_state(first_job, status=JobStatus.CANCELLED)

    order.submit(
        user=superuser,
        job_name="Resend",
        translations=[Translation.objects.get(source=source, target_locale=german)],
    )

    table = build_coverage_table(order)

    assert table.rows[0].cells[french.pk] == CellState.LANDED
    assert table.rows[0].cells[german.pk] == CellState.WITH_SMARTLING


@pytest.mark.django_db
def test_a_job_blocked_after_reaching_smartling_is_still_waiting(smartling_project, root_page, superuser):
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    job.sync_blocked = True
    job.save(update_fields=["sync_blocked"])

    table = build_coverage_table(order)

    assert set(table.rows[0].cells.values()) == {CellState.WITH_SMARTLING}
    assert order.state == OrderState.AWAITING_AUTHORIZATION
    assert _get_annotated_state(order) == OrderState.AWAITING_AUTHORIZATION.value


@pytest.mark.django_db
@pytest.mark.parametrize("keep_the_files", [True, False], ids=["file never uploaded", "no file at all"])
def test_an_order_blocked_with_nothing_sent_has_failed(smartling_project, root_page, superuser, keep_the_files):
    """
    A job is given its Smartling uid before any file goes up, so a push that
    stops in between leaves a job that holds a uid and has sent nothing.
    """
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    job.sync_blocked = True
    job.save(update_fields=["sync_blocked"])
    if keep_the_files:
        job.files.update(file_uri="")
    else:
        job.files.all().delete()

    assert order.state == OrderState.FAILED
    assert _get_annotated_state(order) == OrderState.FAILED.value


@pytest.mark.django_db
def test_an_unfinished_push_reads_the_same_in_python_and_in_db(smartling_project, root_page, superuser):
    never_reached_smartling = _submitted_order_with_one_page(root_page, superuser)[1]
    _set_job_state(never_reached_smartling, status=JobStatus.UNSYNCED)
    # A job is given its uid before any file goes up, so one without a uid has
    # really uploaded nothing. The files carry URIs here so that the missing
    # uid is the only thing left for either reading to answer.
    never_reached_smartling.files.update(file_uri="uploaded.po")

    holds_no_files = _submitted_order_with_one_page(root_page, superuser)[1]
    holds_no_files.files.all().delete()

    nothing_uploaded = _submitted_order_with_one_page(root_page, superuser)[1]
    nothing_uploaded.files.update(file_uri="")

    part_uploaded = _submitted_order_with_pages(root_page, superuser, page_count=2).get_latest_job()
    _set_job_state(part_uploaded, status=JobStatus.AWAITING_AUTHORIZATION)
    part_uploaded.files.filter(pk=part_uploaded.files.first().pk).update(file_uri="")

    everything_uploaded = _submitted_order_with_one_page(root_page, superuser)[1]

    expected_to_be_incomplete = {
        never_reached_smartling: True,
        holds_no_files: True,
        nothing_uploaded: True,
        part_uploaded: True,
        everything_uploaded: False,
    }
    incomplete_in_db = set(
        wls_models.Job.objects.filter(wls_models.Job.push_is_incomplete_condition()).values_list("pk", flat=True)
    )

    for job, is_incomplete in expected_to_be_incomplete.items():
        job.refresh_from_db()
        assert job.push_is_incomplete is is_incomplete
        assert (job.pk in incomplete_in_db) is is_incomplete


@pytest.mark.django_db
def test_an_order_cancelled_in_smartling_says_so_even_though_its_push_stopped(smartling_project, root_page, superuser):
    """
    A blocked job holding a uid keeps being polled, so Smartling can report it
    cancelled long after the push stopped — and that is the later answer to
    what became of the order.
    """
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    job.sync_blocked = True
    job.status = JobStatus.CANCELLED
    job.save(update_fields=["sync_blocked", "status"])
    job.files.update(file_uri="")

    assert order.state == OrderState.CANCELLED
    assert _get_annotated_state(order) == OrderState.CANCELLED.value


@pytest.mark.django_db
def test_an_order_cancelled_part_way_through_delivery_reads_cancelled(smartling_project, root_page, superuser):
    """Some of the files were delivered, but we show CANCELLED state, so no one waits for it."""
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    landed = job.job_translations.first()
    job.job_translations.filter(pk=landed.pk).update(imported_at=timezone.now())
    _set_job_state(job, status=JobStatus.CANCELLED)

    assert job.job_translations.filter(imported_at__isnull=False).count() == 1
    assert job.job_translations.filter(imported_at__isnull=True).count() == 1
    assert order.state == OrderState.CANCELLED
    assert _get_annotated_state(order) == OrderState.CANCELLED.value


@pytest.mark.django_db
def test_an_order_that_landed_everywhere_is_complete_whatever_became_of_its_job(
    smartling_project, root_page, superuser
):
    """Deleting a finished job in Smartling does not take the translations back."""
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    job.job_translations.update(imported_at=timezone.now())
    _set_job_state(job, status=JobStatus.DELETED)

    assert order.state == OrderState.COMPLETE
    assert _get_annotated_state(order) == OrderState.COMPLETE.value


@pytest.mark.django_db
def test_a_sent_order_whose_jobs_are_gone_says_its_record_is_lost(smartling_project, root_page, superuser):
    order, job, source = _submitted_order_with_one_page(root_page, superuser)
    job.delete()

    assert order.state == OrderState.RECORD_LOST
    assert _get_annotated_state(order) == OrderState.RECORD_LOST.value


@pytest.mark.django_db
def test_the_state_comes_from_the_resend_not_the_blocked_send_before_it(smartling_project, root_page, superuser):
    order, first_job, source = _submitted_order_with_one_page(root_page, superuser)
    _set_job_state(first_job, status=JobStatus.UNSYNCED, blocked=True)
    _set_job_state(order.submit(user=superuser, job_name="Resend"), status=JobStatus.IN_PROGRESS)

    assert order.state == OrderState.IN_TRANSLATION
    assert _get_annotated_state(order) == OrderState.IN_TRANSLATION.value


@pytest.mark.django_db
def test_an_order_whose_pages_have_different_source_locales_keeps_every_column(root_page, superuser):
    """
    A column is dropped only for a locale every page is already written in.

    There is no column for translating English into English, so the source
    locale is excluded, but with a French page in the same order, excluding
    French too would take away the column where the English page's missing
    French translation should show as a hole.
    """
    french = Locale.objects.get(language_code="fr")
    order = OrderFactory(submitted_at=None, created_by=superuser)
    for page in [
        InfoPageFactory(parent=root_page, title="English source page"),
        InfoPageFactory(parent=root_page, title="French source page", locale=french),
    ]:
        source, _ = TranslationSource.get_or_create_from_instance(page)
        wls_models.OrderItem.objects.create(order=order, translation_source=source, added_by=superuser)

    table = build_coverage_table(order)

    assert french in table.locales


@pytest.mark.django_db
def test_a_page_sent_again_after_an_edit_stops_reading_as_landed(smartling_project, root_page, superuser):
    order, first_job, source = _submitted_order_with_one_page(root_page, superuser)
    french = target_locales()[0]
    first_job.job_translations.update(imported_at=timezone.now())
    _set_job_state(first_job, status=JobStatus.COMPLETED)

    order.submit(
        user=superuser,
        job_name="Second send",
        translations=[Translation.objects.get(source=source, target_locale=french)],
    )

    table = build_coverage_table(order)

    assert table.rows[0].cells[french.pk] == CellState.WITH_SMARTLING


@pytest.mark.django_db
def test_table_db_count_the_same_whatever_its_size(smartling_project, root_page, superuser):
    small = _submitted_order_with_pages(root_page, superuser, page_count=2)
    large = _submitted_order_with_pages(root_page, superuser, page_count=8)

    # The first build warms caches that outlive it, such as content types, so
    # only a warm build's count is comparable.
    _read_as_a_template_would(build_coverage_table(small))

    with CaptureQueriesContext(connection) as small_queries:
        _read_as_a_template_would(build_coverage_table(small))
    with CaptureQueriesContext(connection) as large_queries:
        _read_as_a_template_would(build_coverage_table(large))

    assert len(small_queries) == len(large_queries)


@pytest.mark.django_db
def test_an_order_that_was_never_saved_has_not_been_sent(superuser):
    assert wls_models.Order(name="Unsaved", created_by=superuser).state == OrderState.NOT_SENT


@pytest.mark.django_db
def test_every_kind_of_order_reads_the_state_it_is_in(root_page, superuser):
    cases = _get_orders_in_every_state(root_page, superuser)
    annotated = {order.pk: order for order in wls_models.Order.annotate_state(wls_models.Order.objects.all())}

    assert [annotated[order.pk].annotated_state for _, order in cases] == [state.value for state, _ in cases]
    assert [order.state for _, order in cases] == [state for state, _ in cases]


@pytest.mark.django_db
def test_a_locale_excluded_after_a_send_keeps_the_column_it_was_sent_in(root_page, superuser, smartling_settings):
    """
    A sent order is the record of what went to Smartling. Dropping a locale's
    column because the setting changed afterwards erases a locale that is on
    its way back, or has already landed.
    """
    order = OrderFactory(created_by=superuser)
    page = InfoPageFactory(parent=root_page, title="Sent page")
    source, _ = TranslationSource.get_or_create_from_instance(page)
    wls_models.OrderItem.objects.create(order=order, translation_source=source, added_by=superuser)
    german = Locale.objects.get(language_code="de")
    JobFactory(
        source_instance=page,
        order=order,
        synced=True,
        translations=[Translation.objects.get_or_create(source=source, target_locale=german)[0]],
    )

    smartling_settings.EXCLUDE_LOCALES = frozenset(["de", "fr"])
    table = build_coverage_table(order)

    language_codes = {locale.language_code for locale in table.locales}
    assert "de" in language_codes, "The locale this order sent lost its column"
    assert "fr" not in language_codes, "A locale nobody sent is still excluded"
