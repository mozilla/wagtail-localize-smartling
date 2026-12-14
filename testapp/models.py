from django.db import models
from wagtail import blocks
from wagtail.admin.panels import FieldPanel
from wagtail.documents.blocks import DocumentChooserBlock
from wagtail.fields import StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.models import Page, TranslatableMixin
from wagtail.snippets.models import register_snippet

from wagtail_localize_smartling.locks import PendingTranslationLockMixin


class BodyBlock(blocks.StreamBlock):
    heading = blocks.CharBlock(
        form_classname="title",
        icon="title",
    )
    paragraph = blocks.RichTextBlock()
    document = DocumentChooserBlock()
    image = ImageChooserBlock()


class InfoPage(PendingTranslationLockMixin, Page):
    body = StreamField(BodyBlock(), use_json_field=True)

    content_panels = Page.content_panels + [
        FieldPanel("body"),
    ]


class UnlockedPage(Page):
    """
    A page model that deliberately does not use `PendingTranslationLockMixin`.

    Most projects mix the lock into some page types only, so the lock's code has
    to answer for a specific page model that does not carry it -- a different
    case from the root page, which never resolves to a specific class at all.
    """


@register_snippet
class InfoSnippet(TranslatableMixin):
    content = models.TextField()
