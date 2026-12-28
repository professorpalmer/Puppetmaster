"""Cache pricing and dashboard/canonical economics parity regressions."""
from __future__ import annotations

import unittest

from test_cost_report import _spec, _usage
from puppetmaster.cost import price_job
from puppetmaster.usage import select_usage_records, token_usage


class CacheEconomicsTests(unittest.TestCase):
    def test_sdk_split_cache_is_exclusive_and_preserved(self):
        for keys in [('inputTokens', 'outputTokens', 'cacheReadTokens', 'cacheWriteTokens'),
                     ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')]:
            with self.subTest(keys=keys):
                record = token_usage(sdk_usage=dict(zip(keys, [1000000, 1000000, 2000000, 500000])))
                artifact = _usage('job_x')
                artifact.payload.update(record)
                selected = select_usage_records([artifact])['t1']
                self.assertEqual(selected.get('cache_read_tokens'), 2000000)
                self.assertEqual(selected.get('cache_write_tokens'), 500000)
                # Fresh 2 + read .4 + write 1 + output 3; cache writes use
                # registry input rates because the registry has no write tier.
                cost = price_job([artifact], [_spec('mid', 'mid-v1', 50, 2, 3)])
                self.assertEqual(cost.total_marginal_cost_usd, 6.4)
                self.assertEqual(cost.nominal_usage_cost_usd, 6.4)

    def test_split_cache_wins_over_legacy_alias(self):
        artifact = _usage('job_x')
        artifact.payload.update(cache_read_tokens=500000, cache_write_tokens=0, tokens_cached=500000)
        self.assertEqual(price_job([artifact], [_spec('mid', 'mid-v1', 50, 2, 3)]).total_marginal_cost_usd, 5.1)


if __name__ == '__main__':
    unittest.main()
