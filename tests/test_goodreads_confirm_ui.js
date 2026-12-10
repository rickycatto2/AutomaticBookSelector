/* Isolated synthetic DOM/API: no database, server or provider access. */
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm');
class Element {
  constructor(tag, className = '', textContent = '') {Object.assign(this, {tag, className, textContent, children: [], listeners: {}, value: '', dataset: {}});}
  append(...nodes) {for (const node of nodes) {node.parentElement = this; this.children.push(node);}}
  remove() {if (this.parentElement) {this.parentElement.children = this.parentElement.children.filter(n => n !== this); this.parentElement = null;}}
  replaceChildren(...nodes) {for (const node of this.children) node.parentElement = null; this.children = []; this.append(...nodes);}
  setAttribute(key, value) {this[key] = value;}
  addEventListener(key, fn) {(this.listeners[key] ||= []).push(fn);}
  all() {return this.children.flatMap(n => [n, ...n.all()]);}
  contains(node) {return node === this || this.all().includes(node);}
  get elements() {return Object.fromEntries(this.all().filter(n => n.name).map(n => [n.name, n]));}
  querySelector() {return this.all().find(n => n.type === 'submit') || new Element('button');}
  querySelectorAll() {return [];}
  focus(options) {document.activeElement = this; this.focusOptions = options;}
}
const document = {activeElement: null};
const nodes = new Map(), calls = [], messages = [];
const $ = key => {if (!nodes.has(key)) nodes.set(key, new Element('div')); return nodes.get(key);};
for (const name of ['output', 'confirm_remaining']) {const input = new Element('input'); input.name = name; $('#gr-reconcile-form').append(input);}
const base = {title: 'Synthetic', author: 'Writer', original_author: 'Writer', isbn: '9780306406157', completed_date: '2026-10-01', completion_snapshot: 'a'.repeat(64), ready: true};
const books = ['first', 'second', 'new', 'failed', 'review', 'old-episode', 'skipped'].map(id => ({...base, id,
  import_state: {new: 'never-attempted', failed: 'import-failed', review: 'returned-to-review'}[id] || 'exported-unconfirmed',
  confirm_import_batch_id: ['first', 'second', 'skipped'].includes(id) ? 'exact-batch' : '', skipped: id === 'skipped'}));
books[1].confirm_import_legacy_date = '2026-10-01';
let fail = false, release;
const context = vm.createContext({$, el: (...args) => new Element(...args), document, console,
  message: text => {messages.push(text); $('#message').hidden = false; $('#message').textContent = text;},
  action: async (button, fn) => {if (button.disabled) return; button.disabled = true; try {await fn();} catch (e) {messages.push(e.message);} finally {button.disabled = false;}},
  api: async (path, payload) => {
    calls.push({path, payload});
    if (path === '/api/goodreads') return {books, excluded: 2, batches: [{id: 'exact-batch', count: 2, imported: 0, failed: 0}]};
    if (path.startsWith('/api/goodreads/batch-items')) return {items: [{id: 'first', title: 'First', author: 'Writer', isbn: '9780306406157', state: 'exported'}]};
    assert.equal(path, '/api/goodreads/confirm-imported');
    if (fail) throw new Error('Stale batch; reload deliberately.');
    await new Promise(resolve => {release = resolve;});
    return {confirmed_imported: true};
  }});
const source = fs.readFileSync('static/companion.js', 'utf8');
vm.runInContext(source.slice(0, source.indexOf('function displayNumber')), context);
const button = card => card.all().find(n => n.textContent === 'Confirm imported');
(async () => {
  await context.loadGoodreads();
  const cards = [...$('#gr-books').children], first = cards[0], second = cards[1];
  assert.ok(button(first) && button(second));
  for (const card of cards.slice(2)) assert.equal(button(card), undefined);
  assert.match(first.all().find(n => n.textContent.includes('your assertion')).textContent, /cannot verify/);
  const basis = second.all().find(n => n.textContent.includes('Older export lacks episode provenance'));
  assert.match(basis.textContent, /stored CSV Date Read matches current ABS completion date 2026-10-01/);
  assert.equal(basis.className, 'gr-state');
  assert.ok(!first.all().some(n => n.textContent.includes('Older export')));
  for (const card of cards.slice(2)) assert.ok(!card.all().some(n => n.textContent.includes('Older export')));
  const draft = second.elements.title; draft.value = 'Other unsaved draft';
  const details = second.all().find(n => n.tag === 'details'); details.open = true;
  vm.runInContext("grSelected.add('second'); grDirty = true", context);
  const titles = $('#gr-batches').all().find(n => n.tag === 'details'); titles.open = true;
  await titles.listeners.toggle[0]();
  const imported = button(first); document.activeElement = imported;
  const pending = imported.listeners.click[0]();
  assert.equal(imported.disabled, true);
  await imported.listeners.click[0](); // no duplicate request while pending
  assert.equal(calls.filter(c => c.path.endsWith('/confirm-imported')).length, 1);
  release(); await pending;
  assert.deepEqual(calls.at(-1).payload.batch_id, 'exact-batch');
  assert.equal(calls.at(-1).payload.book_id, 'first');
  assert.equal(calls.at(-1).payload.card_confirmation, true);
  assert.equal(calls.at(-1).payload.completion_snapshot, base.completion_snapshot);
  assert.equal(calls.at(-1).payload.confirm_import_legacy_date, '');
  assert.equal(calls.filter(c => c.path === '/api/goodreads').length, 1);
   assert.deepEqual($('#gr-books').children, cards.slice(1), 'remove only the confirmed card, preserving neighboring DOM identity/order');
   assert.equal($('#gr-books').contains(first), false);
  assert.equal(draft.value, 'Other unsaved draft'); assert.equal(details.open, true);
  assert.equal(vm.runInContext("grSelected.has('second') && grDirty", context), true);
   assert.equal(document.activeElement, $('#message'));
   assert.match(document.activeElement.textContent, /confirmed imported and removed from the queue/);
  assert.equal(document.activeElement.focusOptions.preventScroll, true);
  assert.match($('#gr-summary').textContent, /5 completed books in queue/);
  assert.match($('#gr-batches').children[0].children[0].textContent, /1 confirmed imported/);
  assert.equal(titles.open, true);
  assert.ok(!titles.all().some(n => n.textContent === 'Confirm imported'));
  fail = true; document.activeElement = draft;
  await button(second).listeners.click[0]();
   assert.equal(calls.at(-1).payload.batch_id, 'exact-batch');
    assert.equal(calls.at(-1).payload.book_id, 'second');
   assert.equal(calls.at(-1).payload.card_confirmation, true);
   assert.equal(calls.at(-1).payload.completion_snapshot, base.completion_snapshot);
   assert.equal(calls.at(-1).payload.confirm_import_legacy_date, '2026-10-01');
  assert.equal(document.activeElement, draft); assert.equal(draft.value, 'Other unsaved draft');
   assert.equal(button(second).hidden, undefined); assert.match(messages.at(-1), /Stale batch/);
   assert.equal(button(second).disabled, false, 'failed request remains retryable');
   assert.deepEqual($('#gr-books').children, cards.slice(1), 'error retains card and all neighbors');
   assert.equal(vm.runInContext("grSelected.has('second')", context), true);
   assert.match($('#gr-summary').textContent, /5 completed books in queue/);
  assert.equal(calls.filter(c => c.path === '/api/goodreads').length, 1);
  // Success after focus has moved must not steal focus.
   document.activeElement = button(second);
   fail = false; const next = button(second).listeners.click[0]();
   document.activeElement = $('#gr-batch'); // user moves focus while request is pending
   release(); await next;
   assert.equal(document.activeElement, $('#gr-batch'));
   assert.deepEqual($('#gr-books').children, cards.slice(2));
   assert.match(messages.at(-1), /confirmed imported and removed from the queue/);
   assert.match($('#gr-summary').textContent, /4 completed books in queue/);
   assert.equal(vm.runInContext("grSelected.has('second')", context), false);
   assert.equal(titles.open, true);
   // Any focus inside the removed card (including export checkbox) gets a safe status target.
   await context.loadGoodreads();
   const again = $('#gr-books').children[0], checkbox = again.all().find(n => n.type === 'checkbox');
   const focused = button(again).listeners.click[0](); document.activeElement = checkbox;
   release(); await focused;
   assert.equal(document.activeElement, $('#message'));
   assert.equal(document.activeElement.focusOptions.preventScroll, true);
   assert.equal($('#gr-books').contains(again), false);
   assert.match(fs.readFileSync('static/index.html', 'utf8'), /id="message" role="status" aria-live="polite"/);
  console.log('Goodreads per-card import confirmation UI checks passed');
})().catch(e => {console.error(e); process.exitCode = 1;});
