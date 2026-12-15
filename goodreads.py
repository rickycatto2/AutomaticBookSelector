"""Reviewed public exports, independent of private recommendation feedback."""
import csv
import contextlib
import datetime as dt
import html
import hashlib
import io
import json
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from core import AppError, NoRedirect, identity, normalize, now, isbn as canonical_isbn
from isbn_catalog import Catalog, authors, work_title, retryable_provider_result

ZONE = ZoneInfo('America/Chicago')
HEADERS = ['Title', 'Author', 'ISBN', 'My Rating', 'Date Read', 'Shelves']
LEGACY_CATALOG_BLOCK = 'Public catalog unavailable or response invalid; review manually.'


def legacy_csv_dates(data, items):
    """Fail closed: original CSV order and exact item identity, never saved matches."""
    try:
        rows = list(csv.reader(io.StringIO(data, newline=''), strict=True))
    except (csv.Error, TypeError, ValueError):
        return {}
    if not rows or rows[0] != HEADERS or len(rows) != len(items) + 1:
        return {}
    identities, dates = set(), {}
    for row, item in zip(rows[1:], items):
        if len(row) != len(HEADERS):
            return {}
        title, author, identifier, rating, date, shelf = row
        key = (title, author, identifier)
        if (key != (item['title'], item['author'], item['isbn']) or key in identities
                or item['book_id'] in dates or not safe_export_text(title)
                or not safe_export_text(author) or not valid_identifier(identifier)
                or not genuine_date(date) or shelf != 'read' or rating not in ('', '1', '2', '3', '4', '5')):
            return {}
        identities.add(key)
        dates[item['book_id']] = date
    return dates


def import_report(text, items):
    """Deliberately narrow grammar: exact ISBN/ASIN or whole 'title by author' row.

    Unknown formats stay local for explicit selection; never infer failures from
    a title/author substring or from a success row in a mixed report.
    """
    failed, succeeded, reasons = set(), set(), {}
    ambiguous, section, table = False, '', False
    expected_failures, table_rows = None, 0
    failure = r'(?:could not import|unable to import|failed(?: to import)?|not imported|error|rejected)'
    success = r'(?:successfully imported|imported successfully|imported|success|successful)'
    for raw in text.splitlines():
        line = html.unescape(re.sub('<[^>]*>', ' ', raw)).strip()
        if not line:
            continue
        clean = normalize(line)
        if re.fullmatch(r'\d+ books? could not be imported\s*:', line, re.I):
            if expected_failures is not None:
                ambiguous = True
            expected_failures = int(line.split()[0])
            section, table = 'failed', False
            continue
        if section == 'failed' and re.fullmatch(r'ISBN\s+Title\s+Author', line, re.I):
            table = True
            continue
        # Goodreads supplies tab-delimited rows, including a blank Title.
        # Do not inherit failure context into arbitrary prose or success rows.
        cells = line.split('\t')
        table_row = bool(table and len(cells) == 3 and valid_identifier(cells[0].strip()))
        if table and not table_row and '\t' not in line:
            # Browser/plain-text copies can collapse the blank Title column to
            # spaces. Token detection alone is not failure evidence: require
            # the remaining cell to be the exact exported author, not prose.
            row = re.fullmatch(r'(\S+)\s+(.+)', line)
            if row and valid_identifier(row[1]) and any(
                    canonical_identifier(b['isbn']) == canonical_identifier(row[1])
                    and normalize(b['author']) == normalize(row[2]) for b in items):
                cells = [row[1], '', row[2]]
                table_row = True
        if table_row:
            table_rows += 1
        if clean in ('failed books', 'failed imports', 'errors', 'rejected books'):
            section = 'failed'
            continue
        if clean in ('successfully imported books', 'imported books', 'successful imports'):
            section = 'success'
            continue
        # A status must lead the row; a title containing "Error" or prose such
        # as "no books failed" is not failure evidence.
        negative = bool(re.match(r'^' + failure + r'\s*[:\-]', line, re.I))
        # Remove negative phrases before checking positive status ("not imported").
        positive = bool(re.search(r'\b' + success + r'\b', re.sub(failure, '', line, flags=re.I), re.I))
        if table_row:
            positive = False
        status = 'success' if positive else 'failed' if negative else section
        payload = re.sub(r'^\s*(?:' + failure + '|' + success + r')\s*[:\-]\s*', '', line, flags=re.I)
        if section and not negative and not positive:
            # Section inheritance is only safe for bare identity rows, not
            # arbitrary prose mentioning an ISBN (e.g. "no errors for ISBN").
            bare_code = valid_identifier(re.sub(r'^(?:ISBN|ASIN)\s*:\s*', '', payload, flags=re.I))
            bare_work = any(normalize(payload) == normalize(b['title'] + ' by ' + b['author']) for b in items)
            if not bare_code and not bare_work and not table_row:
                status = ''
        codes = {canonical_isbn(valid_isbn(m.group())) for m in re.finditer(r'(?<![\w-])(?:\d[ -]?){9,}[\dXx](?![\w-])', line)} - {''}
        codes.update(canonical_identifier(m.group()) for m in re.finditer(r'(?<![\w-])[A-Z0-9]{10}(?![\w-])', line))
        if table_row:
            codes = {canonical_identifier(cells[0].strip())}
        matches = [b for b in items if (valid_identifier(b['isbn']) and canonical_identifier(b['isbn']) in codes)
                   or normalize(payload) == normalize(b['title'] + ' by ' + b['author'])]
        if len(matches) != 1 or not status or (negative and positive):
            ambiguous = True
            # Still protect identifiable successes from automatic/manual failure.
            if positive:
                succeeded.update(b['book_id'] for b in matches)
            continue
        book_id = matches[0]['book_id']
        if status == 'success':
            succeeded.add(book_id)
        else:
            failed.add(book_id)
            reasons[book_id] = line[:500]
    if failed & succeeded or (expected_failures is not None and table_rows != expected_failures):
        ambiguous = True
    failed -= succeeded
    return failed, succeeded, reasons, ambiguous


def source_snapshot(book):
    values = {k: book.get(k, '') for k in ('id', 'title', 'author', 'isbn', 'language', 'narrator')}
    # Preserve existing snapshots when the additive column is still empty.
    if book.get('asin'):
        values['asin'] = book['asin']
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def work_identity(book):
    return work_title(book['title']), authors(book['author'])


def history_date(value):
    """Only complete calendar dates, never import timestamps or read counts."""
    value = str(value or '').replace('/', '-')
    return value if genuine_date(value) else ''


def completion_context(book):
    # Separate from bibliographic fingerprints: catalog attempts remain compatible.
    values = {k: book.get(k) for k in ('finished', 'finished_at', 'ramp_finished')}
    values['source'] = source_snapshot(book)
    snapshot = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    dates = [completed_date(book[k]) for k in ('finished_at', 'ramp_finished') if book.get(k)]
    # Conflicting invalid/future source data cannot be laundered through an older
    # valid telemetry date. The user can still enter the actual date explicitly.
    date = max(dates, default='') if all(genuine_date(d) for d in dates) else ''
    return snapshot, date


def genuine_date(value):
    try:
        date = dt.date.fromisoformat(value)
        return date.isoformat() == value and date <= dt.datetime.now(ZONE).date()
    except (ValueError, TypeError):
        return False


def completed_date(value):
    if not value:
        return ''
    try:
        if isinstance(value, (float, int)) or str(value).isdigit():
            number = float(value)
            stamp = dt.datetime.fromtimestamp(number / 1000 if number > 1e11 else number, dt.timezone.utc)
        else:
            stamp = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                return stamp.date().isoformat()
        return stamp.astimezone(ZONE).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return ''


def valid_isbn(value):
    code = re.sub(r'[\s-]', '', str(value or '')).upper()
    if re.fullmatch(r'97[89]\d{10}', code):
        return code if sum(int(n) * (1 if i % 2 == 0 else 3) for i, n in enumerate(code)) % 10 == 0 else ''
    if re.fullmatch(r'\d{9}[\dX]', code):
        return code if sum((10-i) * (10 if n == 'X' else int(n)) for i, n in enumerate(code)) % 11 == 0 else ''
    return ''


def book_url(value):
    parsed = urllib.parse.urlsplit(str(value).strip())
    match = re.fullmatch(r'/(?:en/)?book/show/(\d+)(?:[.\-][A-Za-z0-9_.%\-]*)?/?', parsed.path)
    if parsed.scheme != 'https' or parsed.hostname not in ('www.goodreads.com', 'goodreads.com') or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.query or parsed.fragment or not match:
        raise AppError('Paste an HTTPS Goodreads book/show link without extra query parameters.')
    return 'https://www.goodreads.com/book/show/' + match[1], match[1]


def valid_asin(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z0-9]{10}', value) else ''


def valid_identifier(value):
    return valid_isbn(value) or valid_asin(value)


def canonical_identifier(value):
    code = valid_isbn(value)
    return canonical_isbn(code) if code else valid_asin(value)


def search_text(value):
    if not isinstance(value, str):
        raise AppError('Search title and author must be text.')
    value = value.strip()
    if not value or len(value) > 1000 or value[0] in '=+-@' or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise AppError('Enter a safe title and author (up to 1,000 characters each).')
    return value


def safe_export_text(value):
    return isinstance(value, str) and bool(value.strip()) and value.lstrip()[0] not in '=+-@' and not any(ord(c) < 32 or ord(c) == 127 for c in value)


class PageData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.collect = False
        self.parts = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and (attrs.get('type') == 'application/ld+json' or attrs.get('id') == '__NEXT_DATA__'):
            self.collect, self.parts = True, []

    def handle_data(self, data):
        if self.collect:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.collect:
            self.scripts.append(''.join(self.parts))
            self.collect = False


def page_metadata(body):
    parser = PageData()
    parser.feed(body)
    books = []
    def walk(node):
        if isinstance(node, dict):
            if node.get('@type') == 'Book' or node.get('__typename') == 'Book':
                books.append(node)
            for val in node.values():
                walk(val)
        elif isinstance(node, list):
            for val in node:
                walk(val)
    for script in parser.scripts:
        try:
            walk(json.loads(script))
        except (ValueError, RecursionError):
            continue
    candidates = []
    for book in books:
        details = book.get('details') or {}
        code = valid_isbn(book.get('isbn') or details.get('isbn13') or details.get('isbn'))
        if code:
            authors = book.get('author') or []
            if isinstance(authors, dict):
                authors = [authors]
            author = ', '.join(a.get('name', '') for a in authors if isinstance(a, dict)) if isinstance(authors, list) else str(authors)
            candidate = {'isbn': code, 'title': book.get('name') or book.get('title') or '', 'author': author}
            if candidate not in candidates:
                candidates.append(candidate)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise AppError('This page contains multiple books or ISBN editions. Open the intended edition and copy its title, author and ISBN for manual review.')
    raise AppError('This page did not provide a usable ISBN. Audiobook pages often list only an ASIN. Use Find print/ebook edition to locate the work, open Book details & editions on a print or ebook edition, and paste its ISBN below — or try Find work ISBN (free catalogs) first.')


class Goodreads:
    def __init__(self, store):
        self.store = store
        self.lookup_lock = threading.Lock()
        self.last_lookup = 0
        self.catalog = Catalog()
        self.auto_lock = threading.Lock()
        self.auto_attempts = {}
        self.auto_budget = []
        self.auto_last = -100
        with store.lock, store.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS gr_matches (
                book_id TEXT PRIMARY KEY,title TEXT NOT NULL,author TEXT NOT NULL,isbn TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',gr_id TEXT NOT NULL DEFAULT '',confirmed INTEGER NOT NULL DEFAULT 0,
                public_rating INTEGER,completed_date TEXT NOT NULL DEFAULT '',ignored INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS gr_exports (id TEXT PRIMARY KEY,created_at TEXT NOT NULL,csv TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS gr_export_items (batch_id TEXT NOT NULL,book_id TEXT NOT NULL,
                title_key TEXT NOT NULL,title TEXT NOT NULL,author TEXT NOT NULL,isbn TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'exported',failure TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(batch_id,book_id));''')
            db.execute('''CREATE TABLE IF NOT EXISTS gr_match_context (
                book_id TEXT PRIMARY KEY,source_snapshot TEXT NOT NULL,provenance TEXT NOT NULL,
                reason TEXT NOT NULL,evidence TEXT NOT NULL,automatic INTEGER NOT NULL DEFAULT 0)''')
            db.executescript('''CREATE TABLE IF NOT EXISTS gr_catalog_attempts (
                book_id TEXT NOT NULL,source_snapshot TEXT NOT NULL,result TEXT NOT NULL,
                PRIMARY KEY(book_id,source_snapshot));
              CREATE TABLE IF NOT EXISTS gr_match_jobs (id TEXT PRIMARY KEY,created_at TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS gr_match_job_items (
                job_id TEXT NOT NULL,book_id TEXT NOT NULL,source_snapshot TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued',result TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(job_id,book_id));''')
            db.execute('''CREATE TABLE IF NOT EXISTS gr_completion_reviews (
                book_id TEXT PRIMARY KEY,completion_snapshot TEXT NOT NULL,
                reread_confirmed INTEGER NOT NULL DEFAULT 0)''')
            db.execute('''CREATE TABLE IF NOT EXISTS gr_export_completions (
                batch_id TEXT NOT NULL,book_id TEXT NOT NULL,completed_date TEXT NOT NULL,
                abs_completed_date TEXT NOT NULL,completion_snapshot TEXT NOT NULL,
                PRIMARY KEY(batch_id,book_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS gr_episode_confirmations (
                book_id TEXT NOT NULL,completion_snapshot TEXT NOT NULL,
                confirmed_at TEXT NOT NULL,batch_id TEXT NOT NULL,method TEXT NOT NULL,
                export_batch_id TEXT NOT NULL,queue_snapshot TEXT NOT NULL,
                PRIMARY KEY(book_id,completion_snapshot))''')

    def migrate_legacy_catalog_attempts(self):
        """Add transport evidence only for the old request-exception marker.

        No provider identity survived that exception, so use a neutral label.
        Existing structured results and bibliographic decisions are untouched.
        """
        upgraded = 0
        with self.store.lock, self.store.db() as db:
            for row in db.execute('SELECT * FROM gr_catalog_attempts').fetchall():
                try:
                    result = json.loads(row['result'])
                except (ValueError, TypeError):
                    continue
                if (not isinstance(result, dict) or result.get('provider_error') is not True
                        or 'provider_failures' in result or result.get('candidate') or result.get('candidates')
                        or result.get('high_confidence') or result.get('automatic')
                        or not isinstance(result.get('reason'), str)
                        or LEGACY_CATALOG_BLOCK not in result['reason']):
                    continue
                result['provider_failures'] = [{'provider': 'catalog', 'status': 'transport',
                    'message': 'Legacy catalog request failed; lookup was blocked and can be retried.'}]
                db.execute('UPDATE gr_catalog_attempts SET result=? WHERE book_id=? AND source_snapshot=?',
                           (json.dumps(result), row['book_id'], row['source_snapshot']))
                upgraded += 1
        return upgraded

    def review(self, *, _db=None, _replay_batch=None):
        if _db is None:
            self.migrate_legacy_catalog_attempts()
        with contextlib.nullcontext(_db) if _db is not None else self.store.db() as db:
            attestations = {(r['book_id'], r['completion_snapshot']): r['batch_id']
                            for r in db.execute('SELECT * FROM gr_episode_confirmations')}
            attested_exports = {(r['book_id'], r['export_batch_id'])
                                for r in db.execute('SELECT * FROM gr_episode_confirmations')}
            history = [dict(r) for r in db.execute('SELECT * FROM history')]
            reads = [h for h in history if h['shelf'] == 'read' or h['date_read'] or h['read_count']]
            seeds = {work_identity(h): h for h in history}
            matches = {r['book_id']: dict(r) for r in db.execute('SELECT * FROM gr_matches')}
            exported = [dict(r) for r in db.execute('''SELECT i.*,
                COALESCE(c.completed_date,'') AS completed_date,
                COALESCE(c.abs_completed_date,'') AS abs_completed_date,
                COALESCE(c.completion_snapshot,'') AS completion_snapshot
                FROM gr_export_items i LEFT JOIN gr_export_completions c
                ON c.batch_id=i.batch_id AND c.book_id=i.book_id WHERE i.state='imported' ''')]
            completion_reviews = {r['book_id']: dict(r) for r in db.execute('SELECT * FROM gr_completion_reviews')}
            latest_items = {r['book_id']: dict(r) for r in db.execute('''SELECT i.*,
                COALESCE(c.completion_snapshot,'') AS completion_snapshot FROM gr_export_items i
                JOIN gr_exports e ON e.id=i.batch_id LEFT JOIN gr_export_completions c
                ON c.batch_id=i.batch_id AND c.book_id=i.book_id ORDER BY e.rowid,i.rowid''')}
            legacy_dates = {}
            legacy_batches = {i['batch_id'] for i in latest_items.values()
                              if i['state'] == 'exported' and not i['completion_snapshot']}
            legacy_batches.update(i['batch_id'] for i in exported if not i['completion_snapshot'])
            for batch_id in legacy_batches:
                batch = db.execute('SELECT csv FROM gr_exports WHERE id=?', (batch_id,)).fetchone()
                items = db.execute('SELECT * FROM gr_export_items WHERE batch_id=? ORDER BY rowid',
                                   (batch_id,)).fetchall()
                legacy_dates[batch_id] = legacy_csv_dates(batch['csv'], items) if batch else {}
            contexts = {r['book_id']: dict(r) for r in db.execute('SELECT * FROM gr_match_context')}
            attempts = {(r['book_id'], r['source_snapshot']): json.loads(r['result'])
                        for r in db.execute('SELECT * FROM gr_catalog_attempts')}
            failures = {r['book_id']: r['failure'] for r in db.execute("SELECT book_id,failure FROM gr_export_items WHERE state='failed' ORDER BY rowid")}
            rows = [dict(r) for r in db.execute('''SELECT b.*,COALESCE(f.dnf,0) AS dnf,
                (SELECT max(completion_timestamp) FROM bookramp_sessions s WHERE s.abs_item_id=b.id AND s.completion_crossed=1) AS ramp_finished
                FROM books b LEFT JOIN feedback f ON f.book_id=b.id
                WHERE b.finished=1 OR b.id IN (SELECT abs_item_id FROM bookramp_sessions WHERE completion_crossed=1)''')]
            batches = [dict(r) for r in db.execute('''SELECT e.id,e.created_at,
                count(i.book_id) AS count,sum(i.state='failed') AS failed,sum(i.state='imported') AS imported
                FROM gr_exports e JOIN gr_export_items i ON i.batch_id=e.id GROUP BY e.id ORDER BY e.rowid DESC''')]
        books, excluded = [], 0
        # Keep the actual rejected ABS ID visible ahead of duplicate editions.
        for b in sorted(rows, key=lambda b: (b['id'] in failures, str(b['finished_at'] or b['ramp_finished'] or '')), reverse=True):
            key = work_identity(b)
            match = matches.get(b['id'], {})
            identifiers = {canonical_identifier(b['isbn']), valid_asin(b['asin'])} - {''}
            if canonical_identifier(match.get('isbn')):
                identifiers.add(canonical_identifier(match['isbn']))
            keys = {key, work_identity(match)} if match else {key}
            episode, abs_date = completion_context(b)
            attested_batch = attestations.get((b['id'], episode))
            if attested_batch and attested_batch != _replay_batch:
                excluded += 1
                continue
            prior = [r for r in exported if r['book_id'] == b['id']]
            # All imported episodes matter, not only the newest batch's state.
            # Absent snapshots get only exact original-CSV/current-date proof;
            # unlike recorded provenance, a legacy date never covers older dates.
            if not attested_batch and any((r['completion_snapshot'] and (r['completion_snapshot'] == episode or
                    (genuine_date(r['abs_completed_date'] or r['completed_date']) and abs_date
                     and abs_date <= (r['abs_completed_date'] or r['completed_date'])))) or
                   (not r['completion_snapshot'] and genuine_date(abs_date)
                    and legacy_dates.get(r['batch_id'], {}).get(b['id']) == abs_date)
                   for r in prior if (r['book_id'], r['batch_id']) not in attested_exports):
                excluded += 1
                continue
            related = [h for h in reads if work_identity(h) in keys or canonical_identifier(h['isbn']) in identifiers]
            related_exports = [r for r in exported if r['book_id'] == b['id'] or work_identity(r) in keys
                               or canonical_identifier(r['isbn']) in identifiers]
            baseline = max((history_date(h['date_read']) for h in related), default='')
            export_baseline = max((r['completed_date'] for r in related_exports if genuine_date(r['completed_date'])), default='')
            baseline = max(baseline, export_baseline)
            conflict = any(work_identity(h) != key for h in history + related_exports
                           if canonical_identifier(h['isbn']) in identifiers)
            uncertain = (conflict or not all(key) or any(not r['completion_snapshot'] for r in related_exports)
                         or bool(match and contexts.get(b['id'], {}).get('source_snapshot') != source_snapshot(b)))
            reread = bool(related or related_exports)
            later = bool(reread and baseline and abs_date and abs_date > baseline and not uncertain)
            decision = completion_reviews.get(b['id'], {})
            episode_saved = decision.get('completion_snapshot') == episode
            reread_confirmed = bool(episode_saved and decision.get('reread_confirmed'))
            seed = seeds.get(key, {})
            saved = {'book_id': b['id'], 'title': seed.get('title', b['title']), 'author': seed.get('author', b['author']),
                     'isbn': valid_asin(b['asin']) or seed.get('isbn', '') or b['isbn'], 'url': 'https://www.goodreads.com/book/show/' + seed['id'] if seed else '',
                      'confirmed': 0, 'public_rating': None, 'completed_date': abs_date} | match
            if reread and not episode_saved and later:
                saved['completed_date'] = abs_date
            saved.update(id=b['id'], original_title=b['title'], original_author=b['author'], audio_isbn=b['isbn'], audio_asin=b['asin'], failure=failures.get(b['id'], ''))
            latest = latest_items.get(b['id'], {})
            saved['import_state'] = {'exported': 'exported-unconfirmed', 'failed': 'import-failed',
                                     'review': 'returned-to-review'}.get(latest.get('state'), 'never-attempted')
            if latest.get('state') != 'failed':
                saved['failure'] = ''
            saved['skipped'] = bool(match.get('ignored'))
            # A card must never confirm an older completion under a newer reread.
            # Legacy proof comes only from the unchanged original batch CSV.
            legacy_date = (legacy_dates.get(latest.get('batch_id'), {}).get(b['id'], '')
                           if not latest.get('completion_snapshot') else '')
            legacy_match = bool(genuine_date(abs_date) and legacy_date == abs_date)
            saved['confirm_import_batch_id'] = (latest['batch_id'] if latest.get('state') == 'exported'
                and (latest.get('completion_snapshot') == episode or legacy_match) and not saved['skipped'] else '')
            saved['confirm_import_legacy_date'] = (legacy_date if legacy_match and saved['confirm_import_batch_id'] else '')
            context = contexts.get(b['id'], {})
            if context.get('automatic') and valid_asin(b['asin']):
                # Only automatic catalog choices yield to the owned edition.
                # Manual saved ISBNs and their stored decisions stay untouched.
                saved['isbn'] = b['asin']
            saved['source_snapshot'] = source_snapshot(b)
            saved['source_changed'] = bool(match and context.get('source_snapshot') != source_snapshot(b))
            saved['provenance'] = context.get('provenance', 'Unreviewed source metadata')
            saved['reason'] = context.get('reason', 'Review title, author, identifier and genuine completion date, then Save.')
            if saved['source_changed']:
                saved['reason'] = 'Source metadata changed or prior confirmation has no source snapshot. Re-review required; saved details retained.'
            saved['ready'] = bool(not saved['skipped'] and not saved['source_changed'] and saved['confirmed'] and valid_identifier(saved['isbn']) and genuine_date(saved['completed_date']) and safe_export_text(saved['title']) and safe_export_text(saved['author']))
            saved.update(completion_snapshot=episode, abs_completed_date=abs_date, reread=reread,
                         goodreads_date=baseline, reread_confirmed=reread_confirmed,
                         prior_completion_date=max((r['abs_completed_date'] or r['completed_date'] for r in prior
                                                    if genuine_date(r['abs_completed_date'] or r['completed_date'])), default=''),
                         reread_requires_confirmation=bool(reread and not later),
                         reread_reason=('New reread candidate: ABS completion is later than the existing read date.' if later else
                             'Possible reread: dates or identity do not prove a new read. Confirm This is a reread and enter the actual completion date.') if reread else '')
            if reread:
                saved['ready'] = bool(saved['ready'] and episode_saved and
                                      (reread_confirmed or (later and saved['completed_date'] == abs_date)))
                if not abs_date and saved['prior_completion_date'] and saved['completed_date'] <= saved['prior_completion_date']:
                    saved['ready'] = False
            elif decision and not episode_saved:
                saved['ready'] = False
            saved['automatic'] = bool(context.get('automatic'))
            saved['saved_decision'] = bool(match)
            persisted = attempts.get((b['id'], saved['source_snapshot']))
            evidence = persisted or json.loads(context.get('evidence') or '{}')
            saved['score'] = evidence.get('score', 0)
            saved['threshold'] = evidence.get('threshold', 90)
            saved['evidence'] = evidence.get('evidence', [])
            saved['match_eligible'] = not bool(match or saved['failure'] or persisted)
            saved['provider_error'] = bool(persisted and persisted.get('provider_error') and not match and not saved['failure'])
            saved['provider_failures'] = evidence.get('provider_failures', [])
            saved['retry_eligible'] = bool(not match and not saved['failure'] and persisted and retryable_provider_result(persisted))
            saved['recheck_eligible'] = bool(
                not match and not saved['failure'] and persisted
                and not persisted.get('candidate') and not persisted.get('high_confidence')
                and not persisted.get('automatic') and not persisted.get('provider_error')
                and not persisted.get('provider_failures') and not persisted.get('skipped')
                and not any(i == b['id'] and snapshot != saved['source_snapshot'] for i, snapshot in attempts))
            if saved['retry_eligible'] and LEGACY_CATALOG_BLOCK in persisted.get('reason', ''):
                saved['lookup_status'] = 'Previous catalog lookup was blocked by a request failure. It can be retried; no match decision was made.'
            if persisted and not match:
                saved['reason'] = persisted.get('reason', 'Previous lookup interrupted; use per-book review.')
                saved['provenance'] = persisted.get('provenance') or 'Free catalog check'
                saved['suggestion'] = persisted.get('candidate')
                saved['candidates'] = persisted.get('candidates', [])
            attempt = self.auto_attempts.get(saved['source_snapshot'])
            if attempt and time.monotonic() - attempt[0] < 86400 and not match and not persisted:
                suggestion = attempt[1]
                saved['reason'] = suggestion['reason']
                saved['provenance'] = suggestion.get('provenance') or 'Automatic catalog check'
                saved['suggestion'] = suggestion.get('candidate')
            saved['identifier_kind'] = 'ISBN' if valid_isbn(saved['isbn']) else 'ASIN' if valid_asin(saved['isbn']) else 'Invalid identifier'
            if valid_asin(saved['isbn']) and saved['isbn'] == b['asin']:
                saved['provenance'] = 'ABS-supplied ASIN from your audiobook edition (Goodreads acceptance unverified)'
                saved['reason'] += ' Identifier is the ASIN of your audiobook edition, not a catalog ISBN.'
            elif saved['identifier_kind'] == 'ASIN':
                saved['provenance'] = 'User-reviewed ASIN (Goodreads acceptance unverified)'
                saved['reason'] += ' Identifier is an ASIN, not a catalog ISBN.'
            books.append(saved)
        queue_binding = sorted((b['id'], b['completion_snapshot'],
                                latest_items.get(b['id'], {}).get('batch_id', ''),
                                latest_items.get(b['id'], {}).get('state', ''))
                               for b in books if not b['skipped'])
        queue_snapshot = hashlib.sha256(json.dumps(queue_binding).encode()).hexdigest()
        return {'books': books, 'excluded': excluded, 'batches': batches,
                'confirmation_queue_snapshot': queue_snapshot, 'match_job': self.match_job()}

    def match_job(self, job_id=None):
        with self.store.db() as db:
            job = db.execute('SELECT * FROM gr_match_jobs WHERE id=?', (job_id,)).fetchone() if job_id else db.execute(
                'SELECT * FROM gr_match_jobs ORDER BY rowid DESC LIMIT 1').fetchone()
            if not job:
                return None
            items = [dict(r) for r in db.execute(
                'SELECT book_id AS id,state FROM gr_match_job_items WHERE job_id=? ORDER BY rowid', (job['id'],))]
        return {'id': job['id'], 'items': items}

    def start_match_batch(self):
        """Create/resume a durable queue only; no network or background execution."""
        with self.store.lock, self.store.db() as db:
            job = self.match_job()
            if job and any(i['state'] == 'queued' for i in job['items']):
                return {'job': job}
            books = [b for b in self.review()['books'] if b['match_eligible'] or b['retry_eligible']][:25]
            if not books:
                return {'job': job}
            job_id = uuid.uuid4().hex
            db.execute('INSERT INTO gr_match_jobs VALUES (?,?)', (job_id, now()))
            db.executemany('INSERT INTO gr_match_job_items(job_id,book_id,source_snapshot,result) VALUES (?,?,?,?)',
                            [(job_id, b['id'], b['source_snapshot'], json.dumps({'provider_retry': b['retry_eligible']})) for b in books])
        return {'job': self.match_job(job_id)}

    def retry_provider_books(self):
        """Explicit bounded retry; retain every durable attempt until claimed again."""
        with self.store.lock, self.store.db() as db:
            job = self.match_job()
            if job and any(i['state'] == 'queued' for i in job['items']):
                raise AppError('Finish the existing matching batch before creating a provider retry queue.')
            books = [b for b in self.review()['books'] if b['retry_eligible']][:25]
            if not books:
                return {'job': job}
            job_id = uuid.uuid4().hex
            db.execute('INSERT INTO gr_match_jobs VALUES (?,?)', (job_id, now()))
            db.executemany('INSERT INTO gr_match_job_items(job_id,book_id,source_snapshot,result) VALUES (?,?,?,?)',
                           [(job_id, b['id'], b['source_snapshot'], '{"provider_retry":true}') for b in books])
        return {'job': self.match_job(job_id)}

    def recheck_books(self):
        """Explicit retry of no-candidate/ambiguous outcomes, not saved decisions."""
        with self.store.lock, self.store.db() as db:
            job = self.match_job()
            if job and any(i['state'] in ('queued', 'pending') for i in job['items']):
                # Repeated clicks resume the same queue, never enlarge it.
                return {'job': job}
            books = [b for b in self.review()['books'] if b['recheck_eligible']][:25]
            if not books:
                return {'job': job}
            job_id = uuid.uuid4().hex
            db.execute('INSERT INTO gr_match_jobs VALUES (?,?)', (job_id, now()))
            db.executemany('INSERT INTO gr_match_job_items(job_id,book_id,source_snapshot,result) VALUES (?,?,?,?)',
                           [(job_id, b['id'], b['source_snapshot'], '{"recheck":true}') for b in books])
        return {'job': self.match_job(job_id)}

    def resolve_batch_item(self, p):
        ids, job_id = p.get('book_ids'), p.get('batch_id')
        if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not isinstance(job_id, str):
            raise AppError('A matching batch resolves one queued ABS book per request.')
        book_id = ids[0]
        with self.store.lock, self.store.db() as db:
            row = db.execute('SELECT * FROM gr_match_job_items WHERE job_id=? AND book_id=?', (job_id, book_id)).fetchone()
            if not row:
                raise AppError('Book is not in this bounded matching batch.')
            if row['state'] != 'queued':
                return {'results': [json.loads(row['result']) | {'id': book_id}], 'job': self.match_job(job_id)}
            book = next((b for b in self.review()['books'] if b['id'] == book_id), None)
            retry = json.loads(row['result']).get('provider_retry', False)
            recheck = json.loads(row['result']).get('recheck', False)
            if not book or not (book['recheck_eligible'] if recheck else book['retry_eligible'] if retry else book['match_eligible']) or book['source_snapshot'] != row['source_snapshot']:
                result = {'id': book_id, 'automatic': False, 'reason': 'Skipped: decision, source or export state changed.'}
                db.execute("UPDATE gr_match_job_items SET state='skipped',result=? WHERE job_id=? AND book_id=?",
                           (json.dumps(result), job_id, book_id))
                # Return after transaction commit below.
                skipped = True
            else:
                skipped = False
                result = {'id': book_id, 'automatic': False, 'provider_error': True,
                          'reason': 'Lookup in flight or interrupted. No automatic retry; use per-book review if needed.'}
                db.execute("UPDATE gr_match_job_items SET state='pending',result=? WHERE job_id=? AND book_id=?",
                           (json.dumps(result), job_id, book_id))
                db.execute('INSERT OR REPLACE INTO gr_catalog_attempts VALUES (?,?,?)',
                           (book_id, row['source_snapshot'], json.dumps(result)))
        if not skipped:
            try:
                result = self.resolve({'book_ids': ids, '_batch_snapshot': row['source_snapshot']})['results'][0]
            except Exception:
                result = {'id': book_id, 'automatic': False, 'provider_error': True,
                          'reason': 'Lookup failed or state changed. Nothing overwritten; review this book explicitly.'}
            state = 'skipped' if result.get('skipped') else 'suggested' if result.get('automatic') else 'provider_error' if result.get('provider_error') else 'review'
            with self.store.lock, self.store.db() as db:
                db.execute('UPDATE gr_match_job_items SET state=?,result=? WHERE job_id=? AND book_id=?',
                           (state, json.dumps(result), job_id, book_id))
                db.execute('INSERT OR REPLACE INTO gr_catalog_attempts VALUES (?,?,?)',
                           (book_id, row['source_snapshot'], json.dumps(result)))
        return {'results': [result], 'job': self.match_job(job_id)}

    def set_skipped(self, p):
        """Toggle only the reversible Goodreads flag; retain decisions and history."""
        if type(p.get('ignored')) is not bool:
            raise AppError('Skip flag must be a boolean value.')
        with self.store.lock, self.store.db() as db:
            book = next((b for b in self.review()['books'] if b['id'] == p.get('book_id')), None)
            if not book:
                raise AppError('Only completed review entries can be skipped or restored.')
            if p.get('source_snapshot') and p['source_snapshot'] != book['source_snapshot']:
                raise AppError('Source changed while this form was open. Reload and re-review.')
            # A first skip stores the displayed source details without confirming
            # them. Subsequent toggles must not rewrite any saved field/context.
            db.execute('INSERT OR IGNORE INTO gr_matches VALUES (?,?,?,?,?,?,0,?,?,0,?)',
                       (book['id'], book['title'], book['author'], book['isbn'], book['url'],
                        book.get('gr_id', ''), book['public_rating'], book['completed_date'], now()))
            db.execute('UPDATE gr_matches SET ignored=?,updated_at=? WHERE book_id=?',
                       (int(p['ignored']), now(), book['id']))
        return {'skipped': p['ignored']}

    def save(self, p):
        if any(k in p and type(p[k]) is not bool for k in ('confirmed', 'ignored', 'reread_confirmed')):
            raise AppError('Match confirmation and skip flags must be boolean values.')
        if any(not isinstance(p.get(k, ''), str) for k in ('title', 'author', 'isbn', 'url', 'completed_date')):
            raise AppError('Book details must be text values.')
        title, author = p.get('title', '').strip(), p.get('author', '').strip()
        if not title or not author or max(len(title), len(author)) > 1000 or title[0] in '=+-@' or author[0] in '=+-@':
            raise AppError('Enter the correct title and author(s) (up to 1,000 characters each).')
        code = p.get('isbn', '')
        if code and not valid_identifier(code):
            raise AppError('Use a checksum-valid ISBN-10/13 or an ASIN of exactly 10 uppercase alphanumeric characters without whitespace.')
        rating = p.get('public_rating')
        if rating is not None and (type(rating) is not int or rating not in range(1, 6)):
            raise AppError('Choose a Goodreads rating from 1 to 5, or leave it blank.')
        date = p.get('completed_date', '')
        try:
            if not (p.get('ignored') and not date):
                parsed_date = dt.date.fromisoformat(date)
                if parsed_date.isoformat() != date or parsed_date > dt.datetime.now(ZONE).date():
                    raise ValueError()
        except (ValueError, TypeError):
            raise AppError('Enter the actual date completed as YYYY-MM-DD. Every export needs it.') from None
        url, gr_id = book_url(p['url']) if p.get('url') else ('', '')
        with self.store.lock, self.store.db() as db:
            source = db.execute('SELECT * FROM books WHERE id=?', (p.get('book_id'),)).fetchone()
            if not source:
                raise AppError('Book not found in your synced catalogue.')
            if p.get('source_snapshot') and p['source_snapshot'] != source_snapshot(dict(source)):
                raise AppError('Source changed while this form was open. Reload and re-review before saving.')
            book = next((b for b in self.review()['books'] if b['id'] == p.get('book_id')), None)
            if book:
                if p.get('completion_snapshot') and p['completion_snapshot'] != book['completion_snapshot']:
                    raise AppError('Completion changed while this form was open. Reload and re-review.')
                if book['reread']:
                    if p.get('completion_snapshot') != book['completion_snapshot']:
                        raise AppError('Reload the reread candidate before confirming this completion.')
                    if not p.get('ignored') and (book['reread_requires_confirmation'] or date != book['abs_completed_date']) and not p.get('reread_confirmed'):
                        raise AppError('Explicitly confirm This is a reread and enter the actual completion date.')
                    if not book['abs_completed_date'] and book['prior_completion_date'] and date <= book['prior_completion_date']:
                        raise AppError('A prior imported completion exists. Enter a genuinely newer completion date for this reread.')
                db.execute('INSERT OR REPLACE INTO gr_completion_reviews VALUES (?,?,?)',
                           (book['id'], book['completion_snapshot'], int(bool(p.get('reread_confirmed')))))
            db.execute('''INSERT INTO gr_matches VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(book_id) DO UPDATE SET
                title=excluded.title,author=excluded.author,isbn=excluded.isbn,url=excluded.url,gr_id=excluded.gr_id,
                confirmed=excluded.confirmed,public_rating=excluded.public_rating,completed_date=excluded.completed_date,
                ignored=excluded.ignored,updated_at=excluded.updated_at''',
                  (p['book_id'], title, author, valid_identifier(code), url, gr_id, int(bool(p.get('confirmed'))), rating, date, int(bool(p.get('ignored'))), now()))
            db.execute('''INSERT INTO gr_match_context VALUES (?,?,?,?,?,0) ON CONFLICT(book_id) DO UPDATE SET
                source_snapshot=excluded.source_snapshot,provenance=excluded.provenance,reason=excluded.reason,evidence=excluded.evidence,automatic=0''',
                (p['book_id'], source_snapshot(dict(source)), 'Manual review (Goodreads acceptance unverified)',
                  'User-reviewed work, authors, language, identifier and actual completion date. Goodreads acceptance unverified.', '{}'))
        return {'saved': True}

    def resolve(self, p):
        if 'batch_id' in p:
            return self.resolve_batch_item(p)
        ids = p.get('book_ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 10 or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise AppError('Choose 1–10 distinct completed books for this explicit action.')
        edited = 'title' in p or 'author' in p
        if edited and (len(ids) != 1 or p.get('_batch_snapshot')):
            raise AppError('Edited search details are only allowed for a single explicit lookup.')
        query = {'title': search_text(p.get('title')), 'author': search_text(p.get('author'))} if edited else None
        results = []
        for book_id in ids:
            with self.store.lock:
                eligible = {b['id']: b for b in self.review()['books']}
                if book_id not in eligible:
                    raise AppError('Only completed, not-yet-confirmed-imported review entries can be resolved.')
                if eligible[book_id]['skipped']:
                    results.append({'id': book_id, 'automatic': False, 'skipped': True,
                                    'reason': 'Skipped: restore to queue before catalog matching.'})
                    continue
                with self.store.db() as db:
                    source = dict(db.execute('SELECT * FROM books WHERE id=?', (book_id,)).fetchone())
                    prior = db.execute('SELECT 1 FROM gr_matches WHERE book_id=?', (book_id,)).fetchone()
                if p.get('_batch_snapshot') and (prior or eligible[book_id]['failure']
                                                or p['_batch_snapshot'] != source_snapshot(source)):
                    results.append({'id': book_id, 'automatic': False, 'skipped': True,
                                    'reason': 'Skipped: source or saved decision changed before lookup.'})
                    continue
            if p.get('source_snapshot') and p['source_snapshot'] != source_snapshot(source):
                raise AppError('Source changed while this form was open. Reload and re-review.')
            if valid_asin(source.get('asin')) and not edited:
                result = {'high_confidence': True, 'candidate': {'title': source['title'], 'author': source['author'], 'isbn': source['asin']},
                          'provenance': 'ABS-supplied ASIN from your audiobook edition (Goodreads acceptance unverified)',
                          'reason': 'Using the ASIN from your audiobook edition, not a catalog ISBN. Goodreads acceptance unverified.'}
            else:
                result = self.catalog.resolve(source | query if query else source)
            # Saved/manual/failed/stale decisions are never overwritten by automation.
            automatic = bool(result['high_confidence'] and not edited and not prior and not eligible[book_id]['failure']
                             and genuine_date(eligible[book_id]['completed_date']))
            with self.store.lock, self.store.db() as db:
                current = dict(db.execute('SELECT * FROM books WHERE id=?', (book_id,)).fetchone())
                latest = {b['id']: b for b in self.review()['books']}.get(book_id)
                if not latest or latest['completed_date'] != eligible[book_id]['completed_date']:
                    raise AppError('Completion/export state changed during lookup. Reload and review.')
                if source_snapshot(current) != source_snapshot(source):
                    raise AppError('Source changed during lookup; nothing saved for this book. Reload and review.')
                if db.execute('SELECT 1 FROM gr_matches WHERE book_id=?', (book_id,)).fetchone() or latest['failure']:
                    automatic = False
                candidate = result.get('candidate')
                if candidate:
                    prior_reads = [dict(r) for r in db.execute("SELECT title,author,isbn FROM history WHERE shelf='read' OR date_read<>'' OR read_count>0")]
                    prior_exports = [dict(r) for r in db.execute("SELECT title,author,isbn FROM gr_export_items WHERE state='imported'")]
                    if any(work_identity(candidate) == work_identity(r) or canonical_identifier(candidate['isbn']) == canonical_identifier(r['isbn'])
                           for r in prior_reads + prior_exports):
                        automatic = False
                        result = result | {'high_confidence': False, 'skipped': True,
                                            'reason': 'Skipped: candidate work/identifier already in Goodreads read history or a confirmed import.'}
                if automatic:
                    candidate = result['candidate']
                    db.execute('INSERT INTO gr_matches VALUES (?,?,?,?,?,?,0,NULL,?,0,?)',
                               (book_id, candidate['title'], candidate['author'], candidate['isbn'], '', '', eligible[book_id]['completed_date'], now()))
                    db.execute('INSERT OR REPLACE INTO gr_match_context VALUES (?,?,?,?,?,1)',
                                (book_id, source_snapshot(source), result['provenance'], result['reason'], json.dumps(result)))
                db.execute('INSERT OR REPLACE INTO gr_catalog_attempts VALUES (?,?,?)',
                           (book_id, source_snapshot(source), json.dumps(result)))
            results.append(result | {'id': book_id, 'automatic': automatic,
                                      'reason': result['reason'] + (' Suggestion filled; review and Save before exporting.' if automatic else ' Export stays blocked; lookup could not run.' if result.get('provider_error') else ' Not auto-saved: review candidate, existing decision and completion date.')})
        return {'results': results}

    def auto_resolve(self):
        """Optional one-book action, ten per rolling day/process; never a bulk job.

        Fingerprint attempts (including uncertainty/errors) are retained durably.
        Existing decisions and failed imports are never sent or overwritten.
        """
        if not self.auto_lock.acquire(blocking=False):
            return {'results': [], 'deferred': True}
        try:
            stamp = time.monotonic()
            self.auto_budget = [s for s in self.auto_budget if stamp - s < 86400]
            self.auto_attempts = {k: v for k, v in self.auto_attempts.items() if stamp - v[0] < 86400}
            if len(self.auto_budget) >= 10 or stamp - self.auto_last < 5:
                return {'results': [], 'deferred': True}
            with self.store.lock, self.store.db() as db:
                saved_ids = {r[0] for r in db.execute('SELECT book_id FROM gr_matches')}
                book = next((b for b in self.review()['books'] if b['match_eligible'] and b['id'] not in saved_ids
                             and not b['failure'] and b['source_snapshot'] not in self.auto_attempts), None)
            if not book:
                return {'results': [], 'deferred': False}
            self.auto_budget.append(stamp)
            self.auto_last = stamp
            result = self.resolve({'book_ids': [book['id']]})
            self.auto_attempts[book['source_snapshot']] = (stamp, result['results'][0])
            return result | {'deferred': False}
        finally:
            self.auto_lock.release()

    def lookup(self, p):
        url, gr_id = book_url(p.get('url', ''))
        with self.lookup_lock:
            if time.monotonic() - self.last_lookup < 5:
                raise AppError('Please wait five seconds between Goodreads lookups.')
            self.last_lookup = time.monotonic()
        # No cookies, credentials, redirects, proxy rotation or challenge bypass.
        req = urllib.request.Request(url, headers={'User-Agent': 'AutomaticBookSelector/1.0 (personal bibliographic lookup)', 'Accept': 'text/html'})
        try:
            with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
                body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ValueError()
            result = page_metadata(body.decode('utf-8'))
        except AppError:
            raise
        except Exception:
            raise AppError('Goodreads did not allow this lookup. Open the link and copy the print-edition ISBN from Book details & editions. Nothing was changed.') from None
        return result | {'url': url, 'gr_id': gr_id}

    def export(self, ids):
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise AppError('Select between 1 and 500 distinct books.')
        with self.store.lock:
            eligible = {b['id']: b for b in self.review()['books']}
            if any(i not in eligible or not eligible[i]['ready'] for i in ids):
                raise AppError('Save each selected identifier and completion date before exporting. Confirmed imported books are excluded.')
            output = io.StringIO(newline='')
            writer = csv.writer(output, lineterminator='\r\n')
            writer.writerow(HEADERS)
            batch = uuid.uuid4().hex
            entries = []
            for i in ids:
                b = eligible[i]
                writer.writerow([b['title'], b['author'], b['isbn'], b['public_rating'] if b['public_rating'] is not None else '', b['completed_date'], 'read'])
                entries.append((batch, i, identity(b['original_title'], b['original_author'])[0], b['title'], b['author'], b['isbn'],
                                b['completed_date'], b['abs_completed_date'], b['completion_snapshot']))
            data = output.getvalue()
            with self.store.db() as db:
                db.execute('INSERT INTO gr_exports VALUES (?,?,?)', (batch, now(), data))
                db.executemany('''INSERT INTO gr_export_items(batch_id,book_id,title_key,title,author,isbn)
                    VALUES (?,?,?,?,?,?)''', [e[:6] for e in entries])
                db.executemany('INSERT INTO gr_export_completions VALUES (?,?,?,?,?)',
                               [(e[0], e[1], *e[6:]) for e in entries])
        return {'id': batch, 'filename': 'goodreads-' + dt.datetime.now(ZONE).date().isoformat() + '-' + batch[:8] + '.csv', 'csv': data, 'count': len(ids)}

    def batch(self, batch_id):
        with self.store.db() as db:
            row = db.execute('SELECT * FROM gr_exports WHERE id=?', (batch_id,)).fetchone()
        if not row:
            raise AppError('Export batch not found.')
        return {'id': batch_id, 'filename': 'goodreads-' + batch_id[:8] + '.csv', 'csv': row['csv']}

    def batch_items(self, batch_id):
        with self.store.db() as db:
            return {'items': [dict(r) for r in db.execute('SELECT book_id AS id,title,author,isbn,state,substr(failure,1,500) AS failure FROM gr_export_items WHERE batch_id=? ORDER BY rowid', (batch_id,))]}

    def return_to_review(self, p):
        """An individual unconfirmed title, never a batch reset or decision deletion."""
        with self.store.lock, self.store.db() as db:
            item = db.execute('SELECT * FROM gr_export_items WHERE batch_id=? AND book_id=?',
                              (p.get('batch_id'), p.get('book_id'))).fetchone()
            if not item:
                raise AppError('Select a title from this export batch only.')
            latest = db.execute('''SELECT i.* FROM gr_export_items i JOIN gr_exports e ON e.id=i.batch_id
                WHERE i.book_id=? ORDER BY e.rowid DESC LIMIT 1''', (item['book_id'],)).fetchone()
            if latest['state'] == 'imported':
                raise AppError('This title is confirmed imported; only unconfirmed titles can return to review.')
            db.execute("UPDATE gr_export_items SET state='review',failure='' WHERE batch_id=? AND book_id=?",
                       (latest['batch_id'], item['book_id']))
            db.execute('UPDATE gr_matches SET confirmed=0 WHERE book_id=?', (item['book_id'],))
        return {'returned': True}

    def confirm_current_imported(self, p):
        """Durable user assertion, not CSV evidence or a Goodreads operation."""
        refresh = 'Current queue changed or is ineligible. Refresh Goodreads review and confirm the exact active episodes.'
        if not isinstance(p, dict) or p.get('confirm_all_imported') is not True:
            raise AppError('confirm_all_imported must be the boolean true.')
        if (not isinstance(p.get('queue_snapshot'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', p['queue_snapshot'])):
            raise AppError('Provide the exact confirmation_queue_snapshot from current review.')
        items = p.get('items')
        if not isinstance(items, list) or not items:
            raise AppError('Provide the exact non-empty current episode list.')
        requested = {}
        for item in items:
            if (not isinstance(item, dict) or set(item) != {'book_id', 'completion_snapshot'}
                    or not isinstance(item['book_id'], str) or not item['book_id']
                    or not isinstance(item['completion_snapshot'], str)
                    or not re.fullmatch(r'[0-9a-f]{64}', item['completion_snapshot'])
                    or item['book_id'] in requested):
                raise AppError('Provide unique book IDs and exact completion snapshots.')
            requested[item['book_id']] = item['completion_snapshot']
        with self.store.lock, self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            recorded = [dict(r) for r in db.execute('SELECT * FROM gr_episode_confirmations')
                        if requested.get(r['book_id']) == r['completion_snapshot']]
            replay_batch = recorded[0]['batch_id'] if recorded else None
            if recorded:
                batch_items = {r['book_id']: r['completion_snapshot'] for r in db.execute(
                    'SELECT * FROM gr_episode_confirmations WHERE batch_id=?', (replay_batch,))}
                if (batch_items != requested or len(recorded) != len(requested)
                        or any(r['queue_snapshot'] != p['queue_snapshot'] for r in recorded)):
                    raise AppError(refresh)
            review = self.review(_db=db, _replay_batch=replay_batch)
            current = {b['id']: b['completion_snapshot'] for b in review['books'] if not b['skipped']}
            if (current != requested or (not recorded and
                    review['confirmation_queue_snapshot'] != p['queue_snapshot'])):
                raise AppError(refresh)
            latest = {r['book_id']: dict(r) for r in db.execute('''SELECT i.* FROM gr_export_items i
                JOIN gr_exports e ON e.id=i.batch_id ORDER BY e.rowid,i.rowid''')}
            prior_batches = {r['book_id']: r['export_batch_id'] for r in recorded}
            for book_id in requested:
                item = latest.get(book_id)
                if (not item or item['state'] not in ('imported', 'exported')
                        or (recorded and (item['batch_id'] != prior_batches[book_id]
                                         or item['state'] != 'imported'))):
                    raise AppError(refresh)
            if recorded:
                return {'batch_id': replay_batch, 'confirmed': len(requested),
                        'created': 0, 'export_items_marked_imported': 0, 'already_confirmed': True}
            batch_id, timestamp, updated = uuid.uuid4().hex, now(), 0
            for book_id, snapshot in requested.items():
                item = latest[book_id]
                db.execute('''INSERT INTO gr_episode_confirmations
                    (book_id,completion_snapshot,confirmed_at,batch_id,method,export_batch_id,queue_snapshot)
                    VALUES(?,?,?,?,?,?,?)''', (book_id, snapshot, timestamp, batch_id,
                    'explicit-user-current-queue', item['batch_id'], p['queue_snapshot']))
                if item['state'] == 'exported':
                    db.execute("UPDATE gr_export_items SET state='imported',failure='' WHERE batch_id=? AND book_id=?",
                               (item['batch_id'], book_id))
                    updated += 1
            return {'batch_id': batch_id, 'confirmed': len(requested), 'created': len(requested),
                    'export_items_marked_imported': updated, 'already_confirmed': False}

    def confirm_imported(self, p):
        """Explicit per-title confirmation on the latest batch, without parsing prose."""
        proof_fields = ('completion_snapshot', 'confirm_import_legacy_date')
        refresh = 'This card changed or is no longer eligible. Refresh Goodreads review and check the exact completion again; use Export history for manual review.'
        if 'card_confirmation' in p:
            if type(p['card_confirmation']) is not bool or p['card_confirmation'] is not True:
                raise AppError('Card confirmation must be the boolean true. Refresh Goodreads review.')
            if (not isinstance(p.get('completion_snapshot'), str)
                    or not re.fullmatch(r'[0-9a-f]{64}', p['completion_snapshot'])
                    or not isinstance(p.get('confirm_import_legacy_date'), str)
                    or (p['confirm_import_legacy_date'] != '' and not genuine_date(p['confirm_import_legacy_date']))):
                raise AppError('Invalid card confirmation proof. Refresh Goodreads review.')
        elif any(k in p for k in proof_fields):
            raise AppError('Card proof requires card_confirmation: true. Refresh Goodreads review.')
        # Reuse the exact card eligibility rules (including legacy CSV proof and
        # imported-episode suppression), holding the same lock through the write.
        with self.store.lock:
            if p.get('card_confirmation') is True:
                current = next((b for b in self.review()['books'] if b['id'] == p.get('book_id')), None)
                if (not current or not current['confirm_import_batch_id']
                        or current['confirm_import_batch_id'] != p.get('batch_id')
                        or any(current[k] != p[k] for k in proof_fields)):
                    raise AppError(refresh)
            return self._confirm_latest_imported(p)

    def _confirm_latest_imported(self, p):
        """Shared exact latest-batch/state gate; history intentionally needs no card proof."""
        with self.store.lock, self.store.db() as db:
            latest = db.execute('''SELECT i.* FROM gr_export_items i JOIN gr_exports e ON e.id=i.batch_id
                WHERE i.book_id=? ORDER BY e.rowid DESC LIMIT 1''', (p.get('book_id'),)).fetchone()
            if not latest or latest['batch_id'] != p.get('batch_id'):
                raise AppError('Confirm a title from its latest export batch only.')
            if latest['state'] != 'exported':
                raise AppError('Only an exported-unconfirmed title can be confirmed imported.')
            db.execute("UPDATE gr_export_items SET state='imported',failure='' WHERE batch_id=? AND book_id=?",
                       (latest['batch_id'], latest['book_id']))
        return {'confirmed_imported': True}

    def reconcile(self, p):
        batch = p.get('batch_id')
        text = p.get('text', '')
        if not isinstance(text, str) or len(text) > 50000:
            raise AppError('Paste Goodreads output shorter than 50,000 characters.')
        if any(k in p and type(p[k]) is not bool for k in ('confirm_remaining', 'preview')):
            raise AppError('Import confirmation and preview must be boolean values.')
        with self.store.lock, self.store.db() as db:
            items = [dict(r) for r in db.execute('SELECT * FROM gr_export_items WHERE batch_id=?', (batch,))]
            if not items:
                raise AppError('Choose an export batch first.')
            selected = p.get('failed_ids', [])
            if not isinstance(selected, list) or any(not isinstance(i, str) or i not in {b['book_id'] for b in items} for i in selected) or len(set(selected)) != len(selected):
                raise AppError('Select failed books from this batch only.')
            detected, succeeded, reasons, ambiguous = import_report(text, items)
            if set(selected) & succeeded:
                raise AppError('Selected book has a success line. Remove that line or correct the selection before marking a failure.')
            manual = bool(selected)
            # A manual/empty selection cannot silently erase explicit failures
            # and then confirm those rejected books as imported.
            chosen = set(selected) | detected
            unresolved = ambiguous and not manual
            # Empty input is always a no-op, even with remaining confirmation.
            no_op = not text.strip() and not selected
            apply = not p.get('preview', False) and not no_op
            marked = []
            for item in items:
                if item['book_id'] in chosen:
                    marked.append(item['title'])
                    if apply:
                        newer = db.execute('''SELECT 1 FROM gr_export_items i JOIN gr_exports e ON e.id=i.batch_id
                            WHERE i.book_id=? AND e.rowid>(SELECT rowid FROM gr_exports WHERE id=?) LIMIT 1''', (item['book_id'], batch)).fetchone()
                        if newer:
                            raise AppError('This book has a newer export. Reconcile the latest batch; nothing was changed.')
                        reason = reasons.get(item['book_id'], 'Marked failed by explicit per-book selection')
                        db.execute("UPDATE gr_export_items SET state='failed',failure=? WHERE batch_id=? AND book_id=?", (reason, batch, item['book_id']))
                        if item['state'] != 'failed':
                            db.execute('UPDATE gr_matches SET confirmed=0 WHERE book_id=?', (item['book_id'],))
            can_confirm = not unresolved and not no_op and bool(chosen or succeeded)
            if apply and p.get('confirm_remaining') and can_confirm:
                db.execute("UPDATE gr_export_items SET state='imported',failure='' WHERE batch_id=? AND state='exported'", (batch,))
            current = [dict(r) for r in db.execute('SELECT book_id AS id,title,author,isbn,state,substr(failure,1,500) AS failure FROM gr_export_items WHERE batch_id=? ORDER BY rowid', (batch,))]
        return {'flagged': marked, 'unrecognized': bool(text.strip()) and not detected and not succeeded and not manual,
                'ambiguous': unresolved, 'mixed': bool(succeeded and detected), 'can_confirm_remaining': can_confirm,
                'preview': bool(p.get('preview')), 'no_op': no_op,
                'items': [b | {'proposed_failed': b['id'] in chosen, 'reported_success': b['id'] in succeeded,
                              'reason': reasons.get(b['id'], '')} for b in current]}
