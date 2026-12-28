from datetime import timedelta
from typing import NamedTuple

import pytest

from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from wagtail.locks import BasicLock, ScheduledForPublishLock
from wagtail.models import GroupApprovalTask, GroupPagePermission, Locale, Page, Workflow, WorkflowTask
from wagtail_localize.models import Translation, TranslationSource

from wagtail_localize_smartling.api.types import JobStatus
from wagtail_localize_smartling.locks import (
    PendingTranslationLock,
    get_in_flight_locales_for_instance,
    get_pending_translation_state,
    get_pending_translation_states_by_pk,
    is_blocked_by_pending_translation,
    is_in_flight_target,
    prefetch_pending_translation_locks,
)
from wagtail_localize_smartling.models import Job, JobFile, JobTranslation

from testapp.factories import InfoPageFactory, InfoSnippetFactory, UnlockedPageFactory


pytestmark = pytest.mark.django_db


@pytest.fixture()
def page_editor_and_locker(regular_user, root_page):
    """A non-superuser who may edit and lock pages, as a real editor would be."""
    group = Group.objects.create(name="Smartling lock tests")
    group.permissions.add(Permission.objects.get(codename="access_admin"))
    for codename in ["add_page", "change_page", "publish_page", "lock_page", "unlock_page"]:
        GroupPagePermission.objects.create(
            group=group,
            page=root_page,
            permission=Permission.objects.get(codename=codename),
        )
    regular_user.groups.add(group)
    return regular_user


def source_page_of(job):
    return job.files.get().translation_source.get_source_instance()


@pytest.fixture()
def source_page_of_smartling_job(smartling_job):
    """The source page of `smartling_job`, fetched before the test body runs."""
    return source_page_of(smartling_job)


def target_page_of(translation):
    """Materialise the translated page, so the predicates get a real instance."""
    translation.save_target(publish=False)
    return translation.get_target_instance()


def language_codes(locales):
    return [locale.language_code for locale in locales]


def set_status(job, status):
    """Move `job` to `status`, keeping its sync fields consistent."""
    unsynced = status == JobStatus.UNSYNCED
    now = timezone.now()
    Job.objects.filter(pk=job.pk).update(
        status=status,
        first_synced_at=None if unsynced else (job.first_synced_at or now),
        last_synced_at=None if unsynced else (job.last_synced_at or now),
        translation_job_uid=("" if unsynced else (job.translation_job_uid or f"test-uid-{job.pk}")),
    )
    if unsynced:
        # A file cannot be sitting in a job that Smartling does not have.
        job.files.update(file_uri="")


class PagesOfEveryShape(NamedTuple):
    source: Page
    french_target: Page
    german_target: Page
    never_translated: Page


def create_pages_of_every_shape(job: Job, root_page: Page) -> PagesOfEveryShape:
    """A source page, its target pages, and a page Smartling has never seen."""
    assert {translation.target_locale.language_code for translation in job.translations.all()} == {"fr", "de"}
    source = source_page_of(job)
    french_target = target_page_of(job.translations.get(target_locale__language_code="fr"))
    german_target = target_page_of(job.translations.get(target_locale__language_code="de"))
    never_translated = InfoPageFactory(parent=root_page, title="Never translated")
    # The source and its targets share a translation_key, so this also covers
    # several pages of the batch grouping onto the same key.
    assert {page.translation_key for page in [source, french_target, german_target]} == {source.translation_key}
    return PagesOfEveryShape(source, french_target, german_target, never_translated)


def get_smartling_queries(queries):
    return [query for query in queries.captured_queries if "smartling_jobtranslation" in query["sql"]]


def test_page_with_no_jobs_is_not_in_flight(root_page, locales):
    page = InfoPageFactory(parent=root_page, title="Never translated")

    assert get_in_flight_locales_for_instance(page) == []
    assert is_in_flight_target(page) is False


def test_pending_job_puts_its_target_locale_in_flight(source_page_of_smartling_job):
    assert language_codes(get_in_flight_locales_for_instance(source_page_of_smartling_job)) == ["fr"]


@pytest.mark.parametrize(
    "status",
    [
        JobStatus.UNSYNCED,
        JobStatus.DRAFT,
        JobStatus.AWAITING_AUTHORIZATION,
        JobStatus.IN_PROGRESS,
    ],
)
def test_every_outstanding_status_locks(smartling_job, source_page_of_smartling_job, status):
    set_status(smartling_job, status)
    assert language_codes(get_in_flight_locales_for_instance(source_page_of_smartling_job)) == ["fr"]


def test_a_page_locks_from_the_moment_of_submission(smartling_job):
    set_status(smartling_job, JobStatus.UNSYNCED)
    assert is_in_flight_target(target_page_of(smartling_job.translations.get())) is True


@pytest.mark.parametrize(
    "status",
    [JobStatus.COMPLETED, JobStatus.CLOSED, JobStatus.CANCELLED, JobStatus.DELETED],
)
def test_finished_statuses_do_not_lock(smartling_job, source_page_of_smartling_job, status):
    set_status(smartling_job, status)

    assert get_in_flight_locales_for_instance(source_page_of_smartling_job) == []


def test_imported_locale_is_no_longer_in_flight(smartling_job, source_page_of_smartling_job):
    JobTranslation.objects.filter(job=smartling_job).update(imported_at=timezone.now())
    assert get_in_flight_locales_for_instance(source_page_of_smartling_job) == []


def test_disabled_translation_is_not_in_flight(smartling_job, source_page_of_smartling_job):
    Translation.objects.filter(smartling_jobs=smartling_job).update(enabled=False)
    assert get_in_flight_locales_for_instance(source_page_of_smartling_job) == []


def test_a_blocked_job_does_not_lock_its_pages(smartling_job):
    """
    A job that never reached Smartling and can not be pushed is not locked.

    The job is not considered locked, since nobody (in Smartling) is translating its page(s).
    """
    set_status(smartling_job, JobStatus.UNSYNCED)
    Job.objects.filter(pk=smartling_job.pk).update(sync_blocked=True)
    fr_page = target_page_of(smartling_job.translations.get())

    assert get_in_flight_locales_for_instance(source_page_of(smartling_job)) == []
    assert is_in_flight_target(fr_page) is False


def test_a_blocked_job_that_reached_smartling_still_locks(smartling_job):
    """
    A job that reached Smartling but is blocked is considered locked.

    The job is considered locked, since a translator (in Smartling) is translating the page(s).
    """
    set_status(smartling_job, JobStatus.IN_PROGRESS)
    Job.objects.filter(pk=smartling_job.pk).update(sync_blocked=True)
    fr_page = target_page_of(smartling_job.translations.get())

    assert language_codes(get_in_flight_locales_for_instance(source_page_of(smartling_job))) == ["fr"]
    assert is_in_flight_target(fr_page) is True


def test_a_blocked_job_whose_file_never_landed_does_not_lock_its_page(smartling_job):
    set_status(smartling_job, JobStatus.AWAITING_AUTHORIZATION)
    Job.objects.filter(pk=smartling_job.pk).update(sync_blocked=True)
    smartling_job.files.update(file_uri="")
    fr_page = target_page_of(smartling_job.translations.get())

    assert get_in_flight_locales_for_instance(source_page_of(smartling_job)) == []
    assert is_in_flight_target(fr_page) is False


def test_a_blocked_job_with_no_file_rows_does_not_lock_its_page(smartling_job, source_page_of_smartling_job):
    set_status(smartling_job, JobStatus.UNSYNCED)
    Job.objects.filter(pk=smartling_job.pk).update(sync_blocked=True)
    smartling_job.files.all().delete()
    fr_page = target_page_of(smartling_job.translations.get())

    assert get_in_flight_locales_for_instance(source_page_of_smartling_job) == []
    assert is_in_flight_target(fr_page) is False


def test_a_blocked_job_locks_only_the_page_whose_file_landed(smartling_job, source_page_of_smartling_job):
    set_status(smartling_job, JobStatus.IN_PROGRESS)
    Job.objects.filter(pk=smartling_job.pk).update(sync_blocked=True)
    unsent_page = InfoPageFactory(title="Never uploaded")
    unsent_source, _ = TranslationSource.get_or_create_from_instance(unsent_page)
    JobFile.objects.create(job=smartling_job, translation_source=unsent_source, file_uri="")
    smartling_job.translations.add(
        Translation.objects.create(
            source=unsent_source,
            target_locale=Locale.objects.get(language_code="fr"),
        )
    )

    assert language_codes(get_in_flight_locales_for_instance(source_page_of_smartling_job)) == ["fr"]
    assert get_in_flight_locales_for_instance(unsent_page) == []


def test_german_unlocks_while_french_is_still_pending(smartling_job_multi_locale):
    """A job is not all-or-nothing: it lands one locale at a time."""
    job = smartling_job_multi_locale
    fr = job.translations.get(target_locale__language_code="fr")
    de = job.translations.get(target_locale__language_code="de")
    fr_page = target_page_of(fr)
    de_page = target_page_of(de)

    # The "fr" job gets importer.
    JobTranslation.objects.filter(job=job, translation=de).update(imported_at=timezone.now())

    assert language_codes(get_in_flight_locales_for_instance(source_page_of(job))) == ["fr"]
    assert is_in_flight_target(fr_page) is True
    assert is_in_flight_target(de_page) is False


def test_source_page_is_never_its_own_target(source_page_of_smartling_job):
    assert is_in_flight_target(source_page_of_smartling_job) is False


def test_a_translated_page_is_not_also_a_source(smartling_job):
    fr_page = target_page_of(smartling_job.translations.get())

    state = get_pending_translation_state(fr_page)

    assert state.is_target is True
    assert state.locales == []


def test_the_same_locale_in_two_pending_jobs_is_named_once(smartling_job, source_page_of_smartling_job, superuser):
    """
    Re-submitting a page can leave two outstanding jobs covering the same locale,
    and callers name those locales to the user, so never "French, French".
    """
    translation = smartling_job.translations.get()
    translation_source = smartling_job.files.get().translation_source
    now = timezone.now()
    second_job = Job.objects.create(
        project=smartling_job.project,
        user=superuser,
        name="Second job for the same page",
        status=JobStatus.AWAITING_AUTHORIZATION,
        # The check constraint requires all three for any status but UNSYNCED.
        first_synced_at=now,
        last_synced_at=now,
        translation_job_uid="second-job-uid",
    )
    JobFile.objects.create(job=second_job, translation_source=translation_source)
    second_job.translations.set([translation])

    assert language_codes(get_in_flight_locales_for_instance(source_page_of_smartling_job)) == ["fr"]


def test_locales_come_back_in_a_stable_order(smartling_job_multi_locale):
    assert language_codes(get_in_flight_locales_for_instance(source_page_of(smartling_job_multi_locale))) == [
        "de",
        "fr",
    ]


def test_the_state_costs_exactly_one_query(smartling_job_multi_locale, django_assert_num_queries):
    page = source_page_of(smartling_job_multi_locale)

    with django_assert_num_queries(1):
        get_pending_translation_state(page)


def test_a_page_with_no_smartling_history_also_costs_one_query(root_page, locales, django_assert_num_queries):
    page = InfoPageFactory(parent=root_page, title="Never translated")

    with django_assert_num_queries(1):
        get_pending_translation_state(page)


def test_each_live_row_in_a_page_listing_costs_one_lock_query(client, root_page, superuser):
    """
    Wagtail asks every live row in the page explorer whether it is locked, to
    decide whether to offer the "Unpublish" button, so the lock's query runs
    once per row. The memo on the instance cannot help, because a listing builds
    a fresh object for every row.

    This is a documented cost, not a bug; the test pins it so that making it
    worse (or fixing it) is a deliberate change.
    """
    parent = InfoPageFactory(parent=root_page, title="Parent")
    client.force_login(superuser)
    url = reverse("wagtailadmin_explore", args=[parent.pk])

    def count_lock_queries():
        # The first request warms caches that outlive a single request, such as
        # content types and the user's permissions.
        client.get(url)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
        assert response.status_code == 200
        return len([q for q in queries.captured_queries if "smartling_jobtranslation" in q["sql"]])

    for i in range(2):
        InfoPageFactory(parent=parent, title=f"Child {i}")
    two_rows = count_lock_queries()

    for i in range(2, 5):
        InfoPageFactory(parent=parent, title=f"Child {i}")
    five_rows = count_lock_queries()

    assert two_rows >= 2
    # Three more rows, three more queries. The absolute number is left alone
    # because Wagtail also checks the parent page, for its own header buttons.
    assert five_rows - two_rows == 3


def test_no_outstanding_job_means_no_lock(root_page, locales):
    page = InfoPageFactory(parent=root_page, title="Never translated")
    assert not Job.objects.filter(files__translation_source__object_id=page.translation_key).exists()
    assert page.get_lock() is None


def test_outstanding_job_locks_the_source_page(source_page_of_smartling_job):
    lock = source_page_of_smartling_job.get_lock()

    assert isinstance(lock, PendingTranslationLock)
    assert lock.is_target is False
    assert language_codes(lock.locales) == ["fr"]


def test_outstanding_job_locks_the_translated_page(smartling_job):
    fr_page = target_page_of(smartling_job.translations.get())

    lock = fr_page.get_lock()

    assert isinstance(lock, PendingTranslationLock)
    assert lock.is_target is True


def test_scheduled_publish_lock_is_not_replaced(source_page_of_smartling_job):
    """
    Wagtail's ScheduledForPublishLock blocks everyone, and carries the
    "Cancel scheduled publish" button; our lock should not replace it.
    """
    page = source_page_of_smartling_job
    page.save_revision(approved_go_live_at=timezone.now() + timedelta(days=1))
    # Refetch rather than refresh_from_db(), which leaves the cached
    # scheduled_revision property in place.
    page = type(page).objects.get(pk=page.pk)

    assert isinstance(page.get_lock(), ScheduledForPublishLock)


def test_manual_lock_is_not_replaced(source_page_of_smartling_job, regular_user):
    page = source_page_of_smartling_job
    page.locked = True
    page.locked_by = regular_user
    page.locked_at = timezone.now()
    page.save()
    page.refresh_from_db()

    assert isinstance(page.get_lock(), BasicLock)


def test_lock_blocks_a_regular_user_and_not_a_superuser(source_page_of_smartling_job, regular_user, superuser):
    """
    The lock object exists for both users, which is what renders the banner, but
    applies to only one, which is what refuses the save.
    """
    lock = source_page_of_smartling_job.get_lock()

    assert lock.for_user(regular_user) is True
    assert lock.for_user(superuser) is False


def test_the_project_decides_who_may_bypass(source_page_of_smartling_job, regular_user, superuser, monkeypatch):
    """A model that overrides the hook gets its own policy, up to letting nobody through."""
    page = source_page_of_smartling_job
    monkeypatch.setattr(type(page), "can_bypass_pending_translation_lock", lambda self, user: False)

    lock = page.get_lock()

    assert lock.for_user(superuser) is True
    assert lock.for_user(regular_user) is True

    monkeypatch.setattr(type(page), "can_bypass_pending_translation_lock", lambda self, user: True)

    lock = page.get_lock()

    assert lock.for_user(superuser) is False
    assert lock.for_user(regular_user) is False


def test_get_lock_is_memoised(source_page_of_smartling_job):
    """
    The edit view, the status side panel and PagePermissionTester each reach
    get_lock() during one request, so the repeat call must not re-run our query.
    """
    page = source_page_of_smartling_job
    plain = InfoPageFactory(parent=page.get_parent(), title="No Smartling history")

    page.get_lock()
    plain.get_lock()

    with CaptureQueriesContext(connection) as repeated_with_job:
        page.get_lock()
    with CaptureQueriesContext(connection) as repeated_without_job:
        plain.get_lock()

    assert [q for q in repeated_with_job.captured_queries if "smartling" in q["sql"]] == []
    assert [q for q in repeated_without_job.captured_queries if "smartling" in q["sql"]] == []


def test_editor_and_superuser_get_different_messages(source_page_of_smartling_job, regular_user, superuser):
    lock = source_page_of_smartling_job.get_lock()

    editor_message = str(lock.get_message(regular_user))
    superuser_message = str(lock.get_message(superuser))

    assert editor_message != superuser_message
    assert "French" in editor_message
    assert "French" in superuser_message
    # The editor is told the page is locked, and why.
    assert "can't be edited" in editor_message
    assert "until that translation comes back" in editor_message
    # The bypassing user is told the consequence of going ahead anyway.
    assert "mismatch" in superuser_message


def test_the_message_follows_the_bypass_policy_not_is_superuser(source_page_of_smartling_job, superuser, monkeypatch):
    """A superuser the project does not let through is being held like anyone else."""
    page = source_page_of_smartling_job
    monkeypatch.setattr(type(page), "can_bypass_pending_translation_lock", lambda self, user: False)

    message = str(page.get_lock().get_message(superuser))

    assert "can't be edited" in message


def test_messages_name_every_locale_in_flight(smartling_job_multi_locale, superuser):
    lock = source_page_of(smartling_job_multi_locale).get_lock()

    message = str(lock.get_message(superuser))

    assert "French" in message
    assert "German" in message


def test_target_page_message_is_about_being_overwritten(smartling_job, regular_user):
    """
    Exercises get_message() in isolation.

    Note: this message does not reach the admin, because wagtail-localize's
    before_edit_page hook overrides the edit view whenever a page
    is the target of an enabled Translation. The warning the user
    actually sees on that page comes from the
    smartling_edit_translation_message tag.
    """
    fr_page = target_page_of(smartling_job.translations.get())

    message = str(fr_page.get_lock().get_message(regular_user))

    assert "overwritten" in message


def test_every_message_carries_the_marker_class(smartling_job, source_page_of_smartling_job, regular_user, superuser):
    """
    The message contains the PendingTranslationLock.message_class CSS class.

    Note: this message does not reach the admin, because wagtail-localize's
    before_edit_page hook overrides the edit view whenever a page
    is the target of an enabled Translation. The warning the user
    actually sees on that page comes from the
    smartling_edit_translation_message tag.
    """
    source_lock = source_page_of_smartling_job.get_lock()
    target_lock = target_page_of(smartling_job.translations.get()).get_lock()

    messages = (
        source_lock.get_message(regular_user),
        source_lock.get_message(superuser),
        target_lock.get_message(regular_user),
    )

    for message in messages:
        assert PendingTranslationLock.message_class in str(message)


def test_the_lock_is_labelled_as_a_translation(source_page_of_smartling_job, regular_user):
    lock = source_page_of_smartling_job.get_lock()

    assert str(lock.get_locked_by(regular_user)) == "Being translated"
    assert lock.get_icon(regular_user) == "wagtail-localize-language"
    assert "French" in str(lock.get_description(regular_user))


def test_an_anonymous_user_is_locked_out(source_page_of_smartling_job):
    lock = source_page_of_smartling_job.get_lock()
    assert lock.for_user(AnonymousUser()) is True


def lock_a_page(page, user):
    """Lock `page` for `user`, exactly as Wagtail's LockView does."""
    page.locked = True
    page.locked_by = user
    page.locked_at = timezone.now()
    page.save()
    # Refetch so the lock is rebuilt from the stored fields.
    return type(page).objects.get(pk=page.pk)


def put_page_in_moderation(page, user):
    """Start a GroupApprovalTask workflow on `page`, with `user` as a reviewer."""
    group = Group.objects.create(name="Smartling lock reviewers")
    user.groups.add(group)
    task = GroupApprovalTask.objects.create(name="Approve translations")
    task.groups.set([group])
    workflow = Workflow.objects.create(name="Moderation for lock tests")
    WorkflowTask.objects.create(workflow=workflow, task=task, sort_order=0)
    page.save_revision()
    workflow.start(page, user)
    return type(page).objects.get(pk=page.pk)


def test_manual_lock_does_not_release_the_smartling_restriction(source_page_of_smartling_job, page_editor_and_locker):
    """
    A BasicLock does not apply to the user who owns it, so an editor who locks a
    page may edit it. That must not also allow them to edit the page while its
    content is in Smartling.
    """
    page = source_page_of_smartling_job

    # The page has no (Wagtail-native) lock of its own, but it has (this
    # package's) PendingTranslationLock.
    assert page.locked is False
    assert language_codes(get_in_flight_locales_for_instance(page)) == ["fr"]
    assert isinstance(page.get_lock(), PendingTranslationLock)
    assert page.get_lock().for_user(page_editor_and_locker) is True

    # Lock the page.
    page = lock_a_page(page, page_editor_and_locker)

    # page.get_lock() still returns True.
    assert page.get_lock().for_user(page_editor_and_locker) is True


def test_workflow_lock_does_not_release_the_smartling_restriction(source_page_of_smartling_job, page_editor_and_locker):
    """
    Applying a WorkflowLock does not not lift the Smartling restriction.
    A WorkflowLock does not apply to a reviewer on the current task, but the
    Smartling restriction applies to all users.
    """
    page = source_page_of_smartling_job
    # The page has no (Wagtail-native) lock of its own, but it has (this
    # package's) PendingTranslationLock.
    assert page.locked is False
    assert language_codes(get_in_flight_locales_for_instance(page)) == ["fr"]
    assert isinstance(page.get_lock(), PendingTranslationLock)
    assert page.get_lock().for_user(page_editor_and_locker) is True

    # Put the page in moderation.
    page = put_page_in_moderation(page, page_editor_and_locker)

    # page.get_lock() still returns True.
    assert page.get_lock().for_user(page_editor_and_locker) is True


def test_a_lock_held_by_someone_else_still_blocks(source_page_of_smartling_job, page_editor_and_locker, superuser):
    """A lock owned by another user still blocks."""
    page = lock_a_page(source_page_of_smartling_job, superuser)
    assert page.get_lock().for_user(page_editor_and_locker) is True


def test_the_editor_who_locked_the_page_is_still_refused_in_the_admin(
    source_page_of_smartling_job, page_editor_and_locker, client
):
    """
    An editor (with lock permission) who locks a page in Smartling can not edit it.

    This test exists to assert a regression does not occur in the way that the
    native Wagtail lock and the Smartling restriction affect each other.
    """
    page = lock_a_page(source_page_of_smartling_job, page_editor_and_locker)
    client.force_login(page_editor_and_locker)

    response = client.get(reverse("wagtailadmin_pages:edit", args=[page.pk]))

    assert response.status_code == 200
    assert response.context["locked_for_user"] is True
    assert PendingTranslationLock.message_class in response.content.decode()


def test_a_bypassing_user_is_told_about_smartling_behind_a_manual_lock(source_page_of_smartling_job, superuser):
    """
    A superuser who locks the page themselves may edit it, but the banner mentions the Smartling lock anyway.
    """
    page = lock_a_page(source_page_of_smartling_job, superuser)
    lock = page.get_lock()

    assert lock.for_user(superuser) is False

    message = str(lock.get_message(superuser))

    assert PendingTranslationLock.message_class in message
    assert "being translated in Smartling" in message
    # The native message is kept, and comes last, so that the page editor's
    # Unlock button stays next to it.
    assert "was locked</b> by <b>you</b>" in message
    assert message.index("Smartling") < message.index("was locked")


def test_a_bypassing_user_is_told_about_smartling_behind_a_scheduled_publish(source_page_of_smartling_job, superuser):
    page = source_page_of_smartling_job
    page.save_revision(approved_go_live_at=timezone.now() + timedelta(days=1))
    page = type(page).objects.get(pk=page.pk)

    message = str(page.get_lock().get_message(superuser))

    assert "being translated in Smartling" in message
    assert "scheduled to go live" in message


def test_a_held_user_gets_the_smartling_message_alone(source_page_of_smartling_job, page_editor_and_locker):
    """The restriction that holds the user is the whole message, as before."""
    page = lock_a_page(source_page_of_smartling_job, page_editor_and_locker)

    message = str(page.get_lock().get_message(page_editor_and_locker))

    assert "being translated in Smartling" in message
    assert "was locked" not in message


def test_the_side_panel_description_names_both_restrictions(source_page_of_smartling_job, superuser):
    page = lock_a_page(source_page_of_smartling_job, superuser)

    description = str(page.get_lock().get_context_for_user(superuser)["description"])

    assert "being translated in Smartling" in description
    assert "Only you can make changes" in description


def test_the_batched_state_costs_one_query(smartling_job_multi_locale, root_page, django_assert_num_queries):
    pages = create_pages_of_every_shape(smartling_job_multi_locale, root_page)

    with django_assert_num_queries(1):
        get_pending_translation_states_by_pk(pages)


def test_the_batch_agrees_with_the_single_instance_query(smartling_job_multi_locale, root_page):
    pages = create_pages_of_every_shape(smartling_job_multi_locale, root_page)

    states_by_pk = get_pending_translation_states_by_pk(pages)

    assert len(states_by_pk) == len(pages)
    for page in pages:
        expected = get_pending_translation_state(page)
        assert states_by_pk[page.pk].is_target == expected.is_target
        assert language_codes(states_by_pk[page.pk].locales) == language_codes(expected.locales)

    # The pages are not all in the same state, so the comparison above cannot
    # be satisfied by a function that always answers "nothing".
    assert states_by_pk[pages.source.pk].is_target is False
    assert states_by_pk[pages.french_target.pk].is_target is True
    assert states_by_pk[pages.german_target.pk].is_target is True
    assert states_by_pk[pages.never_translated.pk].is_target is False
    assert language_codes(states_by_pk[pages.source.pk].locales) == ["de", "fr"]
    assert language_codes(states_by_pk[pages.french_target.pk].locales) == []
    assert language_codes(states_by_pk[pages.german_target.pk].locales) == []
    assert language_codes(states_by_pk[pages.never_translated.pk].locales) == []


def test_prefetching_a_batch_costs_one_db_query(smartling_job_multi_locale, root_page, django_assert_num_queries):
    pages = create_pages_of_every_shape(smartling_job_multi_locale, root_page)

    with django_assert_num_queries(1):
        prefetch_pending_translation_locks([pages.source, pages.french_target])

    with django_assert_num_queries(1):
        prefetch_pending_translation_locks(pages)

    with CaptureQueriesContext(connection) as queries:
        source_lock = pages.source.get_pending_translation_lock()
        french_target_lock = pages.french_target.get_pending_translation_lock()
        german_target_lock = pages.german_target.get_pending_translation_lock()
        never_translated_lock = pages.never_translated.get_pending_translation_lock()

    assert source_lock is not None
    assert french_target_lock is not None
    assert german_target_lock is not None
    assert never_translated_lock is None
    assert get_smartling_queries(queries) == []


def test_prefetching_leaves_pages_without_the_mixin_alone(root_page, django_assert_num_queries):
    with django_assert_num_queries(0):
        prefetch_pending_translation_locks([root_page])


def test_prefetching_no_lock_is_still_a_cache_hit(root_page, locales):
    """
    `None` is a real answer and has to be memoised as one. If the guard in
    get_pending_translation_lock() tested the attribute's truthiness rather than
    `hasattr`, every page with no Smartling history would cost a query again.
    """
    page = InfoPageFactory(parent=root_page, title="Never translated")
    prefetch_pending_translation_locks([page])

    with CaptureQueriesContext(connection) as queries:
        assert page.get_lock() is None

    assert get_smartling_queries(queries) == []


def test_is_blocked_by_pending_translation_answers_the_same_for_a_plain_page(
    source_page_of_smartling_job, regular_user
):
    """is_blocked_by_pending_translation has same answer for the specific page and a plain Page."""
    plain_page = Page.objects.get(pk=source_page_of_smartling_job.pk)
    assert plain_page.get_lock() is None

    assert is_blocked_by_pending_translation(plain_page, regular_user) is True
    assert is_blocked_by_pending_translation(source_page_of_smartling_job, regular_user) is True


def test_is_blocked_by_pending_translation_blocks_a_translated_page_too(smartling_job, regular_user):
    # The target page is blocked because it is where the translation lands when
    # it arrives from Smartling.
    target = target_page_of(smartling_job.translations.get())
    assert is_blocked_by_pending_translation(target, regular_user) is True


def test_is_blocked_by_pending_translation_false_for_superusers(source_page_of_smartling_job, superuser):
    assert is_blocked_by_pending_translation(source_page_of_smartling_job, superuser) is False


def test_is_blocked_by_pending_translation_answers_false_rather_than_raising(root_page, regular_user, locales):
    never_translated = InfoPageFactory(parent=root_page, title="Never translated")
    # A specific page model that does not carry the lock.
    unlocked_page = UnlockedPageFactory(parent=root_page, title="No lock on this model")
    snippet = InfoSnippetFactory(content="Not a page at all")

    for not_a_page in [None, 0, 1, "a page", snippet]:
        assert is_blocked_by_pending_translation(not_a_page, regular_user) is False
        assert is_blocked_by_pending_translation(not_a_page, None) is False

    for page_with_nothing_at_smartling in [root_page, never_translated, unlocked_page]:
        assert is_blocked_by_pending_translation(page_with_nothing_at_smartling, regular_user) is False
        assert is_blocked_by_pending_translation(page_with_nothing_at_smartling, None) is False

    assert is_blocked_by_pending_translation(Page.objects.get(pk=unlocked_page.pk), regular_user) is False


def test_is_blocked_by_pending_translation_no_db_queries_after_prefetching(
    smartling_job_multi_locale, root_page, regular_user
):
    specific_pages = create_pages_of_every_shape(smartling_job_multi_locale, root_page)
    plain_pages = PagesOfEveryShape(*(Page.objects.get(pk=page.pk) for page in specific_pages))
    prefetch_pending_translation_locks(plain_pages)

    with CaptureQueriesContext(connection) as queries:
        source_is_blocked = is_blocked_by_pending_translation(plain_pages.source, regular_user)
        french_target_is_blocked = is_blocked_by_pending_translation(plain_pages.french_target, regular_user)
        german_target_is_blocked = is_blocked_by_pending_translation(plain_pages.german_target, regular_user)
        never_translated_is_blocked = is_blocked_by_pending_translation(plain_pages.never_translated, regular_user)

    assert source_is_blocked is True
    assert french_target_is_blocked is True
    assert german_target_is_blocked is True
    assert never_translated_is_blocked is False
    assert get_smartling_queries(queries) == []


def test_is_blocked_by_pending_translation_reports_a_locked_page_when_there_is_no_user(source_page_of_smartling_job):
    assert is_blocked_by_pending_translation(source_page_of_smartling_job, None) is True
