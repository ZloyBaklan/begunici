from django.contrib import admin
from .vet_models import Veterinary, Status, Tag, VeterinaryCare, WeightRecord, Place

@admin.register(Status)
class StatusAdmin(admin.ModelAdmin):
    readonly_fields = ("status_type",)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(Place)
admin.site.register(VeterinaryCare)
admin.site.register(Veterinary)
admin.site.register(Tag)
admin.site.register(WeightRecord)
