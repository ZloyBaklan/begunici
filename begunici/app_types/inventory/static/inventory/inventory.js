/* Isolated inventory UI. No patches to existing animal/archive JavaScript. */
(() => {
    'use strict';
    const root = document.getElementById('inventory-app');
    if (!root) return;
    const $ = (selector, parent = root) => parent.querySelector(selector);
    const $$ = (selector, parent = root) => [...parent.querySelectorAll(selector)];
    const json = id => { const node = document.getElementById(id); return node ? JSON.parse(node.textContent) : null; };
    const products = json('iv-products-data') || [];
    const payload = json('iv-payload-data') || {};
    const doc = $('#iv-document');
    const revision = () => Number(doc?.dataset.revision);
    const errorBox = $('#iv-error');
    let busy = false;
    let documentDirty = false;
    doc?.addEventListener('input', () => { documentDirty = true; });
    doc?.addEventListener('change', () => { documentDirty = true; });
    const fieldLabels = {product: 'Номенклатура', animal_id: 'Животное', weight: 'Вес, кг', quantity: 'Количество'};
    function error(message) { errorBox.textContent = message; errorBox.hidden = false; errorBox.focus(); }
    async function run(action) {
        if (busy) return;
        busy = true;
        errorBox.hidden = true;
        root.setAttribute('aria-busy', 'true');
        try { await action(); } catch (err) { error(err.message || 'Не удалось выполнить действие. Повторите после обновления страницы.'); }
        finally { busy = false; root.removeAttribute('aria-busy'); }
    }
    async function post(url, data, file) {
        const headers = {'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content};
        let body;
        if (file) { body = new FormData(); body.append('data', JSON.stringify(data)); body.append('file', file); }
        else { headers['Content-Type'] = 'application/json'; body = JSON.stringify(data); }
        const response = await fetch(url, {method: 'POST', credentials: 'same-origin', headers, body});
        let result;
        try { result = await response.json(); } catch { throw new Error('Сервер не вернул ответ. Проверьте вход в программу и обновите страницу.'); }
        if (!response.ok) { const err = new Error(result.error || 'Ошибка запроса.'); err.result = result; throw err; }
        return result;
    }
    const follow = result => { if (result.url) window.location.assign(result.url); };
    function element(tag, text, attrs = {}) {
        const node = document.createElement(tag);
        if (text !== undefined && text !== null) node.textContent = text;
        for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
        return node;
    }
    function input(field, value, type = 'text', attributes = {}) {
        const node = element('input', null, {type, class: 'form-control', 'data-field': field, 'aria-label': fieldLabels[field] || field, ...attributes});
        node.value = value ?? '';
        return node;
    }
    function select(field, choices, value) {
        const node = element('select', null, {class: 'form-select', 'data-field': field, 'aria-label': fieldLabels[field] || field});
        for (const [key, label] of choices) node.append(element('option', label, {value: key}));
        if (value !== undefined && value !== null) node.value = String(value);
        return node;
    }
    function cell(row, node) { const td = element('td'); td.append(node); row.append(td); }
    function removeButton(row) { const button = element('button', 'Удалить', {type: 'button', class: 'btn btn-outline-secondary btn-sm'}); button.addEventListener('click', () => { if (doc?.contains(row)) documentDirty = true; const parent = row.parentElement; row.remove(); parent?.dispatchEvent(new Event('change', {bubbles: true})); }); return button; }
    function fields(row) {
        return Object.fromEntries($$('[data-field]', row).map(node => [node.dataset.field, node.type === 'checkbox' ? node.checked : node.value]));
    }
    function bindSelectionButton(form, selector) {
        const button = form && $('[type="submit"]', form);
        if (!button) return;
        const update = () => { button.disabled = !$(selector + ':checked:not(:disabled)', form); };
        form.addEventListener('change', update);
        update();
    }
    function confirmReplacement(file) {
        if (!file) return true;
        return window.confirm('Заменить текущий документ? Проверьте соответствие нового файла количественным данным.');
    }
    $$('.iv-nav a').forEach(link => { if (window.location.pathname === new URL(link.href).pathname) link.setAttribute('aria-current', 'page'); });
    $$('[data-prepare-tag]').forEach(button => button.addEventListener('click', () => run(async () => {
        follow(await post(button.dataset.url, {kind: 'sp54', tags: [Number(button.dataset.prepareTag)]}));
    })));
    const slaughter = $('#iv-slaughter-select');
    bindSelectionButton(slaughter, 'input[name="tag"]');
    slaughter?.addEventListener('submit', event => { event.preventDefault(); run(async () => {
        const tags = $$('input[name="tag"]:checked', slaughter).map(node => Number(node.value));
        if (!tags.length) throw new Error('Выберите животных.');
        const choice = $('[name="document_id"]', slaughter);
        follow(await post(slaughter.dataset.url, {kind: 'sp55', tags, document_id: choice.value || null, revision: choice.selectedOptions[0].dataset.revision || null}));
    }); });

    const outputs = $('#iv-outputs');
    function addOutput(value = {}) {
        const row = element('tr', null, {class: 'iv-output-row'});
        const animalChoices = [...document.querySelectorAll('#iv-animal-options option')].map(option => [option.value, option.textContent]);
        const kind = doc?.dataset.kind;
        const choices = products.filter(p => (p.category === 'live') === (kind === 'sp54'));
        cell(row, select('animal_id', animalChoices, value.animal_id));
        const productField = select('product', [['', 'Выберите продукцию…'], ...choices.map(p => [p.code, p.name])], value.product);
        productField.required = true;
        cell(row, productField);
        productField.parentElement.append(element('small', '', {class: 'iv-output-hint'}));
        cell(row, input('weight', value.weight, 'number', {step: '0.001', min: '0.001', 'aria-label': 'Вес, кг'}));
        const quantity = input('quantity', value.quantity ?? 1, 'number', {step: '1', min: '0', 'aria-label': 'Количество, шт.'});
        cell(row, quantity);
        const rejected = input('rejected', '', 'checkbox', {class: 'form-check-input', 'aria-label': 'Забраковано'}); rejected.checked = value.rejected === true;
        cell(row, rejected);
        cell(row, input('reason', value.reason || '', 'text', {class: 'form-control iv-reason', 'aria-label': 'Причина брака'}));
        cell(row, removeButton(row));
        productField.addEventListener('change', () => {
            if (!products.find(p => p.code === productField.value)?.counted) quantity.value = '0';
            else if (Number(quantity.value) <= 0) quantity.value = '1';
        });
        if (outputs.dataset.readonly) $$('input,select,button', row).forEach(node => { node.disabled = true; });
        outputs.append(row);
    }
    if (outputs) (payload.outputs || []).forEach(addOutput);
    function updateOutputChoices() {
        if (!outputs || outputs.dataset.readonly || doc?.dataset.kind !== 'sp55') return;
        const rows = $$('tr', outputs);
        const entries = rows.map(row => ({row, value: fields(row)}));
        const byAnimal = new Map();
        for (const entry of entries) {
            const animalId = entry.value.animal_id;
            if (!byAnimal.has(animalId)) byAnimal.set(animalId, []);
            byAnimal.get(animalId).push(entry);
        }
        for (const {row, value: current} of entries) {
            const others = byAnimal.get(current.animal_id).filter(entry => entry.row !== row).map(entry => entry.value);
            const used = code => others.filter(item => item.product === code).reduce((sum, item) => sum + (Number(item.quantity) || 0), 0);
            const carcasses = used('carcass'), halves = used('half');
            const otherMeat = others.filter(item => products.find(p => p.code === item.product)?.category === 'meat');
            const productField = $('[data-field="product"]', row);
            const animal = document.querySelector(`#iv-animal-options option[value="${current.animal_id}"]`);
            if (current.product === 'testes' && animal?.dataset.sex !== 'male') {
                productField.value = '';
                current.product = '';
            }
            for (const option of productField.options) {
                const product = products.find(p => p.code === option.value);
                if (!product) continue;
                option.hidden = product.code === 'testes' && animal?.dataset.sex !== 'male';
                let blocked = false;
                if (product.code === 'carcass') blocked = otherMeat.length > 0;
                else if (product.code === 'half') {
                    blocked = carcasses > 0 || halves >= 2 || otherMeat.some(item => {
                        const part = products.find(p => p.code === item.product);
                        return part.code !== 'half' && (halves + 1 >= 2 ||
                            (part.parts_per_animal != null && used(part.code) > Math.floor(part.parts_per_animal * (1 - (halves + 1) / 2))));
                    });
                } else if (product.category === 'meat') blocked = carcasses > 0 || halves >= 2;
                let maximum = product.parts_per_animal == null ? null : Math.floor(product.parts_per_animal *
                    (product.category === 'meat' && !['carcass', 'half'].includes(product.code) ? 1 - halves / 2 : 1));
                if (product.code === 'half' && otherMeat.some(item => item.product !== 'half')) maximum = 1;
                if (maximum !== null && used(product.code) >= maximum) blocked = true;
                if (option.hidden) blocked = true;
                option.disabled = blocked && option.value !== current.product;
            }
            const product = products.find(p => p.code === current.product);
            const qty = $('[data-field="quantity"]', row);
            qty.disabled = product ? !product.counted : false;
            qty.min = product?.counted ? '1' : '0';
            qty.removeAttribute('max');
            let hint = '';
            if (product) {
                let maximum = product.parts_per_animal == null ? null : Math.floor(product.parts_per_animal *
                    (product.category === 'meat' && !['carcass', 'half'].includes(product.code) ? 1 - halves / 2 : 1));
                if (product.code === 'half' && otherMeat.some(item => item.product !== 'half')) maximum = 1;
                if (maximum !== null) { qty.max = String(Math.max(0, maximum - used(product.code))); hint = `Максимум выбранной позиции: ${qty.max} шт.`; }
            }
            $('.iv-output-hint', row).textContent = hint;
        }
    }
    outputs?.addEventListener('change', updateOutputChoices);
    outputs?.addEventListener('input', updateOutputChoices);
    updateOutputChoices();
    $('#iv-add-output')?.addEventListener('click', () => { documentDirty = true; addOutput(); updateOutputChoices(); });
    const receiptForm = $('#iv-receipt-save');
    receiptForm?.addEventListener('submit', event => { event.preventDefault(); const submit = event.submitter?.value === 'submit'; run(async () => {
        if ($$('input, select', outputs).some(field => !field.disabled && !field.reportValidity())) throw new Error('Проверьте номенклатуру и количество в строках выхода.');
        const file = receiptForm.elements.file.files[0];
        if (!confirmReplacement(file)) return;
        const animals = Object.fromEntries($$('#iv-receipt-animals tr').map(row => [row.dataset.animalId, fields(row)]));
        follow(await post(receiptForm.dataset.url, {revision: revision(), number: receiptForm.elements.number.value,
            payload: {animals, outputs: $$('tr', outputs).map(fields)}, submit,
            reason: receiptForm.elements.reason.value, replace_confirmed: Boolean(file)}, file));
    }); });
    $('#iv-confirm')?.addEventListener('click', event => run(async () => {
        if (documentDirty) throw new Error('В форме есть несохранённые изменения. Сначала сохраните новую версию документа или отмените изменения обновлением страницы.');
        const data = {revision: revision()};
        try { follow(await post(event.target.dataset.url, data)); }
        catch (err) {
            if (!err.result?.needs_keep_open) throw err;
            if (window.confirm(err.message)) follow(await post(event.target.dataset.url, {...data, keep_open: true}));
        }
    }));
    $$('.iv-file-replace').forEach(form => form.addEventListener('submit', event => { event.preventDefault(); run(async () => {
        const file = form.elements.file.files[0]; if (!confirmReplacement(file)) return;
        follow(await post(form.dataset.url, {revision: revision(), reason: form.elements.reason.value, replace_confirmed: true}, file));
    }); }));
    $$('[data-return-url]').forEach(button => button.addEventListener('click', () => run(async () => {
        const reason = window.prompt('Причина возврата СП-55 ветврачу:');
        if (reason === null) return;
        follow(await post(button.dataset.returnUrl, {revision: revision(), reason}));
    })));
    $('#iv-reverse')?.addEventListener('click', event => run(async () => {
        const reason = window.prompt('Причина сторно товарной накладной:');
        if (reason === null) return;
        if (!window.confirm('Сторнировать накладную и вернуть продукцию на склад?')) return;
        follow(await post(event.target.dataset.url, {revision: revision(), reason}));
    }));

    const invoiceForm = $('#iv-invoice-form');
    if (invoiceForm) {
        const oldLines = new Map((payload.lines || []).map(line => [String(line.lot_id), line]));
        const selected = new Set(json('iv-selected-lots') || []);
        const lotRows = $$('#iv-invoice-lots tr[data-lot-id]');
        for (const row of lotRows) {
            const old = oldLines.get(row.dataset.lotId);
            const checkbox = $('[data-field="selected"]', row);
            checkbox.checked = Boolean(old) || selected.has(row.dataset.lotId);
            const weight = $('[data-field="weight"]', row);
            const quantity = $('[data-field="quantity"]', row);
            const price = $('[data-field="unit_price"]', row);
            const unit = $('[data-field="price_unit"]', row);
            if (old) {
                weight.value = old.weight;
                quantity.value = old.quantity;
            }
            const toggle = () => {
                weight.disabled = quantity.disabled = price.disabled = unit.disabled = !checkbox.checked;
                weight.required = quantity.required = checkbox.checked;
            };
            checkbox.addEventListener('change', toggle);
            toggle();
        }
        bindSelectionButton(invoiceForm, '[data-field="selected"]');
        invoiceForm.addEventListener('submit', event => { event.preventDefault(); run(async () => {
            const lines = lotRows.filter(row => $('[data-field="selected"]', row).checked).map(row => ({
                lot_id: Number(row.dataset.lotId),
                weight: $('[data-field="weight"]', row).value,
                quantity: $('[data-field="quantity"]', row).value,
                unit_price: $('[data-field="unit_price"]', row).value,
                price_unit: $('[data-field="price_unit"]', row).value,
            }));
            if (!lines.length) throw new Error('Выберите продукцию для отгрузки.');
            const {file, number, order_number, customer, customer_phone, reason} = invoiceForm.elements;
            const upload = file?.files[0];
            if (!confirmReplacement(upload)) return;
            follow(await post(invoiceForm.dataset.url, {
                document_id: doc ? Number(doc.dataset.id) : null, revision: doc ? revision() : null,
                number: number.value,
                payload: {order_number: order_number.value, customer: customer.value, customer_phone: customer_phone.value, lines},
                reason: reason?.value || '', replace_confirmed: Boolean(upload),
            }, upload));
        }); });
    }
    const cutForm = $('#iv-cut-form');
    if (cutForm) {
        const container = $('#iv-cut-outputs');
        function addCut() {
            const row = element('tr');
            const productField = select('product', products.filter(p => p.code !== 'carcass').map(p => [p.code, p.name]));
            cell(row, productField);
            cell(row, input('weight', '', 'number', {min: '0.001', step: '0.001'}));
            const quantity = input('quantity', 1, 'number', {min: '0', step: '1'});
            cell(row, quantity); cell(row, removeButton(row)); container.append(row);
            productField.addEventListener('change', () => { if (!products.find(p => p.code === productField.value)?.counted) quantity.value = '0'; });
        }
        addCut(); $('#iv-add-cut-output').addEventListener('click', addCut);
        cutForm.addEventListener('submit', event => { event.preventDefault(); run(async () => {
            follow(await post(cutForm.dataset.url, {weight: cutForm.elements.weight.value, quantity: cutForm.elements.quantity.value,
                expected_weight: cutForm.dataset.weight, expected_quantity: cutForm.dataset.quantity,
                loss_weight: cutForm.elements.loss_weight.value, reason: cutForm.elements.reason.value, outputs: $$('tr', container).map(fields)}));
        }); });
    }
})();
