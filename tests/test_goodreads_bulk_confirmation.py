"""Explicit current-episode attestation, using temporary synthetic data only."""
import copy
import unittest
from unittest.mock import patch

from core import AppError
from goodreads import Goodreads
import test_goodreads_identifiers as fixtures


class BulkConfirmationTests(unittest.TestCase):
    def setUp(self):
        fixtures.IdentifierTests.setUp(self)
        with self.store.db() as db:
            template = dict(db.execute("SELECT * FROM books WHERE id='one'").fetchone())
            db.execute('DELETE FROM books')
            for n in range(47):
                book = template | {'id': f'synthetic-{n}', 'title': f'Synthetic work {n}'}
                db.execute('INSERT INTO books (' + ','.join(book) + ') VALUES (' +
                           ','.join('?' for _ in book) + ')', tuple(book.values()))
            db.execute("INSERT INTO gr_exports VALUES ('synthetic-older','2025-01-01','unchanged older CSV')")
            db.execute('''INSERT INTO gr_export_items
                (batch_id,book_id,title_key,title,author,isbn,state)
                VALUES('synthetic-older','synthetic-45','','Synthetic work 45','Synthetic author','','imported')''')
            db.execute("INSERT INTO gr_exports VALUES ('synthetic-export','2026-01-01','unchanged synthetic CSV')")
            for n in range(47):
                db.execute('''INSERT INTO gr_export_items
                    (batch_id,book_id,title_key,title,author,isbn,state,failure) VALUES(?,?,?,?,?,?,?,?)''',
                    ('synthetic-export', f'synthetic-{n}', '', f'Synthetic work {n}',
                     'Synthetic author', '', 'exported' if n == 45 else 'imported', 'unchanged audit'))
                if n % 2:
                    db.execute('INSERT INTO gr_export_completions VALUES(?,?,?,?,?)',
                               ('synthetic-export', f'synthetic-{n}', '', '', 'f' * 64))
            db.execute('''INSERT INTO gr_matches(book_id,title,author,ignored,updated_at)
                VALUES('synthetic-46','Synthetic skipped','Synthetic author',1,'unchanged')''')
        review = self.gr.review()
        self.payload = {'confirm_all_imported': True,
                        'queue_snapshot': review['confirmation_queue_snapshot'], 'items': [
            {'book_id': b['id'], 'completion_snapshot': b['completion_snapshot']}
            for b in review['books'] if not b['skipped']]}
        self.assertEqual(len(self.payload['items']), 46)
        self.assertTrue(all(b['reread'] for b in review['books'] if not b['skipped']))

    def dump(self, *tables):
        with self.store.db() as db:
            return {t: [tuple(r) for r in db.execute('SELECT * FROM ' + t)] for t in tables}

    def assert_atomic_rejection(self, payload):
        tables = ('gr_episode_confirmations', 'gr_export_items', 'gr_matches', 'gr_exports',
                  'gr_export_completions', 'history')
        before = self.dump(*tables)
        with self.assertRaises(AppError):
            self.gr.confirm_current_imported(payload)
        self.assertEqual(self.dump(*tables), before)

    def test_mixed_batch_persistence_idempotency_and_no_rewrites(self):
        protected = ('gr_matches', 'gr_exports', 'gr_export_completions', 'history', 'gr_completion_reviews')
        before = self.dump(*protected)
        items_before = self.dump('gr_export_items')['gr_export_items']
        with patch.object(self.gr.catalog, 'request', side_effect=AssertionError('No providers')):
            result = self.gr.confirm_current_imported(self.payload)
        self.assertEqual(result['created'], 46)
        self.assertEqual(result['export_items_marked_imported'], 1)
        self.assertEqual(self.dump(*protected), before)
        after = self.dump('gr_export_items')['gr_export_items']
        for old, new in zip(items_before, after):
            if old[0] == 'synthetic-export' and old[1] == 'synthetic-45':
                self.assertEqual(new[-2:], ('imported', ''))
                self.assertEqual(new[:-2], old[:-2])
            else:
                self.assertEqual(new, old)
        self.assertEqual([b['id'] for b in self.gr.review()['books']], ['synthetic-46'])
        self.gr = Goodreads(self.store)
        recorded = self.dump('gr_episode_confirmations')
        retry = self.gr.confirm_current_imported(self.payload)
        self.assertTrue(retry['already_confirmed'])
        self.assertEqual(retry['batch_id'], result['batch_id'])
        self.assertEqual(retry['created'], 0)
        self.assertEqual(recorded, self.dump('gr_episode_confirmations'))
        rows = recorded['gr_episode_confirmations']
        self.assertTrue(all(r[2] and r[4] == 'explicit-user-current-queue' and
                            r[5] == 'synthetic-export' for r in rows))

    def test_exact_set_and_strict_contract(self):
        for value in (None, True, '', 'a' * 64):
            self.assert_atomic_rejection(self.payload | {'queue_snapshot': value})
        for value in (False, 1, 'true', None, [], {}):
            self.assert_atomic_rejection(self.payload | {'confirm_all_imported': value})
        variants = [[], self.payload['items'][:-1], self.payload['items'] * 2,
                    self.payload['items'] + [{'book_id': 'synthetic-extra', 'completion_snapshot': 'a' * 64}],
                    self.payload['items'] + [{'book_id': 'synthetic-46', 'completion_snapshot': 'a' * 64}]]
        for bad in ({}, None, {'book_id': [], 'completion_snapshot': 'a' * 64},
                    {'book_id': 'synthetic-0', 'completion_snapshot': True},
                    {'book_id': 'synthetic-0', 'completion_snapshot': 'g' * 64},
                    self.payload['items'][0] | {'extra': True}):
            variants.append([bad] + self.payload['items'][1:])
        for items in variants:
            self.assert_atomic_rejection(self.payload | {'items': items})

    def test_stale_changes_are_atomic(self):
        changes = ["UPDATE books SET finished_at='2026-10-02' WHERE id='synthetic-0'",
                   "UPDATE books SET title='Synthetic changed' WHERE id='synthetic-0'",
                   "UPDATE books SET finished=0 WHERE id='synthetic-0'",
                   "UPDATE gr_matches SET ignored=0 WHERE book_id='synthetic-46'",
                   "INSERT INTO gr_matches(book_id,title,author,ignored,updated_at) VALUES('synthetic-0','Synthetic','Synthetic',1,'')",
                   "UPDATE gr_export_items SET state='failed' WHERE book_id='synthetic-0'",
                   "UPDATE gr_export_items SET state='review' WHERE book_id='synthetic-0'",
                   "DELETE FROM gr_export_items WHERE book_id='synthetic-0'"]
        for sql in changes:
            with self.subTest(sql=sql):
                self.setUp()
                with self.store.db() as db:
                    db.execute(sql)
                self.assert_atomic_rejection(self.payload)

    def test_new_source_or_completion_reappears_and_old_retry_rejects(self):
        for field, value in [('finished_at', '2026-10-02'), ('title', 'Synthetic changed')]:
            with self.subTest(field=field):
                self.setUp()
                self.gr.confirm_current_imported(self.payload)
                with self.store.db() as db:
                    db.execute(f"UPDATE books SET {field}=? WHERE id='synthetic-0'", (value,))
                self.assertIn('synthetic-0', [b['id'] for b in self.gr.review()['books']])
                self.assert_atomic_rejection(self.payload)

    def test_retry_rejects_partial_set_skip_or_new_latest_batch(self):
        for change in ('partial', 'skip', 'new-batch'):
            with self.subTest(change=change):
                self.setUp()
                self.gr.confirm_current_imported(self.payload)
                payload = copy.deepcopy(self.payload)
                with self.store.db() as db:
                    if change == 'partial':
                        payload['items'].pop()
                    elif change == 'skip':
                        db.execute("UPDATE gr_matches SET ignored=0 WHERE book_id='synthetic-46'")
                    else:
                        db.execute("INSERT INTO gr_exports VALUES ('synthetic-new','','unchanged')")
                        db.execute("""INSERT INTO gr_export_items SELECT 'synthetic-new',book_id,title_key,
                            title,author,isbn,'exported','' FROM gr_export_items
                            WHERE book_id='synthetic-45' AND batch_id='synthetic-export'""")
                self.assert_atomic_rejection(payload)

    def test_new_latest_batch_after_preview_never_substituted(self):
        with self.store.db() as db:
            db.execute("INSERT INTO gr_exports VALUES ('synthetic-new','','unchanged')")
            db.execute("""INSERT INTO gr_export_items SELECT 'synthetic-new',book_id,title_key,
                title,author,isbn,'exported','' FROM gr_export_items
                WHERE book_id='synthetic-45' AND batch_id='synthetic-export'""")
        self.assert_atomic_rejection(self.payload)

    def test_attested_export_provenance_cannot_hide_a_changed_source(self):
        episode = next(i['completion_snapshot'] for i in self.payload['items']
                       if i['book_id'] == 'synthetic-45')
        with self.store.db() as db:
            db.execute('''UPDATE gr_export_completions SET completion_snapshot=?,
                completed_date='2026-10-01',abs_completed_date='2026-10-01'
                WHERE book_id='synthetic-45' ''', (episode,))
        self.gr.confirm_current_imported(self.payload)
        with self.store.db() as db:
            db.execute("UPDATE books SET title='Synthetic changed source' WHERE id='synthetic-45'")
        self.assertIn('synthetic-45', [b['id'] for b in self.gr.review()['books']])
        self.assert_atomic_rejection(self.payload)


if __name__ == '__main__':
    unittest.main()
