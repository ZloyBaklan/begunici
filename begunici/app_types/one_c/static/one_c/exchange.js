(() => {
    'use strict';
    const root = document.querySelector('.exchange');
    if (!root) return;
    const report = root.querySelector('#ex-report');
    if (report) {
        const form = report.querySelector('form');
        const year = report.querySelector('#ex-year');
        const month = report.querySelector('#ex-month');
        const through = report.querySelector('[data-through]');
        const warning = report.querySelector('[data-pending]');
        const pending = JSON.parse(root.querySelector('#ex-pending').textContent);
        let kind;

        function updatePeriod() {
            const period = year.value + '-' + month.value;
            form.elements.month.value = period;
            for (const option of month.options) {
                option.disabled = year.validity.valid && year.value + '-' + option.value > month.dataset.current;
            }
            const future = year.validity.valid && period > month.dataset.current;
            month.setCustomValidity(future ? 'Выберите прошедший или текущий месяц.' : '');
            through.hidden = period !== month.dataset.current;
            const count = kind === 'vet' ? pending[period] : 0;
            warning.hidden = !count;
            warning.querySelector('span').textContent = count || '';
        }

        report.addEventListener('show.bs.modal', event => {
            const button = event.relatedTarget;
            kind = button.dataset.kind;
            form.action = button.dataset.download;
            report.querySelector('.modal-title').textContent = button.textContent.trim();
            updatePeriod();
        });
        form.addEventListener('input', updatePeriod);
        form.addEventListener('change', updatePeriod);
        form.addEventListener('submit', () => bootstrap.Modal.getInstance(report).hide());
    }
    for (const filter of root.querySelectorAll('[data-refresh]')) {
        filter.addEventListener('change', () => filter.form.requestSubmit());
    }
    const modal = root.querySelector('#ex-link');
    if (modal) {
        const form = modal.querySelector('form');
        const {target: choice, xml_quantity: external, local_quantity: local} = form.elements;
        const ratio = modal.querySelector('fieldset');
        let source;
        const scales = { 'г': ['mass', 1], 'кг': ['mass', 1000], 'т': ['mass', 1000000],
            'см3': ['volume', 1], 'см³': ['volume', 1], 'мл': ['volume', 1], 'л': ['volume', 1000] };
        function refreshRatio() {
            const from = source.unit;
            const to = choice.selectedOptions[0]?.dataset.unit;
            ratio.hidden = ratio.disabled = !to;
            if (!to) return;
            modal.querySelector('[data-unit-label]').textContent = '(' + from + ')';
            modal.querySelector('[data-local-label]').textContent = '(' + to + ')';
            const a = scales[from], b = scales[to];
            if (source.target === choice.value) {
                external.value = source.xml;
                local.value = source.local;
            } else if (a && b && a[0] === b[0]) {
                const step = Math.min(a[1], b[1]);
                external.value = b[1] / step;
                local.value = a[1] / step;
            } else {
                external.value = 1;
                local.value = from.replace(/\.$/, '') === to.replace(/\.$/, '') ? 1 : '';
            }
        }
        choice.addEventListener('change', refreshRatio);
        for (const button of root.querySelectorAll('[data-edit]')) {
            button.addEventListener('click', () => {
                source = button.dataset;
                form.action = source.edit;
                form.elements.revision.value = source.revision;
                modal.querySelector('[data-name-label]').textContent = source.name;
                modal.querySelector('[data-code-label]').textContent = [source.code, source.unit].filter(Boolean).join(' · ');
                for (const group of choice.querySelectorAll('optgroup[data-group]')) {
                    group.hidden = group.disabled = group.dataset.group !== source.group;
                }
                choice.value = source.target;
                refreshRatio();
                modal.showModal();
                choice.focus();
            });
        }
        for (const close of modal.querySelectorAll('[data-close]')) close.addEventListener('click', () => modal.close());
    }
    const approve = root.querySelector('button[data-ready]');
    if (approve) {
        const update = () => {
            const count = Number(approve.dataset.ready) + root.querySelectorAll('input[name=approved]:checked').length;
            approve.querySelector('[data-count]').textContent = String(count);
            approve.disabled = count === 0;
        };
        root.addEventListener('change', update);
        window.addEventListener('pageshow', update);
        update();
    }
})();
