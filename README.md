# Wagtail Localize Smartling

[![License: MPL 2.0](https://img.shields.io/badge/License-MPL_2.0-brightgreen.svg)](https://opensource.org/licenses/MPL-2.0)
[![PyPI version](https://badge.fury.io/py/wagtail-localize-smartling.svg)](https://badge.fury.io/py/wagtail-localize-smartling)
[![CI](https://github.com/mozilla/wagtail-localize-smartling/actions/workflows/test.yml/badge.svg)](https://github.com/mozilla/wagtail-localize-smartling/actions/workflows/test.yml)

An extension for [Wagtail Localize](https://wagtail-localize.org/stable/) that
integrates with the Smartling translation platform.

## Links

- [Documentation](https://github.com/mozilla/wagtail-localize-smartling/blob/main/README.md)
- [Changelog](https://github.com/mozilla/wagtail-localize-smartling/blob/main/CHANGELOG.md)
- [Contributing](https://github.com/mozilla/wagtail-localize-smartling/blob/main/CONTRIBUTING.md)
- [Security](https://github.com/mozilla/wagtail-localize-smartling/security)
- [Smartling API documentation](https://api-reference.smartling.com/)

## Supported versions

- Python 3.11+
- Django 5.2+
- Wagtail 7.0+

## Installation

1. Install the package from PyPI:

    ```sh
    python -m pip install wagtail-localize-smartling
    ```

2. Add `"wagtail_localize_smartling"` to `INSTALLED_APPS` in your Django
    settings. Make sure it's before `"wagtail_localize"` and
    `"wagtail_localize.locales"`:

    ```python
    INSTALLED_APPS = [
        ...
        "wagtail_localize_smartling",
        "wagtail_localize",
        "wagtail_localize.locales",
        ...
    ]
    ```

3. Configure the plugin in your Django settings:

   ```python
    WAGTAIL_LOCALIZE_SMARTLING = {
        # Required settings (get these from "Account settings" > "API" in the Smartling dashboard)
        "PROJECT_ID": "<project_id>",
        "USER_IDENTIFIER": "<user_identifier>",
        "USER_SECRET": "<user_secret>",
        # Optional settings and their default values
        "REQUIRED": False,  # Set this to True to always send translations to Smartling
        # Whether the "Send to Smartling" checkbox on the submit /
        # update-translation forms is pre-ticked. If omitted, the default
        # is True unless the host project defines a truthy `settings.DEV`
        # flag, in which case it defaults to False to avoid accidental
        # dev → Smartling sync. Pre-ticking is performed client-side via
        # a small static JS file loaded on admin pages — it is CSP-safe
        # under `script-src 'self'` and does not require `'unsafe-inline'`.
        # If JavaScript is unavailable, the checkbox renders unticked.
        # Has no effect when REQUIRED is True (the checkbox is then
        # hidden entirely).
        "SEND_TO_SMARTLING_BY_DEFAULT": True,
        "ENVIRONMENT": "production",  # Set this to "staging" to use Smartling's staging API
        "API_TIMEOUT_SECONDS": 5.0,  # Timeout in seconds for requests to the Smartling API
        # How many times in a row a job's upload to Smartling may fail
        # before the job is blocked and stops being retried.
        "SYNC_FAILURE_LIMIT": 10,
    }
    ```

    ----

    If your project's locales do not match those in Smartling (e.g. `ro` in your
    project, `ro-RO` in Smartling), then you can provide a Wagtail locale ID to
    Smartling locale ID mapping via the `LOCALE_TO_SMARTLING_LOCALE` setting:

    ```python
    WAGTAIL_LOCALIZE_SMARTLING = {
        "LOCALE_TO_SMARTLING_LOCALE": {
            "ro": "ro-RO"
        }
    }
    ```

    ... or you can specify a callable or a dotted path to a callable in the
    `LOCALE_MAPPING_CALLBACK` setting:

    ```python
    def map_project_locale_to_smartling(locale: str) -> str:
        if locale == "ro":
            return "ro-RO"
        return locale


    WAGTAIL_LOCALIZE_SMARTLING = {
        # ...
        "LOCALE_MAPPING_CALLBACK": "settings.map_project_locale_to_smartling"
    }
    ```

    The callback receives a `WAGTAIL_CONTENT_LANGUAGES` locale code string and is
    expected to return a valid mapped locale ID (or the original locale ID).

    Note that by default, when syncing translations the project will attempt to
    reformat a mixed-case, Smartling-style language code (e.g. `zh-CN`) into a
    Django-style all-lowercase code (e.g. `zh-cn`). Depending on how language
    codes are set up in your project, this behaviour may not be appropriate. You
    can disable it by settings the `REFORMAT_LANGUAGE_CODES` setting to `False`
    (the default is `True`):

    ```python
    WAGTAIL_LOCALIZE_SMARTLING = {
        # ...
        "REFORMAT_LANGUAGE_CODES": False
    }

    ```

    ----

    If you need to customize the default Job description, you can specify a callable or a dotted path to a callable in
    the `JOB_DESCRIPTION_CALLBACK` setting:

    ```python
    from wagtail_localize_smartling.models import Job

    def enhance_job_description(description: str, job: Job) -> str:
        # note: the pages the job carries are job.files, each with a translation_source
        return description + " my text."
    ```

    The callback receives the default description string and the `Job`. It is expected to return a string.

    ----

    By default, the description of a Job created from an Order names the people
    who added pages to that Order, so that translators know who to ask about the
    content. Each is named by their full name, falling back to their username if
    they have no full name set. Because a username can be an email address, and
    because a Job's description is read by whoever works the Job in Smartling,
    you can leave these names out of the description:

    ```python
    WAGTAIL_LOCALIZE_SMARTLING = {
        # ...
        "INCLUDE_CONTRIBUTORS_IN_JOB_DESCRIPTION": False,
    }
    ```

    ----

    If you want to pass a [Visual Context](https://help.smartling.com/hc/en-us/articles/360057484273--Overview-of-Visual-Context)
    to Smartling after a Job is synced, you need to provide a way to get hold
    of the appropriate URL for the page to use context. You provide this via
    the `VISUAL_CONTEXT_CALLBACK` setting.

    If this callback is defined, it will be used to send the visual context to Smartling.
    This step happens just after the regular sync of a Job to Smartling and _only_ if
    the callback is defined.

    A Job may carry several pages, so the callback is called once per file of
    the Job and takes the Job and that file's `TranslationSource`. It must return:

    1. a URL for the page that shows the content of that file
    2. the HTML of that page.

    ```python

    from wagtail.models import Page
    from wagtail_localize.models import Job, TranslationSource
    from wagtail_localize_smartling.exceptions import IncapableVisualContextCallback

    def get_visual_context(job: Job, translation_source: TranslationSource) -> tuple[str, str]:

        # This assumes the page is live and visible. If the page is a
        # draft, you will need a some custom work to expose the draft
        # version of the page

        content_obj = translation_source.get_source_instance()

        # IMPORTANT: if your translatable objects include some where a visual
        # context is not available via a standalone, public URL (eg a Snippet,
        # rather than a Page), then your settings.VISUAL_CONTEXT_CALLBACK function
        # should raise IncapableVisualContextCallback with an explaination. Only
        # that file goes without a context; the rest of the Job still gets one.

        # Below, we check if the object is a Page, but depending on how your objects
        # are previewable, you could use isinstance(content_obj, PreviewableMixin)

        if not isinstance(content_obj, Page):
            raise IncapableVisualContextCallback(
                "Object was not visually previewable"
            )

        page_url = page.full_url

        html = # code to render that page instance

        return page_url, html

    ```

    Note that if the syncing of the visual context fails, this will break the
    overall sync to Smartling, leaving an inconsistent state:
    there'll be a Job created in Smartling that's awaiting approval, but Wagtail
    will still think the job needs to be created. This, in turn, will mean we get
    duplicate job errors on the retry. Therefore, it is essential you have log
    handling set up to catch the `ERROR`-level alert that will happen at this point.

    ----

    If your project has locales that should never be sent to Smartling — for
    example, locales like `en-CA` or `en-GB` that don't exist in Smartling, and
    use content from `en-US` — you can exclude them with the `EXCLUDE_LOCALES`
    setting. Translations targeting excluded locales will be filtered out before
    they enter the Smartling job pipeline, preventing API errors for locales
    that aren't configured as target languages in your Smartling project.

    ```python
    WAGTAIL_LOCALIZE_SMARTLING = {
        # ...
        "EXCLUDE_LOCALES": ["en-CA", "en-GB"],
    }
    ```

    The locale codes must match entries in your `WAGTAIL_CONTENT_LANGUAGES`
    setting. An error will be raised at startup if any codes are invalid.

    ----

    By default, when translations for completed Jobs are imported into Wagtail,
    the system will send notification emails to anyone in the `Translation approver`
    Group, and also add a task list of items to (re)publish. You can disable these via
    the settings:
    - `SEND_EMAIL_ON_TRANSLATION_IMPORT`
    and
    - `ADD_APPROVAL_TASK_TO_DASHBOARD`
    respectively.

    The name of the `Translation approver` group is also a setting:
    `TRANSLATION_APPROVER_GROUP_NAME`, but be careful about changing
    this after the first deployment, as a data migration bootstraps the Group.

    You can also control how many tasks are shown on the dashboard
    via the `MAX_APPROVAL_TASKS_ON_DASHBOARD` setting, and how many orders the
    Smartling orders panel shows in each of its groups via
    `MAX_ORDERS_ON_DASHBOARD`.

    ----

    Optionally, you can have a Slack notification sent to a channel whenever a new
    Job is synced to Smartling and is awaiting authorization. Configure a
    [Slack Bot Token](https://api.slack.com/authentication/token-types#bot) with the
    `chat:write` scope and a target channel ID via the settings:

    ```python
    WAGTAIL_LOCALIZE_SMARTLING = {
        # ...
        "SLACK_BOT_TOKEN": os.getenv("SLACK_BOT_TOKEN", ""),
        "SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID": os.getenv("SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID", ""),
        # Optional: override the default message. Supports {job_name}, {job_description},
        # {project_name}, {word_count}, {locale_count}, and {locale_list} placeholders.
        "SLACK_NEW_JOB_NOTIFICATION_MESSAGE_TEMPLATE": "",
    }
    ```

    If either `SLACK_BOT_TOKEN` or `SLACK_NEW_JOB_NOTIFICATION_CHANNEL_ID` is empty,
    no notification will be sent.

4. Run migrations:

    ```sh
    ./manage.py migrate
    ```

## Setup

### Smartling project setup

For the plugin to work with a Smartling project, the Django/Wagtail internationalization- and localization-related settings must be compatible with the project's language settings:

- Only Wagtail content authored in the same language as the Smartling project's source language can be translated.
- Ideally, the language tags in [`WAGTAIL_CONTENT_LANGUAGES`](https://docs.wagtail.org/en/stable/reference/settings.html#wagtail-content-languages) should be the exact, case-insensitive matches for the Smartling projects target locales. For example, if your Smartling project targets `fr-FR`, then you must have `"fr-fr"` in your `WAGTAIL_CONTENT_LANGUAGES`, not just `"fr"`.
  However, if that is not possible, use the `LOCALE_TO_SMARTLING_LOCALE` or `LOCALE_MAPPING_CALLBACK` settings to map your Wagtail language codes to the Smartling language codes.

### Synchronization

The plugin provides a `sync_smartling` management command that:

- Creates jobs in Smartling for new content that's awaiting translation
- Checks the status of pending translation jobs
- Downloads and applies translations for completed jobs

This command should be set to run periodically via `cron` or similiar:

```sh
./manage.py sync_smartling
```

We recommend running this regularly, around once every 10 minutes.

### Callbacks

As well as the `sync_smartling` management command, the plugin sets the `callbackUrl` field on the Smartling jobs it creates to the URL of webhook handler view. This handler will proactively download and apply translations from completed jobs without waiting for the next `sync_smartling` run. This URL is based on the `WAGTAILADMIN_BASE_URL` setting, so it's important that's set and accessible from the internet.

> [!WARNING]
> Callbacks should not be relied on as the only method for downloading translations. Always make sure the `sync_smartling` command is run regularly to ensure your translations are up-to-date.

### Permissions

The `Order` model groups jobs together. Grant these to whoever decides what
goes to Smartling and when:

- `wagtail_localize_smartling.view_order` — read the order listing and see what
  each order holds.
- `wagtail_localize_smartling.change_order` — edit an order and send it to
  Smartling. An order that has already been sent can no longer be changed.
- `wagtail_localize_smartling.delete_order` — discard an order that has not
  been sent.

Django also creates `wagtail_localize_smartling.add_order`, but granting it
does nothing: an order is opened by the first page that joins it, from that
page's own submit-for-translation form.

## Usage

### Submitting new content for translation

Wagtail's "Translate" buttons lead to wagtail-localize's submit form, where
this library asks how the content should reach Smartling:

- **Send now as its own job** — it goes to Smartling immediately, in a job of
  its own. This is the default.
- **Start a new order…** — it is held in a new order, under a name you give.
  Nothing reaches Smartling until someone sends the order.
- **Add to an open order…** — it joins an order someone has already opened.

An order holds pages until they are sent together, which keeps related content
in one job and lets someone review the batch first. A page submitted together
with its subtree has to go into an order, since sending it now would make a
separate job for every page beneath it.

Orders are listed under "Smartling orders" in the admin menu. Open one to see
what it holds, set its due date and notes, and send it.

### Wagtail dashboard
The Wagtail dashboard now also shows a panel for anyone with `view_order`.
It lists:

- **Open orders** — not sent yet. They link to the order's edit screen, or to
  its read-only screen for someone without `change_order`.
- **Needs sending again** — the last send stopped before Smartling had
  everything, and nothing retries it. Only a person can act on these.
- **Stuck, still retrying** — the last sync did not finish, but the next sweep
  will try again, so these may clear on their own.

A send that failed once Smartling had the job keeps a healthy status in the
order listing and on the order's own screen, so for those orders the panel is
the only place the failure is reported.

The panel is hidden entirely when all three groups are empty, and shows at most
`MAX_ORDERS_ON_DASHBOARD` orders in each.

### Updating translations
<!-- TODO -->

### Locking content that is being translated

While a page's content is sitting at Smartling awaiting translation, editing it
in Wagtail creates a mismatch: the text that comes back from Smartling is a
translation of what was sent, not of what the page says now, and the edits made
in the meantime are overwritten when the translation is imported.

To guard against that, mix `PendingTranslationLockMixin` into your page model.
It must come *before* the Wagtail model class, so that its `get_lock()` is
reached first:

```python
from wagtail.models import Page
from wagtail_localize_smartling.locks import PendingTranslationLockMixin


class InfoPage(PendingTranslationLockMixin, Page):
    ...
```

The page is then locked in the Wagtail admin for as long as it has a Smartling
job that is unsynced or pending (`DRAFT`, `AWAITING_AUTHORIZATION` or
`IN_PROGRESS`) and whose translations have not yet been imported.

#### Choosing who can bypass the lock

By default, only superusers can edit a page while its translation is in
progress. Override `can_bypass_pending_translation_lock()` on your model to
change that:

```python
class InfoPage(PendingTranslationLockMixin, Page):
    def can_bypass_pending_translation_lock(self, user):
        return user.is_superuser or user.groups.filter(name="Translation approver").exists()
```

Users who can bypass the lock still see a warning banner.

#### Styling the message

The lock's message is wrapped in a `smartling-pending-translation-lock` CSS
class, so projects can style it independently of Wagtail's other lock messages.

#### Bulk actions

A lock is only visible on the *specific* page instance. Wagtail's bulk actions
load plain `Page` objects, so a lock that a mixin adds to your page model is
never reached: without the action this package registers, an editor who is
refused in the page editor could still unpublish the page from a listing.

This package therefore re-registers Wagtail's **Unpublish** bulk action for
pages. The permission check then sees the Smartling restriction on the
confirmation screen as well as on submit, and the screen says that Smartling is
the reason, rather than only "You don't have permission to unpublish this page".

If your project registers its own Unpublish bulk action for pages, compose
`PendingTranslationBulkActionMixin` onto it (or subclass
`PendingTranslationUnpublishBulkAction`) **and register it with an `order`
greater than 100**:

```python
from wagtail import hooks
from wagtail.admin.views.pages.bulk_actions.unpublish import UnpublishBulkAction
from wagtail_localize_smartling.bulk_actions import PendingTranslationBulkActionMixin


class MyUnpublishBulkAction(PendingTranslationBulkActionMixin, UnpublishBulkAction):
    ...


hooks.register("register_bulk_action", MyUnpublishBulkAction, order=200)
```

Subclassing on its own is not enough. The registry keys on the action type and
keeps the last hook it is given, hooks are sorted by `order`, and this package
registers at order 100.


Only Wagtail's **Unpublish** bulk action consults any lock, so the others
(publish, delete, move) are untouched here, as they are in the page editor.
Elsewhere — in your own views, management commands, or another package — code
holding plain `Page` objects should ask
`is_blocked_by_pending_translation(page, user)` rather than `page.get_lock()`,
for the same reason: the lock is only visible on the specific instance.

#### Querying the state directly

Three helpers are available if you need information about the locks:

```python
from wagtail_localize_smartling.locks import (
    get_in_flight_locales_for_instance,
    is_blocked_by_pending_translation,
    is_in_flight_target,
)

get_in_flight_locales_for_instance(page)  # Locales this page is being translated into
is_in_flight_target(page)  # Is this page the target of a translation still at Smartling?
is_blocked_by_pending_translation(page, user)  # Is Smartling what stops this user changing it?
```

`is_blocked_by_pending_translation()` is the one to use on objects you did not
load as a specific page. Given a plain `Page`, it answers properly — resolving
the specific instance itself — which is what `page.get_lock()` cannot do. Given
a page whose model does not use `PendingTranslationLockMixin`, or something
that is not a page at all, including a translatable snippet, which this lock
does not cover, it answers `False` rather than raising. It reports only the
Smartling restriction, never Wagtail's own locks, so the two can be told apart.

A `user` of `None` — Wagtail's own "no permission check" idiom, as in
`BulkAction.execute_action(objects, user=None)` — is answered as blocked, since
no bypass can be established for a user who is not there. Pass the acting user
to get a real answer.

A page using `PendingTranslationLockMixin` also answers
`page.get_pending_translation_lock()`, which gives the Smartling restriction on
its own, without Wagtail's locks folded in as `get_lock()` does. It is the
method to reach for when composing `PendingTranslationBulkActionMixin` into
your own bulk action. Note that it is only defined on the specific page class:
call it on `page.specific_deferred`, not on a plain `Page`.

#### Query cost in page listings

The lock is worked out per page object, so it costs one extra database query per
live page in a listing. Wagtail asks every live row in the page explorer whether
it is locked, to decide whether to offer the "Unpublish" button, and each of
those checks runs the lock's query.

## How it works
<!-- TODO -->

### Submitting for translation

This library subclasses and serves wagtail-localize's submit-for-translation
views for pages and snippets, under wagtail-localize's own URL names, so that
the confirmation messages are more accurate to what this library does.
If your project redefines those wagtail-localize views, subclass
`SmartlingSubmitTranslationMixin` from `wagtail_localize_smartling.views` to
combine the two.

## Workflow

<!-- TODO make sure this is fleshed out properly -->

### Submitting pages for Smartling translation

```mermaid
flowchart LR

    submitPageForTranslation["Page submitted for translation in Wagtail"]
    submitToSmartling{"
        User choses to submit
        translation job to Smartling?
    "}
    enterSmartlingJobConfig["User enters Smartling job config"]
    pendingSmartlingJobCreated["A pending Smartling job is created in Wagtail"]
    wagtailSyncedTranslationEditView["
        User is redirected to Wagtail's
        synced translation edit view
    "]

    submitPageForTranslation-->submitToSmartling
    submitToSmartling-->|Yes|enterSmartlingJobConfig
    enterSmartlingJobConfig-->pendingSmartlingJobCreated
    pendingSmartlingJobCreated-->wagtailSyncedTranslationEditView
    submitToSmartling-->|No|wagtailSyncedTranslationEditView
```

### Smartling sync

`django-admin sync_smartling`, the below flowchart describes the logic run for each job

```mermaid
flowchart LR

    jobSentToSmartling{"Has the job been
    sent to Smartling yet?"}
    sendJobToSmartling["Send job to Smartling"]
    jobFinished{"Is the job finalised?"}
    updateJobFromSmartling["Update job from Smartling"]
    fin["End"]

    jobSentToSmartling-->|Yes|jobFinished
    jobSentToSmartling-->|No|sendJobToSmartling
    sendJobToSmartling-->fin
    jobFinished-->|Yes|fin
    jobFinished-->|No|updateJobFromSmartling


```

## Signals

This app provides the following Signals.

`wagtail_localize.signals.individual_translation_imported` is sent each time a translation for a single locale (and for a single content object) is imported from Smartling.

Signal kwargs:

- `sender`: The `wagtail_localize_smartling.models.Job` class
- `instance`: The `Job` instance for which translation are being imported
- `translation`: The `wagtail_localize.models.Translation` instance the translations are being imported to.
  Use `translation.get_target_instance()` to get the model instance that the translation is for (e.g. a page or snippet)

`wagtail_localize.signals.translation_import_successful` is sent when all of the translations for a Job have been imported without issue.

Signal kwargs:

- `sender`: The `wagtail_localize_smartling.models.Job` class
- `instance`: The `Job` instance for which translation are being imported
- `translations_imported`: A list of `wagtail_localize.models.Translation` instances that were imported to for the entire Job.

`wagtail_localize_smartling.signals.job_sync_failed` is sent when an attempt to sync a Job to Smartling raised, after the failure has been recorded on the Job.

Signal kwargs:

- `sender`: The `wagtail_localize_smartling.models.Job` class
- `instance`: The `Job` instance whose sync failed
- `exception`: The exception that was raised
- `permanent`: `True` on the attempt that stopped the Job's upload being retried, whether Smartling rejected the upload or it ran out of retries, and `False` otherwise. A Job is sent `True` at most once.

Note: this signal fires on every failed attempt. Only an upload sets `permanent`.
If a receiver only needs to act on permanent failures, it can check the value of `permanent`:

```python
from django.dispatch import receiver
from wagtail_localize_smartling.signals import job_sync_failed


@receiver(job_sync_failed)
def report_sync_failure(sender, instance, exception, permanent, **kwargs):
    if permanent:
        sentry_sdk.capture_exception(exception)
```

## Cutting a new release

1. Bump the version in <https://github.com/mozilla/wagtail-localize-smartling/blob/main/src/wagtail_localize_smartling/__init__.py>
2. Update CHANGELOG.md
3. Commit and land the changes in main (via a PR, or committing to main if you're _sure_ this won't cause clashes)
4. Tag the release as `vX.Y.Z` on `main` – or make a tag via the GH UI in Step 6. (Remember to push up the new tag if you made it locally, with `git push --tags`)
5. Add a new Release via <https://github.com/mozilla/wagtail-localize-smartling/releases>
6. Select (or create) the new tag, add the title and description
7. Ensure the new Release is marked as latest (see checkboxes below the Release description)
8. Publish the new Release within GitHub - automation will take of the rest and push it up to PyPI
