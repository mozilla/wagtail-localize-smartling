import hashlib

from typing import TYPE_CHECKING, cast
from urllib.parse import quote, urljoin, urlparse

from django.conf import settings
from django.urls import reverse
from django.utils.module_loading import import_string
from wagtail.coreutils import (
    get_content_languages,
    get_supported_content_language_variant,
)
from wagtail.models import Locale
from wagtail_localize.models import LocaleSynchronization
from wagtail_localize.tasks import ImmediateBackend

from .api.types import JobStatus
from .settings import settings as smartling_settings


if TYPE_CHECKING:
    from polib import POFile

    from .models import Job, Project


# Room kept back for the "-2", "-3"… a resend appends to the job name it
# resends, because an order is named days before anyone knows it will be
# resent. The hundredth send of one order outgrows what this reserves.
LONGEST_RESEND_SUFFIX_LENGTH = len("-99")


def subtree_pages_arrive_later() -> bool:
    """Whether a subtree is walked by a background worker, rather than inside the request that asked for it."""
    jobs_setting = getattr(settings, "WAGTAILLOCALIZE_JOBS", {"BACKEND": "wagtail_localize.tasks.ImmediateBackend"})
    return not issubclass(import_string(jobs_setting["BACKEND"]), ImmediateBackend)


def format_smartling_locale_id(locale_id: str) -> str:
    """
    Format a locale ID for the Smartling API. Wagtail/Django use lower case
    (e.g. "en-us") whereas Smartling uses lower case for the language code and
    upper case for the region, if any (e.g. "en-US").

    Also, this applies any mapping defined by the LOCALE_MAPPING_CALLBACK or
    LOCALE_TO_SMARTLING_LOCALE settings.
    """
    # Apply any mapping defined in settings
    locale_id = smartling_settings.LOCALE_TO_SMARTLING_LOCALE.get(locale_id, locale_id)

    # Reformat to match Smartling's format/casing
    original_parts = locale_id.split("-")
    if len(original_parts) == 1:
        return original_parts[0].lower()
    elif len(original_parts) == 2:
        return f"{original_parts[0].lower()}-{original_parts[1].upper()}"

    raise ValueError("Invalid locale ID")


def format_wagtail_locale_id(locale_id: str) -> str:
    """
    The opposite of format_smartling_locale_id.

    Returns everything lower case unless the REFORMAT_LANGUAGE_CODES setting is
    False.
    """
    # Apply any mapping defined in settings
    locale_id = smartling_settings.SMARTLING_LOCALE_TO_LOCALE.get(locale_id, locale_id)

    if not smartling_settings.REFORMAT_LANGUAGE_CODES:
        return locale_id

    return locale_id.lower()


def get_prefixed_job_name(name: str) -> str:
    """The name Smartling is given for a job created from a name of this one."""
    prefix = smartling_settings.JOB_NAME_PREFIX
    return f"{prefix} {name}" if prefix else name


def has_job_name_prefix(job_name: str) -> bool:
    """Whether a job name carries JOB_NAME_PREFIX. True when none is configured."""
    prefix = smartling_settings.JOB_NAME_PREFIX
    return not prefix or job_name.startswith(f"{prefix} ")


def get_name_without_job_prefix(job_name: str) -> str:
    """The job name with JOB_NAME_PREFIX stripped, or unchanged when it carries none."""
    prefix = smartling_settings.JOB_NAME_PREFIX
    if prefix and job_name.startswith(f"{prefix} "):
        return job_name[len(prefix) + 1 :]
    return job_name


def get_max_job_name_length() -> int:
    """The longest job name Smartling accepts, as the field that stores one records it."""
    # Imported here because models.py imports this module.
    from .models import Job

    return cast(int, Job._meta.get_field("name").max_length)  # pyright: ignore[reportAttributeAccessIssue]


def get_max_order_name_length() -> int:
    """
    How long an order's name may be before the job name built from it outgrows
    the longest name Smartling accepts.

    Zero or less means the configured prefix leaves room for no name at all.
    """
    prefix_length = len(get_prefixed_job_name(""))
    return get_max_job_name_length() - prefix_length - LONGEST_RESEND_SUFFIX_LENGTH


def _get_smartling_dashboard_base_url() -> str:
    if smartling_settings.ENVIRONMENT == "staging":
        return "https://dashboard.stg.smartling.net"
    return "https://dashboard.smartling.com"


def format_smartling_project_url(project: "Project") -> str:
    pid = quote(project.project_id)
    return urljoin(
        _get_smartling_dashboard_base_url(),
        f"/app/projects/{pid}",
    )


def format_smartling_job_url(job: "Job") -> str:
    if job.status in (JobStatus.UNSYNCED, JobStatus.DELETED):
        # Can't generate a link for a job that doesn't exist in Smartling
        return ""

    pid = quote(job.project.project_id)
    jid = quote(job.translation_job_uid)
    return urljoin(
        _get_smartling_dashboard_base_url(),
        f"/app/projects/{pid}/account-jobs/{pid}:{jid}",
    )


# TODO test
def get_wagtail_source_locale(project: "Project") -> Locale | None:
    """
    Returns the Wagtail Locale that is compatible with the Smartling project's
    source locale if one exists, None otherwise.

    The Smartling source locale is compatible if a matching Locale exists in the
    database and that locale isn't syncing from any other Locale.
    """
    from .models import Project

    project = Project.get_current()

    # TODO factor in LANGUAGE_CODE

    try:
        locale = Locale.objects.get_for_language(project.source_locale_id)  # pyright: ignore[reportAttributeAccessIssue]
    except Locale.DoesNotExist:
        return None

    if LocaleSynchronization.objects.filter(locale=locale).exists():
        return None

    return locale


def suggest_source_locale(project: "Project") -> tuple[str, str] | None:
    """
    Return a tuple of language code and label for a suggested Locale from
    WAGTAIL_CONTENT_LANGUAGES that would match the Smartling project's source
    locale. The Locale doesn't have to exist, it just needs to be creatable. If
    no compatible locale is found, return None.
    """
    from .models import Project

    project = Project.get_current()
    try:
        language_code = get_supported_content_language_variant(project.source_locale_id)
    except LookupError:
        return None

    content_languages = get_content_languages()
    return (language_code, content_languages[language_code])


def compute_content_hash(pofile: "POFile") -> str:
    """
    Generates a hash from a generated PO file. We use this to reliably
    check the translation source content before creating a Smartling Job
    """
    strings = []
    for entry in pofile:
        strings.append(f"{entry.msgctxt}: {entry.msgid}")

    return hashlib.sha256("".join(strings).encode()).hexdigest()


def get_filename_for_visual_context(url: str, max_length: int = 256) -> str:
    """
    Turn the given url into a long sluglike HTML filename, based
    on the hostname and the path
    """
    if not url:
        return url

    _parsed = urlparse(url)

    _hostname = _parsed.hostname or ""
    _path = _parsed.path or ""

    head = "-".join(_hostname.split(".")).rstrip("-").lower()
    tail = "-".join(_path.split("/")).rstrip("-").lower()
    body = f"{head}{tail}"[: max_length - 5]

    return f"{body}.html"


def get_snippet_admin_url(snippet):
    # Crude, but simple and effective
    app_label = snippet._meta.app_label
    model_name = snippet._meta.model_name
    admin_root_path = reverse("wagtailadmin_home")

    return f"{admin_root_path}snippets/{app_label}/{model_name}/edit/{snippet.pk}/"
