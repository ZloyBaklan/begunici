from rest_framework import serializers
from django.utils import timezone  # Не забудь импортировать timezone
from django.db import transaction

from .vet_models import (
    Veterinary,
    Status,
    StatusHistory,
    Tag,
    VeterinaryCare,
    WeightRecord,
    Place,
    PlaceMovement,
)


# Сериализатор для статусов
class StatusSerializer(serializers.ModelSerializer):
    
    class Meta:
        model = Status
        fields = ["id", "status_type", "color"]

    @transaction.atomic
    def create(self, validated_data):
        # Создаем статус
        status = Status.objects.create(**validated_data)
        
        # Создаем подробный лог создания
        from begunici.app_types.animals.models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            moscow_tz = pytz.timezone('Europe/Moscow')
            
            UserActionLog.objects.create(
                user=request.user,
                action_type="Создание статуса",
                object_type="Статус",
                object_id=status.status_type,  # Используем название статуса как ID
                description=f"Создан статус '{status.status_type}'"
            )
        
        return status

    @transaction.atomic
    def update(self, instance, validated_data):
        # Создаем список изменений для лога
        changes = []
        
        # Проверяем изменения полей
        old_status_type = instance.status_type
        new_status_type = validated_data.get("status_type", instance.status_type)
        if old_status_type != new_status_type:
            changes.append(f"Название: {old_status_type} → {new_status_type}")
        
        old_color = instance.color
        new_color = validated_data.get("color", instance.color)
        if old_color != new_color:
            changes.append(f"Цвет: {old_color} → {new_color}")
        
        # Обновляем поля
        instance.status_type = new_status_type
        instance.color = new_color
        instance.save()
        
        # Создаем подробный лог изменений
        if changes:
            from begunici.app_types.animals.models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            # Получаем текущий запрос из контекста (если доступен)
            request = self.context.get('request')
            if request and not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Редактирование статуса",
                    object_type="Статус",
                    object_id=instance.status_type,  # Используем название статуса как ID
                    description=f"Изменения статуса '{instance.status_type}': {changes_text}"
                )
        
        return instance

    def validate_status_type(self, value):
        """Проверяем, что статус с таким названием уникален."""
        if value.strip().casefold() == "Продажа на племя".casefold():
            raise serializers.ValidationError(
                "Статус больше не используется. Выберите «Реализация в живом весе»."
            )
        # Получаем текущий экземпляр, если он существует
        instance = getattr(self, "instance", None)
        if instance:
            # Если текущий объект имеет то же значение, пропускаем проверку
            if instance.status_type == value:
                return value
        # Если объект новый или значение изменено, проверяем на уникальность
        if Status.objects.filter(status_type=value).exists():
            raise serializers.ValidationError(
                "Статус с таким названием уже существует."
            )
        return value


class StatusHistorySerializer(serializers.ModelSerializer):
    old_status = StatusSerializer(
        read_only=True
    )  # Отображает старый статус по его `__str__` реализации
    new_status = StatusSerializer(
        read_only=True
    )  # Отображает новый статус по его `__str__` реализации

    class Meta:
        model = StatusHistory
        fields = "__all__"


# Сериализатор для места
class PlaceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Place
        fields = "__all__"

    @transaction.atomic
    def create(self, validated_data):
        # Создаем овчарню
        place = Place.objects.create(**validated_data)
        
        # Создаем подробный лог создания
        from begunici.app_types.animals.models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            UserActionLog.objects.create(
                user=request.user,
                action_type="Создание овчарни",
                object_type="Овчарня",
                object_id=place.sheepfold,  # Используем название овчарни как ID
                description=f"Создана овчарня '{place.sheepfold}'"
            )
        
        return place

    @transaction.atomic
    def update(self, instance, validated_data):
        # Создаем список изменений для лога
        changes = []
        
        # Проверяем изменения полей
        old_sheepfold = instance.sheepfold
        new_sheepfold = validated_data.get("sheepfold", instance.sheepfold)
        if old_sheepfold != new_sheepfold:
            changes.append(f"Название: {old_sheepfold} → {new_sheepfold}")
        
        # Обновляем поля
        instance.sheepfold = new_sheepfold
        instance.save()
        
        # Создаем подробный лог изменений
        if changes:
            from begunici.app_types.animals.models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            # Получаем текущий запрос из контекста (если доступен)
            request = self.context.get('request')
            if request and not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Редактирование овчарни",
                    object_type="Овчарня",
                    object_id=instance.sheepfold,  # Используем название овчарни как ID
                    description=f"Изменения овчарни '{instance.sheepfold}': {changes_text}"
                )
        
        return instance

    def validate_sheepfold(self, value):
        """Проверяем, что овчарня с таким названием уникальна."""
        instance = getattr(self, "instance", None)
        query = Place.objects.filter(sheepfold=value)
        if instance:
            query = query.exclude(pk=instance.pk)
        if query.exists():
            raise serializers.ValidationError("Овчарня с таким названием уже существует.")
        return value


class VeterinaryCareSerializer(serializers.ModelSerializer):
    class Meta:
        model = VeterinaryCare
        fields = "__all__"

    def validate(self, attrs):
        care_type = attrs.get("care_type")
        care_name = attrs.get("care_name")

        if self.instance:
            if care_type is None:
                care_type = self.instance.care_type
            if care_name is None:
                care_name = self.instance.care_name

        if isinstance(care_name, str):
            care_name = care_name.strip()
            attrs["care_name"] = care_name

        if care_type == VeterinaryCare.TYPE_OTHER and not care_name:
            raise serializers.ValidationError(
                {
                    "care_name": (
                        "Для класса 'Прочее' нужно указать тип ветобработки."
                    )
                }
            )

        if care_type and care_name and not VeterinaryCare.is_valid_type_class(care_type, care_name):
            raise serializers.ValidationError(
                {
                    "care_name": (
                        "Недопустимый тип для выбранного класса ветобработки."
                    )
                }
            )

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        # Создаем ветеринарную обработку
        care = VeterinaryCare.objects.create(**validated_data)
        
        # Создаем подробный лог создания
        from begunici.app_types.animals.models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            moscow_tz = pytz.timezone('Europe/Moscow')
            
            # Формируем сокращенные детали создания
            details = []
            details.append(f"Класс: {care.care_type}")
            details.append(f"Тип: {care.care_name}")
            if care.medication:
                # Ограничиваем длину препарата
                medication = care.medication[:20] + "..." if len(care.medication) > 20 else care.medication
                details.append(f"Препарат: {medication}")
            if care.purpose:
                # Ограничиваем длину цели
                purpose = care.purpose[:15] + "..." if len(care.purpose) > 15 else care.purpose
                details.append(f"Цель: {purpose}")
            if care.default_duration_days > 0:
                details.append(f"Срок: {care.default_duration_days}д")
            else:
                details.append("Срок: бессрочно")
            if care.is_obsolete:
                details.append("Устарела: Да")
            
            details_text = "; ".join(details)
            care_name = f"{care.care_type} - {care.care_name}"
            
            UserActionLog.objects.create(
                user=request.user,
                action_type="Создание ветеринарной обработки",
                object_type="Ветеринарная обработка",
                object_id=care_name,  # Используем комбинацию типа и названия
                description=f"Создана вет.обработка: {details_text}"
            )
        
        return care

    @transaction.atomic
    def update(self, instance, validated_data):
        # Создаем список изменений для лога
        changes = []
        
        # Проверяем изменения полей
        synced_vet_records = 0

        old_care_type = instance.care_type
        new_care_type = validated_data.get("care_type", instance.care_type)
        if old_care_type != new_care_type:
            changes.append(f"Класс: {old_care_type} → {new_care_type}")
        
        old_care_name = instance.care_name
        new_care_name = validated_data.get("care_name", instance.care_name)
        if old_care_name != new_care_name:
            changes.append(f"Тип: {old_care_name} → {new_care_name}")
        
        old_medication = instance.medication or "Не указан"
        new_medication = validated_data.get("medication", instance.medication) or "Не указан"
        if old_medication != new_medication:
            # Ограничиваем длину препаратов
            old_med = old_medication[:15] + "..." if len(old_medication) > 15 else old_medication
            new_med = new_medication[:15] + "..." if len(new_medication) > 15 else new_medication
            changes.append(f"Препарат: {old_med} → {new_med}")
        
        old_purpose = instance.purpose or "Не указана"
        new_purpose = validated_data.get("purpose", instance.purpose) or "Не указана"
        if old_purpose != new_purpose:
            # Ограничиваем длину целей
            old_purp = old_purpose[:15] + "..." if len(old_purpose) > 15 else old_purpose
            new_purp = new_purpose[:15] + "..." if len(new_purpose) > 15 else new_purpose
            changes.append(f"Цель: {old_purp} → {new_purp}")
        
        old_duration = instance.default_duration_days
        new_duration = validated_data.get("default_duration_days", instance.default_duration_days)
        if old_duration != new_duration:
            old_duration_str = f"{old_duration}д" if old_duration > 0 else "бессрочно"
            new_duration_str = f"{new_duration}д" if new_duration > 0 else "бессрочно"
            changes.append(f"Срок: {old_duration_str} → {new_duration_str}")

        new_obsolete = validated_data.get("is_obsolete", instance.is_obsolete)
        if new_obsolete != instance.is_obsolete:
            changes.append("Устарела: Нет → Да" if new_obsolete else "Устарела: Да → Нет")
        
        # Обновляем поля
        with transaction.atomic():
            for attr, value in validated_data.items():
                setattr(instance, attr, value)
            instance.save(sync_related_durations=False)

            if old_duration != instance.default_duration_days:
                synced_vet_records = instance.sync_related_durations()

        if synced_vet_records:
            changes.append(f"Синхронизировано применений: {synced_vet_records}")
        
        # Создаем подробный лог изменений
        if changes:
            from begunici.app_types.animals.models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            # Получаем текущий запрос из контекста (если доступен)
            request = self.context.get('request')
            if request and not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                care_name = f"{instance.care_type} - {instance.care_name}"
                
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Редактирование ветеринарной обработки",
                    object_type="Ветеринарная обработка",
                    object_id=care_name,  # Используем комбинацию типа и названия
                    description=f"Изменения вет.обработки: {changes_text}"
                )
        
        return instance


class PlaceMovementSerializer(serializers.ModelSerializer):
    old_place = PlaceSerializer(read_only=True)
    new_place = PlaceSerializer(read_only=True)

    class Meta:
        model = PlaceMovement
        fields = "__all__"

    def update(self, instance, validated_data):
        """
        Обновление существующего перемещения.
        """
        # Этот метод не должен обновлять ветобработку, исправляем логику
        return instance


class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = "__all__"

    def update(self, instance, validated_data):
        new_tag_number = validated_data.get("tag_number", instance.tag_number)

        if new_tag_number and new_tag_number != instance.tag_number:
            instance.update_tag(new_tag_number)  # Вызываем метод для обновления бирки
        return instance


class SelectableVeterinaryCareField(serializers.PrimaryKeyRelatedField):
    default_error_messages = {"does_not_exist": "Ветобработка не найдена или устарела."}

    def get_queryset(self):
        return VeterinaryCare.objects.available()

    def to_internal_value(self, data):
        instance = self.parent.instance
        current_id = getattr(instance, f"{self.source}_id", None)
        if current_id is not None and str(current_id) == str(data):
            return getattr(instance, self.source)
        return super().to_internal_value(data)


class VeterinarySerializer(serializers.ModelSerializer):
    # Поля для чтения (read-only)
    tag = TagSerializer(read_only=True)
    veterinary_care = VeterinaryCareSerializer(read_only=True)
    duration_days = serializers.IntegerField(read_only=True)
    care_date = serializers.SerializerMethodField()
    expiry_date = serializers.SerializerMethodField()

    # Поля для записи (write-only)
    tag_write = serializers.SlugRelatedField(
        queryset=Tag.objects.all(),
        slug_field='tag_number',
        write_only=True,
        source='tag'
    )
    veterinary_care_write = SelectableVeterinaryCareField(
        write_only=True,
        source='veterinary_care'
    )

    class Meta:
        model = Veterinary
        fields = [
            'id', 'tag', 'veterinary_care', 'date_of_care', 'care_date', 'duration_days', 'expiry_date', 'comments',
            'tag_write', 'veterinary_care_write'
        ]

    def get_care_date(self, obj):
        care_date = obj.get_care_date()
        return care_date.isoformat() if care_date else None

    def get_expiry_date(self, obj):
        expiry_date = obj.get_expiry_date()
        return expiry_date.isoformat() if expiry_date else None

    def validate_date_of_care(self, value):
        care_date = timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
        if care_date > timezone.localdate():
            raise serializers.ValidationError("Дата и время обработки не может быть в будущем.")
        return value

    def _set_duration_from_care(self, validated_data, instance=None):
        care = validated_data.get("veterinary_care")
        if care is None and instance is not None:
            care = instance.veterinary_care

        if care is not None:
            validated_data["duration_days"] = care.default_duration_days

        return validated_data

    @transaction.atomic
    def create(self, validated_data):
        # Создаем ветеринарную обработку
        validated_data = self._set_duration_from_care(validated_data)
        veterinary = Veterinary.objects.create(**validated_data)
        
        # Создаем подробный лог создания
        from begunici.app_types.animals.models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            moscow_tz = pytz.timezone('Europe/Moscow')
            
            # Преобразуем дату в московское время
            date_str = veterinary.date_of_care.astimezone(moscow_tz).strftime('%d.%m.%Y')
            
            # Формируем сокращенное описание
            care_name = f"{veterinary.veterinary_care.care_type} - {veterinary.veterinary_care.care_name}"
            if len(care_name) > 30:
                care_name = care_name[:30] + "..."
            
            UserActionLog.objects.create(
                user=request.user,
                action_type="Добавление ветеринарной обработки",
                object_type="Ветеринарная обработка",
                object_id=veterinary.tag.tag_number,
                description=f"Добавлена обработка '{care_name}'; Дата: {date_str}; Бирка: {veterinary.tag.tag_number}"
            )
        
        return veterinary

    def update(self, instance, validated_data):
        validated_data = self._set_duration_from_care(validated_data, instance)
        return super().update(instance, validated_data)


class WeightRecordSerializer(serializers.ModelSerializer):
    # Для чтения
    tag = TagSerializer(read_only=True)
    tag_write = serializers.SlugRelatedField(
        queryset=Tag.objects.all(),
        slug_field='tag_number',
        write_only=True,
        source='tag'
    )

    class Meta:
        model = WeightRecord
        fields = ['id', 'tag', 'weight', 'weight_date', 'tag_write']

    @transaction.atomic
    def create(self, validated_data):
        # Создаем или обновляем запись о весе за выбранную дату.
        tag = validated_data["tag"]
        weight_date = validated_data["weight_date"]
        new_weight = validated_data["weight"]

        same_day_records = (
            WeightRecord.objects
            .select_for_update()
            .filter(tag=tag, weight_date=weight_date)
            .order_by("-id")
        )
        weight_record = same_day_records.first()
        was_updated = weight_record is not None

        if weight_record:
            old_weight = weight_record.weight
            weight_record.weight = new_weight
            weight_record.save(update_fields=["weight"])
            same_day_records.exclude(pk=weight_record.pk).delete()
        else:
            old_weight = None
            weight_record = WeightRecord.objects.create(**validated_data)
        
        # Создаем подробный лог создания или обновления.
        from begunici.app_types.animals.models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            moscow_tz = pytz.timezone('Europe/Moscow')
            
            # Преобразуем дату в московское время
            date_str = weight_record.weight_date.strftime('%d.%m.%Y')
            if was_updated:
                action_type = "Обновление записи о весе"
                description = (
                    f"Обновлен вес {old_weight} кг -> {weight_record.weight} кг; "
                    f"Дата: {date_str}; Бирка: {weight_record.tag.tag_number}"
                )
            else:
                action_type = "Добавление записи о весе"
                description = (
                    f"Добавлен вес {weight_record.weight} кг; "
                    f"Дата: {date_str}; Бирка: {weight_record.tag.tag_number}"
                )
            
            UserActionLog.objects.create(
                user=request.user,
                action_type=action_type,
                object_type="Запись о весе",
                object_id=weight_record.tag.tag_number,
                description=description
            )
        
        return weight_record

# Сериализатор для изменения веса
class WeightChangeSerializer(serializers.Serializer):
    date = serializers.DateField()
    weight = serializers.DecimalField(max_digits=5, decimal_places=2)
    change = serializers.DecimalField(max_digits=5, decimal_places=2)
