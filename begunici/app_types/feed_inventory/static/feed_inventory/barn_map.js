/* Independent map extension: existing placement and animal handlers are unchanged. */
(() => {
    'use strict';
    const config = document.getElementById('barn-feed-bridge');
    const list = document.getElementById('barns-list');
    const period = document.querySelector('[data-barn-week-period]');
    if (!config || !list || !period) return;
    const range = period.querySelector('[data-week-range]');
    const element = (tag, text, className) => { const e=document.createElement(tag); if(text!==undefined)e.textContent=text; if(className)e.className=className; return e; };
    const qty = value => Number(value).toLocaleString('ru-RU', {maximumFractionDigits:3});
    const valueWithUnit = (value, unit) => value === null ? '—' : `${qty(value)} ${unit}`;
    const shortDate = value => `${value.slice(8, 10)}.${value.slice(5, 7)}`;
    const fullDate = value => `${shortDate(value)}.${value.slice(0, 4)}`;
    let data;
    let refreshVersion = 0;

    function makeFeedTable() {
        const table = element('table');
        for (const [className, span] of [['bf-feed-column', 1], ['bf-use-columns', 2], ['bf-balance-column', 1]]) {
            const columns = element('colgroup', undefined, className);
            columns.span = span;
            table.append(columns);
        }
        const groups = element('tr');
        for (const [title, colSpan, rowSpan] of [['Корм', 1, 2], ['Расход', 2, 1], ['Остаток на овчарне', 1, 2]]) {
            const header = element('th', title);
            header.scope = colSpan === 2 ? 'colgroup' : 'col';
            header.colSpan = colSpan;
            header.rowSpan = rowSpan;
            groups.append(header);
        }
        const details = element('tr');
        for (const title of ['Норма', 'Факт']) {
            const header = element('th', title);
            header.scope = 'col';
            details.append(header);
        }
        const header = element('thead');
        header.append(groups, details);
        const body = element('tbody');
        table.append(header, body);
        return {table, body};
    }

    const decorate = () => list.querySelectorAll('.barn-selector-card').forEach(card => {
            if (!data) return;
            if(card.dataset.feedBound) return;
            const n=Number(card.querySelector('h3')?.textContent.match(/\d+/)?.[0]);
            const item=data.barns.find(b=>b.barn===n);
            if(!item) return;
            card.dataset.feedBound='1';
            const headcount = element('div', `Число голов: ${qty(item.heads)}`, 'bf-headcount fw-bold');
            card.querySelector('.barn-stats').append(headcount);
            const area=element('section', undefined, 'bf-map');
            const composition = element('ul', undefined, 'bf-herd-composition');
            for (const type of item.animal_types) {
                const abbreviation = element('abbr', type.short_name);
                abbreviation.title = type.name;
                const typeCount = element('li');
                typeCount.append(abbreviation, element('strong', qty(type.count)));
                composition.append(typeCount);
            }
            if (item.animal_types.length) area.append(composition);
            area.append(element('p', 'Движение за неделю', 'bf-movement-heading'));
            const flow=element('div', undefined, 'bf-map-flow');
            flow.append(element('span',`Прибыло ${item.weekly.arrived}`),element('span',`Переведено ${item.weekly.transferred}`),element('span',`Убыло ${item.weekly.left}`));
            area.append(flow);
            area.append(element('small', `Расход с понедельника, ${shortDate(data.week.start)}, по ${shortDate(data.week.as_of)} включительно. Остаток общий.`, 'bf-fact-date'));
            const {table, body} = makeFeedTable();
            for (const row of item.rows) {
                if (![row.weekly_norm, row.weekly_actual_use, row.balance, row.actual_balance].some(value => Number(value) > 0)) continue;
                const tr = element('tr');
                const actual = element('td', valueWithUnit(row.weekly_actual_use, row.unit));
                if (row.weekly_actual_use !== null) {
                    const value = Number(row.weekly_actual_use);
                    const norm = Number(row.weekly_norm);
                    const difference = value - norm;
                    actual.classList.add(value >= norm ? 'bf-use-good' : value >= norm * 0.85 ? 'bf-use-warning' : 'bf-use-danger');
                    actual.title = `Норма за тот же период: ${valueWithUnit(row.weekly_norm, row.unit)}`;
                    const arrow = element('span', difference > 0 ? '↑' : difference < 0 ? '↓' : '→', 'bf-use-arrow');
                    arrow.setAttribute('aria-label', difference > 0 ? 'выше нормы' : difference < 0 ? 'ниже нормы' : 'по норме');
                    actual.append(arrow);
                }
                const stock = element('td');
                if (item.actual_balance_date === data.week.end && row.actual_balance !== null) {
                    stock.textContent = valueWithUnit(row.actual_balance, row.unit);
                } else {
                    stock.textContent = `≈ ${valueWithUnit(row.estimate, row.unit)}`;
                }
                if (row.low_balance) {
                    const warning = element('strong', '!', 'bf-stock-alert');
                    warning.title = `Остаток ниже нормы на день: ${valueWithUnit(row.daily_norm, row.unit)}`;
                    warning.setAttribute('aria-label', warning.title);
                    stock.append(warning);
                }
                if (row.actual_balance !== null) {
                    const measured = item.actual_balance_date === data.week.end ?
                        `Факт ${shortDate(item.actual_balance_date)}` :
                        `Факт ${shortDate(item.actual_balance_date)}: ${valueWithUnit(row.actual_balance, row.unit)}`;
                    stock.append(element('small', measured));
                }
                tr.append(element('td', row.name), element('td', valueWithUnit(row.weekly_norm, row.unit)), actual, stock);
                body.append(tr);
            }
            area.append(table);card.append(area);
    });
    const refresh = async () => {
        const version = ++refreshVersion;
        const finish = globalThis.serviceLoading?.begin('#barn-feed-loading', 'Загружаем сводку по овчарням…');
        try {
            const response = await fetch(config.dataset.url, {credentials:'same-origin', cache:'no-store'});
            if (!response.ok) throw new Error('Не удалось обновить кормовую сводку. Обновите карту.');
            const latest = await response.json();
            if (version !== refreshVersion) return;
            data = latest;
            range.textContent = `с ${fullDate(latest.week.start)} по ${fullDate(latest.week.end)}`;
            period.hidden = false;
            config.replaceChildren();
            list.querySelectorAll('.barn-selector-card').forEach(card => {
                card.querySelector('.bf-headcount')?.remove();
                card.querySelector('.bf-map')?.remove();
                delete card.dataset.feedBound;
            });
            decorate();
        } catch (error) {
            if (version === refreshVersion) config.replaceChildren(element('p', error.message, 'text-warning'));
        } finally {
            finish?.();
        }
    };
    new MutationObserver(decorate).observe(list,{childList:true,subtree:true});
    document.addEventListener('barn-feed-updated', refresh);
    document.addEventListener('barn-animals-moved', refresh);
    refresh();
})();
