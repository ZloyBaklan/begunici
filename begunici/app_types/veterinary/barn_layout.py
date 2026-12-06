"""Section allocation for the calculator only. Never moves live animals."""
from collections import Counter, defaultdict
from decimal import Decimal

from .barn_calculator import GROUP_IDS, GROUPS, PLACE_PATTERN, CalculatorInputError, _number, empty_composition

LAMB_GROUPS = {"lambs_0_45", "lambs_45_4"}
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII")


def section_catalog():
    from .vet_models import Place

    result = defaultdict(list)
    for name in Place.objects.values_list("sheepfold", flat=True):
        match = PLACE_PATTERN.fullmatch(name)
        if match:
            barn, section = map(int, match.groups())
            if barn > 0 and section > 0:
                result[barn].append(section)
    return {barn: sorted(set(sections)) for barn, sections in result.items()}


def section_numbers(barn, draft, catalog):
    if barn is None:
        count = _number(draft.get("section_count", 8), "Количество отсеков", maximum=100, integer=True, positive=True)
        return list(range(1, count + 1))
    return catalog.get(barn) or list(range(1, 9))


def side_of(section):
    return "left" if section % 2 else "right"


def normalize_layout(raw, sections):
    if not isinstance(raw, dict):
        raise CalculatorInputError("Разметка должна быть объектом")
    allowed = set(sections)
    nurseries, occupied, linked = [], set(), set()
    entries = raw.get("nurseries", [])
    if not isinstance(entries, list) or len(entries) > len(sections):
        raise CalculatorInputError("Проверьте количество детских")
    for row in entries:
        if not isinstance(row, dict):
            raise CalculatorInputError("Проверьте параметры детской")
        section = _number(row.get("section"), "Отсек детской", integer=True, positive=True)
        if section not in allowed or section in occupied:
            raise CalculatorInputError("Выберите отдельный существующий отсек для каждой детской")
        item = {"section": section}
        for key in ("left", "right"):
            neighbor = row.get(key)
            item[key] = None if neighbor in (None, "") else _number(neighbor, "Соседний отсек", integer=True, positive=True)
            if item[key] is not None:
                if item[key] not in allowed or item[key] == section or item[key] in linked:
                    raise CalculatorInputError("Каждый соседний отсек можно связать только с одной детской")
                linked.add(item[key])
        occupied.add(section)
        nurseries.append(item)
    if occupied & linked:
        raise CalculatorInputError("Нельзя указать детскую как соседний отсек другой детской")
    allocations = raw.get("allocations")
    if allocations is not None:
        if not isinstance(allocations, list) or len(allocations) > len(sections) * len(GROUPS):
            raise CalculatorInputError("Размещение животных должно быть списком")
        merged = Counter()
        for row in allocations:
            if not isinstance(row, dict):
                raise CalculatorInputError("Проверьте строку размещения")
            section = _number(row.get("section"), "Отсек", integer=True, positive=True)
            group = row.get("group")
            if section not in allowed or not isinstance(group, str) or group not in GROUP_IDS:
                raise CalculatorInputError("Выберите существующие группу животных и отсек")
            heads = _number(row.get("heads"), "Число голов", integer=True)
            if heads and section in occupied and group not in LAMB_GROUPS:
                raise CalculatorInputError(f"Отсек {section} — детская. Взрослых разместите в другом отсеке")
            if heads:
                merged[(section, group)] += heads
        allocations = [{"section": section, "group": group, "heads": heads}
                       for (section, group), heads in sorted(merged.items())]
    return {"section_count": len(sections), "nurseries": nurseries, "allocations": allocations}


def placement_composition(allocations):
    composition = empty_composition()
    for row in allocations:
        composition[row["group"]][side_of(row["section"])] += row["heads"]
    return composition


def auto_allocate(sections, composition, nurseries):
    reserved = {row["section"] for row in nurseries}
    result = []
    for side in ("left", "right"):
        ordinary = [number for number in sections if side_of(number) == side and number not in reserved]
        children = [number for number in sections if side_of(number) == side and number in reserved]
        occupied = set()
        for group, _, _, _, maximum in GROUPS:
            heads = composition[group][side]
            eligible = (children or ordinary) if group in LAMB_GROUPS else ordinary
            if heads and not eligible:
                continue
            for number in sorted(eligible, key=lambda section: (section in occupied, section)):
                if not heads:
                    break
                take = min(maximum, heads)
                result.append({"section": number, "group": group, "heads": take})
                heads -= take
                occupied.add(number)
            if heads:
                result[-1]["heads"] += heads
    return result


def describe_layout(result, sections, layout, allocations):
    """Deduct nursery space from adult supply and check the lambs assigned to each nursery."""
    norms = {row["key"]: row for row in result["rows"]}
    rooms = {number: {"number": number, "side": side_of(number), "groups": [], "nursery": None}
             for number in sections}
    nurseries = {item["section"]: item for item in layout["nurseries"]}
    served = {side: nursery for nursery, item in nurseries.items() for side in (item["left"], item["right"]) if side is not None}
    for number, item in nurseries.items():
        rooms[number]["nursery"] = {**item, "heads": 0}
    nursery_heads = defaultdict(Counter)
    regular_groups = defaultdict(Counter)
    room_totals = Counter()
    conflicts = set()
    for row in allocations:
        number, group, heads = row["section"], row["group"], row["heads"]
        if number not in rooms:
            continue
        rooms[number]["groups"].append({"key": group, "heads": heads})
        room_totals[number, group] += heads
        if number in nurseries and group not in LAMB_GROUPS:
            conflicts.add(number)
        nursery = (number if number in nurseries else served.get(number)) if group in LAMB_GROUPS else None
        if nursery is not None:
            nursery_heads[nursery][group] += heads
        else:
            regular_groups[side_of(number)][group] += heads

    def need(groups, key):
        return sum((Decimal(str(norms[group][key])) * heads for group, heads in groups.items()), Decimal(0))

    def set_check(check, available, required):
        remaining = available - required
        check.update(available=float(available), required=float(required), remaining=float(remaining), passed=remaining >= 0)

    # No individual dimensions are registered. Divide the side's length and usable front evenly among its sections.
    expected = result["total_heads"]
    assigned = sum(row["heads"] for row in allocations if row["section"] in rooms)
    if nurseries:
        checks = {check["key"]: check for check in result["checks"]}
        for side, label in (("left", "слева"), ("right", "справа")):
            values = result["sides"][side]
            count = sum(room["side"] == side for room in rooms.values())
            reserved = [number for number in nurseries if side_of(number) == side]
            for metric, norm, check_prefix in (("area", "area_norm", "area"), ("feeding", "front_norm", "feeding")):
                available = Decimal(str(values[f"{metric}_available"]))
                per_section = available / count if count else Decimal(0)
                required = need(regular_groups[side], norm)
                adjusted = available - per_section * len(reserved)
                set_check(checks[f"{check_prefix}_{side}"], adjusted, required)
                values.update({f"{metric}_available": float(adjusted), f"{metric}_required": float(required),
                               f"{metric}_remaining": float(adjusted - required)})
                for number in reserved:
                    check = {"key": f"nursery_{number}_{metric}",
                             "label": f"Детская {number}: " + ("площадь" if metric == "area" else "кормовой фронт"),
                             "unit": "м²" if metric == "area" else "м"}
                    set_check(check, per_section, need(nursery_heads[number], norm))
                    result["checks"].append(check)
            for number in reserved:
                rooms[number]["nursery"]["heads"] = sum(nursery_heads[number].values())
    for number in sorted(conflicts):
        check = {"key": f"nursery_{number}_adults", "label": f"Детская {number}: взрослые в отсеке", "unit": "гол."}
        adults = sum(heads for (room, group), heads in room_totals.items() if room == number and group not in LAMB_GROUPS)
        set_check(check, Decimal(0), Decimal(adults))
        result["checks"].append(check)
    for (number, group), heads in sorted(room_totals.items()):
        limit = norms[group]["section_limit"]
        if heads > limit:
            check = {"key": f"room_{number}_{group}", "label": f"Отсек {number}: {norms[group]['label']}", "unit": "гол."}
            set_check(check, Decimal(limit), Decimal(heads))
            result["checks"].append(check)
    result["layout"] = {**layout, "rooms": list(rooms.values()), "unplaced_heads": expected - assigned}
    result["passed"] = all(check["passed"] for check in result["checks"])
    if expected != assigned:
        result["complete"] = False
        if result["passed"]:
            result["passed"] = None
    return result
