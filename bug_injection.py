"""Wstrzykiwanie kontrolowanych bugów CSS w PRAWDZIWE strony (Playwright) + dokładne etykiety z DOM.

Po co: model v4 uczył się bugów głównie na syntetyce (gen_dataset.py) i na prawdziwych stronach ich
nie widzi. Tutaj bierzemy prawdziwy wygląd (fonty, kolory, układ) i psujemy go w znany sposób,
więc ramka buga jest dokładnie znana. Klasy i sposób liczenia ramek są zgodne z gen_dataset.py:

    6 bug_clipping       tekst ucięty przez własny kontener (overflow: hidden)   -> ramka kontenera
    7 bug_text_overflow  tekst wychodzi poza element z tłem/ramką                 -> suma ramki i tekstu
    8 bug_overlap        element przesunięty na sąsiada                            -> część wspólna

Elementy z bugiem 6/7 dostają atrybut data-bugai-skip, żeby nie były jednocześnie etykietowane
jako button/link (tak samo robi generator syntetyczny).

Użycie (z collect_real.py):  --inject 3   -> 3 warianty z bugami na każdy widok strony.
"""

from __future__ import annotations

import random
from typing import Any

BUG_TYPES = ("clip", "overflow", "overlap")

# Wspólne funkcje pomocnicze w przeglądarce (doklejane do każdego skryptu).
_HELPERS = """
  const W = innerWidth, H = innerHeight;
  const visible = el => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) < 0.3) return false;
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };
  const inView = (r, m = 2) => r.left >= m && r.top >= m && r.right <= W - m && r.bottom <= H - m;
  const directText = el => [...el.childNodes]
      .filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join(' ').trim();
  const textRect = el => { const g = document.createRange(); g.selectNodeContents(el); return g.getBoundingClientRect(); };
  const related = (a, b) => a === b || a.contains(b) || b.contains(a);
  const onTop = (el, r) => {
    const e = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return !!e && (el === e || el.contains(e));
  };
  const opaque = c => { const m = c.match(/rgba?\\(([^)]+)\\)/); if (!m) return false;
                        const p = m[1].split(',').map(Number); return p.length < 4 || p[3] > 0.15; };
  const hasBox = el => { const s = getComputedStyle(el);
                         return opaque(s.backgroundColor) || parseFloat(s.borderTopWidth) > 0 || s.backgroundImage !== 'none'; };
  const hasContent = el => !!directText(el) || hasBox(el) ||
      ['IMG', 'INPUT', 'BUTTON', 'SELECT', 'TEXTAREA', 'SVG', 'svg', 'VIDEO', 'CANVAS'].includes(el.tagName);
  const busy = el => !!el.closest('[data-bugai]') || !!el.querySelector('[data-bugai]');
"""

INJECT_JS = """
(opts) => {
""" + _HELPERS + """
  const rnd = (a, b) => a + Math.random() * (b - a);
  const pick = arr => arr[Math.floor(Math.random() * arr.length)];
  window.__bugaiUndo = window.__bugaiUndo || [];
  const mutate = (el, css, kind) => {
    window.__bugaiUndo.push([el, el.getAttribute('style')]);
    el.setAttribute('style', (el.getAttribute('style') || '') + ';' + css);
    el.dataset.bugai = kind;
    if (kind !== 'overlap') el.dataset.bugaiSkip = '1';
  };

  const all = [...document.querySelectorAll('body *')].filter(el => {
    if (['SCRIPT', 'STYLE', 'HTML', 'BODY', 'svg', 'SVG', 'path', 'IFRAME'].includes(el.tagName)) return false;
    if (!visible(el)) return false;
    const r = el.getBoundingClientRect();
    return inView(r) && onTop(el, r);
  });
  // Kandydaci tekstowi: element z własnym tekstem, rozsądnego rozmiaru, tekst jednoliniowy.
  const textual = all.filter(el => {
    const t = directText(el), r = el.getBoundingClientRect();
    if (t.length < 6 || r.width < 40 || r.width > 700 || r.height < 12 || r.height > 120) return false;
    const tr = textRect(el);
    return tr.width >= 40 && tr.height <= Math.max(48, r.height * 1.2);
  });

  const applied = [];
  const kinds = opts.kinds;
  for (let i = 0; i < opts.count; i++) {
    const kind = pick(kinds);
    if (kind === 'clip') {
      const el = pick(textual.filter(e => !busy(e)));
      if (!el) continue;
      const r = el.getBoundingClientRect(), tr = textRect(el);
      const inline = getComputedStyle(el).display.startsWith('inline') ? 'display:inline-block;' : '';
      if (Math.random() < 0.6) {          // ucięcie w poziomie: kontener węższy niż tekst
        const w = Math.max(24, Math.round(tr.width * rnd(0.35, 0.7)));
        mutate(el, `${inline}width:${w}px;max-width:${w}px;overflow:hidden;white-space:nowrap;text-overflow:clip`, kind);
      } else {                            // ucięcie w pionie: za niski kontener (litery przecięte)
        const h = Math.max(8, Math.round(tr.height * rnd(0.45, 0.7)));
        mutate(el, `${inline}height:${h}px;max-height:${h}px;overflow:hidden;white-space:nowrap;line-height:${Math.round(tr.height)}px`, kind);
      }
      applied.push(kind);
    } else if (kind === 'overflow') {
      // Przepełnienie widać tylko na elemencie z tłem lub ramką (inaczej tekst wygląda normalnie).
      const el = pick(textual.filter(e => !busy(e) && hasBox(e)));
      if (!el) continue;
      const r = el.getBoundingClientRect(), tr = textRect(el);
      const inline = getComputedStyle(el).display.startsWith('inline') ? 'display:inline-block;' : '';
      if (Math.random() < 0.5) {          // za wąski element
        const w = Math.max(20, Math.round(tr.width * rnd(0.35, 0.65)));
        mutate(el, `${inline}width:${w}px;min-width:0;max-width:${w}px;overflow:visible;white-space:nowrap;padding-left:2px;padding-right:2px`, kind);
      } else {                            // za duży font w elemencie o stałym rozmiarze
        const fs = parseFloat(getComputedStyle(el).fontSize) * rnd(1.7, 2.6);
        mutate(el, `${inline}width:${Math.round(r.width)}px;height:${Math.round(r.height)}px;overflow:visible;white-space:nowrap;font-size:${fs.toFixed(1)}px`, kind);
      }
      applied.push(kind);
    } else if (kind === 'overlap') {
      const cands = all.filter(e => {
        if (busy(e)) return false;
        const s = getComputedStyle(e), r = e.getBoundingClientRect();
        return s.position === 'static' && hasContent(e) && r.width >= 40 && r.width <= 600 && r.height >= 16 && r.height <= 250;
      });
      // Przesuwamy element w stronę konkretnego sąsiada z treścią (losowy kierunek zwykle trafia w puste tło).
      const center = r => [r.left + r.width / 2, r.top + r.height / 2];
      let done = false;
      for (let tries = 0; tries < 8 && !done; tries++) {
        const el = pick(cands);
        if (!el) break;
        const r = el.getBoundingClientRect(), [ax, ay] = center(r);
        const near = all.filter(n => {
          if (related(n, el) || busy(n) || !hasContent(n)) return false;
          const q = n.getBoundingClientRect(), [nx, ny] = center(q);
          return q.width * q.height <= 3 * r.width * r.height && q.width >= 16 && q.height >= 12
              && Math.hypot(nx - ax, ny - ay) < 260;
        });
        const n = pick(near);
        if (!n) continue;
        const [nx, ny] = center(n.getBoundingClientRect()), f = rnd(0.45, 0.8);
        const dx = Math.round((nx - ax) * f), dy = Math.round((ny - ay) * f);
        mutate(el, `position:relative;left:${dx}px;top:${dy}px;z-index:2147483000`, kind);
        applied.push(kind);
        done = true;
      }
    }
  }
  return applied;
}
"""

MEASURE_JS = """
() => {
""" + _HELPERS + """
  const out = [];
  const push = (c, l, t, r, b) => {
    const a = (r - l) * (b - t);
    const L = Math.max(0, l), T = Math.max(0, t), R = Math.min(W, r), B = Math.min(H, b);
    const w = R - L, h = B - T;
    if (a <= 0 || w < 6 || h < 6 || (w * h) / a < 0.7) return false;
    out.push([c, (L + w / 2) / W, (T + h / 2) / H, w / W, h / H]);
    return true;
  };
  for (const el of document.querySelectorAll('[data-bugai]')) {
    const kind = el.dataset.bugai, b = el.getBoundingClientRect();
    if (!visible(el)) continue;
    if (kind === 'clip') {
      // Bug istnieje tylko, gdy tekst faktycznie się nie mieści.
      if (el.scrollWidth > el.clientWidth + 3 || el.scrollHeight > el.clientHeight + 2) {
        if (onTop(el, b)) push(6, b.left, b.top, b.right, b.bottom);
      }
    } else if (kind === 'overflow') {
      const t = textRect(el);
      if (t.width > b.width * 1.15 + 4 || t.height > b.height * 1.15 + 4) {
        push(7, Math.min(b.left, t.left), Math.min(b.top, t.top), Math.max(b.right, t.right), Math.max(b.bottom, t.bottom));
      }
    } else if (kind === 'overlap') {
      // Szukamy elementu z treścią pod przesuniętym elementem (siatka 6x6 punktów).
      const seen = new Map();
      for (let i = 1; i <= 6; i++) for (let j = 1; j <= 6; j++) {
        const x = b.left + b.width * i / 7, y = b.top + b.height * j / 7;
        if (x < 0 || y < 0 || x >= W || y >= H) continue;
        for (const n of document.elementsFromPoint(x, y)) {
          if (n === document.body || n === document.documentElement || related(n, el)) continue;
          if (!hasContent(n) || seen.has(n)) continue;
          const r = n.getBoundingClientRect();
          if (r.width * r.height > 3 * b.width * b.height) continue;   // duży kontener (karta, sekcja) to nie bug
          seen.set(n, r);
        }
      }
      let best = null, area = 0;
      for (const r of seen.values()) {
        const l = Math.max(b.left, r.left), t = Math.max(b.top, r.top);
        const rr = Math.min(b.right, r.right), bt = Math.min(b.bottom, r.bottom);
        const a = Math.max(0, rr - l) * Math.max(0, bt - t);
        // Część wspólna musi być wyraźna: >= 25% mniejszego z dwóch elementów.
        const minArea = Math.min(b.width * b.height, r.width * r.height);
        if (rr - l > 12 && bt - t > 12 && a >= 0.25 * minArea && a > area) { area = a; best = [l, t, rr, bt]; }
      }
      if (best) push(8, ...best);
    }
  }
  return out;
}
"""

UNDO_JS = """
() => {
  const undo = window.__bugaiUndo || [];
  for (const [el, style] of undo.reverse()) {
    if (style === null) el.removeAttribute('style'); else el.setAttribute('style', style);
    delete el.dataset.bugai;
    delete el.dataset.bugaiSkip;
  }
  window.__bugaiUndo = [];
  return undo.length;
}
"""


def inject(page: Any, count: int, kinds: tuple[str, ...] = BUG_TYPES) -> list[str]:
    """Wstrzykuje do `count` bugów (losowe typy z `kinds`). Zwraca listę zastosowanych typów."""
    return page.evaluate(INJECT_JS, {"count": count, "kinds": list(kinds)})


def measure(page: Any) -> list[list[float]]:
    """Etykiety YOLO [klasa, xc, yc, w, h] tylko dla bugów, które faktycznie są widoczne."""
    return page.evaluate(MEASURE_JS)


def undo(page: Any) -> int:
    return page.evaluate(UNDO_JS)


def random_count(max_bugs: int) -> int:
    return random.randint(1, max(1, max_bugs))
