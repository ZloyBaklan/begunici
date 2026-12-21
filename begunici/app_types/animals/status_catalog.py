"""System names are used by farm rules; group labels are for display only."""

STATUS_INSEMINATED = "Осемененная"
STATUS_LAMBED = "Объягненная"
STATUS_NOT_INSEMINATED = "Неосемененная"
STATUS_UNDEFINED = "Не определено"
STATUS_FATTENING = "Откорм"
STATUS_REPAIR = "Ремонт"
STATUS_IN_GROUP = "В группе"

ARCHIVE_GROUP = "Выбытие"
STATUS_GROUPS = {
    "Состояние": (STATUS_INSEMINATED, STATUS_NOT_INSEMINATED, STATUS_LAMBED, STATUS_IN_GROUP),
    "Назначение": (STATUS_UNDEFINED, STATUS_REPAIR, STATUS_FATTENING),
    ARCHIVE_GROUP: ("Падеж", "Вынужденная прирезка", "Реализация в живом весе", "Убой на мясо"),
}
ARCHIVE_STATUS_NAMES = frozenset(STATUS_GROUPS[ARCHIVE_GROUP])
GROUP_BY_STATUS = {name: group for group, names in STATUS_GROUPS.items() for name in names}


def status_label(status):
    name = str(status) if status else ""
    group = GROUP_BY_STATUS.get(name)
    return f"{group}: {name}" if group else name


def grouped_statuses(statuses):
    by_name = {status.status_type: status for status in statuses}
    for group, names in STATUS_GROUPS.items():
        options = [by_name[name] for name in names if name in by_name]
        if options:
            yield group, options
