# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json

from unittest.mock import patch
from urllib.parse import quote

import pytest
import requests

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import override_settings
from wagtail.models import Page
from wagtail_localize.models import Translation, TranslationSource

from wagtail_localize_smartling.api.client import FailedResponse
from wagtail_localize_smartling.api.types import JobStatus
from wagtail_localize_smartling.models import Job, JobFile, LandedTranslationTask
from wagtail_localize_smartling.signal_handlers import (
    _close_translation_landed_task,
    _model_is_registered_as_snippet,
    close_translation_landed_task_on_page_published,
    close_translation_landed_task_on_snippet_published,
    create_landed_translation_task,
    send_email_notification_upon_overall_translation_import,
    send_slack_notification_on_job_sync,
)
from wagtail_localize_smartling.signals import (
    individual_translation_imported,
    job_sync_failed,
    job_synced_to_smartling,
    translation_import_successful,
)
from wagtail_localize_smartling.sync import SyncJobException, sync_job

from testapp.factories import InfoPageFactory
from tests.factories import (
    JobFactory,
    OrderFactory,
    TranslationApproverGroupFactory,
    WagtailUserFactory,
)


pytestmark = [pytest.mark.django_db]


@pytest.fixture
def recorded_sync_failures():
    """Collect what job_sync_failed sends, and disconnect afterwards."""
    received = []

    def record(**kwargs):
        received.append(kwargs)

    job_sync_failed.connect(record)
    yield received
    job_sync_failed.disconnect(record)


def test_individual_translation_imported_is_connected_to_the_expected_handlers():
    assert len(individual_translation_imported.receivers) == 1
    assert individual_translation_imported.receivers[0][1] == create_landed_translation_task


def test_translation_import_successful_is_connected_to_the_expected_handlers():
    assert len(translation_import_successful.receivers) == 1
    assert translation_import_successful.receivers[0][1] == send_email_notification_upon_overall_translation_import


def test_job_synced_to_smartling_is_connected_to_the_expected_handlers():
    assert len(job_synced_to_smartling.receivers) == 1
    assert job_synced_to_smartling.receivers[0][1] == send_slack_notification_on_job_sync


def _mock_translation(mocker, *, language_code, language_name, edit_path):
    t = mocker.MagicMock(spec=Translation, name=f"mock-translation-{language_code}")
    t.target_locale.language_code = language_code
    t.target_locale.language_name = language_name
    t.get_target_instance_edit_url.return_value = edit_path
    return t


@override_settings(
    DEFAULT_FROM_EMAIL="from@example.com",
    WAGTAILADMIN_BASE_URL="https://cms.example.com",
)
def test_notify_of_imported_translations__happy_path(mocker):
    mock_logger_info = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.info")

    admin_1 = WagtailUserFactory(
        username="admin_1",
        email="admin_1@example.com",
        is_superuser=True,
    )
    user_1 = WagtailUserFactory(
        username="user_1",
        email="user_1@example.com",
        is_superuser=False,
    )
    submitter = WagtailUserFactory(
        username="submitter",
        email="submitter@example.com",
        is_superuser=False,
    )
    WagtailUserFactory(
        username="admin_2",
        email="admin_2@example.com",
        is_superuser=True,
    )

    ta_group = TranslationApproverGroupFactory()
    ta_group.user_set.add(admin_1)
    ta_group.user_set.add(user_1)

    mock_job = mocker.MagicMock(spec=Job)
    mock_job.name = "Test Job"
    mock_job.pk = 9876
    mock_job.user = submitter
    mock_job.user_id = submitter.pk
    mock_source = mocker.Mock(name="test-source")
    mock_job.translation_source.get_source_instance.return_value = mock_source

    mock_translation_fr = _mock_translation(
        mocker,
        language_code="fr",
        language_name="French",
        edit_path="/admin/pages/12/edit/",
    )
    mock_translation_fr_CA = _mock_translation(
        mocker,
        language_code="fr-CA",
        language_name="French (Canada)",
        edit_path="/admin/pages/13/edit/",
    )

    mock_send_mail = mocker.patch("wagtail_localize_smartling.signal_handlers.send_mail")

    translation_import_successful.send(
        sender=Job,
        instance=mock_job,
        translations_imported=[mock_translation_fr, mock_translation_fr_CA],
    )
    assert mock_send_mail.call_count == 1
    assert mock_send_mail.call_args[1]["subject"] == "New translations imported from Smartling"
    assert mock_send_mail.call_args[1]["from_email"] == "from@example.com"
    assert mock_send_mail.call_args[1]["recipient_list"] == [
        "admin_1@example.com",
        "user_1@example.com",
        "submitter@example.com",
    ]

    message = mock_send_mail.call_args[1]["message"]
    for expected_string in [
        "ACTION REQUIRED: Translations have been synced back from Smartling and need to be published.",
        "They are for Job 'Test Job'",
        "* French - https://cms.example.com/admin/pages/12/edit/",
        "* French (Canada) - https://cms.example.com/admin/pages/13/edit/",
    ]:
        assert expected_string in message
    assert mock_logger_info.call_args_list[0][0][0] == "Translation-imported notification sent to 3 users"


@override_settings(
    DEFAULT_FROM_EMAIL="from@example.com",
    WAGTAILADMIN_BASE_URL="https://cms.example.com",
)
def test_notify_of_imported_translations__submitter_already_in_group_dedupes(mocker):
    # If the Job submitter is also a Translation Approver, they should
    # only receive the email once.
    submitter = WagtailUserFactory(
        username="submitter",
        email="approver@example.com",
        is_superuser=False,
    )

    ta_group = TranslationApproverGroupFactory()
    ta_group.user_set.add(submitter)

    mock_job = mocker.MagicMock(spec=Job)
    mock_job.name = "Test Job"
    mock_job.user = submitter
    mock_job.user_id = submitter.pk
    mock_job.translation_source.get_source_instance.return_value = mocker.Mock(name="src")

    mock_translation = _mock_translation(
        mocker,
        language_code="fr",
        language_name="French",
        edit_path="/admin/pages/1/edit/",
    )

    mock_send_mail = mocker.patch("wagtail_localize_smartling.signal_handlers.send_mail")
    translation_import_successful.send(
        sender=Job,
        instance=mock_job,
        translations_imported=[mock_translation],
    )

    assert mock_send_mail.call_args[1]["recipient_list"] == ["approver@example.com"]


@override_settings(
    DEFAULT_FROM_EMAIL="from@example.com",
    WAGTAILADMIN_BASE_URL="https://cms.example.com",
)
def test_notify_of_imported_translations__submitter_only_when_group_missing(mocker, smartling_settings):
    # When the Translation Approver group doesn't exist, the submitter
    # alone should still receive the email — previously this branch
    # returned early.
    #
    # Note: a data migration creates the group on install, so we have to
    # explicitly delete it to exercise the missing-group path.
    from django.contrib.auth.models import Group

    Group.objects.filter(name=smartling_settings.TRANSLATION_APPROVER_GROUP_NAME).delete()

    mock_logger_warning = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.warning")

    submitter = WagtailUserFactory(
        username="submitter",
        email="submitter@example.com",
    )

    mock_job = mocker.MagicMock(spec=Job)
    mock_job.name = "Test Job"
    mock_job.user = submitter
    mock_job.user_id = submitter.pk
    mock_job.translation_source.get_source_instance.return_value = mocker.Mock(name="src")

    mock_translation = _mock_translation(
        mocker,
        language_code="fr",
        language_name="French",
        edit_path="/admin/pages/1/edit/",
    )

    mock_send_mail = mocker.patch("wagtail_localize_smartling.signal_handlers.send_mail")
    translation_import_successful.send(
        sender=Job,
        instance=mock_job,
        translations_imported=[mock_translation],
    )

    assert mock_send_mail.call_args[1]["recipient_list"] == ["submitter@example.com"]
    # The missing-group warning still fires.
    assert any(
        f"Could not find the {smartling_settings.TRANSLATION_APPROVER_GROUP_NAME}" in call.args[0]
        for call in mock_logger_warning.call_args_list
    )


@pytest.mark.parametrize(
    "translation_targets",
    (
        [
            {"locale_name": "French", "edit_url": "https://cms.example.com/admin/pages/1/edit/"},
            {"locale_name": "French (Canada)", "edit_url": "https://cms.example.com/admin/pages/2/edit/"},
            {"locale_name": "German", "edit_url": "https://cms.example.com/admin/pages/3/edit/"},
        ],
        [
            {"locale_name": "French", "edit_url": "https://cms.example.com/admin/pages/1/edit/"},
        ],
    ),
)
def test_notification_body_rendering(translation_targets):
    email_body = render_to_string(
        template_name="wagtail_localize_smartling/admin/email/notifications/translations_imported__body.txt",
        context={
            "job_name": "TEST JOB",
            "order_name": "ORDER NAME",
            "translation_targets": translation_targets,
        },
    )
    if len(translation_targets) == 1:
        assert "It is for Job 'TEST JOB' for 'ORDER NAME" in email_body
    else:
        assert "They are for Job 'TEST JOB' for 'ORDER NAME" in email_body

    for target in translation_targets:
        assert f"* {target['locale_name']} - {target['edit_url']}" in email_body


def test_notification_body_rendering__no_edit_url():
    # If we couldn't resolve a target's edit URL (deleted instance,
    # whatever), the locale name still appears but the dash + URL is
    # suppressed.
    email_body = render_to_string(
        template_name="wagtail_localize_smartling/admin/email/notifications/translations_imported__body.txt",
        context={
            "job_name": "TEST JOB",
            "order_name": "ORDER NAME",
            "translation_targets": [
                {"locale_name": "French", "edit_url": ""},
            ],
        },
    )
    assert "* French" in email_body
    assert "* French - " not in email_body


def test_notify_of_imported_translations__no_group_members_and_no_submitter(mocker, smartling_settings):
    # No approver group members + no submitter on the Job → nothing to send.
    mock_logger_warning = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.warning")
    TranslationApproverGroupFactory()  # Group exists but is empty.

    mock_job = mocker.MagicMock(spec=Job)
    mock_job.name = "Test Job"
    mock_job.pk = 9876
    mock_job.user = None
    mock_job.user_id = None
    mock_source = mocker.Mock(name="test-source")
    mock_job.translation_source.get_source_instance.return_value = mock_source

    mock_translation_fr = _mock_translation(
        mocker,
        language_code="fr",
        language_name="French",
        edit_path="/admin/pages/1/edit/",
    )

    mock_send_mail = mocker.patch("wagtail_localize_smartling.signal_handlers.send_mail")

    translation_import_successful.send(
        sender=Job,
        instance=mock_job,
        translations_imported=[mock_translation_fr],
    )
    assert mock_send_mail.call_count == 0
    assert any(
        f"no members of the {smartling_settings.TRANSLATION_APPROVER_GROUP_NAME} group in the system "
        "and no Job submitter email available" in call.args[0]
        for call in mock_logger_warning.call_args_list
    )


def test_create_landed_translation_task__task_created(
    mocker,
    smartling_settings,
):
    smartling_settings.ADD_APPROVAL_TASK_TO_DASHBOARD = True
    mock_create_from_source_and_translation = mocker.patch(
        "wagtail_localize_smartling.models.LandedTranslationTask.objects.create_from_source_and_translation"
    )

    mock_job = mocker.MagicMock(spec=Job)
    mock_translation = mocker.MagicMock(spec=Translation)
    mock_source_instance = mocker.Mock(name="test-source")
    mock_translation.source.get_source_instance.return_value = mock_source_instance

    create_landed_translation_task(
        sender=Job,
        instance=mock_job,
        translation=mock_translation,
    )

    mock_create_from_source_and_translation.assert_called_once_with(
        source_object=mock_source_instance,
        translated_locale=mock_translation.target_locale,
    )


def test_create_landed_translation_task__disabled_by_settings(
    mocker,
    smartling_settings,
):
    smartling_settings.ADD_APPROVAL_TASK_TO_DASHBOARD = False

    mock_logger_debug = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.debug")
    mock_create_from_source_and_translation = mocker.patch(
        "wagtail_localize_smartling.models.LandedTranslationTask.objects.create_from_source_and_translation"
    )

    mock_job = mocker.MagicMock(spec=Job)
    mock_translation = mocker.MagicMock(spec=Translation)

    create_landed_translation_task(sender=Job, instance=mock_job, translation=mock_translation)

    mock_logger_debug.assert_called_once_with("Creation of a landed-translation task is disabled by settings")
    assert not mock_create_from_source_and_translation.called


def test__close_translation_landed_task__happy_path(mocker):
    mock_task = mocker.MagicMock(spec=LandedTranslationTask)
    mock_task.complete = mocker.MagicMock()

    mock_tasks_filter = mocker.patch(
        "wagtail_localize_smartling.signal_handlers.LandedTranslationTask.objects.filter",
        return_value=[mock_task],
    )
    mock_instance = mocker.Mock()
    mock_instance.pk = 1234
    mock_content_type = mocker.patch(
        "wagtail_localize_smartling.signal_handlers.ContentType.objects.get_for_model",
        return_value=mocker.Mock(),
    )

    _close_translation_landed_task(mock_instance)

    mock_content_type.assert_called_once_with(mock_instance)
    mock_tasks_filter.assert_called_once_with(
        content_type=mock_content_type.return_value,
        object_id=1234,
    )
    mock_task.complete.assert_called_once()


def test__close_translation_landed_task__no_tasks_found(mocker):
    mock_tasks_filter = mocker.patch(
        "wagtail_localize_smartling.signal_handlers.LandedTranslationTask.objects.filter",
        return_value=[],
    )
    mock_instance = mocker.Mock()
    mock_instance.pk = 5432
    mock_content_type = mocker.patch(
        "wagtail_localize_smartling.signal_handlers.ContentType.objects.get_for_model",
        return_value=mocker.Mock(),
    )

    _close_translation_landed_task(mock_instance)

    mock_content_type.assert_called_once_with(mock_instance)
    mock_tasks_filter.assert_called_once_with(
        content_type=mock_content_type.return_value,
        object_id=5432,
    )


@pytest.mark.parametrize("fake_a_page", [True, False])
def test_close_translation_landed_task_on_page_published(fake_a_page, mocker):
    if fake_a_page:
        instance = Page()
    else:
        instance = User()

    mock_close_translation_landed_task = mocker.patch(
        "wagtail_localize_smartling.signal_handlers._close_translation_landed_task"
    )

    close_translation_landed_task_on_page_published(
        sender=Page,
        instance=instance,
    )

    if fake_a_page:
        mock_close_translation_landed_task.assert_called_once_with(instance)
    else:
        assert not mock_close_translation_landed_task.called


@pytest.mark.parametrize("is_a_snippet", [True, False])
def test_close_translation_landed_task_on_snippet_published(is_a_snippet, mocker):
    mock_instance = mocker.Mock()
    mock_close_translation_landed_task = mocker.patch(
        "wagtail_localize_smartling.signal_handlers._close_translation_landed_task"
    )
    mock_model_is_registered_as_snippet = mocker.patch(
        "wagtail_localize_smartling.signal_handlers._model_is_registered_as_snippet",
        return_value=is_a_snippet,
    )

    close_translation_landed_task_on_snippet_published(
        sender=mock_instance.__class__,
        instance=mock_instance,
    )

    mock_model_is_registered_as_snippet.assert_called_once_with(mock_instance.__class__)
    if is_a_snippet:
        mock_close_translation_landed_task.assert_called_once_with(mock_instance)
    else:
        assert not mock_close_translation_landed_task.called


def test_close_translation_landed_task_on_snippet_published__skips_when_raw(mocker):
    mock_instance = mocker.Mock()
    mock_close_translation_landed_task = mocker.patch(
        "wagtail_localize_smartling.signal_handlers._close_translation_landed_task"
    )
    mock_model_is_registered_as_snippet = mocker.patch(
        "wagtail_localize_smartling.signal_handlers._model_is_registered_as_snippet"
    )
    mock_logger_debug = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.debug")

    close_translation_landed_task_on_snippet_published(
        sender=mock_instance.__class__,
        instance=mock_instance,
        raw=True,
    )

    assert not mock_model_is_registered_as_snippet.called
    assert not mock_close_translation_landed_task.called
    mock_logger_debug.assert_called_once()


@pytest.mark.parametrize("is_a_snippet", [True, False])
def test_model_is_registered_as_snippet(is_a_snippet, mocker):
    model_1 = mocker.Mock("model_1")
    model_2 = mocker.Mock("model_2")
    model_3 = mocker.Mock("model_3")
    if is_a_snippet:
        get_snippet_models_retval = [model_1, model_2, model_3]
    else:
        get_snippet_models_retval = [model_1, model_3]

    mocker.patch(
        "wagtail_localize_smartling.signal_handlers.get_snippet_models",
        return_value=get_snippet_models_retval,
    )

    assert _model_is_registered_as_snippet(model_2) == is_a_snippet


def _job_of_two_pages(root_page, **kwargs):
    """A job carrying two pages, as an order's job does."""
    sources = [
        TranslationSource.get_or_create_from_instance(InfoPageFactory(parent=root_page, title=title))[0]
        for title in ("First page", "Second page, which has rather more words in its title")
    ]
    job = JobFactory(source_instance=sources[0].get_source_instance(), files=sources, synced=True, **kwargs)
    return job, sources


def test_the_approval_task_is_filed_against_the_page_that_landed(root_page, locales, smartling_settings):
    smartling_settings.ADD_APPROVAL_TASK_TO_DASHBOARD = True
    job, (_, second_source) = _job_of_two_pages(root_page)
    landed = job.translations.get(source=second_source, target_locale__language_code="fr")
    landed.save_target(publish=False)

    individual_translation_imported.send(sender=Job, instance=job, translation=landed)

    task = LandedTranslationTask.objects.get()
    assert task.object_id == landed.get_target_instance().pk
    assert task.relevant_locale == landed.target_locale


def test_the_slack_notification_counts_every_file(root_page, locales, smartling_settings, mocker):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = ""
    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_post.return_value.json.return_value = {"ok": True}
    job, sources = _job_of_two_pages(root_page)

    job_synced_to_smartling.send(sender=Job, instance=job)

    def words(*translation_sources):
        return sum(len(entry.msgid.split()) for source in translation_sources for entry in source.export_po())

    # Without this the whole-job count and the first file's count could coincide.
    assert words(*sources) > words(sources[0])
    assert f"Word count: {words(*sources)}" in mock_post.call_args[1]["json"]["text"]


def test_the_slack_notification_names_a_locale_the_files_share_once(root_page, locales, smartling_settings, mocker):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = ""
    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_post.return_value.json.return_value = {"ok": True}
    job, _ = _job_of_two_pages(root_page)

    job_synced_to_smartling.send(sender=Job, instance=job)

    assert "Locales (2): de, fr" in mock_post.call_args[1]["json"]["text"]


@override_settings(
    DEFAULT_FROM_EMAIL="from@example.com",
    WAGTAILADMIN_BASE_URL="https://cms.example.com",
)
def test_the_imported_email_names_the_order_rather_than_one_of_its_pages(root_page, locales, mocker):
    approver = WagtailUserFactory(username="approver", email="approver@example.com")
    TranslationApproverGroupFactory().user_set.add(approver)
    job, sources = _job_of_two_pages(root_page, order=OrderFactory(name="WNP 157"))
    mock_send_mail = mocker.patch("wagtail_localize_smartling.signal_handlers.send_mail")

    translation_import_successful.send(
        sender=Job,
        instance=job,
        translations_imported=[
            _mock_translation(mocker, language_code="fr", language_name="French", edit_path="/admin/pages/12/edit/")
        ],
    )

    message = mock_send_mail.call_args[1]["message"]
    assert "WNP 157" in message
    # The job carries both pages, so naming either one of them would be a lie.
    for source in sources:
        assert str(source.get_source_instance()) not in message


def _make_mock_job_for_slack(mocker):
    import polib

    mock_job = mocker.MagicMock(spec=Job)
    mock_job.name = "Test Job"
    mock_job.description = "A test job description"
    mock_job.project.name = "Mozilla L10n"

    po = polib.POFile()
    po.append(polib.POEntry(msgid="Hello world", msgstr=""))
    po.append(polib.POEntry(msgid="Goodbye", msgstr=""))
    mock_file = mocker.MagicMock(spec=JobFile)
    mock_file.translation_source.export_po.return_value = po
    mock_job.files.select_related.return_value = [mock_file]
    mock_job.translations.values_list.return_value = ["fr", "de"]

    return mock_job


def test_slack_notification__happy_path(mocker, smartling_settings):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = ""

    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_post.return_value.json.return_value = {"ok": True}

    mock_job = _make_mock_job_for_slack(mocker)

    job_synced_to_smartling.send(sender=Job, instance=mock_job)

    mock_post.assert_called_once()
    call_kwargs = mock_post.call_args
    assert call_kwargs[0][0] == "https://slack.com/api/chat.postMessage"
    assert call_kwargs[1]["headers"]["Authorization"] == "Bearer xoxb-test-token"
    assert call_kwargs[1]["json"]["channel"] == "C0123456789"
    text = call_kwargs[1]["json"]["text"]
    assert "Test Job" in text
    assert "Mozilla L10n" in text
    assert "A test job description" in text
    assert "3" in text  # word count: "Hello world" (2) + "Goodbye" (1) = 3
    assert "2" in text  # locale_count
    assert "fr" in text
    assert "de" in text


def test_slack_notification__not_configured(mocker, smartling_settings):
    smartling_settings.SLACK_BOT_TOKEN = ""
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = ""

    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_logger_debug = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.debug")

    mock_job = _make_mock_job_for_slack(mocker)
    job_synced_to_smartling.send(sender=Job, instance=mock_job)

    assert not mock_post.called
    mock_logger_debug.assert_called_once_with("Slack new-job notifications are not configured, skipping")


def test_slack_notification__custom_template(mocker, smartling_settings):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = (
        "{job_name} | {project_name} | {job_description} | {word_count} | {locale_count} | {locale_list}"
    )

    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_post.return_value.json.return_value = {"ok": True}

    mock_job = _make_mock_job_for_slack(mocker)
    job_synced_to_smartling.send(sender=Job, instance=mock_job)

    text = mock_post.call_args[1]["json"]["text"]
    assert text == "Test Job | Mozilla L10n | A test job description | 3 | 2 | de, fr"


def test_slack_notification__bad_template(mocker, smartling_settings):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = "{unknown_placeholder}"

    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_logger_exception = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.exception")

    mock_job = _make_mock_job_for_slack(mocker)
    # Should not raise even with a bad template
    job_synced_to_smartling.send(sender=Job, instance=mock_job)

    mock_post.assert_not_called()
    mock_logger_exception.assert_called_once()


def test_slack_notification__slack_api_error(mocker, smartling_settings):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = ""

    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_post.return_value.json.return_value = {"ok": False, "error": "channel_not_found"}
    mock_logger_error = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.error")

    mock_job = _make_mock_job_for_slack(mocker)
    # Should not raise
    job_synced_to_smartling.send(sender=Job, instance=mock_job)

    mock_logger_error.assert_called_once()
    assert "channel_not_found" in mock_logger_error.call_args[0][1]


def test_slack_notification__network_error(mocker, smartling_settings):
    smartling_settings.SLACK_BOT_TOKEN = "xoxb-test-token"  # noqa: S105
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID = "C0123456789"
    smartling_settings.SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE = ""

    mock_post = mocker.patch("wagtail_localize_smartling.signal_handlers.requests.post")
    mock_post.side_effect = requests.exceptions.ConnectionError("connection refused")
    mock_logger_exception = mocker.patch("wagtail_localize_smartling.signal_handlers.logger.exception")

    mock_job = _make_mock_job_for_slack(mocker)
    # Should not raise
    job_synced_to_smartling.send(sender=Job, instance=mock_job)

    mock_logger_exception.assert_called_once()
    assert "Test Job" in mock_logger_exception.call_args[0][1]


def test_job_sync_failed_is_sent_on_failure(root_page, smartling_project, responses, settings, recorded_sync_failures):
    project_id = settings.WAGTAIL_LOCALIZE_SMARTLING["PROJECT_ID"]
    responses.add(
        method="POST",
        url=f"https://api.smartling.com/jobs-api/v3/projects/{quote(project_id)}/jobs",
        body=json.dumps({"response": {"code": "VALIDATION_ERROR", "errors": [{"key": "name", "message": "dupe"}]}}),
        status=400,
    )
    job = JobFactory(source_instance=root_page, unsynced=True)

    with pytest.raises(SyncJobException):
        sync_job(job.pk)

    assert len(recorded_sync_failures) == 1
    assert recorded_sync_failures[0]["instance"] == job
    assert recorded_sync_failures[0]["permanent"] is True
    assert isinstance(recorded_sync_failures[0]["exception"], FailedResponse)


def test_job_sync_failed_stops_being_sent_once_the_failures_pass_the_limit(
    root_page, smartling_project, smartling_settings, recorded_sync_failures
):
    smartling_settings.SYNC_FAILURE_LIMIT = 1
    job = JobFactory(source_instance=root_page, synced=True)
    job.files.update(file_uri="job.po")

    for _ in range(3):
        with (
            patch(
                "wagtail_localize_smartling.sync.client.get_job_details",
                side_effect=TimeoutError("smartling unreachable"),
            ),
            pytest.raises(SyncJobException),
        ):
            sync_job(job.pk)

    assert len(recorded_sync_failures) == 1
    assert recorded_sync_failures[0]["permanent"] is False


def test_job_sync_failed_reports_the_attempt_that_blocks_a_job_as_permanent(
    root_page, smartling_project, smartling_settings, recorded_sync_failures
):
    smartling_settings.SYNC_FAILURE_LIMIT = 3
    job = JobFactory(source_instance=root_page, unsynced=True)

    for _ in range(3):
        with (
            patch(
                "wagtail_localize_smartling.sync.client.create_job",
                side_effect=TimeoutError("smartling unreachable"),
            ),
            pytest.raises(SyncJobException),
        ):
            sync_job(job.pk)

    job.refresh_from_db()
    assert job.sync_blocked is True
    assert [failure["permanent"] for failure in recorded_sync_failures] == [False, False, True]


def test_job_sync_failed_reports_a_rejected_poll_as_not_permanent(root_page, smartling_project, recorded_sync_failures):
    """A rejected poll stops nothing: the job's files are in Smartling and the next sweep polls it again."""
    job = JobFactory(source_instance=root_page, synced=True)
    job.files.update(file_uri="job.po")

    for _ in range(3):
        with (
            patch(
                "wagtail_localize_smartling.sync.client.get_job_details",
                side_effect=FailedResponse(code="VALIDATION_ERROR", errors=[], status_code=400),
            ),
            pytest.raises(SyncJobException),
        ):
            sync_job(job.pk)

    job.refresh_from_db()
    assert job.sync_blocked is False
    assert [failure["permanent"] for failure in recorded_sync_failures] == [False, False, False]


def test_job_sync_failed_announces_a_blocked_job_past_the_failure_limit(
    root_page, smartling_project, smartling_settings, recorded_sync_failures
):
    """Blocking is announced once and never again, so the failure limit must not be what silences it."""
    smartling_settings.SYNC_FAILURE_LIMIT = 10
    job = JobFactory(source_instance=root_page, unsynced=True)

    for _ in range(3):
        with (
            patch(
                "wagtail_localize_smartling.sync.client.create_job",
                side_effect=TimeoutError("smartling unreachable"),
            ),
            pytest.raises(SyncJobException),
        ):
            sync_job(job.pk)

    # An administrator lowers the limit to one this job has already passed.
    smartling_settings.SYNC_FAILURE_LIMIT = 2
    with (
        patch(
            "wagtail_localize_smartling.sync.client.create_job",
            side_effect=TimeoutError("smartling unreachable"),
        ),
        pytest.raises(SyncJobException),
    ):
        sync_job(job.pk)

    job.refresh_from_db()
    assert job.sync_blocked is True
    assert recorded_sync_failures[-1]["permanent"] is True


def test_job_sync_failed_announces_a_job_blocked_after_smartling_took_the_job(
    root_page, smartling_project, recorded_sync_failures
):
    """A rejected upload stops the push even though Smartling already holds the job, which keeps being polled."""
    job = JobFactory(source_instance=root_page, synced=True, files__pushed=False)

    with (
        patch(
            "wagtail_localize_smartling.sync.client.create_batch_for_job",
            side_effect=FailedResponse(code="VALIDATION_ERROR", errors=[], status_code=400),
        ),
        pytest.raises(SyncJobException),
    ):
        sync_job(job.pk)

    job.refresh_from_db()
    assert job.translation_job_uid != ""
    assert job.sync_blocked is True
    assert recorded_sync_failures[-1]["permanent"] is True


def test_job_sync_failed_is_not_sent_when_a_sync_succeeds(root_page, smartling_project, recorded_sync_failures):
    job = JobFactory(source_instance=root_page, synced=True)
    job.files.update(file_uri="job_1_ts_1.po")
    job_details = {
        "jobStatus": JobStatus.AWAITING_AUTHORIZATION,
        "description": "",
        "referenceNumber": "",
        "dueDate": None,
    }

    with patch("wagtail_localize_smartling.sync.client.get_job_details", return_value=job_details):
        sync_job(job.pk)

    assert recorded_sync_failures == []
