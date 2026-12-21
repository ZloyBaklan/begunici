// Keep raw option text and IDs: the archive and lambing forms use both.
window.animalStatuses = (() => {
    const groups = Object.entries(JSON.parse(document.getElementById('animal-status-catalog').textContent));
    const labels = new Map(groups.flatMap(([group, names]) => names.map(name => [name, group])));

    function label(name) {
        return labels.has(name) ? labels.get(name) + ': ' + name : name;
    }

    function fill(select, statuses, {placeholder, selectedId, archiveOnly = false} = {}) {
        const options = new Map(statuses.map(status => [status.status_type, status.id]));
        select.replaceChildren();
        if (placeholder) select.add(new Option(placeholder, ''));
        for (const [group, names] of groups) {
            if (archiveOnly && group !== 'Выбытие') continue;
            const section = document.createElement('optgroup');
            section.label = group;
            for (const name of names) {
                if (options.has(name)) section.append(new Option(name, options.get(name)));
            }
            if (section.childElementCount) select.append(section);
        }
        // Regrouping must not silently change a preselected value.
        const preferred = selectedId ?? (!placeholder && statuses.find(s =>
            !archiveOnly || labels.get(s.status_type) === 'Выбытие')?.id);
        if (preferred && Array.from(select.options).some(option => option.value === String(preferred))) {
            select.value = String(preferred);
        }
    }

    return {fill, label};
})();
