"""Legacy per-card proof uses synthetic stored CSVs and isolated fixtures only."""
import csv
import io
import unittest

from core import AppError
from goodreads import HEADERS, legacy_csv_dates
import test_goodreads_identifiers as fixtures


class LegacyConfirmTests(unittest.TestCase):
    setUp = fixtures.IdentifierTests.setUp
    save = fixtures.IdentifierTests.save

    def book(self):
        return next(b for b in self.gr.review()['books'] if b['id'] == 'one')

    def legacy(self):
        self.save()
        batch = self.gr.export(['one'])
        with self.store.db() as db:
            db.execute('DELETE FROM gr_export_completions WHERE batch_id=?', (batch['id'],))
        return batch

    def card_proof(self):
        book = self.book()
        return dict(batch_id=book['confirm_import_batch_id'], book_id='one', card_confirmation=True,
                    completion_snapshot=book['completion_snapshot'],
                    confirm_import_legacy_date=book['confirm_import_legacy_date'])

    def assert_unconfirmed(self, batch):
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT state FROM gr_export_items WHERE batch_id=? AND book_id='one'",
                                        (batch['id'],)).fetchone()[0], 'exported')

    def test_stale_card_completion_source_and_eligibility(self):
        for legacy in (False, True):
            for change in ('date', 'source', 'unfinished', 'skip', 'state', 'csv'):
                if change == 'csv' and not legacy:
                    continue
                with self.subTest(legacy=legacy, change=change):
                    self.setUp()
                    self.save()
                    batch = self.legacy() if legacy else self.gr.export(['one'])
                    proof = self.card_proof()
                    if change == 'skip':
                        self.gr.set_skipped({'book_id': 'one', 'ignored': True})
                    else:
                        with self.store.db() as db:
                            if change == 'date':
                                db.execute("UPDATE books SET finished_at='2026-10-02T18:00:00Z' WHERE id='one'")
                            elif change == 'source':
                                db.execute("UPDATE books SET title='Changed source' WHERE id='one'")
                            elif change == 'unfinished':
                                db.execute("UPDATE books SET finished=0 WHERE id='one'")
                            elif change == 'state':
                                db.execute("UPDATE gr_export_items SET state='review' WHERE batch_id=?", (batch['id'],))
                            else:
                                db.execute("UPDATE gr_exports SET csv='bad csv' WHERE id=?", (batch['id'],))
                    with self.assertRaisesRegex(AppError, 'Refresh'):
                        self.gr.confirm_imported(proof)
                    if change != 'state':
                        self.assert_unconfirmed(batch)

    def test_stale_batch_rejected_and_exact_new_card_succeeds(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.setUp()
                self.save()
                old = self.legacy() if legacy else self.gr.export(['one'])
                proof = self.card_proof()
                new = self.legacy() if legacy else self.gr.export(['one'])
                with self.assertRaisesRegex(AppError, 'Refresh'):
                    self.gr.confirm_imported(proof)
                self.assert_unconfirmed(old)
                self.assert_unconfirmed(new)
                current = self.card_proof()
                self.assertEqual(current['batch_id'], new['id'])
                self.assertTrue(self.gr.confirm_imported(current)['confirmed_imported'])

    def test_history_without_card_proof_remains_manual_fallback(self):
        batch = self.legacy()
        with self.store.db() as db:
            db.execute("UPDATE books SET finished_at='2026-10-02T18:00:00Z',title='Changed source' WHERE id='one'")
        self.assertEqual(self.book()['confirm_import_batch_id'], '')
        self.assertTrue(self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})['confirmed_imported'])

    def test_malformed_card_contract_never_falls_back_to_history(self):
        batch = self.legacy()
        proof = self.card_proof()
        variants = []
        for marker in (False, None, 0, 1, 'true', [], {}):
            variants.append(proof | {'card_confirmation': marker})
        for key in ('completion_snapshot', 'confirm_import_legacy_date'):
            for value in (None, False, 1, [], {}):
                variants.append(proof | {key: value})
            variants.append({k: v for k, v in proof.items() if k != key})
        variants.extend(proof | {'completion_snapshot': v} for v in ('', 'a' * 63, 'g' * 64))
        variants.extend(proof | {'confirm_import_legacy_date': v} for v in ('bad', '2026-02-30', '2099-01-01'))
        variants.append({k: v for k, v in proof.items() if k != 'card_confirmation'})
        variants.append(proof | {'completion_snapshot': 'a' * 64})
        variants.append(proof | {'confirm_import_legacy_date': ''})
        for payload in variants:
            with self.subTest(payload=payload), self.assertRaises(AppError):
                self.gr.confirm_imported(payload)
            self.assert_unconfirmed(batch)

    def test_exact_date_and_original_csv_not_mutable_match(self):
        batch = self.legacy()
        with self.store.db() as db:
            db.execute("UPDATE gr_matches SET completed_date='2026-09-01'")
        self.assertEqual(self.book()['confirm_import_batch_id'], batch['id'])
        self.assertEqual(self.book()['confirm_import_legacy_date'], '2026-10-01')
        with self.store.db() as db:
            db.execute("INSERT INTO gr_export_completions VALUES (?, 'one', '', '', '')", (batch['id'],))
        self.assertEqual(self.book()['confirm_import_batch_id'], batch['id'])
        self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})

    def test_missing_invalid_future_or_changed_abs_date(self):
        self.legacy()
        for value in ('', 'bad-date', '2099-01-01T18:00:00Z', '2026-02-30', '2026-10-02T18:00:00Z'):
            with self.subTest(value=value):
                with self.store.db() as db:
                    db.execute('UPDATE books SET finished_at=? WHERE id=?', (value, 'one'))
                self.assertEqual(self.book()['confirm_import_batch_id'], '')
                self.assertEqual(self.book()['confirm_import_legacy_date'], '')

    def test_bad_stored_csv_never_offers_target(self):
        batch = self.legacy()
        rows = list(csv.reader(io.StringIO(batch['csv'])))
        variants = [[], [HEADERS], [HEADERS, rows[1], rows[1]],
                    [list(reversed(HEADERS)), rows[1]], [HEADERS, rows[1][:-1]],
                    [HEADERS, rows[1] + ['extra']]]
        for column, value in ((0, 'Different Synthetic Title'), (1, 'Other Synthetic Writer'),
                              (2, 'B000000001'), (4, ''), (4, 'invalid'), (4, '2099-01-01'),
                              (4, '2026-02-30'), (4, '2026-09-01')):
            row = rows[1].copy()
            row[column] = value
            variants.append([HEADERS, row])
        for variant in variants:
            output = io.StringIO(newline='')
            csv.writer(output).writerows(variant)
            with self.subTest(variant=variant):
                with self.store.db() as db:
                    db.execute('UPDATE gr_exports SET csv=? WHERE id=?', (output.getvalue(), batch['id']))
                self.assertEqual(self.book()['confirm_import_batch_id'], '')
        with self.store.db() as db:
            db.execute('UPDATE gr_exports SET csv=? WHERE id=?', ('"unterminated', batch['id']))
        self.assertEqual(self.book()['confirm_import_batch_id'], '')

    def test_latest_state_skip_and_stale_endpoint(self):
        old = self.legacy()
        self.save()
        latest = self.gr.export(['one'])
        with self.store.db() as db:
            db.execute('DELETE FROM gr_export_completions')
        self.assertEqual(self.book()['confirm_import_batch_id'], latest['id'])
        with self.assertRaises(AppError):
            self.gr.confirm_imported({'batch_id': old['id'], 'book_id': 'one'})
        self.gr.set_skipped({'book_id': 'one', 'ignored': True})
        self.assertEqual(self.book()['confirm_import_batch_id'], '')
        self.gr.set_skipped({'book_id': 'one', 'ignored': False})
        for state in ('failed', 'review'):
            with self.subTest(state=state):
                with self.store.db() as db:
                    db.execute('UPDATE gr_export_items SET state=? WHERE batch_id=?', (state, latest['id']))
                self.assertEqual(self.book()['confirm_import_batch_id'], '')
                with self.assertRaises(AppError):
                    self.gr.confirm_imported({'batch_id': latest['id'], 'book_id': 'one'})

    def test_order_ambiguity_and_quoted_csv(self):
        items = [dict(book_id='synthetic-a', title='Synthetic, "First"', author='Writer A', isbn='B000000001'),
                 dict(book_id='synthetic-b', title='Synthetic Second', author='Writer B', isbn='B000000002')]
        def encoded(entries):
            output = io.StringIO(newline='')
            csv.writer(output).writerows([HEADERS] + [[i['title'], i['author'], i['isbn'], '', '2026-10-01', 'read'] for i in entries])
            return output.getvalue()
        self.assertEqual(legacy_csv_dates(encoded(items), items), {'synthetic-a': '2026-10-01', 'synthetic-b': '2026-10-01'})
        self.assertEqual(legacy_csv_dates(encoded(items[::-1]), items), {})
        duplicates = [items[0], dict(items[0], book_id='synthetic-other')]
        self.assertEqual(legacy_csv_dates(encoded(duplicates), duplicates), {})
        self.assertEqual(legacy_csv_dates(encoded(items), [items[0], dict(items[1], book_id='synthetic-a')]), {})


if __name__ == '__main__':
    unittest.main()
