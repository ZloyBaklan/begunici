"""Immutable document attachments in the feed and veterinary ledgers."""
import hashlib
import logging

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Sum
from django.db.models.functions import Length

from .models import AppendOnly

logger = logging.getLogger(__name__)
INTEGRITY_ERROR = "Контрольная сумма вложения не совпадает. Проверьте предыдущую версию."


class AttachedVersion(AppendOnly):
    # Keep the original database column and the public version.content API.
    # Only the original revision stores bytes in its own row.
    stored_content = models.BinaryField(db_column="content", default=bytes, blank=True)
    attachment_source = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, editable=False, related_name="+",
    )

    class Meta:
        abstract = True

    @property
    def content(self):
        return checked_content(self) if self.attachment_source_id else self.stored_content

    @content.setter
    def content(self, value):
        self.stored_content = value


def checked_content(version):
    """Resolve at most one reference, never across documents or ledgers."""
    source = version
    if getattr(version, "attachment_source_id", None):
        source = version.attachment_source
        if (
            version.stored_content or source.attachment_source_id or source.document_id != version.document_id
            or source.number >= version.number or source.sha256 != version.sha256
        ):
            raise ValidationError(INTEGRITY_ERROR)
    content = bytes(source.content)
    if content or version.filename or version.sha256:
        if hashlib.sha256(content).hexdigest() != version.sha256 or (version.filename and not content):
            raise ValidationError(INTEGRITY_ERROR)
    return content


def _check_quota(model, new_size):
    # Commands already serialize uploads under the settings lock of each ledger.
    limit = getattr(settings, "STOCK_ATTACHMENT_MAX_BYTES", 0)
    if not limit:
        return
    total = model.objects.aggregate(size=Sum(Length("stored_content"), default=0))["size"] + new_size
    if total * 5 >= limit * 4:
        logger.warning("Attachment capacity ledger=%s requested=%d limit=%d", model._meta.label, total, limit)
    if total > limit:
        raise ValidationError("Недостаточно места для нового вложения. Обратитесь к администратору.")


def attachment_fields(model, document, upload, previous):
    """Only original uploads store bytes. Revisions keep their own metadata."""
    if upload:
        from .documents import read_upload

        content, filename, content_type = read_upload(upload)
        digest = hashlib.sha256(content).hexdigest()
        source_id = None
        if getattr(document, "pk", None) and document.revision > 1:
            original = model.objects.filter(
                document=document, number__lt=document.revision,
                attachment_source__isnull=True, sha256=digest,
            ).order_by("number").first()
            if original and bytes(original.content) == content:
                source_id = original.pk
        if not source_id and getattr(document, "pk", None):
            _check_quota(model, len(content))
    elif previous:
        content = checked_content(previous)
        filename, content_type, digest = previous.filename, previous.content_type, previous.sha256
        source_id = getattr(previous, "attachment_source_id", None) or getattr(previous, "pk", None)
        if source_id and (
            not isinstance(previous, model) or previous.document_id != document.pk
            or previous.number >= document.revision
        ):
            raise ValidationError(INTEGRITY_ERROR)
    else:
        return {}
    data = {"filename": filename, "content_type": content_type, "sha256": digest}
    if source_id and content:
        data["attachment_source_id"] = source_id
    else:
        # Also supports initial ingestion of a file without a persisted source.
        data["content"] = content
    return data
