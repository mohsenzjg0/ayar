#!/usr/bin/env python3
"""Deterministic bazaar-language and confirmed AI-to-ledger regression."""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['MOHSEN_BASE_DIR'] = tempfile.mkdtemp(prefix='ayar-market-test-')
os.environ['GOLD_RATE_ONLINE'] = '0'

import gold_ai  # noqa: E402
import gold_shop  # noqa: E402


class MarketLanguage(unittest.TestCase):
    def test_examples_and_voice_transcripts(self):
        cases = [
            ('خرید ۱۰۰ گرم در ۲۳/۵۰۰', 23_500_000, 'gram_750'),
            ('خرید صد گرم در بیست و سه و پونصد', 23_500_000, 'gram_750'),
            ('خرید صد گرم در بیست و سه پانصد', 23_500_000, 'gram_750'),
            ('خرید صد گرم در ۲۳/۵۰۰/۰۰۰', 23_500_000, 'gram_750'),
            ('خرید صد گرم در بیست و سه میلیون و پونصد', 23_500_000, 'gram_750'),
            ('خرید ۱۰۰ گرم در ۱۰۰/۲۰۰', 100_200_000, 'mesghal_market'),
            ('خرید صد گرم در صدو دویست', 100_200_000, 'mesghal_market'),
            ('خرید صد گرم در صد و دویست', 100_200_000, 'mesghal_market'),
            ('خرید صد گرم در ۱۰۰', 100_000_000, 'mesghal_market'),
            ('خرید صد گرم در ۱۰۰/۲۰۰.', 100_200_000, 'mesghal_market'),
            ('خرید صد گرم رو بیست و سه و پونصد', 23_500_000, 'gram_750'),
            ('خرید صد گرم فی بیست و سه و پونصد', 23_500_000, 'gram_750'),
            ('فروش صد گرم در صدو دویست', 100_200_000, 'mesghal_market'),
        ]
        for phrase, amount, basis in cases:
            with self.subTest(phrase=phrase):
                got = gold_ai._market_intent(phrase)
                print(phrase, {k: got.get(k) for k in ('kind', 'cash', 'weight', 'raw_rate', 'quoted_rate', 'rate_basis', 'needs_confirmation')})
                self.assertEqual(got['kind'], 'sell' if phrase.startswith('فروش') else 'buy')
                self.assertIs(got['cash'], True)
                self.assertEqual(got['weight'], 100)
                self.assertEqual(got['quoted_rate'], amount)
                self.assertEqual(got['rate_basis'], basis)
                self.assertFalse(got['needs_confirmation'])

    def test_explicit_units_and_separators(self):
        for phrase, rate, basis in [
            ('خرید صد گرم فی ۱۰۰/۲۰۰ گرمی', 100_200_000, 'gram_750'),
            ('خرید صد گرم فی ۱۰۰/۲۰۰ گرم ۷۵۰', 100_200_000, 'gram_750'),
            ('خرید صد گرم در ۲۳/۵۰۰ مظنه', 23_500_000, 'mesghal_market'),
            ('خرید صد گرم مظنه بازار ۱۰۰/۲۰۰', 100_200_000, 'mesghal_market'),
            ('خرید 100 گرم در 23,500', 23_500_000, 'gram_750'),
            ('خرید 100 گرم در 23.500', 23_500_000, 'gram_750'),
            ('خرید 100 گرم در 23،500', 23_500_000, 'gram_750'),
            ('خرید 100 گرم در 23,500,000', 23_500_000, 'gram_750'),
            ('خرید 100 گرم در 100.200', 100_200_000, 'mesghal_market'),
        ]:
            with self.subTest(phrase=phrase):
                got = gold_ai._market_intent(phrase)
                self.assertEqual((got['quoted_rate'], got['rate_basis']), (rate, basis))
                self.assertEqual(got['weight'], 100)

    def test_ambiguous_rate_has_no_draft(self):
        phrase = 'خرید صد گرم در ۵۰'
        got = gold_ai._market_intent(phrase)
        self.assertTrue(got['needs_confirmation'])
        self.assertEqual(got['quoted_rate'], 50_000_000)
        self.assertIsNone(gold_ai._draft(3, {'draft': {'kind': 'buy', 'weight': 100,
                            'rate': 50_000_000}}, {'txn': set()}, got))
        original = gold_shop.release_on
        gold_shop.release_on = lambda key, session=None: True
        try:
            response = gold_ai.ask(3, phrase)
            self.assertEqual(response['answer'], 'این نرخ گرمی است یا مظنه؟')
            self.assertIsNone(response['draft'])
        finally:
            gold_shop.release_on = original

    def test_corrupt_model_draft_and_confirmed_accounting(self):
        owner = 7
        cid = gold_shop.save_customer(owner, {'name': 'حاج رضایی'})
        for phrase, amount, basis in [
            ('خرید صد گرم از حاج رضایی در ۲۳/۵۰۰', 23_500_000, 'gram_750'),
            ('خرید صد گرم از حاج رضایی در ۱۰۰/۲۰۰', 100_200_000, 'mesghal_market'),
        ]:
            doc = {'answer': 'پیشنهاد ثبت آماده است.',
                   'draft': {'op': 'edit', 'id': 1, 'kind': 'sell', 'trade': 'gold',
                    'customer': 'حاج رضایی', 'weight': 1, 'purity': 705,
                    'rate': 23.5, 'mesghal': 100.2, 'total': 12, 'day': '2001-01-01'}}
            with patch.object(gold_shop, 'release_on', return_value=True), \
                 patch.object(gold_ai, '_generate', return_value=({}, gold_ai.MODEL)), \
                 patch.object(gold_ai, '_answer_json', return_value=doc):
                response = gold_ai.ask(owner, phrase)
            preview = response['draft']
            self.assertTrue(preview['ready'], preview)
            self.assertEqual((preview['op'], preview['kind_fa']), ('add', 'خرید'))
            payload = preview['fields']
            self.assertEqual((payload['weight'], payload['purity'], payload['cash'], payload['customer_id']),
                             (100, 750, True, cid))
            key = 'rate' if basis == 'gram_750' else 'mesghal'
            self.assertEqual(payload[key], amount)
            self.assertNotIn('mesghal' if key == 'rate' else 'rate', payload)
            self.assertEqual(preview['rate_quote']['normalized'], amount)
            self.assertEqual(preview['rate_quote']['basis'], basis)
            self.assertNotIn('total', payload)
            self.assertNotIn('day', payload)
            # This is exactly the body the confirmation button sends to txn.
            tid = gold_shop.add_txn(owner, dict(payload))
            row = gold_shop.db().execute('SELECT * FROM gs_txn WHERE id=? AND owner=?', (tid, owner)).fetchone()
            self.assertEqual((row['kind'], row['trade'], row['weight'], row['purity']),
                             ('buy', 'gold', 100, 750))
            self.assertAlmostEqual(row['rate'], amount if basis == 'gram_750'
                                   else gold_shop.gram18_from_mesghal(amount), delta=1)
            self.assertAlmostEqual(row['total'], 100 * (amount if basis == 'gram_750'
                                   else gold_shop.gram18_from_mesghal(amount)), delta=1)

    def test_existing_trade_semantics(self):
        for phrase, kind, cash in [
            ('صد گرم از مهران بخر', 'buy', True),
            ('صد گرم به مهران بفروش', 'sell', True),
            ('صد گرم از مهران بخر، تحویل گرفتم', 'buy', False),
        ]:
            got = gold_ai._market_intent(phrase)
            self.assertEqual((got['kind'], got['cash']), (kind, cash))
            self.assertIsNone(got.get('quoted_rate'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
