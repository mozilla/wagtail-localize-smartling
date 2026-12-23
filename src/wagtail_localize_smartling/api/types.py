from datetime import datetime
from typing import Any, Literal, TypedDict

from django.db import models
from django.utils.translation import gettext_lazy as _


class _SmartlingAPIErrorDictBase(TypedDict):
    key: str
    message: str


class SmartlingAPIErrorDict(_SmartlingAPIErrorDictBase, total=False):
    details: Any


class AuthenticateResponseData(TypedDict):
    accessToken: str
    expiresIn: int
    refreshExpiresIn: int
    refreshToken: str
    tokenType: Literal["Bearer"]


class RefreshAccessTokenResponseData(AuthenticateResponseData):
    pass


class TargetLocaleData(TypedDict):
    description: str
    enabled: bool
    localeId: str


class GetProjectDetailsResponseData(TypedDict):
    accountUid: str
    archived: bool
    projectId: str
    projectName: str
    projectTypeCode: str
    sourceLocaleDescription: str
    sourceLocaleId: str
    targetLocales: list[TargetLocaleData]


class ListJobsItem(TypedDict):
    jobName: str


class ListJobsResponseData(TypedDict):
    items: list[ListJobsItem]


class JobStatus(models.TextChoices):
    UNSYNCED = ("UNSYNCED", _("Unsynced"))
    DRAFT = ("DRAFT", _("Draft"))
    AWAITING_AUTHORIZATION = ("AWAITING_AUTHORIZATION", _("Awaiting authorization"))
    IN_PROGRESS = ("IN_PROGRESS", _("In progress"))
    COMPLETED = ("COMPLETED", _("Completed"))
    CANCELLED = ("CANCELLED", _("Cancelled"))
    CLOSED = ("CLOSED", _("Closed"))
    DELETED = ("DELETED", _("Deleted"))


class UploadFileResponseData(TypedDict):
    overWritten: bool
    stringCount: int
    wordCount: int


class IssuesCountData(TypedDict):
    sourceIssuesCount: int
    translationIssuesCount: int


class CreateJobResponseData(TypedDict):
    callbackMethod: str | None
    callbackUrl: str | None
    createdByUserUid: str
    createdDate: datetime
    description: str
    dueDate: datetime | None
    firstCompletedDate: datetime | None
    firstAuthorizedDate: datetime | None
    jobName: str
    jobNumber: str | None
    jobStatus: JobStatus
    lastCompletedDate: datetime | None
    lastAuthorizedDate: datetime | None
    modifiedByUserUid: str | None
    modifiedDate: datetime
    targetLocaleIds: list[str]
    translationJobUid: str
    referenceNumber: str | None
    issues: IssuesCountData | None


class SourceFileData(TypedDict):
    name: str
    uri: str
    fileUid: str


class GetJobDetailsResponseData(CreateJobResponseData):
    priority: int | None
    sourceFiles: list[SourceFileData]


class AddVisualContextToJobResponseData(TypedDict):
    processUid: str


class CreateBatchForJobResponseData(TypedDict):
    batchUid: str


class UploadFileToBatchResponseData(TypedDict):
    pass


class BatchItemData(TypedDict):
    fileUri: str
    # Any string (rather than a Literal), so that a status Smartling adds later
    # is waited for rather than failing the sync that read it. Smartling
    # documents UPLOADING, UPLOADED, PROCESSING, COMPLETED, FAILED and CANCELED.
    status: str
    # Documented as a JSON string and empty for a file Smartling accepted, but
    # sent as a list of key/message pairs too. A rejected file's errors reach
    # the blocked job's last_sync_error, which the order's page shows.
    errors: Any


class GetBatchStatusResponseData(TypedDict):
    # Any string (rather than a Literal), so that a status Smartling adds later
    # is treated as a batch that still takes files rather than failing the sync
    # that read it. Smartling documents DRAFT, ADDING_FILES, EXECUTING and COMPLETED.
    status: str
    files: list[BatchItemData]
    # When the batch last changed. None when Smartling sends null or no date at all.
    updatedDate: datetime | None


class FileStatusResponseData(TypedDict):
    """Response data from GET /files-api/v2/projects/{projectId}/locales/{localeId}/file/status"""

    fileUri: str
    totalStringCount: int
    totalWordCount: int
    authorizedStringCount: int
    authorizedWordCount: int
    completedStringCount: int
    completedWordCount: int
    excludedStringCount: int
    excludedWordCount: int
