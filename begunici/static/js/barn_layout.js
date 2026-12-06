export function setupBarnLayout({ escape, state, onChange, number }) {
    const get = id => document.getElementById(id);
    const editor = get('calculator-layout-editor');
    const edit = get('calculator-edit-layout');
    const count = get('calculator-section-count');
    const nurseries = get('calculator-nurseries');
    const allocationList = get('calculator-allocations');
    const preview = get('calculator-layout-preview');
    const sections = () => state.barn === 'arbitrary'
        ? Array.from({length: Math.min(100, Math.max(0, Number(count.value) || 0))}, (_, i) => i + 1)
        : state.config.profiles.find(item => String(item.barn_number) === state.barn)?.sections || [];

    function select(name, values, selected, blankLabel) {
        const blank = blankLabel ? `<option value="">${escape(blankLabel)}</option>` : '';
        return `<select class="form-select form-select-sm" data-field="${name}">${blank}${values.map(([value, text]) =>
            `<option value="${escape(value)}"${String(value) === String(selected) ? ' selected' : ''}>${escape(text)}</option>`).join('')}</select>`;
    }

    const sectionOptions = () => sections().map(id => [id, `Отсек ${id}`]);
    const removeButton = '<button type="button" class="btn btn-outline-danger btn-sm" data-remove aria-label="Удалить строку">Удалить</button>';

    function renderInputs() {
        const choices = sectionOptions();
        const layout = state.layout;
        nurseries.innerHTML = layout.nurseries.map(item => `<div class="calculator-layout-line">
            <label>Детская${select('section', choices, item.section)}</label>
            <label>Сосед слева${select('left', choices, item.left, 'Нет')}</label>
            <label>Сосед справа${select('right', choices, item.right, 'Нет')}</label>${removeButton}</div>`).join('');
        const groups = state.config.norms.map(item => [item.key, `${item.roman} · ${item.label}`]);
        allocationList.innerHTML = (layout.allocations || []).map(item => `<div class="calculator-layout-line">
            <label>Отсек${select('section', choices, item.section)}</label>
            <label class="calculator-group-choice">Группа${select('group', groups, item.group)}</label>
            <label>Голов<input class="form-control form-control-sm" data-field="heads" type="number" min="0" max="1000000" step="1" value="${escape(item.heads)}" required></label>${removeButton}</div>`).join('');
    }

    const readRows = parent => Array.from(parent.children, row => Object.fromEntries(
        Array.from(row.querySelectorAll('[data-field]'), field => [field.dataset.field, field.value])
    ));
    const change = () => {
        state.layout.nurseries = readRows(nurseries);
        if (state.layout.allocations !== null) state.layout.allocations = readRows(allocationList);
        onChange();
    };
    for (const list of [nurseries, allocationList]) {
        list.addEventListener('input', change);
        list.addEventListener('click', event => {
            if (!event.target.closest('[data-remove]')) return;
            event.target.closest('.calculator-layout-line').remove();
            change();
        });
    }
    get('calculator-add-nursery').addEventListener('click', () => {
        const existing = new Set(state.layout.nurseries.map(row => Number(row.section)));
        const section = sections().find(id => !existing.has(id));
        if (!section) return;
        state.layout.nurseries.push({section, left: null, right: null});
        renderInputs();
        onChange();
    });
    get('calculator-add-allocation').addEventListener('click', () => {
        const reserved = new Set(state.layout.nurseries.map(row => Number(row.section)));
        const section = sections().find(id => !reserved.has(id)) || sections()[0];
        if (!section) return;
        state.layout.allocations.push({section, group: state.config.norms[0].key, heads: 0});
        renderInputs();
        allocationList.lastElementChild?.querySelector('select')?.focus();
        onChange();
    });

    function openEditor(visible) {
        editor.hidden = !visible;
        edit.setAttribute('aria-expanded', String(visible));
    }

    get('calculator-auto-layout').addEventListener('click', () => {
        state.layout.allocations = null;
        openEditor(false);
        renderInputs();
        onChange();
    });
    edit.addEventListener('click', () => {
        if (!editor.hidden) { openEditor(false); return; }
        if (state.layout.allocations === null) {
            state.layout.allocations = (state.result?.layout?.rooms || []).flatMap(room =>
                room.groups.map(group => ({section: room.number, group: group.key, heads: group.heads})));
            renderInputs();
            onChange();
        }
        openEditor(true);
    });
    count.addEventListener('input', () => {
        state.layout.section_count = count.value;
        const available = new Set(sections());
        state.layout.nurseries = state.layout.nurseries.filter(item => available.has(Number(item.section))).map(item => ({
            ...item, left: available.has(Number(item.left)) ? item.left : null, right: available.has(Number(item.right)) ? item.right : null,
        }));
        if (state.layout.allocations) state.layout.allocations = state.layout.allocations.filter(item => available.has(Number(item.section)));
        renderInputs();
        onChange();
    });

    function load(layout) {
        state.layout = {section_count: 8, nurseries: [], allocations: null, ...structuredClone(layout || {})};
        count.value = state.layout.section_count;
        get('calculator-section-count-field').hidden = state.barn !== 'arbitrary';
        openEditor(false);
        renderInputs();
    }

    function draw(layout) {
        preview.hidden = !layout;
        if (!layout) return;
        const groups = new Map(state.config.norms.map(item => [item.key, item]));
        const roomHtml = room => {
            const nursery = room.nursery;
            const arrows = nursery
                ? `<div class="fw-semibold">${nursery.left ? `← отсек ${number(nursery.left)} · ` : ''}Детская: ${number(nursery.heads)} гол.${nursery.right ? ` · отсек ${number(nursery.right)} →` : ''}</div>` : '';
            return `<article class="calculator-room${nursery ? ' calculator-room--nursery' : ''}">
                <strong>Отсек ${number(room.number)}</strong>${arrows}
                ${room.groups.length ? `<ul>${room.groups.map(row => {
                    const group = groups.get(row.key);
                    return `<li><strong>${escape(group.roman)}</strong> · ${escape(group.label)} · ${number(row.heads)} гол.</li>`;
                }).join('')}</ul>` : '<div class="text-muted small">Пусто</div>'}</article>`;
        };
        get('calculator-layout-map').innerHTML = ['left', 'right'].map(side =>
            `<div class="calculator-room-row" aria-label="${side === 'left' ? 'Левая сторона' : 'Правая сторона'}">${layout.rooms.filter(room => room.side === side).map(roomHtml).join('')}</div>`
        ).join('<p class="calculator-aisle">Кормовой проезд</p>') + (layout.unplaced_heads ?
            `<p class="text-danger mt-2">Не размещены: ${number(layout.unplaced_heads)} гол.</p>` : '');
    }

    return {load, draw, openEditor};
}
