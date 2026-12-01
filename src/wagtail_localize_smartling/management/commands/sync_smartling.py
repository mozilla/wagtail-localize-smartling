import logging

from django.core.management import BaseCommand
from django.db.models import Exists, OuterRef

from wagtail_localize_smartling.constants import FINAL_STATUSES
from wagtail_localize_smartling.models import Job, JobFile, Project
from wagtail_localize_smartling.sync import SyncJobException, sync_job


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    """
    Management command intended to be run on a schedule (e.g. every 10 minutes) that:
    - Picks up any pending translation jobs that need to be sent to Smartling
    - Checks the status of any unfinalised jobs and updates them as appropriate
    - Applies any new translations
    """

    def handle(self, *args, **kwargs) -> None:
        project = Project.get_current()
        job_holds_a_sent_file = JobFile.objects.filter(job=OuterRef("pk")).exclude(file_uri="")

        for job_id in (
            Job.objects.exclude(project=project, status__in=FINAL_STATUSES)
            # Exclude blocked jobs with nothing at Smartling, since no one
            # there is working on them and no later sweep can change that.
            .alias(holds_a_sent_file=Exists(job_holds_a_sent_file))
            .exclude(sync_blocked=True, holds_a_sent_file=False)
            .values_list("pk", flat=True)
        ):
            try:
                sync_job(job_id)
            except SyncJobException:
                logger.exception("Error syncing job with ID %s", job_id)
            except Exception:
                logger.exception("Unexpected error syncing job with ID %s", job_id)
