from functools import wraps
from django.core.exceptions import PermissionDenied


def can_access_one_c(user):
    return bool(user and user.is_authenticated and user.is_active
                and user.username != "main" and (user.is_superuser or user.username in {"admin", "finans"}))


def require_one_c(user):
    if not can_access_one_c(user):
        raise PermissionDenied("Нет доступа к разделу 1С.")


def require_access(view):
    @wraps(view)
    def checked(request, *args, **kwargs):
        require_one_c(request.user)
        return view(request, *args, **kwargs)
    return checked
