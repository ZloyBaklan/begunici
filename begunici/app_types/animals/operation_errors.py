"""Expose only intentional validation messages to API clients."""
import logging
from uuid import uuid4

from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
from django.http import Http404
from rest_framework.exceptions import ValidationError as DRFValidationError


class PublicInputError(ValueError):
    """An input or business rule violation written for the operator."""


def internal_error(exc, logger_name):
    reference = uuid4().hex
    logging.getLogger(logger_name).error(
        "Operation failed id=%s type=%s", reference, type(exc).__name__,
    )
    return {"error": "Не удалось выполнить операцию.", "event_id": reference}


def validation_message(exc):
    if isinstance(exc, (PublicInputError, DjangoValidationError, DRFValidationError)):
        return str(exc)
    if isinstance(exc, (Http404, ObjectDoesNotExist)):
        return "Объект не найден."
    return None


def row_error(exc, logger_name):
    """Keep row-level text in bulk replies without exposing driver diagnostics."""
    message = validation_message(exc)
    if message is not None:
        return message
    detail = internal_error(exc, logger_name)
    return f"{detail['error']} Код события {detail['event_id']}"
