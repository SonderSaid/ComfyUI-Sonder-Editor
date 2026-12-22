"""A small fake DOM for the notification presenters (toast stack, run card).

It has no layout: a test sets an element's size, and its rect follows from its fixed
position; overlap and wrapping are checked in the running editor.
``moves`` counts every insertion, so a test can tell an element that was left in
place from one that was taken out and put back."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

MINI_DOM = r'''
import assert from 'node:assert/strict';
let moves = 0;
class El {
    constructor(tag) { this.tagName = tag.toUpperCase(); this._text = ''; this.children = []; this.parentNode = null; this.dataset = {}; this.attributes = {}; this.listeners = {}; this.offsetHeight = 0; this.offsetWidth = 0; this.textWrites = 0;
        const css = {}; this.style = new Proxy(css, { get: (t, k) => k in t ? t[k] : '', set: (t, k, v) => { if (k === 'cssText') { for (const part of String(v).split(';')) { const at = part.indexOf(':'); if (at > 0) t[part.slice(0, at).trim().replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = part.slice(at + 1).trim(); } } else t[k] = String(v); return true; } }); }
    _place(node, at) { node.remove(); moves += 1; node.parentNode = this; this.children.splice(at < 0 ? this.children.length : at, 0, node); return node; }
    append(...nodes) { for (const node of nodes) this._place(node, -1); }
    appendChild(node) { return this._place(node, -1); }
    insertBefore(node, ref) { if (node === ref) return node; node.remove(); return this._place(node, ref ? this.children.indexOf(ref) : -1); }
    replaceChildren(...nodes) { for (const child of [...this.children]) child.remove(); this.append(...nodes); }
    remove() { if (!this.parentNode) return; const a = this.parentNode.children; a.splice(a.indexOf(this), 1); this.parentNode = null; }
    get parentElement() { return this.parentNode; }
    get options() { return this.children; }
    get firstChild() { return this.children[0] || null; }
    get nextSibling() { const a = this.parentNode?.children || []; return a[a.indexOf(this) + 1] || null; }
    contains(node) { for (; node; node = node.parentNode) if (node === this) return true; return false; }
    focus() { document.activeElement = this; }
    getClientRects() { return this.isConnected && visible(this) ? [this.getBoundingClientRect()] : []; }
    get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === document.body; }
    get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
    set textContent(v) { this.replaceChildren(); this._text = String(v); this.textWrites += 1; }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    getAttribute(k) { return this.attributes[k] ?? null; }
    removeAttribute(k) { delete this.attributes[k]; }
    getBoundingClientRect() { const px = k => Number.parseFloat(this.style[k]), [dx = 0, dy = 0] = (String(this.style.transform).match(/-?[\d.]+/g) || []).map(Number), width = this.offsetWidth, height = this.offsetHeight;
        return { width, height, left: dx + (Number.isFinite(px('left')) ? px('left') : window.innerWidth - px('right') - width), top: dy + (Number.isFinite(px('top')) ? px('top') : window.innerHeight - px('bottom') - height) }; }
    addEventListener(k, f) { (this.listeners[k] ||= []).push(f); }
    fire(k, extra = {}) { const e = { type: k, target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...extra }; for (const f of this.listeners[k] || []) f(e); return e; }
}
const walk = (n) => [n, ...n.children.flatMap(walk)];
const byLabel = (root, label) => walk(root).find(n => n.getAttribute('aria-label') === label);
const byText = (root, text) => walk(root).find(n => !n.children.length && n.textContent === text);
const visible = (n) => { for (; n; n = n.parentNode) if (n.style.display === 'none') return false; return true; };
globalThis.document = { createElement: tag => new El(tag), getElementById: () => null, body: new El('body'), head: new El('head') };
globalThis.requestAnimationFrame = fn => fn();
// Timers run only when a test advances the clock.
let clock = 1_000_000, timerId = 0; const timers = new Map();
Date.now = () => clock;
globalThis.setTimeout = (fn, ms) => { timers.set(++timerId, { fn, at: clock + (Number(ms) || 0) }); return timerId; };
globalThis.setInterval = (fn, ms) => { timers.set(++timerId, { fn, at: clock + ms, every: ms }); return timerId; };
globalThis.clearTimeout = globalThis.clearInterval = id => { timers.delete(id); };
const advance = (ms) => { const end = clock + ms; for (;;) { const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0]; if (!due) break; const [id, t] = due; clock = t.at; if (t.every) t.at += t.every; else timers.delete(id); t.fn(); } clock = end; };
const stored = new Map();
globalThis.window = { setTimeout, clearTimeout, setInterval, clearInterval, innerWidth: 1300, innerHeight: 900, listeners: {},
    addEventListener(k, f) { (this.listeners[k] ||= []).push(f); }, removeEventListener(k, f) { this.listeners[k] = (this.listeners[k] || []).filter(g => g !== f); },
    fire(k, e = {}) { for (const f of [...(this.listeners[k] || [])]) f({ type: k, ...e }); },
    localStorage: { getItem: k => stored.get(k) ?? null, setItem: (k, v) => stored.set(k, String(v)), removeItem: k => stored.delete(k) } };
globalThis.localStorage = window.localStorage;
// "observed()" is a size change of everything watched, "observed(el)" of one element.
const observers = new Set();
const observed = (el = null) => { for (const o of [...observers]) if (!el || o.targets.has(el)) o.fn(); };
globalThis.ResizeObserver = class { constructor(fn) { this.fn = fn; this.targets = new Set(); observers.add(this); } observe(el) { this.targets.add(el); } disconnect() { observers.delete(this); } };

const ticking = () => [...timers.values()].filter(t => t.every).length;

const url = name => new URL(name, JS_ROOT).href;
const N = await import(url('editor_notifications.js'));
const M = await import(url('run_feedback_notice.js'));
const R = await import(url('run_status_view.js'));
const L = await import(url('run_log.js'));
const now = () => clock;
const rec = (pid, seq, state, extra = {}) => ({ prompt_id: pid, seq, epoch: 'e1', state, purpose: 'run', host_ids: ['h1'], run_ids: [],
    stage: '', node: '', node_title: '', count: null, waited_ms: 0, elapsed_ms: 0, receipt_rev: 1, ...extra });
const driver = (extra = {}) => M.createRunFeedbackDriver({ page: 'p', ownerMatch: r => (r.host_ids || []).includes('h1'), notify: N.notify, now, ...extra });
const running = (pid, seq, value = 1) => rec(pid, seq, 'running', { stage: 'rendering', count: { value, max: 49 }, elapsed_ms: 100 });
const done = (pid, seq) => rec(pid, seq, 'completed', { terminal: { outcome: 'success', take_saved: true } });
const failed = (pid, seq) => rec(pid, seq, 'failed', { terminal: { outcome: 'error', node_type: 'VAEDecode' } });
'''


def run_js(body, tmp_path, name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node required")
    prelude = MINI_DOM.replace("JS_ROOT", json.dumps((ROOT / "web/js").as_uri() + "/"))
    path = tmp_path / f"{name}.mjs"
    path.write_text(prelude + body + "\nconsole.log('ok'); process.exit(0);\n", encoding="utf-8")
    result = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok"), result.stdout
