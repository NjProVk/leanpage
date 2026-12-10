"""What a visitor sees of a page: its HTML without what its styles hide.

The script runs in leanpage's own JavaScript world, where the page's scripts cannot change
the functions it uses (getComputedStyle and the like).
"""

# The page's HTML without what a visitor does not see, computed from the styles the page
# really has. A stylesheet that has not arrived yet would hide nothing, so one the page is
# still loading is waited for first: until it loads or fails, until the window's load event,
# for 3 seconds at most. A page that has loaded costs nothing extra.
SCRIPT = r"""(async () => {
  if (document.readyState !== 'complete') {
    const pending = [...document.querySelectorAll('link[rel~="stylesheet"]')]
      .filter(link => !link.sheet && !link.disabled && !link.relList.contains('alternate'));
    if (pending.length) {
      const arrived = link => new Promise(done => {
        link.addEventListener('load', done, {once: true});
        link.addEventListener('error', done, {once: true});
      });
      await Promise.race([
        Promise.all(pending.map(arrived)),
        new Promise(done => addEventListener('load', done, {once: true})),
        new Promise(done => setTimeout(done, 3000)),
      ]);
    }
  }
  const SKIPPED = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'LINK', 'META', 'IFRAME',
    'OBJECT', 'EMBED', 'CANVAS']);
  const width = Math.max(document.documentElement.scrollWidth, innerWidth);
  const hidden = (e) => {
    if (e.hidden || e.getAttribute('aria-hidden') === 'true' || e.hasAttribute('inert'))
      return true;
    const style = getComputedStyle(e);
    if (style.display === 'contents') return false;
    if (e.checkVisibility && !e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true,
        opacityProperty: true, visibilityProperty: true})) return true;
    if (style.display === 'none' || style.visibility !== 'visible' || +style.opacity === 0
        || parseFloat(style.fontSize) === 0) return true;
    const r = e.getBoundingClientRect();
    const left = r.left + scrollX, top = r.top + scrollY;
    if ((r.width || r.height) && (left + r.width <= 0 || top + r.height <= 0 || left >= width))
      return true;
    const clipped = style.overflow === 'hidden' || style.overflow === 'clip'
      || style.clip !== 'auto' || (style.clipPath && style.clipPath !== 'none');
    return clipped && r.width <= 1 && r.height <= 1;
  };
  const copy = (from, into) => {
    for (const node of from.childNodes) {
      if (node.nodeType === 3) into.appendChild(document.createTextNode(node.data));
      if (node.nodeType !== 1 || SKIPPED.has(node.tagName) || hidden(node)) continue;
      const clone = node.cloneNode(false);
      into.appendChild(clone);
      if (node.shadowRoot) copy(node.shadowRoot, clone);
      copy(node, clone);
    }
  };
  const root = document.documentElement.cloneNode(false);
  const head = document.createElement('head');
  const base = document.createElement('base');
  base.setAttribute('href', document.baseURI);
  head.appendChild(base);
  if (document.title) {
    const title = document.createElement('title');
    title.textContent = document.title;
    head.appendChild(title);
  }
  const source = document.body || document.documentElement;
  const body = document.createElement('body');
  copy(source, body);
  root.append(head, body);
  return '<!doctype html>' + root.outerHTML;
})()"""
