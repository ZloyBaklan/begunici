// Phones use the server-rendered photographs directly. Only build the
// desktop viewer when it can be seen, including after a rotation.
export function mountGallery(mast, motion, signal) {
  const cuts = document.querySelector('.surface:not(.outgoing) .cuts');
  if (!cuts) return;
  const wide = matchMedia('(min-width:921px)');
  if (!wide.matches) {
    wide.addEventListener('change', () => mountGallery(mast, motion, signal), {once: true, signal});
    return;
  }
  const viewer = cuts.querySelector('.viewer');
  const roll = cuts.querySelector('.roll');
  const closeup = cuts.querySelector('.closeup');
  const strip = cuts.querySelector('.negatives');
  const rows = [...cuts.querySelectorAll('.roll .item')];
  let active = -1;
  let scrollTarget = null;
  let releaseTimer;
  function releaseScroll() {
    clearTimeout(releaseTimer);
    scrollTarget = null;
  }

  function centerThumb(index) {
    const button = strip.children[index];
    const thumb = button.getBoundingClientRect();
    const box = strip.getBoundingClientRect();
    const offset = thumb.left - box.left + (thumb.width - box.width) / 2;
    const smooth = motion.matches && Math.abs(offset) < box.width;
    strip.scrollTo({left: strip.scrollLeft + offset, behavior: smooth ? 'smooth' : 'instant'});
  }

  function select(index) {
    if (active === index || !wide.matches) return;
    const previous = active;
    const photo = closeup.children[index];
    if (!photo.hasAttribute('src')) photo.src = rows[index].querySelector('img').src;
    active = index;
    rows.forEach((row, i) => {
      row.classList.toggle('selected', i === index);
      closeup.children[i].classList.toggle('previous', i === previous);
      closeup.children[i].classList.toggle('selected', i === index);
      strip.children[i].setAttribute('aria-pressed', String(i === index));
    });
    centerThumb(index);
  }

  function reveal(index) {
    const row = rows[index];
    const rect = row.getBoundingClientRect();
    const top = mast.offsetHeight + 10;
    const panel = viewer.getBoundingClientRect();
    if (rect.top < top || rect.bottom > innerHeight || panel.top < top || panel.bottom > innerHeight) {
      // Keep the controls visible even when the selection wraps from first to last.
      const list = roll.getBoundingClientRect();
      const center = (rect.top + rect.bottom - top - innerHeight) / 2;
      const end = list.bottom - panel.height - top;
      const offset = Math.max(list.top - top, Math.min(center, end));
      // A short step can scroll continuously. A wrap across the entire list
      // should not flash every intervening product.
      const smooth = motion.matches && Math.abs(offset) < innerHeight;
      scrollTarget = smooth ? window.scrollY + offset : null;
      window.scrollBy({top: offset, behavior: smooth ? 'smooth' : 'instant'});
      clearTimeout(releaseTimer);
      if (smooth) releaseTimer = setTimeout(releaseScroll, 650);
    }
    lastY = window.scrollY;
    select(index);
  }

  cuts.querySelectorAll('.step').forEach(button => {
    button.addEventListener('click', () => {
      reveal((active + Number(button.dataset.step) + rows.length) % rows.length);
    });
  });
  rows.forEach((row, index) => {
    const image = row.querySelector('img');
    const large = new Image();
    large.alt = '';
    large.decoding = 'async';
    closeup.append(large);
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-label', row.querySelector('h2').textContent);
    button.append(image.cloneNode());
    button.firstChild.alt = '';
    strip.append(button);
    button.addEventListener('click', () => reveal(index));
    button.addEventListener('keydown', e => {
      if (!['ArrowLeft', 'ArrowRight'].includes(e.key)) return;
      e.preventDefault();
      const next = (index + (e.key === 'ArrowRight' ? 1 : -1) + rows.length) % rows.length;
      strip.children[next].focus({ preventScroll: true });
      reveal(next);
    });
    row.addEventListener('pointermove', e => {
      if (e.pointerType === 'mouse') select(index);
    });
    row.addEventListener('focusin', () => select(index));
    row.addEventListener('click', () => select(index));
  });

  // Keep the picture paired with a visible row when scrolling through the list.
  let lastY = window.scrollY;
  let frame = 0;
  function follow() {
    frame = 0;
    if (signal.aborted || !wide.matches || lastY === window.scrollY) return;
    if (scrollTarget !== null) {
      if (Math.abs(window.scrollY - scrollTarget) < 1) releaseScroll();
      lastY = window.scrollY;
      return;
    }
    lastY = window.scrollY;
    const rect = cuts.getBoundingClientRect();
    const top = mast.offsetHeight;
    if (rect.top > innerHeight || rect.bottom < top) return;
    // A visible choice stays selected. Only change photos as a row leaves
    // the viewport, including on tall screens.
    const current = rows[active].getBoundingClientRect();
    const edge = Math.min(60, current.height / 2);
    if (current.bottom > top + edge && current.top < innerHeight - edge) return;
    const target = current.bottom <= top + edge ? top + edge : innerHeight - edge;
    const index = rows.findIndex(row => row.getBoundingClientRect().bottom >= target);
    select(index < 0 ? rows.length - 1 : index);
  }
  function sync() {
    if (wide.matches) {
      select(Math.max(0, active));
      lastY = -1;
      follow();
      centerThumb(active);
    }
  }
  cuts.classList.add('ready');
  sync();
  window.addEventListener('resize', sync, {signal});
  window.addEventListener('wheel', releaseScroll, {passive: true, signal});
  window.addEventListener('touchstart', releaseScroll, {passive: true, signal});
  signal.addEventListener('abort', () => {
    cancelAnimationFrame(frame);
    releaseScroll();
  }, {once: true});
  window.addEventListener('scroll', () => {
    if (!frame && wide.matches) frame = requestAnimationFrame(follow);
  }, {passive: true, signal});
}
