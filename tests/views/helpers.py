import html

from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.urls import reverse

from wagtail_localize_smartling.models import Job


def resubmit_url(job: Job) -> str:
    return reverse("wagtail_localize_smartling_retry_job", args=[job.pk])


def reported_messages(response: HttpResponse) -> str:
    """
    The messages as the screen reads them.

    Wagtail renders each one through a template, so what is stored is escaped
    HTML padded with newlines: an apostrophe in the text arrives as &#x27;.
    Read from the request rather than the context, so that a redirect's
    messages are covered too.
    """
    return " ".join(" ".join(html.unescape(str(message)).split()) for message in get_messages(response.wsgi_request))


def reported_message_levels(response: HttpResponse) -> list[str]:
    """The level of each message, in the order the screen shows them."""
    return [message.level_tag for message in get_messages(response.wsgi_request)]


def get_form_errors(response: HttpResponse, field: str) -> list[ValidationError]:
    """
    The errors the form raised on `field`, in the order it raised them.

    Empty when the form raised none, so that a caller comparing codes gets a
    mismatch it can read rather than a KeyError.
    """
    return response.context["form"].errors.as_data().get(field, [])
