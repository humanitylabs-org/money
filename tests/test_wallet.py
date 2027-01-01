"""Crypto wallet accounts (#57, on for everyone): a public 0x address valued live across EVM networks."""
import json
import tempfile
import unittest
from pathlib import Path

from test_alerts import load

ADDR = '0x1234567890abcdef1234567890abcdef12345678'
ETH_USDC = '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48'
LINEA_USDC = '0x176211869ca2b568f2a7d4ee941e073a821ee1ff'
SPAM = '0x00000000000000000000000000000000000000aa'
LINK = '0x514910771af9ca656af84ff5502e3d47d36d7a4c'


class FakeChains:
    """Answers JSON-RPC batches, Blockscout and DefiLlama the way the real services do."""

    def __init__(self):
        self.down = set()          # RPC hosts that fail
        self.balances = {          # host -> {None: native wei, token: raw}
            'ethereum-rpc.publicnode.com': {None: 2 * 10 ** 18, ETH_USDC: 150 * 10 ** 6},
            'rpc.linea.build': {LINEA_USDC: 40 * 10 ** 6},
        }
        self.prices = {'coingecko:ethereum': 2000.0, 'ethereum:' + ETH_USDC: 1.0, 'ethereum:' + SPAM: 0.01, 'ethereum:' + LINK: 7.0}
        self.calls = []

    def __call__(self, url, payload=None, timeout=8):
        host = url.split('/')[2]
        self.calls.append(host)
        if host in self.down:
            raise OSError('down')
        if host == 'coins.llama.fi':
            keys = url.rsplit('/', 1)[1].split(',')
            return {'coins': {k: {'price': self.prices[k], 'confidence': 0.99} for k in keys if k in self.prices}}
        if host.endswith('blockscout.com'):
            if host == 'eth.blockscout.com':
                return {'items': [{'token': {'address_hash': SPAM, 'symbol': 'FREE', 'decimals': '18', 'exchange_rate': None}, 'value': str(10 ** 24)},
                                  {'token': {'address_hash': LINK, 'symbol': 'LINK', 'decimals': '18', 'exchange_rate': '7.2', 'reputation': 'ok'}, 'value': str(10 ** 19)}]}
            raise OSError('403 challenge')
        bal = self.balances.get(host, {})
        out = []
        for req in payload:
            if req['method'] == 'eth_getBalance':
                out.append({'id': req['id'], 'result': hex(bal.get(None, 0))})
            else:
                out.append({'id': req['id'], 'result': '0x' + format(bal.get(req['params'][0]['to'].lower(), 0), '064x')})
        return out


class WalletTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = load(self.tmp.name)
        self.fake = FakeChains()
        self.m._evm.http_json = self.fake

    def tearDown(self):
        self.tmp.cleanup()

    def wallet(self):
        c = self.m.db()
        try:
            return next(m for m in self.m.manual_accounts(c) if m['kind'] == 'evm')
        finally:
            c.close()

    def test_no_switch_left_and_stored_value_cleared(self):
        self.assertNotIn('crypto-wallets', [x['id'] for x in self.m.switches_doc()['switches']])
        Path(self.tmp.name, 'switches.json').write_text(json.dumps({'crypto-wallets': False, 'other': True}))
        self.assertNotIn('crypto-wallets', [x['id'] for x in self.m.switches_doc()['switches']])
        self.m._sw_forget_retired()
        self.assertEqual(json.loads((Path(self.tmp.name) / 'switches.json').read_text()), {'other': True})

    def test_address_checked_and_name_defaults(self):
        for bad in ('0x123', 'hello', '0x' + 'g' * 40):
            with self.assertRaises(self.m.Problem):
                self.m.manual_save({'kind': 'evm', 'address': bad})
        with self.assertRaises(self.m.Problem) as e:
            self.m.manual_save({'kind': 'evm', 'address': '0x' + 'ab' * 32})
        self.assertIn('private key', e.exception.message)
        with self.assertRaises(self.m.Problem) as e:
            self.m.manual_save({'kind': 'evm', 'address': ' '.join(['word'] * 12)})
        self.assertIn('seed phrase', e.exception.message)
        r = self.m.manual_save({'kind': 'evm', 'address': ADDR})
        w = self.wallet()
        self.assertEqual(w['name'], 'Wallet 0x1234…5678')
        self.assertEqual(w['address'], ADDR)
        self.assertEqual(r['total'], 4260.0)

    def test_values_every_network_and_counts_in_net_worth(self):
        self.m.manual_save({'name': 'Hot wallet', 'kind': 'evm', 'address': ADDR})
        w = self.wallet()
        self.assertEqual(w['balance'], 4260.0)   # 2 ETH at 2000 + 150 USDC + 10 LINK found by Blockscout + 40 Linea USDC (stablecoin at ~1 with no price)
        got = {(b['network'], b['token']): b['usd'] for b in w['breakdown']}
        self.assertEqual(got, {('Ethereum', 'ETH'): 4000.0, ('Ethereum', 'USDC'): 150.0, ('Linea', 'USDC'): 40.0, ('Ethereum', 'LINK'): 70.0})
        self.assertNotIn('FREE', json.dumps(w))   # discovered airdrop with no market listing: ignored, never valued
        nw = self.m.networth()
        row = next(a for a in nw['accounts'] if a['name'] == 'Hot wallet')
        self.assertEqual(nw['net_worth'], 4260.0)
        self.assertIn('USDC on Linea', row['detail'])
        self.assertEqual(len(row['breakdown']), 4)
        ov = next(m for m in self.m.overview()['manual'] if m['kind'] == 'evm')
        self.assertIn('ETH on Ethereum', ov['detail'])

    def test_live_wallet_is_not_called_manual(self):
        """#65: only typed-in amounts are Manual; a wallet read from its address says so everywhere."""
        self.m._btc_price = lambda c: {'price': 50000.0}
        self.m.manual_save({'name': 'Hot wallet', 'kind': 'evm', 'address': ADDR})
        self.m.manual_save({'name': 'Cold storage', 'kind': 'btc', 'amount': 0.1})
        mid = self.m.manual_save({'name': 'Cash', 'kind': 'usd', 'amount': 900})['id']
        want = {'Hot wallet': ('wallet', 'Live wallet'), 'Cold storage': ('manual', 'Manual'), 'Cash': ('manual', 'Manual')}
        out = self.m.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'money_net_worth', 'arguments': {}}})
        rows = json.loads(out['result']['content'][0]['text'])['accounts']
        self.assertEqual({a['name']: (a['origin'], a['origin_name']) for a in rows}, want)
        self.assertEqual({a['name']: a['institution'] for a in rows}, {k: v[1] for k, v in want.items()})
        self.assertEqual({a['name']: (a['origin'], a['origin_name']) for a in self.m.overview()['manual']}, want)
        self.m.manual_save({'id': mid, 'name': 'Cash', 'kind': 'evm', 'address': ADDR[:-1] + '9'})   # converted: follows the new kind
        self.assertEqual(next(a for a in self.m.networth()['accounts'] if a['name'] == 'Cash')['origin'], 'wallet')

    def test_failed_network_keeps_last_good_value(self):
        mid = self.m.manual_save({'name': 'w', 'kind': 'evm', 'address': ADDR})['id']
        self.fake.down = {'rpc.linea.build', 'linea-rpc.publicnode.com', 'linea.drpc.org'}
        self.fake.balances['ethereum-rpc.publicnode.com'][None] = 3 * 10 ** 18
        r = self.m.wallet_refresh(mid)
        self.assertEqual(r['failed'], ['Linea'])
        w = self.wallet()
        self.assertEqual(w['balance'], 6260.0)   # new ETH read, Linea's 40 USDC kept
        linea = next(b for b in w['breakdown'] if b['network'] == 'Linea')
        self.assertTrue(linea['stale'])
        self.assertEqual(w['failed'], ['Linea'])
        self.assertIn('not read this time', self.m.wallet_detail(w))

    def test_price_lookup_down_keeps_last_price(self):
        mid = self.m.manual_save({'name': 'w', 'kind': 'evm', 'address': ADDR})['id']
        self.fake.down = {'coins.llama.fi'}
        self.m.wallet_refresh(mid)
        self.assertEqual(self.wallet()['balance'], 4260.0)

    def test_dollar_account_converts_and_back(self):
        mid = self.m.manual_save({'name': 'Crypto', 'kind': 'usd', 'amount': 900})['id']
        self.m.manual_save({'id': mid, 'name': 'Crypto', 'kind': 'evm', 'address': ADDR})
        rows = self.m.manual_accounts(self.m.db())
        self.assertEqual([(r['id'], r['kind'], r['balance']) for r in rows], [(mid, 'evm', 4260.0)])
        self.m.manual_save({'id': mid, 'name': 'Crypto', 'kind': 'usd', 'amount': 10})
        self.assertEqual(self.m.db().execute('SELECT COUNT(*) FROM wallet').fetchone()[0], 0)
        self.m.manual_delete(mid)

    def test_scheduled_refresh_and_mcp(self):
        out = self.m.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                          'params': {'name': 'money_manual_account', 'arguments': {'kind': 'evm', 'address': ADDR}}})
        self.assertFalse(out['result']['isError'])
        tools = {t['name']: t for t in self.m.rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})['result']['tools']}
        self.assertIn('evm', tools['money_manual_account']['inputSchema']['properties']['kind']['enum'])
        self.fake.balances['ethereum-rpc.publicnode.com'][None] = 0
        self.m._wallet_loop_once()
        self.assertEqual(self.wallet()['balance'], 260.0)
        self.fake.balances['ethereum-rpc.publicnode.com'][None] = 10 ** 18
        self.m._wallet_loop_once()   # not due again until the sync interval passes
        self.assertEqual(self.wallet()['balance'], 260.0)


if __name__ == '__main__':
    unittest.main()
