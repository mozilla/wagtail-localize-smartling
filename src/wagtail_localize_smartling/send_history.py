"""One row per Smartling job an order has created."""

import dataclasses

from typing import TYPE_CHECKING

from django.db.models import Count
from django.urls import reverse
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from .api.types import JobStatus
from .constants import UNTRANSLATED_STATUSES
from .models import Job
from .permissions import user_may_resubmit
from .utils import format_smartling_job_url


if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser

    from .models import Order


@dataclasses.dataclass
class SendRow:
    job: "Job"
    file_count: int
    locale_count: int
    reader: "AbstractBaseUser | AnonymousUser"

    @property
    def push_is_blocked(self) -> bool:
        """Whether this send gave up with pages still to go to Smartling."""
        return self.job.sync_blocked and self.job.push_is_incomplete

    @property
    def status_label(self) -> str | Promise:
        # A cancelled job is named for the cancelling, in the order the order's
        # own badge reads these, so that the two cannot disagree about one job.
        if self.job.status in UNTRANSLATED_STATUSES:
            return self.job.get_status_display()
        if self.push_is_blocked:
            return _("Submission failed")
        if self.job.status == JobStatus.UNSYNCED:
            # The stored value is "Unsynced", which names the field rather than
            # telling the editor where the pages have got to.
            return _("Not yet sent to Smartling")
        return self.job.get_status_display()

    @property
    def error_message(self) -> str:
        return self.job.last_sync_error if self.push_is_blocked else ""

    @property
    def failed_at(self):
        """When the send gave up, which is the only timestamp such a send has."""
        return self.job.last_sync_error_at if self.push_is_blocked else None

    @property
    def smartling_url(self) -> str:
        return format_smartling_job_url(self.job)

    @property
    def reader_may_resubmit(self) -> bool:
        """Whether this row's reader can still have these translations under a new job."""
        # Asked per row rather than once for the list: Django caches a user's
        # permissions on the instance, so every row after the first requires no
        # extra database queries.
        return user_may_resubmit(self.reader) and self.job.can_be_sent_again

    @property
    def resubmit_url(self) -> str:
        if not self.reader_may_resubmit:
            return ""
        return reverse("wagtail_localize_smartling_retry_job", args=(self.job.pk,))


def build_send_history(order: "Order", reader) -> list[SendRow]:
    """Every send of this order, newest first, offering `reader` a resubmit only where permitted."""
    jobs = list(
        order.jobs.select_related("project", "user")
        # A failed send reads its files, to say whether it got everything it
        # was carrying to Smartling.
        .prefetch_related(*Job.RESUBMIT_SCOPE_PREFETCH)
        .annotate(
            # distinct, because the joins multiply each other's rows. The
            # locales are counted across the whole send.
            file_count=Count("files", distinct=True),
            locale_count=Count("job_translations__translation__target_locale", distinct=True),
        )
        # By pk, not Job.Meta.ordering, which puts a job that never reached
        # Smartling ahead of the one that replaced it.
        .order_by("pk")
    )
    rows = [
        SendRow(
            job=job,
            file_count=job.file_count,  # pyright: ignore[reportAttributeAccessIssue]
            locale_count=job.locale_count,  # pyright: ignore[reportAttributeAccessIssue]
            reader=reader,
        )
        for job in jobs
    ]
    rows.reverse()
    return rows
