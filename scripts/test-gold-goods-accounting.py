#!/usr/bin/env python3
"""Goods wages, assay metadata, and receipt regression tests; isolated ledger."""
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
os.environ['MOHSEN_BASE_DIR'] = tempfile.mkdtemp(prefix='ayar-goods-accounting-')
import gold_shop as g


class GoodsAccounting(unittest.TestCase):
    def setUp(self):
        self.owner = 0
        self.cid = g.save_customer(0, {'name': self.id()})
        self.iid = g.save_item(0, {'name': self.id(), 'cls': 'gold', 'weight': 1000,
                                 'purity': 750, 'sale_wage_val': 2,
                                 'sale_profit_pct': 3, 'sale_vat_pct': 99})
        g.save_settings(0, {'gram18': 7000000})

    def body(self, kind, **kw):
        d = dict(kind=kind, customer_id=self.cid, item_id=self.iid, trade='item',
                 weight=100, purity=750, wage_kind='pct', wage_val=2,
                 profit_pct=3 if kind == 'gold_out' else 0)
        d.update(kw)
        return d

    def row(self, tid):
        return dict(g.db().execute('SELECT * FROM gs_txn WHERE id=?', (tid,)).fetchone())

    def balance(self):
        return next(c for c in g.customer_balances(0) if c['id'] == self.cid)['gold']

    def stock(self):
        return g.db().execute('SELECT weight FROM gs_item WHERE id=?', (self.iid,)).fetchone()[0]

    def test_create_edit_and_stock(self):
        for kind, sign, amount in [('gold_in', -1, 102), ('gold_out', 1, 105)]:
            with self.subTest(kind=kind):
                before, stock = self.balance(), self.stock()
                body = self.body(kind, vat_pct=99, tag='stale', lab='stale')
                tid = g.add_txn(0, body)
                self.assertEqual(self.row(tid)['gold'], sign * amount)
                self.assertEqual(self.balance(), before + sign * amount)
                self.assertEqual(self.stock(), stock - sign * 100)
                self.assertEqual((self.row(tid)['tag'], self.row(tid)['lab']), ('', ''))
                self.assertEqual(self.row(tid)['vat_amt'], 0)
                g.update_txn(0, tid, body)
                self.assertEqual(self.balance(), before + sign * amount)
                self.assertEqual(self.stock(), stock - sign * 100)
                body['weight'] = 50
                g.update_txn(0, tid, body)
                self.assertEqual(self.balance(), before + sign * amount / 2)
                self.assertEqual(self.stock(), stock - sign * 50)
                body['weight'] = 100
                g.update_txn(0, tid, body)
                self.assertEqual(self.balance(), before + sign * amount)

    def test_tax_cannot_override_shelf_defaults(self):
        body = self.body('gold_out')
        for key in ('wage_kind', 'wage_val', 'profit_pct'):
            body.pop(key)
        for vat in (None, 0, 100):
            if vat is not None:
                body['vat_pct'] = vat
            tid = g.add_txn(0, body)
            self.assertEqual(self.row(tid)['gold'], 105)
            self.assertEqual(self.row(tid)['money'], 0)
            self.assertEqual(self.row(tid)['vat_amt'], 0)

    def test_purity_and_money_wage_units(self):
        body = self.body('gold_out')
        body['purity'] = 740
        row = self.row(g.add_txn(0, body))
        self.assertEqual(row['gold'], 103.6)
        for wk in ('fixed', 'gram'):
            body.update(purity=750, wage_kind=wk, wage_val=2000)
            self.assertEqual(self.row(g.add_txn(0, body))['gold'], 103)

    def test_milligram_rounding(self):
        for weight, wage, expected in ((0.1, 0.5, -0.101), (0.06, 2.5, -0.062)):
            body = self.body('gold_in')
            body.update(weight=weight, wage_val=wage)
            self.assertEqual(self.row(g.add_txn(0, body))['gold'], expected)

    def test_other_trades_and_invoice_math(self):
        for trade, cls in [('melted', 'melted'), ('scrap', 'scrap')]:
            iid = g.save_item(0, {'name': self.id()+trade, 'cls': cls, 'purity': 750, 'weight': 500,
                                  'tag': '123', 'lab': 'آزمایشگاه'})
            for kind, expected in [('gold_in', -103), ('gold_out', 103)]:
                body = self.body(kind)
                body.update(trade=trade, item_id=iid, profit_pct=3, wage_val=0)
                self.assertEqual(self.row(g.add_txn(0, body))['gold'], expected)
        for kind in ('buy', 'sell'):
            body = self.body(kind, rate=7000000, vat_pct=10, cash=False)
            body['profit_pct'] = 3
            row = self.row(g.add_txn(0, body))
            expected = g.invoice(100, 750, 7000000, 'pct', 2, 3, 10)
            self.assertEqual(row['total'], expected['total'])
            self.assertEqual(row['vat_amt'], expected['vat'])
            self.assertEqual(row['gold'], 0)
            self.assertIn('نرخ', g._txn_lines(row, 0)[1])

    def test_assay_create_edit(self):
        for cls in ('gold', 'scrap', 'melted'):
            body = {'name': self.id()+cls, 'cls': cls, 'weight': 10, 'purity': 750,
                    'tag': '123', 'lab': 'آزمایشگاه'}
            iid = g.save_item(0, body)
            for editing in (False, True):
                if editing:
                    body['id'] = iid
                    g.save_item(0, body)
                row = g.db().execute('SELECT tag,lab FROM gs_item WHERE id=?', (iid,)).fetchone()
                self.assertEqual(tuple(row), ('123', 'آزمایشگاه') if cls == 'melted' else ('', ''))

    def test_receipt_goods_rates_and_legacy_metadata(self):
        for kind in ('gold_in', 'gold_out'):
            row = self.row(g.add_txn(0, self.body(kind)))
            row.update(rate=7000000, mesghal=30322600, tag='old', lab='old', vat_amt=99)
            detail = g._txn_lines(row, 0)[1]
            for word in ('نرخ', 'مظنه', 'انگ', 'آزمایشگاه'):
                self.assertNotIn(word, detail)
            if kind == 'gold_out':
                self.assertNotIn('مالیات', detail)
            self.assertIn('اجرت', detail)
            self.assertIn('وزن محاسباتی', detail)
            self.assertIn(g.gr_fa(102 if kind == 'gold_in' else 105), detail)
        raw, name = g.receipt_pdf(0, {'kind': ['customer'], 'id': [str(self.cid)]})
        self.assertTrue(raw.startswith(b'%PDF'))

    def test_operational_title_ignored_on_create_and_preserved_on_edit(self):
        # Operational kinds ignore client-submitted title on create
        for kind in ('gold_in', 'gold_out', 'buy', 'sell'):
            b = self.body(kind, title='شرح تست عملیاتی')
            if kind in ('buy', 'sell'):
                b['rate'] = 7000000
            tid = g.add_txn(0, b)
            self.assertEqual(self.row(tid)['title'], '')

            # Historical title in DB must be preserved when editing, ignoring stale submitted title
            g.db().execute('UPDATE gs_txn SET title=? WHERE id=?', ('شرح تاریخی محفوظ', tid))
            g.db().commit()
            self.assertEqual(self.row(tid)['title'], 'شرح تاریخی محفوظ')

            b['title'] = 'شرح کهنه کلاینت'
            b['weight'] = 110
            g.update_txn(0, tid, b)
            self.assertEqual(self.row(tid)['title'], 'شرح تاریخی محفوظ')

        # Opening balance preserves functional title
        op_id = g.add_txn(0, {'kind': 'open', 'customer_id': self.cid, 'open_gold': 10, 'title': 'افتتاحیه سفارشی'})
        self.assertEqual(self.row(op_id)['title'], 'افتتاحیه سفارشی')

        # Melt sheet insert stores empty title
        mid = g.save_melt(0, {'day': '1405/01/01', 'title': 'شرح ذوب',
                              'lines': [{'kind': 'item', 'item_id': self.iid, 'weight': 10}],
                              'out_weight': 10, 'out_purity': 750})
        melt_row = g.db().execute('SELECT title FROM gs_melt WHERE id=?', (mid,)).fetchone()
        self.assertEqual(melt_row[0], '')

    def test_goods_in_scrap_new_item(self):
        # Goods entry with custom scrap piece
        b = self.body('gold_in', trade='scrap', new_item='شکسته النگو ویژه', weight=45, purity=750)
        b.pop('item_id', None)
        tid = g.add_txn(0, b)
        r = self.row(tid)
        item = g.db().execute('SELECT id, name, cls, weight FROM gs_item WHERE id=?', (r['item_id'],)).fetchone()
        self.assertEqual(item['name'], 'شکسته النگو ویژه')
        self.assertEqual(item['cls'], 'scrap')
        self.assertEqual(item['weight'], 45)

        # Goods entry with generic scrap
        b2 = self.body('gold_in', trade='scrap', item_id=0, new_item='', weight=30, purity=750)
        tid2 = g.add_txn(0, b2)
        r2 = self.row(tid2)
        item2 = g.db().execute('SELECT id, name, cls, weight FROM gs_item WHERE id=?', (r2['item_id'],)).fetchone()
        self.assertEqual(item2['name'], 'طلای شکسته')
        self.assertEqual(item2['cls'], 'scrap')

    def test_goods_in_melted_new_item_and_assay(self):
        # Goods entry with custom melted piece and assay fields
        b = self.body('gold_in', trade='melted', new_item='شمش اختصاصی ۲', weight=85, purity=750,
                      tag='ENG-77', lab='آزمایشگاه عیار', conditional=1)
        b.pop('item_id', None)
        tid = g.add_txn(0, b)
        r = self.row(tid)
        item = g.db().execute('SELECT id, name, cls, weight, purity, tag, lab, conditional FROM gs_item WHERE id=?',
                              (r['item_id'],)).fetchone()
        self.assertEqual(item['name'], 'شمش اختصاصی ۲')
        self.assertEqual(item['cls'], 'melted')
        self.assertEqual(item['weight'], 85)
        self.assertEqual(item['purity'], 750)
        self.assertEqual(item['tag'], 'ENG-77')
        self.assertEqual(item['lab'], 'آزمایشگاه عیار')
        self.assertEqual(item['conditional'], 1)
        self.assertEqual(r['tag'], 'ENG-77')
        self.assertEqual(r['lab'], 'آزمایشگاه عیار')
        self.assertEqual(r['conditional'], 1)

        # Goods entry melted requires selection or custom name
        b_empty = self.body('gold_in', trade='melted', item_id=0, new_item='', weight=50, purity=750)
        with self.assertRaises(g.GoldError):
            g.add_txn(0, b_empty)

    def test_goods_in_atomic_rollback_no_orphan_item(self):
        # Scrap: validation failure on missing customer must not leave orphan item
        b = self.body('gold_in', customer_id=0, trade='scrap', new_item='شکسته ناموفق', weight=40, purity=750)
        b.pop('item_id', None)
        with self.assertRaises(g.GoldError):
            g.add_txn(0, b)
        item = g.db().execute('SELECT id FROM gs_item WHERE owner=? AND name=?', (0, 'شکسته ناموفق')).fetchone()
        self.assertIsNone(item)

        # Melted: validation failure on negative weight must not leave orphan item
        b2 = self.body('gold_in', trade='melted', new_item='شمش ناموفق', weight=-10, purity=750)
        b2.pop('item_id', None)
        with self.assertRaises(g.GoldError):
            g.add_txn(0, b2)
        item2 = g.db().execute('SELECT id FROM gs_item WHERE owner=? AND name=?', (0, 'شمش ناموفق')).fetchone()
        self.assertIsNone(item2)

    def test_goods_in_edit_does_not_duplicate_item(self):
        # Create goods entry with new piece
        b = self.body('gold_in', trade='melted', new_item='شمش یکتا', weight=50, purity=750)
        b.pop('item_id', None)
        tid = g.add_txn(0, b)
        r = self.row(tid)
        item_id = r['item_id']

        items_before = g.db().execute('SELECT id, weight FROM gs_item WHERE owner=? AND name=?', (0, 'شمش یکتا')).fetchall()
        self.assertEqual(len(items_before), 1)
        self.assertEqual(items_before[0]['weight'], 50)

        # Edit transaction weight
        edit_body = self.body('gold_in', item_id=item_id, trade='melted', weight=60, purity=750)
        g.update_txn(0, tid, edit_body)

        items_after = g.db().execute('SELECT id, weight FROM gs_item WHERE owner=? AND name=?', (0, 'شمش یکتا')).fetchall()
        self.assertEqual(len(items_after), 1)
        self.assertEqual(items_after[0]['id'], item_id)
        self.assertEqual(items_after[0]['weight'], 60)

    def test_duplicate_name_new_piece_rejected_and_dropdown_reuse_works(self):
        # 1. Selecting existing scrap piece from dropdown reuses it
        scrap_id = g.save_item(0, {'name': 'شکسته انتخابی', 'cls': 'scrap', 'weight': 10, 'purity': 750})
        b = self.body('gold_in', trade='scrap', item_id=scrap_id, weight=20, purity=750)
        tid = g.add_txn(0, b)
        self.assertEqual(self.row(tid)['item_id'], scrap_id)
        scraps = g.db().execute('SELECT id, weight FROM gs_item WHERE owner=? AND name=?', (0, 'شکسته انتخابی')).fetchall()
        self.assertEqual(len(scraps), 1)
        self.assertEqual(scraps[0]['weight'], 30)

        # 2. Typing an existing name in 'new_item' for scrap must be rejected with clear error
        b_dup_s = self.body('gold_in', trade='scrap', new_item='شکسته انتخابی', weight=15, purity=750)
        b_dup_s.pop('item_id', None)
        with self.assertRaises(g.GoldError) as ctx:
            g.add_txn(0, b_dup_s)
        self.assertIn('قبلاً در موجودی ثبت شده', str(ctx.exception))
        # Existing item remains completely unchanged after rejection
        unchanged_s = g.db().execute('SELECT id, weight FROM gs_item WHERE id=?', (scrap_id,)).fetchone()
        self.assertEqual(unchanged_s['weight'], 30)

        # 3. Selecting existing melted piece from dropdown reuses it
        melted_id = g.save_item(0, {'name': 'شمش انتخابی', 'cls': 'melted', 'weight': 50, 'purity': 750})
        b_m = self.body('gold_in', trade='melted', item_id=melted_id, weight=25, purity=750)
        tid_m = g.add_txn(0, b_m)
        self.assertEqual(self.row(tid_m)['item_id'], melted_id)
        melts = g.db().execute('SELECT id, weight FROM gs_item WHERE owner=? AND name=?', (0, 'شمش انتخابی')).fetchall()
        self.assertEqual(len(melts), 1)
        self.assertEqual(melts[0]['weight'], 75)

        # 4. Typing an existing name in 'new_item' for melted must be rejected with clear error
        b_dup_m = self.body('gold_in', trade='melted', new_item='شمش انتخابی', weight=10, purity=750)
        b_dup_m.pop('item_id', None)
        with self.assertRaises(g.GoldError) as ctx:
            g.add_txn(0, b_dup_m)
        self.assertIn('قبلاً در موجودی ثبت شده', str(ctx.exception))
        # Existing item remains completely unchanged after rejection
        unchanged_m = g.db().execute('SELECT id, weight FROM gs_item WHERE id=?', (melted_id,)).fetchone()
        self.assertEqual(unchanged_m['weight'], 75)


if __name__ == '__main__':
    unittest.main(verbosity=2)
