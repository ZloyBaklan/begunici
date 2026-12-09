from django.core.exceptions import PermissionDenied
from django.db.models import Q


def can_access_one_c(user):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    username = user.get_username().lower()
    if username == "main":
        return False
    return (
        user.is_superuser
        or username in {"admin", "finans", "finance"}
        or user.groups.filter(Q(name__iexact="Admin") | Q(name__iexact="Finance")).exists()
    )


def require_one_c(user):
    if not can_access_one_c(user):
        raise PermissionDenied("Раздел 1С доступен только Admin и Finance.")
