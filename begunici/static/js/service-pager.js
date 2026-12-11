// AJAX lists keep their own filters, selection and data loader.
function renderServicePager(container, {page, total, pageSize, onPage}) {
    const last = Math.max(1, Math.ceil(total / pageSize));
    const restoreFocus = container.contains(document.activeElement);
    const root = document.createElement('div');
    root.className = 'service-pager';

    if (last > 1) {
        const nav = document.createElement('nav');
        nav.setAttribute('aria-label', 'Страницы списка');
        const list = document.createElement('ul');
        list.className = 'pagination';
        nav.append(list);
        root.append(nav);

        function item(number, size = '', direction = '') {
            const li = document.createElement('li');
            li.className = ('page-item ' + size).trim();
            list.append(li);
            if (!number) {
                li.classList.add('pager-gap');
                li.setAttribute('aria-hidden', 'true');
                li.textContent = '…';
                return;
            }
            const current = number === page;
            const control = document.createElement(current ? 'span' : 'button');
            control.className = 'page-link';
            if (current) {
                li.classList.add('active');
                control.setAttribute('aria-current', 'page');
                control.tabIndex = -1;
            } else {
                control.type = 'button';
                control.addEventListener('click', () => onPage(number));
            }
            if (direction) {
                const prev = direction === 'prev';
                const label = prev ? 'Предыдущая' : 'Следующая';
                control.classList.add('pager-' + direction);
                control.setAttribute('aria-label', label);
                const arrow = document.createElement('span');
                arrow.setAttribute('aria-hidden', 'true');
                arrow.textContent = prev ? '‹' : '›';
                const word = document.createElement('span');
                word.className = 'pager-word';
                word.textContent = label;
                control.append(...(prev ? [arrow, word] : [word, arrow]));
            } else {
                control.textContent = number;
                if (!current) control.setAttribute('aria-label', 'Страница ' + number);
            }
            li.append(control);
        }

        if (page > 1) item(page - 1, '', 'prev');
        for (const size of ['pager-wide', 'pager-compact']) {
            const numbers = new Set([1, page, last]);
            if (size === 'pager-wide' || last <= 5) {
                const start = Math.max(1, Math.min(page - 1, last - 2));
                for (let n = start; n <= Math.min(last, start + 2); n++) numbers.add(n);
            }
            let previous = 0;
            for (const n of Array.from(numbers).sort((a, b) => a - b)) {
                if (n > previous + 1) item(null, size);
                item(n, size);
                previous = n;
            }
        }
        if (page < last) item(page + 1, '', 'next');
    }

    const count = document.createElement('small');
    count.className = 'pager-count';
    const first = (page - 1) * pageSize + 1;
    count.textContent = 'Показано ' + (total ? first + '–' + Math.min(page * pageSize, total) : '0') + ' из ' + total;
    root.append(count);
    container.replaceChildren(root);
    if (restoreFocus) {
        Array.from(root.querySelectorAll('[aria-current="page"]')).find(el => el.offsetWidth)?.focus({preventScroll: true});
    }
}
