"""Selectors beyond CSS, for the methods of live pages and frames.

    page.click("text=Log in")                    # visible text
    page.click('role=button[name="Save"]')       # ARIA role and accessible name
    page.text("xpath=//table//tr[2]/td[1]")      # XPath; "//..." works too
    page.click("@e3")                            # a ref from page.outline()

`query(selector)` turns a selector into a JavaScript expression for the first matching
element (or every one), which the methods in actions.py put into their scripts. A CSS
selector becomes `document.querySelector(...)`, exactly what it was before; only the other
kinds bring code of their own.
"""

import json
import re

_REF = re.compile(r"@e[0-9]+")
_ROLE_NAME = re.compile(r"[a-z][a-z-]*")
# States a role selector can ask for, and the type of their value.
_STATES = {"level": int, "checked": bool, "disabled": bool, "expanded": bool}
_STATES |= {"selected": bool, "pressed": bool}


def is_ref(selector: str) -> bool:
    """Whether the selector is a ref from `outline()`, such as "@e3"."""
    return selector[:2] == "@e" and _REF.fullmatch(selector) is not None


def _kind(selector: str) -> str:
    if selector[:5] == "text=":
        return "text"
    if selector[:5] == "role=":
        return "role"
    if selector[:6] == "xpath=" or selector[:2] == "//" or selector[:3] == "(//":
        return "xpath"
    if is_ref(selector):
        return "ref"
    return "css"


def _words(text: str) -> str:
    return " ".join(text.split())


def parse_role(selector: str) -> tuple[str, str | None, str, dict]:
    """'role=button[name="Save"][level=2]' -> (role, name, "exact" or "contains", states).

    The name is compared without regard to case or runs of whitespace: `name="Save"` asks
    for that whole name, `name*="sav"` for a name that contains it. States are `level`,
    `checked`, `disabled`, `expanded`, `selected` and `pressed`; a bare `[checked]` means
    true. Raises ValueError for anything else.
    """
    rest = selector[5:]
    found = _ROLE_NAME.match(rest)
    if found is None:
        raise ValueError(f"{selector!r}: a role selector starts with a role, as in role=button")
    role, position = found.group(), found.end()
    name: str | None = None
    mode = "exact"
    states: dict = {}
    while position < len(rest):
        if rest[position] != "[":
            raise ValueError(f"{selector!r}: expected '[' at {rest[position:]!r}")
        key = re.compile(r"\s*([a-z]+)\s*(\*?=)?\s*").match(rest, position + 1)
        if key is None or not key.group(1):
            raise ValueError(f"{selector!r}: expected a name such as [name=...] or [level=2]")
        attribute, operator, position = key.group(1), key.group(2), key.end()
        value: str | None = None
        if operator:
            if position < len(rest) and rest[position] in "\"'":
                quote, end, chars = rest[position], position + 1, []
                while end < len(rest) and rest[end] != quote:
                    if rest[end] == "\\" and end + 1 < len(rest):
                        end += 1
                    chars.append(rest[end])
                    end += 1
                if end >= len(rest):
                    raise ValueError(f"{selector!r}: a quoted value is not closed")
                value, position = "".join(chars), end + 1
            else:
                bare = re.compile(r"[^\]\s]*").match(rest, position)
                value, position = bare.group(), bare.end()
        closing = re.compile(r"\s*\]").match(rest, position)
        if closing is None:
            raise ValueError(f"{selector!r}: expected ']' after [{attribute}...")
        position = closing.end()
        if attribute == "name":
            if value is None:
                raise ValueError(f'{selector!r}: [name] needs a value, as in [name="Save"]')
            name, mode = _words(value).lower(), "contains" if operator == "*=" else "exact"
        elif attribute in _STATES:
            if operator == "*=":
                raise ValueError(f"{selector!r}: *= is for names only")
            states[attribute] = _state(selector, attribute, value)
        else:
            raise ValueError(
                f"{selector!r}: unknown [{attribute}]; use name, " + ", ".join(_STATES)
            )
    return role, name, mode, states


def _state(selector: str, attribute: str, value: str | None):
    if _STATES[attribute] is int:
        if value is None or not value.isdigit():
            raise ValueError(f"{selector!r}: [{attribute}] takes a number")
        return int(value)
    if value is None or value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    raise ValueError(f"{selector!r}: [{attribute}] is true or false")


# --- In the page ---------------------------------------------------------------------------
#
# What a screen reader would call an element: its role, its accessible name, whether it is
# shown. A compact form of the ARIA rules that covers ordinary pages; shared by role= and by
# outline().

A11Y = r"""
  const words = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const INPUTS = {button: 'button', submit: 'button', reset: 'button', image: 'button',
    checkbox: 'checkbox', radio: 'radio', range: 'slider', number: 'spinbutton',
    search: 'searchbox', file: 'button', color: 'button'};
  const LANDMARKS = {nav: 'navigation', main: 'main', aside: 'complementary', form: 'form',
    dialog: 'dialog', ul: 'list', ol: 'list', menu: 'list', li: 'listitem', table: 'table',
    tr: 'row', td: 'cell', th: 'columnheader', summary: 'button', details: 'group',
    progress: 'progressbar', meter: 'meter', hr: 'separator', article: 'article',
    option: 'option', textarea: 'textbox', button: 'button', p: 'paragraph', fieldset: 'group',
    figure: 'figure', dl: 'list', dt: 'term', dd: 'definition'};
  const implicit = (e) => {
    const tag = e.localName;
    if (tag === 'a' || tag === 'area') return e.hasAttribute('href') ? 'link' : null;
    if (tag === 'input') {
      const type = (e.getAttribute('type') || 'text').toLowerCase();
      if (type === 'hidden') return null;
      if (e.list && ['text', 'search', 'email', 'tel', 'url'].includes(type)) return 'combobox';
      return INPUTS[type] || 'textbox';
    }
    if (tag === 'select') return e.multiple || e.size > 1 ? 'listbox' : 'combobox';
    if (/^h[1-6]$/.test(tag)) return 'heading';
    if (tag === 'img') return e.getAttribute('alt') === '' ? null : 'img';
    if (tag === 'header' || tag === 'footer') {
      if (e.closest('article, aside, main, nav, section')) return null;
      return tag === 'header' ? 'banner' : 'contentinfo';
    }
    if (tag === 'section') return e.hasAttribute('aria-label') ||
      e.hasAttribute('aria-labelledby') ? 'region' : null;
    if (LANDMARKS[tag]) return LANDMARKS[tag];
    if (e.isContentEditable && !(e.parentElement && e.parentElement.isContentEditable))
      return 'textbox';
    return null;
  };
  const roleOf = (e) => {
    const given = (e.getAttribute('role') || '').trim().split(/\s+/)[0].toLowerCase();
    if (given) return given === 'none' || given === 'presentation' ? null : given;
    return implicit(e);
  };
  const INLINE = new Set(['a', 'abbr', 'b', 'bdi', 'bdo', 'cite', 'code', 'data', 'dfn', 'em',
    'i', 'kbd', 'label', 'mark', 'q', 's', 'samp', 'small', 'span', 'strong', 'sub', 'sup',
    'time', 'u', 'var']);
  const SILENT = new Set(['script', 'style', 'noscript', 'template', 'svg', 'select']);
  const said = (node) => {
    let out = '';
    for (const child of node.childNodes) {
      if (child.nodeType === 3) out += child.data;
      if (child.nodeType !== 1 || SILENT.has(child.localName)) continue;
      if (child.getAttribute('aria-hidden') === 'true' || child.hidden) continue;
      if (child.localName === 'img') { out += ' ' + (child.getAttribute('alt') || '') + ' '; continue; }
      if (child.localName === 'input') { out += ' ' + (child.value || '') + ' '; continue; }
      const label = child.getAttribute('aria-label');
      const inner = label ? label : said(child);
      out += INLINE.has(child.localName) ? inner : ' ' + inner + ' ';
    }
    return out;
  };
  const FROM_CONTENT = new Set(['button', 'link', 'heading', 'checkbox', 'radio', 'switch',
    'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'option', 'treeitem', 'cell',
    'columnheader', 'rowheader', 'row', 'tooltip', 'listitem', 'term', 'gridcell']);
  const nameOf = (e) => {
    const ids = e.getAttribute('aria-labelledby');
    if (ids) {
      const named = words(ids.split(/\s+/).map((id) => {
        const target = e.ownerDocument.getElementById(id);
        return target ? said(target) : '';
      }).join(' '));
      if (named) return named;
    }
    const label = words(e.getAttribute('aria-label'));
    if (label) return label;
    const tag = e.localName, type = (e.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && ['button', 'submit', 'reset'].includes(type))
      return words(e.value) || (type === 'submit' ? 'Submit' : type === 'reset' ? 'Reset' : '');
    if (tag === 'input' && type === 'image') return words(e.alt) || 'Submit';
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const labels = words([...(e.labels || [])].map(said).join(' '));
      return labels || words(e.getAttribute('title')) || words(e.getAttribute('placeholder'));
    }
    if (tag === 'img' || tag === 'area') return words(e.getAttribute('alt') || e.getAttribute('title'));
    if (tag === 'fieldset') {
      const legend = e.querySelector(':scope > legend');
      if (legend) return words(said(legend));
    }
    if (FROM_CONTENT.has(roleOf(e)) || tag === 'summary') {
      const text = words(said(e));
      if (text) return text;
    }
    return words(e.getAttribute('title'));
  };
  const shown = (e) => {
    if (e.closest('[aria-hidden="true"], [inert]')) return false;
    if (e.checkVisibility) return e.checkVisibility({checkVisibilityCSS: true, visibilityProperty: true});
    const style = getComputedStyle(e);
    return style.display !== 'none' && style.visibility !== 'hidden';
  };
  const stateOf = (e, state) => {
    const aria = (name) => e.getAttribute('aria-' + name);
    if (state === 'level') {
      const level = parseInt(aria('level'), 10);
      return level || (/^h[1-6]$/.test(e.localName) ? +e.localName[1] : null);
    }
    if (state === 'checked') return e.localName === 'input' ? e.checked : aria('checked') === 'true';
    if (state === 'disabled') return !!e.disabled || aria('disabled') === 'true';
    if (state === 'expanded') return aria('expanded') === 'true';
    if (state === 'selected') return e.localName === 'option' ? e.selected : aria('selected') === 'true';
    if (state === 'pressed') return aria('pressed') === 'true';
    return null;
  };
"""

_TEXT = r"""((needle, exact, every) => {
  const words = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const skipped = new Set(['script', 'style', 'noscript', 'template', 'head', 'title']);
  // The text an element shows: textContent would also give the source of its scripts and
  // styles, and <body> would then "hold" whatever a script says.
  const known = new Map();
  const own = (e) => {
    if (e.localName === 'input' && /^(button|submit|reset)$/i.test(e.type)) return e.value;
    if (known.has(e)) return known.get(e);
    let text = '';
    const walker = document.createTreeWalker(e, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
      acceptNode: (node) => node.nodeType === 1 && skipped.has(node.localName)
        ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT,
    });
    for (let node = walker.nextNode(); node; node = walker.nextNode())
      if (node.nodeType === 3) text += node.data;
    known.set(e, text);
    return text;
  };
  const holds = (e) => (exact ? words(own(e)) : words(own(e)).toLowerCase()).includes(needle);
  const fits = (e) => exact ? words(own(e)) === needle : holds(e);
  const shown = (e) => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden';
  };
  let found = [];
  // The innermost elements that hold the text: an element whose child holds it too is not one.
  const visit = (e) => {
    let inner = false;
    for (const child of e.children) {
      if (!skipped.has(child.localName) && holds(child) && visit(child)) {
        inner = true;
        if (!every && found.length) return true;
      }
    }
    if (inner || !fits(e)) return inner;
    if (shown(e)) found.push(e);
    return true;
  };
  const root = document.body || document.documentElement;
  if (root && holds(root)) visit(root);
  // Input buttons show their value, which is in no element's text.
  const buttons = [...document.querySelectorAll('input[type=button i], input[type=submit i], input[type=reset i]')]
    .filter((e) => fits(e) && shown(e));
  if (buttons.length) {
    found = found.concat(buttons).sort((a, b) =>
      a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
  }
  return every ? found : (found[0] ?? null);
})"""

_ROLE = (
    r"""((role, name, mode, states, every) => {"""
    + A11Y
    + r"""
  const found = [];
  for (const e of document.querySelectorAll('*')) {
    if (roleOf(e) !== role || !shown(e)) continue;
    if (name !== null) {
      const own = nameOf(e).toLowerCase();
      if (mode === 'exact' ? own !== name : !own.includes(name)) continue;
    }
    if (Object.entries(states).some(([state, value]) => {
      const actual = stateOf(e, state);
      return typeof value === 'boolean' ? !!actual !== value : actual !== value;
    })) continue;
    if (!every) return e;
    found.push(e);
  }
  return every ? found : null;
})"""
)

_XPATH = r"""((path, every) => {
  const result = document.evaluate(path, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
  const found = [];
  for (let i = 0; i < result.snapshotLength; i++) {
    const node = result.snapshotItem(i);
    if (node.nodeType !== 1) continue;
    if (!every) return node;
    found.push(node);
  }
  return every ? found : null;
})"""

# Refs live in leanpage's own JavaScript world of the document (see Actions._isolated), where
# the page's scripts cannot see or change them.
REFS = "globalThis.__leanpageRefs"
_REF_FIND = r"""((ref, every) => {
  const e = REFS?.get(ref);
  if (e === undefined)
    throw new Error(`No element @${ref} here: refs come from this page's latest outline()`);
  const found = e.isConnected ? e : null;
  return every ? (found ? [found] : []) : found;
})""".replace("REFS", REFS)


# page.outline(): the elements a person can use, a line each, with refs; headings between
# them. Runs in leanpage's own world, where it keeps the refs.
OUTLINE = (
    r"""((limit, inView) => {"""
    + A11Y
    + r"""
  const USABLE = new Set(['button', 'link', 'checkbox', 'radio', 'switch', 'tab', 'menuitem',
    'menuitemcheckbox', 'menuitemradio', 'option', 'combobox', 'textbox', 'searchbox',
    'slider', 'spinbutton', 'treeitem', 'listbox']);
  const VALUED = new Set(['textbox', 'searchbox', 'spinbutton', 'slider', 'combobox']);
  const TICKED = new Set(['checkbox', 'radio', 'switch', 'menuitemcheckbox', 'menuitemradio']);
  const SKIPPED = new Set(['script', 'style', 'noscript', 'template', 'head', 'svg', 'math']);
  const width = innerWidth, height = innerHeight;
  const cut = (text, size) => text.length > size ? text.slice(0, size - 1) + '…' : text;
  const quoted = (text, size = 80) => JSON.stringify(cut(text, size));
  const area = (e) => {
    const r = e.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return r;
    // A styled checkbox hides its input and shows its label.
    const label = (e.labels || [])[0];
    const shown = label && label.getBoundingClientRect();
    return shown && shown.width > 0 && shown.height > 0 ? shown : null;
  };
  const describe = (e, role) => {
    const parts = [role];
    const name = nameOf(e);
    if (name) parts.push(quoted(name));
    const tag = e.localName, type = (e.getAttribute('type') || '').toLowerCase();
    if (tag === 'select') {
      const chosen = [...e.selectedOptions].map((o) => words(o.label)).join(', ');
      if (chosen) parts.push('value=' + quoted(chosen));
      const options = [...e.options].map((o) => words(o.label));
      const shownOptions = options.slice(0, 12).join(' | ') + (options.length > 12 ? ' | …' : '');
      parts.push('options=' + quoted(shownOptions, 160));
    } else if (VALUED.has(role)) {
      const value = 'value' in e && typeof e.value === 'string' ? e.value
        : e.isContentEditable ? e.innerText : e.getAttribute('aria-valuenow') || '';
      if (value && type === 'password') parts.push('filled');
      else if (value) parts.push('value=' + quoted(value));
    }
    if (TICKED.has(role)) {
      const mixed = e.indeterminate || e.getAttribute('aria-checked') === 'mixed';
      if (mixed) parts.push('mixed');
      else if (stateOf(e, 'checked')) parts.push('checked');
    }
    if ((role === 'tab' || role === 'option' || role === 'treeitem') && stateOf(e, 'selected'))
      parts.push('selected');
    if (stateOf(e, 'pressed')) parts.push('pressed');
    const expanded = e.getAttribute('aria-expanded');
    if (expanded) parts.push(expanded === 'true' ? 'expanded' : 'collapsed');
    if (stateOf(e, 'disabled')) parts.push('disabled');
    if (e.required || e.getAttribute('aria-required') === 'true') parts.push('required');
    return parts.join(' ');
  };
  const refs = new Map(), lines = [];
  let more = 0;
  const stack = [document.documentElement];
  while (stack.length) {
    const e = stack.pop();
    if (!e || SKIPPED.has(e.localName)) continue;
    if (e.getAttribute('aria-hidden') === 'true' || e.hasAttribute('inert')) continue;
    if (e.checkVisibility && !e.checkVisibility()) {
      // Not rendered, and nothing inside it is; an input a styled label stands for still is.
      if (!(e.localName === 'input' && /^(checkbox|radio)$/i.test(e.type) && area(e))) continue;
    }
    let role = roleOf(e);
    if (role === 'option' && e.closest('select, datalist')) role = null;
    if (!USABLE.has(role) && role !== 'heading' &&
        (e.hasAttribute('onclick') || (e.tabIndex >= 0 && e.hasAttribute('tabindex'))))
      role = role || 'clickable';
    const listed = USABLE.has(role) || role === 'clickable';
    if (role === 'heading' || listed) {
      const r = area(e);
      const visible = r && getComputedStyle(e).visibility !== 'hidden' &&
        (!inView || (r.bottom > 0 && r.right > 0 && r.top < height && r.left < width));
      if (visible && role === 'heading') {
        const text = nameOf(e);
        const level = Math.min(stateOf(e, 'level') || 2, 6);
        if (text) lines.push('#'.repeat(level) + ' ' + cut(text, 100));
      } else if (visible) {
        if (limit !== null && refs.size >= limit) more++;
        else {
          const ref = 'e' + (refs.size + 1);
          refs.set(ref, e);
          lines.push('@' + ref + ' ' + describe(e, role));
        }
      }
    }
    if (e.localName === 'select') continue;  // Its options are listed with it.
    const children = [...e.children];
    if (e.shadowRoot) children.unshift(...e.shadowRoot.children);
    for (let i = children.length - 1; i >= 0; i--) stack.push(children[i]);
  }
  REFS = refs;
  if (more) lines.push(`… ${more} more; outline(limit=None) lists them all`);
  return lines.join('\n');
})""".replace("REFS =", REFS + " =")
)


def query(selector: str, every: bool = False) -> str:
    """A JavaScript expression for the first element `selector` matches, or null; with
    `every`, an array (CSS: a NodeList) of all of them."""
    kind = _kind(selector)
    if kind == "css":
        return f"document.querySelector{'All' if every else ''}({json.dumps(selector)})"
    flag = "true" if every else "false"
    if kind == "text":
        needle = selector[5:]
        exact = len(needle) >= 2 and needle[0] == needle[-1] and needle[0] in "\"'"
        needle = _words(needle[1:-1] if exact else needle)
        if not exact:
            needle = needle.lower()
        if not needle:
            raise ValueError(f"{selector!r}: text= needs some text")
        return f"{_TEXT}({json.dumps(needle)}, {'true' if exact else 'false'}, {flag})"
    if kind == "role":
        role, name, mode, states = parse_role(selector)
        arguments = ", ".join(json.dumps(item) for item in (role, name, mode, states))
        return f"{_ROLE}({arguments}, {flag})"
    if kind == "xpath":
        path = selector[6:] if selector.startswith("xpath=") else selector
        return f"{_XPATH}({json.dumps(path)}, {flag})"
    return f"{_REF_FIND}({json.dumps(selector[1:])}, {flag})"
