// Restore the selection after Django has attached its native bulk-action handlers.
document.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('changelist-form');
    const rows = Array.from(form?.querySelectorAll('input.action-select') || []);
    if (!rows.length) return;
    const key = 'admin-pager-selection';
    const visible = new Set(rows.map(box => box.value));
    const across = form.querySelector('input[name=select_across]');
    const toggle = form.querySelector('#action-toggle');
    const chain = history.state?.pagerSelection;
    let saved;
    try {
        const incoming = JSON.parse(sessionStorage.getItem(key));
        if (incoming && (incoming.target === location.href || incoming.chain === chain)) saved = incoming;
    } catch { /* Storage can be disabled. */ }
    const chainId = saved?.chain || Math.random().toString(36).slice(2);
    history.replaceState({...history.state, pagerSelection: chainId}, '');
    const selected = new Set(saved?.ids);
    function restore(state) {
        selected.clear();
        state.ids.forEach(id => selected.add(id));
        rows.forEach(box => {
            box.checked = state.across || selected.has(box.value);
            box.closest('tr').classList.toggle('selected', box.checked);
        });
        if (toggle) toggle.checked = rows.every(box => box.checked);
        if (state.across) form.querySelector('.actions .question a')?.click();
    }
    if (saved) restore(saved);
    function persist(target = null) {
        try {
            sessionStorage.setItem(key, JSON.stringify({
                chain: chainId, target, ids: Array.from(selected), across: across?.value === '1',
            }));
        } catch { /* Native page navigation still works. */ }
    }

    function collect() {
        rows.forEach(box => box.checked ? selected.add(box.value) : selected.delete(box.value));
    }
    function showCount() {
        collect();
        const counter = form.querySelector('.action-counter');
        if (counter && across?.value !== '1') counter.textContent = 'Выбрано: ' + selected.size;
        persist();
    }
    showCount();
    form.addEventListener('change', event => {
        if (event.target.matches('.action-select, #action-toggle')) showCount();
    });
    form.addEventListener('click', event => {
        if (event.target.closest('.actions .clear a')) {
            selected.clear();
            showCount();
        }
        if (event.target.closest('.actions .question a')) showCount();
        const link = event.target.closest('.service-pager a');
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        collect();
        persist(link.href);
    });
    window.addEventListener('pageshow', event => {
        // Django updates its counter on pageshow, after DOMContentLoaded.
        // Reapply “all pages” then so that Clear selection stays accessible.
        if (!event.persisted && !saved?.across) return;
        try {
            const state = JSON.parse(sessionStorage.getItem(key));
            if (state?.chain === chainId) restore(state);
            showCount();
        } catch { /* Restored native form state remains usable. */ }
    });
    form.addEventListener('formdata', event => {
        if (!event.formData.has('index') || across?.value === '1') return;
        collect();
        for (const id of selected) {
            if (!visible.has(id)) event.formData.append('_selected_action', id);
        }
    });
}, {once: true});
