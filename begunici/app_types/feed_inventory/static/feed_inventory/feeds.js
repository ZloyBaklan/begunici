/* Feed UI stays scoped: no handlers or state in the existing animal module. */
(() => {
    'use strict';
    const card = document.getElementById('feed-plan');
    if (card && !card.dataset.bound) {
        card.dataset.bound = 'yes';
        const content = card.querySelector('#feed-plan-content');
        const toggle = card.querySelector('[data-feed-toggle]');
        const expand = show => { content.hidden = !show; toggle.textContent = show ? 'Свернуть' : 'Развернуть'; toggle.setAttribute('aria-expanded', String(show)); };
        toggle.addEventListener('click', () => expand(content.hidden));
        if (window.location.hash === '#feed-plan' || !content.hidden) expand(true);
        window.addEventListener('hashchange', () => { if (window.location.hash === '#feed-plan') expand(true); });
        const calendar = card.querySelector('[data-feed-calendar]');
        if (calendar) bindCalendar(card, calendar);
        const normsContent = card.querySelector('#feed-norms-content');
        const normsToggle = card.querySelector('[data-feed-norms-toggle]');
        const showNorms = show => {
            normsContent.hidden = !show;
            normsToggle.setAttribute('aria-expanded', String(show));
            normsToggle.textContent = show ? 'Свернуть' : 'Развернуть';
        };
        normsToggle.addEventListener('click', () => showNorms(normsContent.hidden));
        const form = card.querySelector('[data-feed-norms]');
        if (form) bindNorms(card, form, expand, showNorms);
    }

    function bindCalendar(card, calendar) {
        const panel = card.querySelector('#feed-calendar-day');
        let activeRequest;
        calendar.addEventListener('click', async event => {
            const link = event.target.closest('[data-feed-calendar-date]');
            if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
            event.preventDefault();
            activeRequest?.abort();
            const request = new AbortController();
            activeRequest = request;
            const url = new URL(calendar.dataset.dayUrl, location.origin);
            url.searchParams.set('day', link.dataset.feedCalendarDate);
            const finish = globalThis.serviceLoading?.begin(calendar);
            try {
                const response = await fetch(url, {signal: request.signal, cache: 'no-store', credentials: 'same-origin'});
                if (!response.ok || response.redirected) throw new Error('Не удалось загрузить сохранённый итог');
                const html = await response.text();
                if (activeRequest !== request) return;
                panel.innerHTML = html;
                panel.hidden = false;
                calendar.querySelector('[aria-current]')?.removeAttribute('aria-current');
                link.setAttribute('aria-current', 'date');
                history.replaceState(null, '', link.href);
                panel.querySelector('h6')?.focus({preventScroll: true});
                panel.scrollIntoView({block: 'nearest'});
            } catch (error) {
                if (activeRequest === request && error.name !== 'AbortError') location.assign(link.href);
            } finally {
                finish?.();
            }
        });
    }

    function bindNorms(card, form, expand, showNorms) {
        const editButton = card.querySelector('[data-feed-edit]');
        const modeLabels = {norm: 'Норма на одну голову в сутки', daily: 'Расход на поголовье за сутки', monthly: 'Расход на поголовье за месяц', yearly: 'Расход на поголовье до конца года'};
        const exportLink = card.querySelector('[data-feed-export]');
        const periodLabel = card.querySelector('[data-feed-period-label]');
        const setMode = mode => {
            form.querySelectorAll('[data-feed-mode]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.feedMode === mode)));
            form.querySelectorAll('[data-feed-metric]').forEach(value => { value.hidden = value.dataset.feedMetric !== mode || form.dataset.editing === 'true' || Boolean(value.closest('[data-feed-empty-norm]')); });
            form.querySelector('[data-feed-view-heading]').textContent = modeLabels[mode];
            exportLink.href = mode === 'yearly' ? exportLink.dataset.yearUrl : exportLink.dataset.monthUrl;
            exportLink.textContent = mode === 'yearly' ? 'Скачать Excel до конца года' : 'Скачать Excel за месяц';
            periodLabel.textContent = mode === 'yearly' ? periodLabel.dataset.yearCaption : periodLabel.dataset.monthCaption;
        };
        form.querySelectorAll('[data-feed-mode]').forEach(button => button.addEventListener('click', () => setMode(button.dataset.feedMode)));
        const editing = enabled => {
            form.dataset.editing = String(enabled);
            form.querySelectorAll('.feed-norm').forEach(input => { input.disabled = !enabled; input.hidden = !enabled; });
            form.querySelectorAll('[data-feed-unused]').forEach(cell => { cell.hidden = !enabled; });
            form.querySelectorAll('[data-feed-mode]').forEach(button => { button.disabled = enabled; });
            if (editButton) editButton.hidden = enabled;
            if (form.querySelector('[data-feed-save]')) {
                form.querySelector('[data-feed-save]').hidden = !enabled;
                form.querySelector('[data-feed-cancel]').hidden = !enabled;
            }
            form.querySelector('[data-feed-norm-hint]').hidden = !enabled;
            setMode('norm');
        };
        editing(form.dataset.editing === 'true');
        editButton?.addEventListener('click', () => {
            expand(true); showNorms(true); editing(true); form.scrollIntoView({behavior: 'smooth', block: 'start'});
            form.querySelector('.feed-norm')?.focus({preventScroll: true});
        });
        form.querySelector('[data-feed-cancel]')?.addEventListener('click', () => { form.reset(); editing(false); editButton?.focus(); });
    }
    document.querySelectorAll('.feeds nav a').forEach(link => {
        if (window.location.pathname === new URL(link.href).pathname) {
            link.classList.replace('btn-outline-secondary', 'btn-secondary');
            link.setAttribute('aria-current', 'page');
        }
    });
    document.querySelectorAll('.feeds form').forEach(form => {
        if (form.dataset.feedBound) return;
        form.dataset.feedBound = 'yes';
        form.addEventListener('submit', event => {
            if (form.dataset.feedAsk && !window.confirm(form.dataset.feedAsk)) { event.preventDefault(); return; }
            // A separate confirmation must not post an unsaved edit underneath it.
            if (form.hasAttribute('data-feed-confirm') && document.querySelector('[data-feed-draft][data-dirty]')) {
                event.preventDefault(); window.alert('Сначала сохраните исправления черновика или обновите страницу, чтобы их отменить.'); return;
            }
            if (form.dataset.submitting) { event.preventDefault(); return; }
            form.dataset.submitting = 'yes';
        });
        if (form.hasAttribute('data-feed-draft')) form.addEventListener('input', () => { form.dataset.dirty = 'yes'; });
    });
})();
