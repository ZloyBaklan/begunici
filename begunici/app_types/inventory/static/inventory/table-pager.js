// Keep selectable rows in the form so paging does not discard checked animals.
document.querySelectorAll('[data-inventory-pager]').forEach(container => {
    const table = document.getElementById(container.dataset.inventoryPager);
    if (!table) return;
    const field = document.querySelector(`[data-filter-table="${table.id}"]`);
    const rows = table.querySelectorAll('tbody tr:not([data-source-empty], [data-filter-empty])');
    const noResults = table.querySelector('[data-filter-empty]');
    const emptyList = table.querySelector('[data-source-empty]');
    const pageSize = 10;
    const render = page => {
        const search = field ? field.value.trim().toLocaleLowerCase() : '';
        const start = (page - 1) * pageSize;
        let matches = 0;
        rows.forEach(row => {
            const match = !search || row.textContent.toLocaleLowerCase().includes(search);
            row.hidden = !match || matches < start || matches >= start + pageSize;
            if (match) matches++;
        });
        if (noResults) noResults.hidden = !search || matches > 0;
        if (emptyList) emptyList.hidden = Boolean(search);
        renderServicePager(container, {page, total: matches, pageSize, onPage: render});
    };
    field?.addEventListener('input', () => render(1));
    render(1);
});
