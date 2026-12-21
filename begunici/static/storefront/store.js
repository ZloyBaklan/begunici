import {mountGallery} from './gallery.js';

const mast = document.querySelector('.mast');
const nav = mast.querySelector('nav');
const motion = matchMedia('(prefers-reduced-motion: no-preference)');
const tabs = new Map([...nav.querySelectorAll('a')].map(a => [a.pathname, a]));
const main = document.querySelector('main');
let section = new AbortController();
let shownPath = location.pathname;
let pending;

function pin() {
  mast.classList.toggle('pinned', window.scrollY > 0);
}
pin();
window.addEventListener('scroll', pin, {passive: true});
mountGallery(mast, motion, section.signal);

// One permanent highlight. Only its clipping rectangle moves. A new click
// retargets the current transition, even if the previous page is still loading.
const layer = document.createElement('span');
layer.className = 'nav-highlight';
layer.setAttribute('aria-hidden', 'true');
const clips = new Map();
let selected = tabs.get(shownPath);

function layoutRail() {
  const box = nav.getBoundingClientRect();
  const style = getComputedStyle(selected);
  const labels = [];
  for (const link of tabs.values()) {
    const rect = link.getBoundingClientRect();
    const label = document.createElement('span');
    label.textContent = link.innerText.trim();
    label.style.left = (rect.left - box.left) + 'px';
    label.style.width = rect.width + 'px';
    labels.push(label);
    const inset = [rect.top - box.top, box.right - rect.right, box.bottom - rect.bottom, rect.left - box.left];
    clips.set(link, 'inset(' + inset.map(n => n + 'px').join(' ') + ' round 32px)');
  }
  layer.classList.remove('moving');
  layer.style.font = style.font;
  layer.style.letterSpacing = style.letterSpacing;
  layer.replaceChildren(...labels);
  layer.style.clipPath = clips.get(selected);
  if (!layer.isConnected) {
    nav.append(layer);
    nav.classList.add('enhanced');
  }
}

function highlight(link) {
  selected = link;
  layer.classList.add('moving');
  layer.style.clipPath = clips.get(link);
}

if (selected && window.ResizeObserver && CSS.supports('clip-path', 'inset(0 round 20px)')) {
  layoutRail();
  // Ignore height-only viewport changes when mobile browser controls move.
  const sizes = new ResizeObserver(layoutRail);
  for (const link of tabs.values()) sizes.observe(link);
  document.fonts.ready.then(layoutRail);
}

// Remember scroll positions per history entry, including multiple visits to
// the same catalogue. Fragment links still work on a direct server request.
let entry = history.state?.storeEntry ?? 0;
let sequence = entry;
const positions = new Map();
history.replaceState({...history.state, storeEntry: entry}, '');
history.scrollRestoration = 'manual';

function restorePosition(url, savedY, smooth) {
  const target = url.hash && document.getElementById(url.hash.slice(1));
  const behavior = smooth && motion.matches ? 'smooth' : 'instant';
  if (savedY !== undefined || !target) {
    window.scrollTo({top: savedY ?? 0, behavior});
  } else {
    target.scrollIntoView({block: 'start', behavior});
  }
  if (!nav.contains(document.activeElement)) {
    (target?.hasAttribute('tabindex') ? target : main).focus({preventScroll: true});
  }
  pin();
}

async function loadSection(url, signal) {
  // Always ask Django for the current catalogue, prices and uploaded photos.
  const response = await fetch(url, {signal, cache: 'no-store', mode: 'same-origin'});
  if (!response.ok || response.redirected) throw new Error('Unexpected storefront response');
  const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
  const content = doc.querySelector('main[data-page] > .surface');
  const active = doc.querySelector('.mast nav a[aria-current]');
  if (!content || active?.pathname !== url.pathname) throw new Error('Not a storefront page');
  return {content, page: content.parentElement.dataset.page, title: doc.title};
}

function commitAddress(url, restore) {
  positions.set(entry, window.scrollY);
  if (restore) {
    entry = history.state?.storeEntry ?? ++sequence;
    sequence = Math.max(sequence, entry);
  } else if (url.href !== location.href) {
    entry = ++sequence;
    history.pushState({storeEntry: entry}, '', url);
  }
}

// Cross-fade only the previous viewport. The incoming section is already
// painted beneath it, so there is no empty frame or temporary layout gap.
function showSection({content, title, page}, link) {
  main.querySelector('.outgoing')?.remove();
  const old = main.firstElementChild;
  const scroll = window.scrollY;
  const height = mast.offsetHeight;
  section.abort();
  section = new AbortController();
  document.body.classList.replace(main.dataset.page, page);
  main.dataset.page = page;
  document.title = title;
  nav.querySelector('[aria-current]').removeAttribute('aria-current');
  link.setAttribute('aria-current', 'page');
  shownPath = link.pathname;

  if (motion.matches && old.animate && 'inert' in old) {
    old.inert = true;
    old.setAttribute('aria-hidden', 'true');
    old.querySelectorAll('[id]').forEach(node => node.removeAttribute('id'));
    old.style.setProperty('--header', height + 'px');
    old.classList.add('outgoing');
    main.prepend(content);
    old.scrollTop = scroll;
    const fade = old.animate([{opacity: 1}, {opacity: 0}], {
      duration: 155, easing: 'ease-in-out', fill: 'forwards',
    });
    fade.onfinish = fade.oncancel = () => old.remove();
  } else {
    main.replaceChildren(content);
  }
  mountGallery(mast, motion, section.signal);
}

async function visit(url, restore = false) {
  pending?.abort();
  const link = tabs.get(url.pathname);
  highlight(link);
  if (url.pathname === shownPath) {
    commitAddress(url, restore);
    restorePosition(url, restore ? positions.get(entry) : undefined, !restore);
    return;
  }

  const request = new AbortController();
  pending = request;
  const {signal} = request;
  try {
    // Fetch during the slide. Avoid relaying out a long catalogue while the
    // indicator is moving, particularly on slower touch devices.
    const slide = layer.getAnimations?.().find(a => a.transitionProperty === 'clip-path');
    const [next] = await Promise.all([
      loadSection(url, signal),
      slide?.finished.catch(() => {}), // A second tap can retarget the slide.
    ]);
    if (signal.aborted) return;
    commitAddress(url, restore);
    showSection(next, link);
    restorePosition(url, restore ? positions.get(entry) : undefined, false);
  } catch (error) {
    if (!signal.aborted) {
      // A regular navigation also works if a new deployment changes the markup.
      if (restore || url.href === location.href) location.reload();
      else location.assign(url.href);
    }
  } finally {
    if (pending === request) pending = null;
  }
}

// Only enhance the five public routes. Keep open-in-new-tab, downloads,
// external maps, e-mail, telephone and all other application links native.
document.addEventListener('click', event => {
  if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
      event.shiftKey || event.altKey) return;
  const a = event.target.closest('a[href]');
  if (!a || a.target || a.hasAttribute('download')) return;
  const url = new URL(a.href);
  if (url.origin !== location.origin || url.search || !tabs.has(url.pathname)) return;
  event.preventDefault();
  visit(url);
});
window.addEventListener('popstate', () => {
  if (tabs.has(location.pathname)) visit(new URL(location.href), true);
});
