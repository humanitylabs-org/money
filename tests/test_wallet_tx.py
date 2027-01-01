"""Crypto wallet transactions (#62, switch wallet-transactions): transfers in and out of tracked wallets, in review."""
import datetime as dt
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import unquote

from test_alerts import load

ME = '0x1234567890abcdef1234567890abcdef12345678'
MINE2 = '0x9999567890abcdef1234567890abcdef12349999'
CLIENT = '0xaaaabbbbccccddddeeeeffff0000111122223333'
LOOKALIKE = '0xaaaa0000000000000000000000000000000' + '03333'
USDC = '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913'
WETH = '0x4200000000000000000000000000000000000006'
SPAM = '0x00000000000000000000000000000000000000aa'
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
TIP = 10_000_000
pad = lambda a: '0x' + a[2:].rjust(64, '0')


class Chains:
    """Every network's public RPCs: 2-second blocks, a limit on the blocks per query, Base with real transfers."""

    def __init__(self):
        self.tip, self.now = TIP, int(time.time())
        self.logs, self.receipts, self.coins = [], {}, []
        self.down, self.pruned, self.asked = set(), {}, []
        self.eth_then, self.limit = 2500.0, 50000

    def ts(self, block):
        return self.now - (TIP - block) * 2

    def send(self, frm, to, raw, block, token=USDC, tx=None, index=1, gas_from=None):
        tx = tx or '0x' + format(len(self.logs) + 1, '064x')
        self.logs.append({'address': token, 'topics': [TRANSFER, pad(frm), pad(to)], 'data': '0x' + format(raw, '064x'),
                          'blockNumber': hex(block), 'logIndex': hex(index), 'transactionHash': tx, 'removed': False})
        # 100,000 gas at 1 gwei + 0.0001 ETH to the main chain = 0.0002 ETH
        self.receipts[tx] = {'from': gas_from or frm, 'gasUsed': hex(100_000), 'effectiveGasPrice': hex(10 ** 9), 'l1Fee': hex(10 ** 14)}
        return tx

    def __call__(self, url, payload=None, timeout=8):
        host = url.split('/')[2]
        if host in self.down:
            raise OSError('down')
        if host == 'coins.llama.fi':
            if 'batchHistorical' in url:
                ask = json.loads(unquote(re.search(r'coins=([^&]+)', url).group(1)))
                return {'coins': {k: {'prices': [{'timestamp': t, 'price': self.eth_then} for t in v]} for k, v in ask.items()}}
            return {'coins': {k: {'price': 9999.0} for k in url.rsplit('/', 1)[1].split(',')}}
        if host == 'api.routescan.io' and '/evm/1/' in url:
            start = int(re.search(r'startblock=(\d+)', url).group(1))
            rows = [r for r in self.coins if int(r['blockNumber']) >= start]
            return {'status': '1' if rows else '0', 'message': 'OK' if rows else 'No transactions found', 'result': rows}
        if host.endswith('blockscout.com') or host == 'api.routescan.io':
            raise OSError('403')
        return [dict(id=q['id'], **self.answer(host, q['method'], q['params'])) for q in payload]

    def answer(self, host, method, p):
        if method == 'eth_blockNumber':
            return {'result': hex(self.tip)}
        if method == 'eth_getBlockByNumber':
            return {'result': {'timestamp': hex(self.ts(int(p[0], 16)))}}
        if method == 'eth_getTransactionReceipt':
            return {'result': self.receipts[p[0]]}
        if method != 'eth_getLogs':
            return {'result': '0x0'}
        q = p[0]
        lo, hi = int(q['fromBlock'], 16), int(q['toBlock'], 16)
        if 'base' not in host:
            return {'result': []}
        if hi - lo >= self.limit or lo < self.pruned.get(host, 0):
            return {'error': {'message': 'not that many blocks'}}
        self.asked.append((lo, hi))
        want = q['address'] if isinstance(q['address'], list) else [q['address']]
        return {'result': [g for g in self.logs if lo <= int(g['blockNumber'], 16) <= hi and g['address'] in [a.lower() for a in want]
                           and all(t is None or t == g['topics'][i] for i, t in enumerate(q['topics']))]}


class WalletTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = load(self.tmp.name)
        self.m.TRANSFERS_PAUSE = 0
        chains = self.m._evm.CHAINS   # three networks are enough here, and quick
        self.addCleanup(setattr, self.m._evm, 'CHAINS', chains)
        self.m._evm.CHAINS = [ch for ch in chains if ch['id'] in ('ethereum', 'base', 'avalanche')]
        self.m._SRC.update(at=time.time() + 86400, list=[])
        self.net = self.m._evm.http_json = Chains()
        self.posts = []
        self.m.notify_owner = lambda title, message, *a, **k: self.posts.append((title, message)) or True
        self.switch(True)
        self.mid = self.m.manual_save({'name': 'Hot wallet', 'kind': 'evm', 'address': ME})['id']

    def tearDown(self):
        self.tmp.cleanup()

    def switch(self, on):
        Path(self.tmp.name, 'switches.json').write_text(json.dumps({'wallet-transactions': on}))

    def rows(self, **args):
        return self.m.transactions({'origin': 'wallet', **args})['transactions']

    def sync(self):
        return self.m.wallet_transfers(True)

    def test_off_by_default_and_off_changes_nothing(self):
        sw = next(s for s in self.m.switches_doc()['switches'] if s['id'] == 'wallet-transactions')
        self.assertEqual((sw['default'], sw['reason'], sw['issues']), (False, 'experimental', ['humanitylabs-org/money#62']))
        self.net.send(CLIENT, ME, 12_200 * 10 ** 6, TIP - 5000)
        self.sync()
        self.assertEqual(self.m.overview()['to_review'], 1)
        self.switch(False)
        self.net.asked.clear()
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.net.asked, [])
        ov = self.m.overview()
        self.assertEqual((ov['to_review'], ov['transactions']), (0, 0))
        self.assertNotIn('wallet_transactions', ov)
        self.assertNotIn('transfers', ov['manual'][0])
        self.assertEqual(self.m.inbox()['items'], [])
        self.assertNotIn('wallet', json.dumps([t for t in self.m._tools() if t['name'] == 'money_transactions']))

    def test_payment_in_lands_in_review_with_its_details(self):
        tx = self.net.send(CLIENT, ME, 12_200 * 10 ** 6, TIP - 5000)
        self.sync()
        r, = self.rows(reviewed='false')
        self.assertEqual((r['amount'], r['status'], r['merchant'], r['account_name'], r['origin_name']),
                         (12200.0, 'posted', '0xaaaa…3333', 'Hot wallet', 'Base'))
        self.assertEqual(r['date'], dt.datetime.fromtimestamp(self.net.ts(TIP - 5000)).date().isoformat())
        self.assertEqual(r['chain'], {'network': 'Base', 'token': 'USDC', 'amount': 12200.0, 'fee': 0.0, 'hash': tx,
                                      'address': CLIENT, 'link': 'https://basescan.org/tx/' + tx})
        self.assertIn('12,200 USDC on Base', r['description'])
        self.assertEqual(self.m.inbox()['total'], 1)
        self.assertEqual(self.m.transactions({'account': self.mid})['total'], 1)
        self.assertIn('basescan.org', self.m.reply_context({'source': 'wallet', 'id': r['id']})['message'])

    def test_price_and_gas_are_those_of_the_moment_and_gas_is_part_of_the_send(self):
        self.net.send(ME, CLIENT, 10 ** 18, TIP - 5000, token=WETH)
        tx = self.net.send(ME, CLIENT, 100 * 10 ** 6, TIP - 4000)
        self.net.send(ME, MINE2, 50 * 10 ** 6, TIP - 4000, tx=tx, index=2)          # the same transaction: its gas counts once
        self.net.send(ME, CLIENT, 7 * 10 ** 6, TIP - 3000, gas_from=CLIENT)         # someone else paid the gas
        self.sync()
        self.assertEqual(sorted(r['amount'] for r in self.rows()), [-2500.5, -100.5, -50.0, -7.0])
        self.assertEqual(next(r for r in self.rows() if r['amount'] == -100.5)['chain']['fee'], 0.5)

    def test_coin_transfers_from_the_explorer(self):
        row = {'hash': '0xc0', 'blockNumber': str(TIP - 900), 'timeStamp': str(self.net.ts(TIP - 900)), 'from': CLIENT, 'to': ME,
               'value': str(2 * 10 ** 18), 'isError': '0'}
        self.net.coins = [row, dict(row, hash='0xc1', isError='1'), dict(row, hash='0xc2', value='0'),
                          dict(row, hash='0xc3', **{'from': ME, 'to': CLIENT})]
        self.net.receipts['0xc3'] = {'from': ME, 'gasUsed': hex(100_000), 'effectiveGasPrice': hex(10 ** 9)}
        self.sync()
        self.sync()
        self.assertEqual(sorted((r['amount'], r['chain']['token'], r['chain']['network']) for r in self.rows()),
                         [(-5000.25, 'ETH', 'Ethereum'), (5000.0, 'ETH', 'Ethereum')])
        st = self.m.overview()['manual'][0]['transfers']
        self.assertIn('Base', st['coins_not_read'])   # its explorer refused: said, and the tokens still come in
        self.assertEqual((st['not_read'], st['older_not_read']), ([], []))

    def test_an_explorer_that_stops_halfway_waits_for_the_next_sync(self):
        row = {'timeStamp': str(self.net.now), 'from': CLIENT, 'to': ME, 'value': str(10 ** 18), 'isError': '0'}
        self.net.coins = [dict(row, hash=f'0xc{i}', blockNumber=str(TIP - 9000 + i)) for i in range(4)]
        self.m._evmtx.EXPLORER_PAGE, page = 2, self.m._evmtx.EXPLORER_PAGE
        self.addCleanup(setattr, self.m._evmtx, 'EXPLORER_PAGE', page)
        real, asked = self.m._evmtx.coin_transfers, []

        def once(ch, addr, start):
            if ch['id'] == 'ethereum':
                asked.append(start)
                if len(asked) == 2:
                    raise self.m._evm.ChainError('429')
                found, _, _ = real(ch, addr, start)
                found = sorted(found, key=lambda t: t['block'])[:2]
                return found, max([t['block'] for t in found] or [0]), len(found) < 2
            return real(ch, addr, start)
        self.m._evmtx.coin_transfers = once
        self.addCleanup(setattr, self.m._evmtx, 'coin_transfers', real)
        self.sync()
        self.assertEqual(len(self.rows()), 2)
        for _ in range(3):
            self.m.wallet_transfers()   # the rounds between syncs leave it alone
        self.assertEqual(len(asked), 2)
        self.sync()
        self.assertEqual(len(self.rows()), 4)

    def test_what_fails_to_save_is_read_again(self):
        self.net.send(CLIENT, ME, 10 * 10 ** 6, TIP - 900)
        save = self.m._transfers_save

        def locked(w, net, st, found=(), *a):
            if found:
                raise RuntimeError('database is locked')
            return save(w, net, st, found, *a)
        self.m._transfers_save = locked
        self.sync()
        self.assertEqual(self.rows(), [])
        self.m._transfers_save = save
        self.sync()
        self.assertEqual([r['amount'] for r in self.rows()], [10.0])

    def test_naming_an_address_once_sticks_but_not_for_a_lookalike(self):
        self.net.send(CLIENT, ME, 500 * 10 ** 6, TIP - 9000)
        self.sync()
        r, = self.rows()
        self.m.update({'source': 'wallet', 'id': r['id'], 'merchant': 'James', 'category': 'Business', 'reviewed': True})
        self.net.send(CLIENT, ME, 800 * 10 ** 6, TIP + 1000)
        self.net.send(LOOKALIKE, ME, 900 * 10 ** 6, TIP + 1001)
        self.net.tip += 5000
        self.sync()
        got = {r['amount']: (r['merchant'], r['category'], r['reviewed']) for r in self.rows()}
        self.assertEqual(got[800.0], ('James', 'Business', False))
        self.assertEqual(got[900.0], ('0xaaaa…3333', None, False))

    def test_rules_match_the_address(self):
        self.net.send(CLIENT, ME, 500 * 10 ** 6, TIP - 9000)
        self.m.rules_change({'action': 'add', 'match': CLIENT, 'category': 'Income', 'merchant': 'Client'})
        self.sync()
        r, = self.rows()
        self.assertEqual((r['category'], r['category_from'], r['merchant']), ('Income', 'rule', 'Client'))

    def test_pending_until_confirmed_and_gone_when_dropped(self):
        tip = self.m._evmtx.head(self.m._evm.BY_ID['base'])
        self.net.send(CLIENT, ME, 10 * 10 ** 6, tip - 2)
        self.net.send(CLIENT, ME, 20 * 10 ** 6, tip - 1)
        self.sync()
        self.assertEqual({r['amount']: r['status'] for r in self.rows()}, {10.0: 'pending', 20.0: 'pending'})
        self.m.update({'source': 'wallet', 'id': self.rows(search='10 USDC')[0]['id'], 'reviewed': True})
        self.net.logs.pop()   # the network dropped it
        self.net.tip += 1000
        self.sync()
        self.assertEqual([(r['amount'], r['status'], r['reviewed']) for r in self.rows()], [(10.0, 'posted', True)])

    def test_his_own_wallets_and_a_labelled_exchange_are_transfers(self):
        self.m.manual_save({'name': 'Cold', 'kind': 'evm', 'address': MINE2})
        self.net.send(ME, MINE2, 1000 * 10 ** 6, TIP - 9000)
        self.net.send(ME, CLIENT, 300 * 10 ** 6, TIP - 8000)
        self.sync()
        own = [r for r in self.rows() if abs(r['amount']) >= 1000]
        self.assertEqual(sorted((r['account_name'], r['amount'], r['category'], r['transfer']) for r in own),
                         [('Cold', 1000.0, 'Transfer', True), ('Hot wallet', -1000.5, 'Transfer', True)])
        sent = next(r for r in self.rows() if r['amount'] == -300.5)
        self.assertIsNone(sent['category'])
        self.m.update({'source': 'wallet', 'id': sent['id'], 'merchant': 'Coinbase deposit'})
        self.assertEqual(self.m.transactions({'origin': 'wallet'})['summary']['out'], 0)
        self.m.update({'source': 'wallet', 'id': sent['id'], 'category': 'Business'})   # his own pick still wins
        self.assertEqual(self.m.transactions({'origin': 'wallet'})['summary']['out'], -300.5)

    def test_a_swap_is_not_spending_and_income(self):
        tx = self.net.send(ME, CLIENT, 2500 * 10 ** 6, TIP - 900)
        self.net.send(CLIENT, ME, 10 ** 18, TIP - 900, token=WETH, tx=tx, index=2, gas_from=ME)
        self.net.send(CLIENT, ME, 40 * 10 ** 6, TIP - 800)
        self.sync()
        self.assertEqual({r['amount']: r['category'] for r in self.rows()}, {-2500.5: 'Transfer', 2500.0: 'Transfer', 40.0: None})

    def test_ninety_days_then_only_new_blocks(self):
        day = 43200
        self.net.send(CLIENT, ME, 1 * 10 ** 6, TIP - 89 * day)
        self.net.send(CLIENT, ME, 2 * 10 ** 6, TIP - 91 * day)
        self.sync()
        self.assertEqual([r['amount'] for r in self.rows()], [1.0])
        first = {hi for _, hi in self.net.asked}
        self.assertEqual(max(first), self.net.asked[0][1])   # newest first
        self.net.asked.clear()
        self.net.tip += 100
        self.sync()
        self.assertLess(sum(hi - lo + 1 for lo, hi in set(self.net.asked)), 1000)

    def test_failed_network_keeps_rows_and_catches_up_without_doubles(self):
        hosts = {u.split('/')[2] for u, _, _ in self.m._evmtx.NET['base']['logs']}
        self.net.send(CLIENT, ME, 10 * 10 ** 6, TIP - 9000)
        self.sync()
        self.net.send(CLIENT, ME, 20 * 10 ** 6, TIP + 10)
        self.net.tip += 5000
        self.net.down = hosts | {'base.drpc.org'}
        self.sync()
        self.assertEqual([r['amount'] for r in self.rows()], [10.0])
        self.assertEqual(self.m.overview()['manual'][0]['transfers']['not_read'], ['Base'])
        self.net.down = {'coins.llama.fi'}
        self.net.send(CLIENT, ME, 10 ** 18, TIP + 20, token=WETH)
        self.sync()   # no price to be had: that stretch waits, nothing is lost
        self.assertNotIn(2500.0, [r['amount'] for r in self.rows()])
        self.net.down = set()
        self.sync()
        self.sync()
        self.assertEqual(sorted(r['amount'] for r in self.rows()), [10.0, 20.0, 2500.0])
        self.assertEqual(self.m.overview()['manual'][0]['transfers']['not_read'], [])

    def test_nodes_without_old_blocks(self):
        for u, _, _ in self.m._evmtx.NET['base']['logs']:
            self.net.pruned[u.split('/')[2]] = TIP - 600_000
        self.net.send(CLIENT, ME, 10 * 10 ** 6, TIP - 9000)
        self.net.send(CLIENT, ME, 30 * 10 ** 6, TIP - 900_000)
        self.sync()
        self.sync()
        self.assertEqual([r['amount'] for r in self.rows()], [10.0])
        st = self.m.overview()['manual'][0]['transfers']
        self.assertEqual((st['not_read'], st['older_not_read']), ([], ['Base']))
        self.net.pruned.clear()
        self.sync()
        self.assertEqual(sorted(r['amount'] for r in self.rows()), [10.0, 30.0])

    def test_unknown_tokens_dust_and_zero_transfers_ignored(self):
        self.net.send(CLIENT, ME, 10 ** 24, TIP - 900, token=SPAM)
        self.net.send(CLIENT, ME, 1000, TIP - 901)     # $0.001
        self.net.send(ME, LOOKALIKE, 0, TIP - 902)     # address poisoning: a zero "send" anyone can fake
        self.net.send(ME, ME, 5 * 10 ** 6, TIP - 903)
        self.sync()
        self.assertEqual(self.rows(), [])

    def test_large_ones_notify_once_each(self):
        self.m.check_alerts()   # the first check only learns what is already there
        self.net.send(CLIENT, ME, 12_200 * 10 ** 6, TIP - 900)
        self.sync()
        self.sync()
        self.assertEqual(self.posts, [('Large payment received', '+$12,200.00 from 0xaaaa…3333 on Hot wallet (Uncategorized).')])
        self.net.tip += 5000
        self.net.send(CLIENT, ME, 12_200 * 10 ** 6, TIP + 100)   # the same amount again is a new payment
        self.net.send(ME, MINE2, 5 * 10 ** 6, TIP + 101)
        self.sync()
        self.assertEqual(len(self.posts), 2)

    def test_removed_wallet_takes_its_rows_and_added_again_keeps_his_edits(self):
        self.net.send(CLIENT, ME, 10 * 10 ** 6, TIP - 900)
        self.sync()
        self.m.update({'source': 'wallet', 'id': self.rows()[0]['id'], 'merchant': 'James', 'reviewed': True})
        self.m.manual_delete(self.mid)
        self.assertEqual(self.rows(), [])
        c = self.m.db()
        self.assertEqual([c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('wallet_tx', 'wallet_sync', 'accounts')], [0, 0, 0])
        c.close()
        self.m.manual_save({'kind': 'evm', 'address': ME})
        self.sync()
        r, = self.rows()
        self.assertEqual((r['merchant'], r['reviewed']), ('James', True))

    def test_polygon_and_zksync_write_their_coin_in_the_logs(self):
        x, by = self.m._evmtx, self.m._evm.BY_ID
        log = {'blockNumber': '0x10', 'blockTimestamp': '0x1', 'logIndex': '0x2', 'transactionHash': '0xab', 'data': '0x' + format(3 * 10 ** 18, '064x') + 'ff' * 32}
        pol = dict(log, address=x.COIN_LOG['polygon'], topics=[x.POL_TRANSFER, pad(x.COIN_LOG['polygon']), pad(CLIENT), pad(ME)])
        t, = x.from_logs(by['polygon'], ME, [pol])
        self.assertEqual((t['symbol'], t['amount'], t['out'], t['other']), ('POL', 3.0, False, CLIENT))
        zk = dict(log, address=x.COIN_LOG['zksync'], topics=[TRANSFER, pad(ME), pad(CLIENT)])
        gas = dict(zk, logIndex='0x1', topics=[TRANSFER, pad(ME), pad(x.ZK_FEES)])
        t, = x.from_logs(by['zksync'], ME, [gas, zk])
        self.assertEqual((t['symbol'], t['out'], t['other']), ('ETH', True, CLIENT))


if __name__ == '__main__':
    unittest.main()
