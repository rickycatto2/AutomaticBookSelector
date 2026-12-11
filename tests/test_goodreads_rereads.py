"""Offline synthetic completion episodes: no providers or real reading data."""
import csv
import io
import unittest

from core import AppError
from goodreads import Goodreads, completion_context
import test_companion


class RereadTests(unittest.TestCase):
    setUp = test_companion.CompanionTests.setUp
    finish = test_companion.CompanionTests.finish

    def history(self, date='', title='One', code='', ident='seed'):
        with self.store.db() as db:
            db.execute('INSERT INTO history VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (ident, title, 'Writer', code, 0, 'read', date, '', '', 1, title.lower(), 'writer'))

    def book(self):
        return next(b for b in self.gr.review()['books'] if b['id'] == 'one')

    def save(self, **extra):
        b = self.book()
        self.gr.save({'book_id': 'one', 'title': b['title'], 'author': b['author'],
                      'isbn': '9780306406157', 'completed_date': b['completed_date'],
                      'confirmed': True, 'completion_snapshot': b['completion_snapshot'],
                      'source_snapshot': b['source_snapshot'], **extra})

    def change_completion(self, value):
        with self.store.db() as db:
            db.execute('UPDATE books SET finished_at=? WHERE id=?', (value, 'one'))

    def test_later_abs_completion_is_review_only_and_exports_exact_date(self):
        self.finish()
        self.history('2025/08/12')
        self.history('2026-09-30', ident='seed2')
        b = self.book()
        self.assertEqual(b['goodreads_date'], '2026-09-30')
        self.assertTrue(b['reread'])
        self.assertFalse(b['reread_requires_confirmation'] or b['ready'])
        self.assertIn('later', b['reread_reason'])
        with self.assertRaises(AppError):
            self.gr.export(['one'])
        self.save()
        batch = self.gr.export(['one'])
        self.assertEqual(list(csv.DictReader(io.StringIO(batch['csv'])))[0]['Date Read'], '2026-10-01')
        self.assertEqual(self.book()['import_state'], 'exported-unconfirmed')
        self.assertTrue(self.book()['reread'])
        self.assertEqual(self.book()['goodreads_date'], '2026-09-30')
        self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})
        self.assertEqual(self.gr.review()['books'], [])

    def test_missing_same_and_older_history_dates_need_explicit_confirmation(self):
        self.finish()
        self.history()
        for date in ('', '2026-10-01', '2026-11-01', 'invalid', '2099/01/01'):
            with self.subTest(date=date):
                with self.store.db() as db:
                    db.execute('UPDATE history SET date_read=?', (date,))
                    db.execute('DELETE FROM gr_completion_reviews')
                self.assertTrue(self.book()['reread_requires_confirmation'])
                with self.assertRaises(AppError):
                    self.save()
                self.save(reread_confirmed=True)
                self.assertTrue(self.book()['ready'])
                self.gr = Goodreads(self.store)
                self.assertTrue(self.book()['reread_confirmed'])

    def test_actual_date_required_even_with_explicit_confirmation(self):
        self.finish(when='')
        self.history()
        for date in ('', 'bad-date', '2099-01-01', '2026-02-30'):
            with self.subTest(date=date), self.assertRaises(AppError):
                self.save(completed_date=date, reread_confirmed=True)
        self.assertFalse(self.book()['ready'])
        self.save(completed_date='2026-10-01', reread_confirmed=True)
        self.assertTrue(self.book()['ready'])

    def test_invalid_future_abs_dates_cannot_auto_prove_a_reread(self):
        self.finish()
        self.history('2025-01-01')
        for value in ('', 'invalid', '2099-01-01T12:00:00Z'):
            with self.subTest(value=value):
                self.change_completion(value)
                self.assertTrue(self.book()['reread_requires_confirmation'])
                with self.assertRaises(AppError):
                    self.save()
        self.assertEqual(completion_context({'id': 'synthetic', 'finished_at': '2099-01-01',
                                             'ramp_finished': '2026-10-01'})[1], '')

    def test_confirmations_bound_to_completion_and_source(self):
        self.finish()
        self.history()
        self.save(reread_confirmed=True)
        old = self.book()
        self.change_completion('2026-11-01T18:00:00Z')
        self.assertFalse(self.book()['reread_confirmed'] or self.book()['ready'])
        with self.assertRaises(AppError):
            self.save(completion_snapshot=old['completion_snapshot'], reread_confirmed=True)
        self.save(completed_date='2026-11-01', reread_confirmed=True)
        with self.store.db() as db:
            db.execute("UPDATE books SET narrator='Synthetic Narrator' WHERE id='one'")
        self.assertFalse(self.book()['reread_confirmed'] or self.book()['ready'])
        self.assertTrue(self.book()['source_changed'])

    def test_prior_import_suppresses_same_episode_and_only_newer_returns(self):
        self.finish()
        self.save()
        first = self.gr.export(['one'])
        self.gr.confirm_imported({'batch_id': first['id'], 'book_id': 'one'})
        self.assertEqual(self.gr.review()['books'], [])
        self.change_completion('2026-09-01T18:00:00Z')
        self.assertEqual(self.gr.review()['books'], [])
        self.change_completion('2026-11-01T18:00:00Z')
        self.assertEqual(self.book()['completed_date'], '2026-11-01')
        self.assertFalse(self.book()['ready'])
        self.save()
        second = self.gr.export(['one'])
        self.assertEqual(self.book()['import_state'], 'exported-unconfirmed')
        self.gr.confirm_imported({'batch_id': second['id'], 'book_id': 'one'})
        self.assertEqual(self.gr.review()['books'], [])
        self.assertEqual(self.gr.batch(first['id'])['csv'], first['csv'])
        self.change_completion('2026-11-15T18:00:00Z')
        self.assertFalse(self.book()['ready'])
        self.assertFalse(self.book()['reread_requires_confirmation'])

    def test_old_import_is_not_masked_by_later_unconfirmed_or_failed_export(self):
        self.finish()
        self.save()
        first = self.gr.export(['one'])
        self.gr.confirm_imported({'batch_id': first['id'], 'book_id': 'one'})
        self.change_completion('2026-11-01T18:00:00Z')
        self.save()
        second = self.gr.export(['one'])
        self.gr.reconcile({'batch_id': second['id'], 'failed_ids': ['one']})
        self.assertEqual(self.book()['import_state'], 'import-failed')
        self.assertFalse(self.book()['ready'])
        self.change_completion('2026-10-01T18:00:00+00:00')
        self.assertEqual(self.gr.review()['books'], [])

    def test_legacy_import_without_provenance_requires_explicit_review_for_new_episode(self):
        self.finish()
        self.save()
        batch = self.gr.export(['one'])
        self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})
        with self.store.db() as db:
            original_items = [tuple(r) for r in db.execute('SELECT * FROM gr_export_items')]
            original_matches = [tuple(r) for r in db.execute('SELECT * FROM gr_matches')]
            db.execute('DROP TABLE gr_export_completions')
            db.execute('DROP TABLE gr_completion_reviews')
        self.gr = Goodreads(self.store)  # additive migration is idempotent
        self.gr = Goodreads(self.store)
        with self.store.db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM gr_export_items')], original_items)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM gr_matches')], original_matches)
            self.assertEqual(db.execute('SELECT count(*) FROM gr_export_completions').fetchone()[0], 0)
        self.assertEqual(self.gr.review()['books'], [])  # original CSV proves this episode
        self.change_completion('2026-11-01T18:00:00Z')
        self.assertTrue(self.book()['reread_requires_confirmation'])
        self.assertFalse(self.book()['ready'])
        with self.assertRaises(AppError):
            self.save()
        self.save(reread_confirmed=True)
        self.assertTrue(self.book()['ready'])
        self.assertEqual(self.gr.batch(batch['id'])['csv'], batch['csv'])

    def test_missing_current_abs_date_cannot_reexport_prior_known_completion(self):
        self.finish()
        self.save()
        batch = self.gr.export(['one'])
        self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})
        self.change_completion('')
        with self.assertRaises(AppError):
            self.save(completed_date='2026-10-01', reread_confirmed=True)
        self.save(completed_date='2026-11-01', reread_confirmed=True)
        self.assertTrue(self.book()['ready'])

    def test_prior_user_dated_export_cannot_be_reentered_by_same_abs_date(self):
        self.finish(when='')
        self.save(completed_date='2026-10-01')
        batch = self.gr.export(['one'])
        self.gr.confirm_imported({'batch_id': batch['id'], 'book_id': 'one'})
        self.assertEqual(self.gr.review()['books'], [])
        self.change_completion('2026-10-01T18:00:00Z')
        self.assertEqual(self.gr.review()['books'], [])
        self.change_completion('2026-11-01T18:00:00Z')
        self.assertFalse(self.book()['reread_requires_confirmation'])

    def test_canonical_identifier_matches_but_conflicting_work_cannot_prove_date(self):
        self.finish()
        with self.store.db() as db:
            db.execute("UPDATE books SET isbn='0306406152' WHERE id='one'")
        self.history('2025-01-01', code='9780306406157')
        self.assertFalse(self.book()['reread_requires_confirmation'])
        self.history('2025-01-02', title='Unrelated Synthetic Work', code='9780306406157', ident='conflict')
        self.assertTrue(self.book()['reread_requires_confirmation'])
        with self.assertRaises(AppError):
            self.save()
        self.save(reread_confirmed=True)
        self.assertTrue(self.book()['ready'])

    def test_skip_restore_and_failure_controls_retain_reread_decision(self):
        self.finish()
        self.history()
        self.save(reread_confirmed=True)
        self.gr.set_skipped({'book_id': 'one', 'ignored': True})
        self.assertFalse(self.book()['ready'])
        self.assertTrue(self.book()['reread_confirmed'])
        self.gr.set_skipped({'book_id': 'one', 'ignored': False})
        self.assertTrue(self.book()['ready'])
        batch = self.gr.export(['one'])
        self.gr.reconcile({'batch_id': batch['id'], 'failed_ids': ['one']})
        self.assertFalse(self.book()['ready'])
        self.save(reread_confirmed=True)
        self.assertTrue(self.book()['ready'])
        self.assertEqual(self.book()['import_state'], 'import-failed')

    def test_editing_proven_date_requires_explicit_confirmation(self):
        self.finish()
        self.history('2025-01-01')
        with self.assertRaises(AppError):
            self.save(completed_date='2025-01-01')
        self.save(completed_date='2025-01-01', reread_confirmed=True)
        self.assertTrue(self.book()['ready'])

    def test_explicit_confirmation_must_be_boolean_and_have_current_snapshot(self):
        self.finish()
        self.history()
        for extra in ({'reread_confirmed': 'true'}, {'completion_snapshot': '', 'reread_confirmed': True}):
            with self.subTest(extra=extra), self.assertRaises(AppError):
                self.save(**extra)
