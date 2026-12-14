// Only foreground work opts in. Background fetches and the scanner run independently.
(() => {
    'use strict';
    const template = document.getElementById('service-loading-template');
    const delay = 400;
    const active = new Map();

    // Keep the mark in the visible part of tall or horizontally scrolled tables.
    function positionBlock(host, overlay) {
        const content = overlay.firstElementChild;
        function position() {
            const rect = host.getBoundingClientRect();
            const top = Math.max(0, -rect.top);
            const bottom = Math.min(host.clientHeight, innerHeight - rect.top);
            const center = Math.max(0, Math.min(host.clientHeight, (top + bottom) / 2));
            const y = Math.max(0, Math.min(host.clientHeight - content.offsetHeight, center - content.offsetHeight / 2));
            overlay.style.transform = 'translate(' + host.scrollLeft + 'px,' + host.scrollTop + 'px)';
            content.style.top = y + 'px';
        }
        position();
        const observer = new ResizeObserver(position);
        observer.observe(host);
        window.addEventListener('scroll', position, true);
        window.addEventListener('resize', position);
        return () => {
            observer.disconnect();
            window.removeEventListener('scroll', position, true);
            window.removeEventListener('resize', position);
        };
    }

    // Each block has one current operation. An older response cannot clear a newer one.
    function begin(target, label) {
        const element = typeof target === 'string' ? document.querySelector(target) : target;
        if (!element) return;
        const host = element.closest('.table-responsive') || element;
        const page = host === document.body;
        active.get(host)?.();
        active.set(host, finish);
        let overlay, detach;
        const showTimer = setTimeout(() => {
            if (!host.isConnected) return finish();
            overlay = template.content.firstElementChild.cloneNode(true);
            if (label) overlay.querySelector('span').textContent = label;
            if (!page) host.classList.add('service-loading-host');
            host.append(overlay);
            if (!page) detach = positionBlock(host, overlay);
        }, delay);
        // A missing navigation event or a stalled connection must never strand a veil.
        // Only the visual indicator expires, not the underlying request.
        const safetyTimer = setTimeout(finish, 15000);
        function finish() {
            if (active.get(host) !== finish) return;
            active.delete(host);
            clearTimeout(showTimer);
            clearTimeout(safetyTimer);
            detach?.();
            overlay?.remove();
            if (overlay && !page) host.classList.remove('service-loading-host');
        }
        return finish;
    }
    window.serviceLoading = {begin};

    function reset() {
        active.forEach(finish => finish());
    }
    function endPage() {
        active.get(document.body)?.();
    }
    window.addEventListener('pagehide', reset);
    window.addEventListener('pageshow', event => { if (event.persisted) reset(); });
    window.addEventListener('keydown', event => { if (event.key === 'Escape') reset(); });
    window.addEventListener('pointerdown', endPage, true);

    function isPage(href) {
        const url = new URL(href, location.href);
        if (url.origin !== location.origin || !/^https?:$/.test(url.protocol)) return false;
        if (/^\/(site|static|media|api)(\/|$)/.test(url.pathname)) return false;
        if (/\/(api|versions|files|certificate|genealogy|print)(\/|$)|export|download|\.[a-z0-9]+$/i.test(url.pathname)) return false;
        return !['export', 'download', 'print'].some(key => url.searchParams.has(key));
    }
    if (window.navigation) {
        // Observe native links, forms, back/forward and location.assign without intercepting them.
        navigation.addEventListener('navigate', event => {
            endPage();
            if (event.defaultPrevented || event.destination.sameDocument || event.hashChange ||
                event.downloadRequest != null || !isPage(event.destination.url)) return;
            const finish = begin(document.body);
            event.signal.addEventListener('abort', finish, {once: true});
        });
        navigation.addEventListener('navigateerror', endPage);
        navigation.addEventListener('navigatesuccess', endPage);
    } else {
        // Older browsers only expose the initiating link or form.
        window.addEventListener('click', event => {
            const a = event.target.closest('a[href]');
            if (!a || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey ||
                event.altKey || event.shiftKey || a.hasAttribute('download') ||
                (a.target && a.target !== '_self') || !isPage(a.href)) return;
            if (a.href.includes('#') && a.href.split('#')[0] === location.href.split('#')[0]) return;
            begin(document.body);
        });
        window.addEventListener('submit', event => {
            const form = event.target;
            const target = event.submitter?.getAttribute('formtarget') ?? form.target;
            const url = event.submitter?.getAttribute('formaction') ?? form.action;
            if (!event.defaultPrevented && (!target || target === '_self') && isPage(url)) begin(document.body);
        });
    }
})();
