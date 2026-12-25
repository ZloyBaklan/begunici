(() => {
    'use strict';
    document.querySelectorAll('[data-feed-month-form]').forEach(form => {
        if (form.dataset.bound) return;
        form.dataset.bound = '1';
        form.addEventListener('change', event => {
            if (event.target.matches('select')) form.requestSubmit();
        });
    });
    const card = document.getElementById('feed-actual');
    if (!card || card.dataset.bound) return;
    card.dataset.bound = '1';
    const content = card.querySelector('#feed-actual-content');
    const toggle = card.querySelector('[data-feed-actual-toggle]');
    const expand = show => { content.hidden = !show; toggle.textContent = show ? 'Свернуть' : 'Развернуть'; toggle.setAttribute('aria-expanded', String(show)); };
    toggle.addEventListener('click', () => expand(content.hidden));
    if (location.hash === '#feed-actual') expand(true);
    window.addEventListener('hashchange', () => { if (location.hash === '#feed-actual') expand(true); });
})();
