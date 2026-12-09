from django.contrib import admin

from .models import Reference, SourceBinding
from .permissions import can_access_one_c


class OneCAdmin(admin.ModelAdmin):
    def has_module_permission(self, request):
        return can_access_one_c(request.user) and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return can_access_one_c(request.user) and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return can_access_one_c(request.user) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return can_access_one_c(request.user) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return can_access_one_c(request.user) and super().has_delete_permission(request, obj)


@admin.register(Reference)
class ReferenceAdmin(OneCAdmin):
    list_display = ("name", "kind", "code", "active")
    list_filter = ("kind", "active")
    search_fields = ("name", "uid", "code")


@admin.register(SourceBinding)
class SourceBindingAdmin(OneCAdmin):
    list_display = ("local_key", "source_unit", "card", "unit", "factor")
    search_fields = ("local_key", "card__name")
    autocomplete_fields = ("card", "unit")
