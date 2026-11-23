from django.contrib import admin
from begunici.app_types.veterinary.vet_models import VeterinaryCare
from .models import Maker, Ram, Ewe, Sheep, Lambing, SheepBodyConditionRecord


admin.site.register(Maker)
admin.site.register(Ram)


@admin.register(Lambing)
class LambingAdmin(admin.ModelAdmin):
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "tracked_veterinary_care":
            kwargs["queryset"] = VeterinaryCare.objects.available()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.tracked_veterinary_care and obj.tracked_veterinary_care.is_obsolete:
            return (*fields, "tracked_veterinary_care")
        return fields


# Функция действия для преобразования ярки в овцу
def convert_to_sheep(modeladmin, request, queryset):
    for ewe in queryset:
        ewe.to_sheep()
    modeladmin.message_user(request, "Выбранные ярки успешно переведены в овец")


# Админ-класс для Ewe с кастомным действием
class EweAdmin(admin.ModelAdmin):
    list_display = ("tag", "animal_status", "birth_date", "place")
    actions = [convert_to_sheep]  # Добавляем действие в админку


class SheepAdmin(admin.ModelAdmin):
    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if (
            obj and "lambing_history" not in fields
        ):  # Проверяем, есть ли уже поле в списке
            fields.append("lambing_history")  # Добавляем только при редактировании
        return fields


# Регистрируем модель с кастомным админом
admin.site.register(Sheep, SheepAdmin)
admin.site.register(Ewe, EweAdmin)
admin.site.register(SheepBodyConditionRecord)
