"""Read-only legacy episode suppression; isolated synthetic databases only."""
import csv
import io
import unittest
from unittest.mock import patch

from core import AppError
from goodreads import Goodreads, HEADERS, legacy_csv_dates
from telemetry import Telemetry
import test_companion
import test_goodreads_legacy_confirm as fixtures


class LegacyImportedTests(unittest.TestCase):
    setUp = fixtures.LegacyConfirmTests.setUp
    save = fixtures.LegacyConfirmTests.save
    legacy = fixtures.LegacyConfirmTests.legacy
    book = fixtures.LegacyConfirmTests.book

    def imported(self):
        batch = self.legacy()
        self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})
        return batch

    def snapshot(self):
        with self.store.db() as db:
            return {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table)]
                    for table in ('gr_exports', 'gr_export_items', 'gr_export_completions',
                                  'gr_matches', 'gr_completion_reviews', 'history')}

    def assert_review_only(self):
        book = self.book()
        self.assertTrue(book['reread'])
        self.assertTrue(book['reread_requires_confirmation'])
        self.assertFalse(book['ready'])
        self.assertEqual(book['confirm_import_batch_id'], '')
        with self.assertRaises(AppError):
            self.gr.export(['one'])

    def test_same_episode_suppressed_across_restart_without_rewrites(self):
        self.imported()
        with self.store.db() as db:
            db.execute("UPDATE gr_matches SET completed_date='2026-09-01'")
        before = self.snapshot()
        for _ in range(2):
            self.gr = Goodreads(self.store)
            result = self.gr.review()
            self.assertEqual(result['books'], [])
            self.assertEqual(result['excluded'], 1)
            self.assertEqual(self.snapshot(), before)

    def test_newer_episode_needs_explicit_review_not_legacy_baseline_approval(self):
        self.imported()
        with self.store.db() as db:
            db.execute("UPDATE books SET finished_at='2026-11-01T18:00:00Z'")
        before = self.snapshot()
        self.assert_review_only()
        self.assertEqual(self.snapshot(), before)
        book = self.book()
        payload = dict(book_id='one', title=book['title'], author=book['author'], isbn=book['isbn'],
                       completed_date='2026-11-01', confirmed=True,
                       completion_snapshot=book['completion_snapshot'], source_snapshot=book['source_snapshot'])
        with self.assertRaises(AppError):
            self.gr.save(payload)
        self.gr.save(payload | {'reread_confirmed': True})
        self.assertTrue(self.book()['ready'])

    def test_different_missing_invalid_future_current_dates_never_suppress(self):
        self.imported()
        for date in ('', 'invalid', '2026-02-30', '2099-01-01T18:00:00Z',
                     '2026-09-01T18:00:00Z', '2026-10-02T18:00:00Z'):
            with self.subTest(date=date):
                with self.store.db() as db:
                    db.execute('UPDATE books SET finished_at=?', (date,))
                self.assert_review_only()

    def test_genuine_bookramp_completion_can_prove_same_episode(self):
        self.imported()
        self.telemetry = Telemetry(self.store)
        _, connection = test_companion.CompanionTests.connection(self)
        session = test_companion.CompanionTests.session(
            self, completion_crossed=True, completion_timestamp='2026-10-01T18:59:59Z')
        self.telemetry.ingest({'sessions': [session]}, connection)
        with self.store.db() as db:
            db.execute("UPDATE books SET finished=0,finished_at=''")
        self.assertEqual(self.gr.review()['books'], [])
        # Invalid ABS context must not be laundered through valid telemetry.
        with self.store.db() as db:
            db.execute("UPDATE books SET finished_at='invalid'")
        self.assert_review_only()

    def test_bad_original_csv_never_suppresses_or_changes_history(self):
        batch = self.imported()
        rows = list(csv.reader(io.StringIO(batch['csv'])))
        variants = ['', '"unterminated']
        malformed = [[], [HEADERS], [HEADERS, rows[1], rows[1]],
                     [HEADERS[::-1], rows[1]], [HEADERS, rows[1][:-1]],
                     [HEADERS, rows[1] + ['extra']]]
        for column, value in ((0, 'Different title'), (1, 'Different author'), (2, 'B000000001'),
                              (4, ''), (4, 'invalid'), (4, '2099-01-01'),
                              (4, '2026-02-30'), (4, '2026-09-01')):
            row = rows[1].copy()
            row[column] = value
            malformed.append([HEADERS, row])
        for variant in malformed:
            output = io.StringIO(newline='')
            csv.writer(output).writerows(variant)
            variants.append(output.getvalue())
        for variant in variants:
            with self.subTest(csv=variant):
                with self.store.db() as db:
                    db.execute('UPDATE gr_exports SET csv=?', (variant,))
                before = self.snapshot()
                self.assert_review_only()
                self.assertEqual(self.snapshot(), before)

    def test_batch_parsed_once_and_reordered_or_duplicate_rows_fail_closed(self):
        batch = self.imported()
        rows = list(csv.reader(io.StringIO(batch['csv'])))
        second = ['Second synthetic', 'Second writer', 'B000000002', '', '2026-10-01', 'read']
        with self.store.db() as db:
            db.execute('INSERT INTO gr_export_items(batch_id,book_id,title_key,title,author,isbn,state,failure) '
                       'VALUES (?,?,?,?,?,?,?,?)', (batch['id'], 'other', 'second synthetic', *second[:3], 'imported', ''))
        for body, suppressed in (([rows[1], second], True), ([second, rows[1]], False),
                                 ([rows[1], rows[1]], False)):
            output = io.StringIO(newline='')
            csv.writer(output).writerows([HEADERS] + body)
            with self.store.db() as db:
                db.execute('UPDATE gr_exports SET csv=?', (output.getvalue(),))
            with patch('goodreads.legacy_csv_dates', wraps=legacy_csv_dates) as parser:
                result = self.gr.review()
                self.assertEqual(parser.call_count, 1)
                self.assertEqual(result['books'] == [], suppressed)

    def test_older_import_not_masked_by_later_failed_batch(self):
        self.imported()
        with self.store.db() as db:
            db.execute("UPDATE books SET finished_at='2026-11-01T18:00:00Z'")
        book = self.book()
        self.gr.save(dict(book_id='one', title=book['title'], author=book['author'], isbn=book['isbn'],
                         completed_date='2026-11-01', confirmed=True, reread_confirmed=True,
                         completion_snapshot=book['completion_snapshot'], source_snapshot=book['source_snapshot']))
        later = self.gr.export(['one'])
        self.gr.reconcile({'batch_id': later['id'], 'failed_ids': ['one']})
        with self.store.db() as db:
            db.execute("UPDATE books SET finished_at='2026-10-01T18:00:00Z'")
        self.assertEqual(self.gr.review()['books'], [])

    def test_nonempty_provenance_never_uses_legacy_fallback(self):
        batch = self.imported()
        with self.store.db() as db:
            db.execute('INSERT INTO gr_export_completions VALUES (?, ?, ?, ?, ?)',
                       (batch['id'], 'one', '2026-09-01', '2026-09-01', 'different-snapshot'))
        with patch('goodreads.legacy_csv_dates', wraps=legacy_csv_dates) as parser:
            self.assertEqual(len(self.gr.review()['books']), 1)
            parser.assert_not_called()

    def test_empty_snapshot_cannot_use_partial_provenance_instead_of_csv(self):
        batch = self.imported()
        with self.store.db() as db:
            db.execute('INSERT INTO gr_export_completions VALUES (?, ?, ?, ?, ?)',
                       (batch['id'], 'one', '2026-11-01', '2026-11-01', ''))
            db.execute("UPDATE books SET finished_at='2026-09-01T18:00:00Z'")
        self.assert_review_only()
        with self.store.db() as db:
            db.execute("UPDATE books SET finished_at='2026-10-01T18:00:00Z'")
        self.assertEqual(self.gr.review()['books'], [])


if __name__ == '__main__':
    unittest.main()
