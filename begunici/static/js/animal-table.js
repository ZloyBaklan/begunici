// Values come from user-editable fields, including historical records.
export function appendAnimalLink(cell, text, url) {
    if (!/^\/animals\/(?:maker|ram|ewe|sheep)\/[^/?#\\]+\/info\/$/.test(url || '')) {
        cell.append(String(text || '-'));
        return;
    }
    const link = document.createElement('a');
    link.href = url;
    link.textContent = text || '-';
    cell.appendChild(link);
}

export function animalRow(animal, kind, number, common = null) {
    const row = document.createElement('tr');
    row.className = getAnimalPurposeRowClass(animal);
    const cell = value => {
        const td = row.insertCell();
        td.textContent = value ?? '';
        return td;
    };
    const status = missing => {
        const td = cell(animalStatuses.label(animal.animal_status?.status_type) ?? missing);
        td.className = 'animal-status-cell';
        const color = animal.animal_status?.color;
        td.style.setProperty('--animal-status-color', /^#[0-9a-f]{6}$/i.test(color) ? color : '#FFFFFF');
    };
    const tag = animal.tag?.tag_number || '';
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.className = common ? 'select-common' : 'select-' + kind;
    box.dataset.tag = tag;
    box.dataset.animalId = common ? animal.tag_id : animal.id;
    if (common) {
        box.dataset.key = common.key;
        box.dataset.type = kind;
        box.dataset.tagId = animal.tag_id;
    }
    cell().appendChild(box);
    cell(number);
    if (common) cell(common.label);
    const url = '/animals/' + kind + '/' + encodeURIComponent(tag) + '/info/';
    appendAnimalLink(cell(), common?.displayName || tag, url);
    return {row, cell, status};
}
