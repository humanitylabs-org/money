"""Live Bitcoin wallet (#66, switch bitcoin-wallet), against a fake chain served the two real ways: Esplora's HTTP API
behind a SOCKS proxy that stands in for Tor, and an Electrum server."""
import calendar
import contextlib
import hashlib
import io
import json
import os
import shutil
import socketserver
import sqlite3
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_alerts import load

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import btc  # noqa: E402

# the published BIP84 and BIP86 test wallets ("abandon ... about")
ZPUB = 'zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtfSdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs'
XPUB86 = 'xpub6BgBgsespWvERF3LHQu6CnqdvfEvtMcQjYrcRzx53QJjSxarj2afYWcLteoGVky7D3UKDP9QyrLprQ3VCECoY49yfdDEHGCtMMj92pReUsQ'
XPRV = 'xprv9s21ZrQH143K3GJpoapnV8SFfukcVBSfeCficPSGfubmSFDxo1kuHnLisriDvSnRRuL2Qrg5ggqHKNVpxR86QEC8w35uxmGoggxtQTPvfUu'
SEED = 'abandon ' * 11 + 'about'
SHOP, EMPLOYER = 'bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh', '1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2'
DAY, PRICE = 86400, 50000.0


def addr(chain, i, key=ZPUB):
    return btc.address_of(btc.Wallet(key).branches[0][chain].script(i))


def varint(n):
    return bytes([n]) if n < 253 else b'\xfd' + struct.pack('<H', n)


class Chain:
    """A tiny ledger. tx(ins, outs): ins are (txid, n) of earlier outputs, or an address for a stranger's coin."""

    def __init__(self):
        self.txs, self.asked, self.hosts, self.users, self.down, self.busy = {}, [], [], [], False, set()
        self.now = int(time.time())

    def tx(self, ins, outs, ago=5 * DAY, confirmed=True):
        full = []
        for i in ins:
            if isinstance(i, str):
                i = (self.tx([], [(i, 10 ** 9)], 200 * DAY), 0)
            full.append(i)
        outs = [(btc.script_of(a), sats) for a, sats in outs]
        raw = b'\2\0\0\0' + varint(len(full) or 1)
        for t, n in full or [('00' * 32, 0xffffffff)]:
            raw += bytes.fromhex(t)[::-1] + struct.pack('<I', n) + b'\0' + b'\xff' * 4
        raw += varint(len(outs)) + b''.join(struct.pack('<Q', v) + varint(len(s)) + s for s, v in outs) + struct.pack('<I', len(self.txs))
        txid = hashlib.sha256(hashlib.sha256(raw).digest()).digest()[::-1].hex()
        ts = self.now - ago
        self.txs[txid] = {'raw': raw, 'ins': full, 'outs': outs, 'ts': ts, 'height': ts // 600 if confirmed else None}
        return txid

    def confirm(self, txid):
        self.txs[txid]['height'] = self.txs[txid]['ts'] // 600

    def prevout(self, i):
        return self.txs[i[0]]['outs'][i[1]]

    def of(self, spk):
        return sorted((t for t, x in self.txs.items() if any(s == spk for s, _ in x['outs']) or any(self.prevout(i)[0] == spk for i in x['ins'])),
                      key=lambda t: (self.txs[t]['height'] is not None, -(self.txs[t]['height'] or 0), t))

    def confirmed(self, spk):
        mine = [self.txs[t] for t in self.of(spk) if self.txs[t]['height']]
        return sum(v for x in mine for s, v in x['outs'] if s == spk) - sum(v for x in mine for s, v in map(self.prevout, x['ins']) if s == spk)

    # ---- Esplora ----
    def esplora(self, path):
        if path == '/api/blocks/tip/height':
            return 900000
        parts = path.split('/')[2:]
        spk = btc.script_of(parts[1])
        hist = self.of(spk)
        if len(parts) == 2:
            n = sum(1 for t in hist if self.txs[t]['height'])
            return {'address': parts[1], 'chain_stats': {'funded_txo_sum': self.confirmed(spk), 'spent_txo_sum': 0, 'tx_count': n},
                    'mempool_stats': {'funded_txo_sum': 0, 'spent_txo_sum': 0, 'tx_count': len(hist) - n}}
        if len(parts) > 3:
            hist = hist[hist.index(parts[4]) + 1:]
        else:
            self.asked.append('txs')
        return [self.as_json(t) for t in hist[:25]]

    def as_json(self, t):
        x = self.txs[t]
        fee = sum(self.prevout(i)[1] for i in x['ins']) - sum(v for _, v in x['outs'])
        return {'txid': t, 'fee': max(0, fee), 'status': {'confirmed': True, 'block_height': x['height'], 'block_time': x['ts']} if x['height'] else {'confirmed': False},
                'vin': [{'prevout': {'scriptpubkey': self.prevout(i)[0].hex(), 'value': self.prevout(i)[1]}} for i in x['ins']] or [{'prevout': None}],
                'vout': [{'scriptpubkey': s.hex(), 'value': v} for s, v in x['outs']]}

    # ---- Electrum ----
    def electrum(self, method, p):
        if method == 'server.version':
            return ['fake', '1.4']
        if method == 'blockchain.transaction.get':
            return self.txs[p[0]]['raw'].hex()
        if method == 'blockchain.block.header':
            return (bytes(68) + struct.pack('<I', next(x['ts'] for x in self.txs.values() if x['height'] == p[0])) + bytes(8)).hex()
        spk = next((s for x in self.txs.values() for s, _ in x['outs'] if hashlib.sha256(s).digest()[::-1].hex() == p[0]), None)
        if method.endswith('get_balance'):
            return {'confirmed': self.confirmed(spk), 'unconfirmed': 0}
        return [{'tx_hash': t, 'height': self.txs[t]['height'] or 0} for t in reversed(self.of(spk))] if spk else []


def serve(chain):
    """-> (fake Tor port, own Esplora port, own Electrum port), closer"""
    class Web(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            chain.asked.append(self.path)
            busy = self.headers['Host'] in chain.busy
            b = b'busy' if busy else json.dumps(chain.esplora(self.path)).encode()
            self.send_response(429 if busy else 200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)

    class Tor(socketserver.BaseRequestHandler):
        def handle(self):
            s = self.request
            s.recv(2 + 1)
            s.sendall(b'\5\2')
            n = s.recv(2)[1]
            chain.users.append(s.recv(n)); s.recv(s.recv(1)[0]); s.sendall(b'\1\0')
            _, _, _, kind, n = s.recv(5)
            host = s.recv(n).decode(); s.recv(2)
            chain.hosts.append(host)
            if chain.down:
                return s.sendall(b'\5\4\0\1' + bytes(6))
            s.sendall(b'\5\0\0\1' + bytes(6))
            Web(s, self.client_address, self.server)

    class Electrum(socketserver.StreamRequestHandler):
        def handle(self):
            for line in self.rfile:
                q = json.loads(line)
                chain.asked.append(q['method'])
                self.wfile.write(json.dumps({'id': q['id'], 'result': chain.electrum(q['method'], q['params'])}).encode() + b'\n')
    servers = [socketserver.ThreadingTCPServer(('127.0.0.1', 0), Tor), ThreadingHTTPServer(('127.0.0.1', 0), Web), socketserver.ThreadingTCPServer(('127.0.0.1', 0), Electrum)]
    for s in servers:
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()

    def close():
        for s in servers:
            s.shutdown(); s.server_close()
    return [s.server_address[1] for s in servers], close


class KeyTests(unittest.TestCase):
    def test_published_addresses(self):
        self.assertEqual([addr(0, 0), addr(0, 1), addr(1, 0)], ['bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu', 'bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g',
                                                               'bc1q8c6fshw2dlwun7ekn9qwf37cu2rn755upcp6el'])   # BIP84
        tr = f"tr([73c5da0a/86'/0'/0']{XPUB86}/<0;1>/*)"
        self.assertEqual([addr(0, 0, tr), addr(1, 0, tr)], ['bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr',
                                                           'bc1p3qkhfews2uk44qtvauqyr2ttdsw7svhkl9nkm9s9c3x4ax5h60wqwruhk7'])   # BIP86

    def test_an_xpub_says_nothing_about_its_address_type(self):
        w = btc.Wallet(XPUB86)
        self.assertTrue(w.guess)
        self.assertEqual([btc.address_of(g[0].script(0))[:4] for g in w.branches], ['bc1q', btc.address_of(w.branches[1][0].script(0))[:4], btc.address_of(w.branches[2][0].script(0))[:4], 'bc1p'])
        self.assertEqual([btc.address_of(w.branches[k][0].script(0))[0] for k in (1, 2)], ['3', '1'])

    def test_descriptors(self):
        self.assertEqual(btc.descriptor_checksum('raw(deadbeef)'), '89f8spxm')   # BIP380
        body = f'wpkh({ZPUB}/0/*)'
        both = btc.Wallet(body + '#' + btc.descriptor_checksum(body))
        self.assertEqual([btc.address_of(b.script(0)) for b in both.branches[0]], [addr(0, 0), addr(1, 0)])   # its change chain is added
        two = btc.Wallet(f'wpkh({ZPUB}/0/*)\nwpkh({ZPUB}/1/*)')
        self.assertEqual([[btc.address_of(b.script(0)) for b in g] for g in two.branches], [[addr(0, 0)], [addr(1, 0)]])
        for shape, start in (('wsh(sortedmulti(2,{0}/<0;1>/*,{1}/<0;1>/*))', 'bc1q'), ('sh(wsh(sortedmulti(1,{0}/0/*,{1}/0/*)))', '3'), ('sh(wpkh({0}))', '3'), ('pkh({0}/<0;1>/*)', '1')):
            w = btc.Wallet(shape.format(ZPUB, XPUB86))
            self.assertEqual(len(w.branches[0]), 2)
            self.assertTrue(btc.address_of(w.branches[0][1].script(3)).startswith(start), shape)
        a, b = (btc.Wallet(f'wsh(sortedmulti(2,{x}/0/*,{y}/0/*))') for x, y in ((ZPUB, XPUB86), (XPUB86, ZPUB)))
        self.assertEqual((a.branches[0][0].script(5), a.fingerprint), (b.branches[0][0].script(5), b.fingerprint))
        for bad in (body + '#aaaaaaaa', f"wpkh({ZPUB}/0'/*)", f'wpkh({ZPUB}/0/5)', 'combo(' + ZPUB + ')', f'wsh(multi(3,{ZPUB}/0/*))'):
            with self.assertRaises(btc.KeyProblem):
                btc.Wallet(bad)

    def test_secrets_are_refused_and_never_repeated(self):
        numbered = ' '.join(f'{i + 1}. {w}' for i, w in enumerate(SEED.split()))
        wif = '5HueCGU8rMjxEXxiPuD5BDku4MkFqeZyd4dZ1jvhTVqvbTLvyTJ'
        for secret in (SEED, numbered, SEED.replace(' ', '\n'), SEED.replace(' ', ', '), XPRV, XPRV.replace('xprv', 'zprv'), XPRV.replace('xprv', 'yprv'), f'wpkh({XPRV}/0/*)', wif, 'ab' * 32):
            with self.assertRaises(btc.KeyProblem) as e:
                btc.Wallet(secret)
            self.assertIn('seed phrase or private key', str(e.exception))
            self.assertNotIn(secret[:12], str(e.exception))
        for wrong, why in ((ZPUB[:-1] + 'A', 'typo'), (ZPUB[:50], 'typo'), ('hello', "Can't read"), ('', 'Paste'), ('tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx', 'test network'), ('0x' + 'ab' * 20, "Can't read")):
            with self.assertRaises(btc.KeyProblem) as e:
                btc.Wallet(wrong)
            self.assertIn(why, str(e.exception))

    def test_a_long_paste_is_answered_at_once(self):
        t = time.time()
        with self.assertRaises(btc.KeyProblem):
            btc.Wallet('a' * 7000 + '!')
        self.assertLess(time.time() - t, 1)

    def test_own_server_address(self):
        kinds = {t: (btc.server(t)['kind'], btc.server(t)['port'], btc.server(t)['tls']) for t in
                 ('http://umbrel.local:3006', 'https://node.example/mempool/', 'tcp://10.0.0.5:50001', '10.0.0.5:50002', 'node:50001:t')}
        self.assertEqual(list(kinds.values()), [('esplora', 3006, False), ('esplora', 443, True), ('electrum', 50001, False), ('electrum', 50002, True), ('electrum', 50001, False)])
        for bad in ('', 'umbrel.local', 'ftp://x', 'http://me:pw@node', 'tcp://node', 'http://x:99999'):
            with self.assertRaises(btc.KeyProblem):
                btc.server(bad)
        with self.assertRaises(btc.KeyProblem) as e:   # never a plain connection to a public server
            btc.server('https://mempool.space/api')
        self.assertIn('Tor', str(e.exception))


class BtcWalletTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = load(self.tmp.name)
        self.m._SRC.update(at=time.time() + DAY, list=[])
        self.chain = Chain()
        (tor, self.web, self.electrum), close = serve(self.chain)
        self.addCleanup(close)
        self.m.BTC_TOR = f'127.0.0.1:{tor}'
        pause = btc.TOR_PAUSE
        self.addCleanup(setattr, self.m._btc, 'TOR_PAUSE', pause)
        self.m._btc.TOR_PAUSE = (0, 0)
        self.m._btc_price = lambda c: {'price': PRICE, 'at': time.time()}
        self.real_prices, self.m._btc_prices = self.m._btc_prices, lambda stamps: {t: PRICE for t in stamps}
        self.posts = []
        self.m.notify_owner = lambda title, message, *a, **k: self.posts.append((title, message)) or True
        self.switch(True)

    def switch(self, on):
        Path(self.tmp.name, 'switches.json').write_text(json.dumps({'bitcoin-wallet': on}))

    def add(self, key=ZPUB, **more):
        return self.m.manual_save({'kind': 'btcwallet', 'name': 'Cold storage', 'key': key, **more})['id']

    def read(self, mid=None):
        if mid:
            self.m.manual_refresh(mid)
        self.m.btc_due()

    def account(self):
        return self.m.overview()['manual'][0]

    def rows(self, **args):
        return self.m.transactions({'origin': 'wallet', **args})['transactions']

    def history(self):
        """Paid 0.5, then 0.1 to a shop with the change back to this wallet."""
        pay = self.chain.tx([EMPLOYER], [(addr(0, 0), 50_000_000)], 9 * DAY)
        return pay, self.chain.tx([(pay, 0)], [(SHOP, 10_000_000), (addr(1, 0), 39_990_000)], 5 * DAY)

    def test_off_by_default_declared_and_off_changes_nothing(self):
        sw = next(s for s in self.m.switches_doc()['switches'] if s['id'] == 'bitcoin-wallet')
        self.assertEqual((sw['default'], sw['reason'], sw['issues'], set(sw['cloud'])), (False, 'personal-data', ['humanitylabs-org/money#66'], {'sends', 'to'}))
        md = (Path(__file__).resolve().parents[1] / 'wizard.md').read_text()
        self.assertIn('    bitcoin-wallet:\n      sends: ', md)
        self.history()
        self.add(); self.read()
        self.assertEqual(self.m.overview()['to_review'], 2)
        self.switch(False)
        self.chain.asked.clear()
        c = self.m.db()
        with c:
            c.execute("UPDATE btc_wallet SET data=json_set(data, '$.next', 0)")
        c.close()
        self.read()
        self.assertEqual(self.chain.asked, [])
        ov = self.m.overview()
        self.assertEqual((ov['to_review'], ov['manual'][0]['amount'], ov['manual'][0]['off'], ov['manual'][0]['reading']), (0, 0.3999, True, False))
        self.assertNotIn('bitcoin_wallet', ov)
        for call in (lambda: self.add(), lambda: self.m.manual_refresh(ov['manual'][0]['id'])):
            with self.assertRaises(self.m.Problem):
                call()

    def test_the_owners_flip_is_recorded(self):
        doc = self.m._sw_set('bitcoin-wallet', True, 'owner@example.com')
        sw = next(s for s in doc['switches'] if s['id'] == 'bitcoin-wallet')
        self.assertEqual(sw['owner_flip']['by'], 'owner@example.com')
        self.assertAlmostEqual(sw['owner_flip']['at'], time.time(), delta=5)
        self.m._sw_set('wallet-transactions', True, 'owner@example.com')
        rows = {s['id']: s for s in self.m.switches_doc()['switches']}
        self.assertIn('owner_flip', rows['bitcoin-wallet'])
        self.assertNotIn('owner_flip', rows['wallet-transactions'])
        doc = self.m._sw_set('bitcoin-wallet', False, 'owner@example.com')
        self.assertNotIn('owner_flip', next(s for s in doc['switches'] if s['id'] == 'bitcoin-wallet'))

    def test_balance_and_payments_without_change(self):
        _, sent = self.history()
        mid = self.add()
        self.assertTrue(self.account()['reading'])
        self.assertIsNone(self.account()['balance'])
        self.read()
        a = self.account()
        self.assertEqual((a['amount'], a['balance'], a['addresses'], a['stale'], a['reading'], a['origin_name']), (0.3999, 19995.0, 2, False, False, 'Live wallet'))
        self.assertTrue(a['as_of'])
        out, pay = self.rows()
        self.assertEqual((pay['amount'], pay['merchant'], pay['status'], pay['reviewed']), (25000.0, '1BvBMS…NVN2', 'posted', False))
        self.assertEqual((out['amount'], out['chain']['address'], out['chain']['amount'], out['chain']['fee']), (-5005.0, SHOP, 0.1, 5.0))   # the fee is in the send
        self.assertEqual((out['chain']['hash'], out['chain']['link'], out['origin_name'], out['account_name']), (sent, None, 'Bitcoin', 'Cold storage'))
        self.assertEqual(next(r for r in self.m.networth()['accounts'])['balance'], 19995.0)
        self.read(mid); self.read(mid)
        self.assertEqual(len(self.rows()), 2)
        self.m.reply_context({'source': out['source'], 'id': out['id']})

    def test_gap_limit(self):
        self.chain.tx([EMPLOYER], [(addr(0, 19), 1_000_000)])
        self.chain.tx([EMPLOYER], [(addr(0, 39), 2_000_000)])
        self.chain.tx([EMPLOYER], [(addr(0, 60), 4_000_000)])   # 20 unused ones before it: a wallet app doesn't see it either
        self.add(); self.read()
        self.assertEqual((self.account()['amount'], self.account()['addresses']), (0.03, 2))

    def test_xpub_finds_its_address_type(self):
        w = btc.Wallet(XPUB86)
        self.chain.tx([EMPLOYER], [(btc.address_of(w.branches[3][0].script(0)), 7_000_000), (btc.address_of(w.branches[3][1].script(2)), 1_000_000)])
        self.add(XPUB86); self.read()
        self.assertEqual(self.account()['amount'], 0.08)

    def test_pending_until_confirmed_and_gone_when_replaced(self):
        mid = self.add()
        tx = self.chain.tx([EMPLOYER], [(addr(0, 0), 3_000_000)], 60, confirmed=False)
        self.read()
        self.assertEqual([(r['status'], r['amount']) for r in self.rows()], [('pending', 1500.0)])
        self.assertEqual(self.account()['amount'], 0)   # only confirmed coins count
        self.m.update({'source': 'bitcoin', 'id': self.rows()[0]['id'], 'category': 'Income', 'reviewed': True})
        self.chain.confirm(tx)
        self.read(mid)
        self.assertEqual([(r['status'], r['amount'], r['category'], r['reviewed']) for r in self.rows()], [('posted', 1500.0, 'Income', True)])
        self.assertEqual(self.account()['amount'], 0.03)
        gone = self.chain.tx([EMPLOYER], [(addr(0, 1), 2_000_000)], 30, confirmed=False)
        self.read(mid)
        self.assertEqual(len(self.rows()), 2)
        self.chain.txs.pop(gone)   # replaced by one with a higher fee: still one unconfirmed payment on that address
        self.chain.tx([EMPLOYER], [(addr(0, 1), 1_990_000)], 20, confirmed=False)
        self.read(mid)
        self.assertEqual([r['amount'] for r in self.rows(reviewed=False)], [995.0])

    def test_moving_coins_within_the_wallet_is_no_payment(self):
        pay, sent = self.history()
        self.chain.tx([(sent, 1)], [(addr(0, 1), 39_980_000)], DAY)
        self.add(); self.read()
        self.assertEqual((len(self.rows()), self.account()['amount']), (2, 0.3998))

    def test_only_what_changed_is_read_again(self):
        self.history()
        mid = self.add(); self.read()
        self.chain.asked.clear()
        self.read(mid)
        self.assertNotIn('txs', self.chain.asked)
        self.chain.tx([EMPLOYER], [(addr(0, 1), 1_000_000)], 600)
        self.read(mid)
        self.assertEqual((self.chain.asked.count('txs'), len(self.rows())), (1, 3))

    def test_first_read_goes_ninety_days_back_over_many_pages(self):
        for k in range(60):
            self.chain.tx([EMPLOYER], [(addr(0, 0), 100_000)], (k + 1) * 2 * DAY)
        self.add(); self.read()
        self.assertIn(len(self.rows()), (44, 45))
        self.assertEqual(self.account()['amount'], 0.06)

    def test_every_look_up_goes_through_tor_on_its_own_circuit(self):
        self.history()
        self.add(); self.read()
        self.assertEqual(set(self.chain.hosts), {'mempoolhqx4isw62xs7abwphsq7ldayuidyx2v2oethdhhj6mlo2r6ad.onion'})
        self.assertEqual(len(set(self.chain.users)), len(self.chain.hosts))
        looked = [p for p in self.chain.asked if p.count('/') == 3]
        self.assertEqual(len(looked), len(set(looked)))
        self.assertGreaterEqual(len(looked), 41)

    def test_a_busy_server_hands_over_to_the_next(self):
        self.history()
        self.chain.busy.add('mempoolhqx4isw62xs7abwphsq7ldayuidyx2v2oethdhhj6mlo2r6ad.onion')
        self.add(); self.read()
        self.assertEqual(self.account()['amount'], 0.3999)

    def test_without_tor_the_last_good_balance_stays_and_says_why(self):
        self.history()
        mid = self.add(); self.read()
        as_of = self.account()['as_of']
        self.chain.down = True
        self.read(mid)
        a = self.account()
        self.assertEqual((a['amount'], a['stale'], a['error'], a['as_of']), (0.3999, True, 'the server could not be reached through Tor', as_of))
        self.assertIn('last known balance', a['detail'])
        self.m.BTC_TOR = '127.0.0.1:9'   # nothing there
        self.chain.asked.clear()
        self.read(mid)
        self.assertEqual((self.account()['error'], self.account()['amount'], self.chain.asked), ('Tor is not running on this Wizard', 0.3999, []))
        self.m.BTC_TOR = ''   # not set up at all: no plain connection either
        with mock.patch.object(btc.socket, 'create_connection', side_effect=AssertionError('plain connection')):
            self.read(mid)
        self.assertEqual(self.account()['error'], 'Tor is not running on this Wizard')
        self.assertEqual(len(self.rows()), 2)

    def test_own_servers_give_the_same_answer_and_tor_is_not_used(self):
        self.history()
        self.chain.tx([EMPLOYER], [(addr(0, 2), 1_500_000)], 60, confirmed=False)
        mid = self.add(); self.read()
        first = [(r['id'], r['amount'], r['chain'], r['status']) for r in self.rows()]
        self.assertEqual(len(first), 3)
        self.chain.hosts.clear()
        for server in (f'http://127.0.0.1:{self.web}', f'tcp://127.0.0.1:{self.electrum}'):
            self.m.manual_delete(mid)
            mid = self.add(server=server); self.read()
            self.assertEqual((self.account()['error'], self.account()['amount'], self.account()['via']), (None, 0.3999, 'your own server'))
            self.assertEqual([(r['id'], r['amount'], r['chain'], r['status']) for r in self.rows()], first)
        self.assertEqual(self.chain.hosts, [])
        self.m.manual_save({'id': mid, 'kind': 'btcwallet', 'server': 'tcp://127.0.0.1:9'})   # down: no other way is tried
        self.read()
        self.assertEqual((self.chain.hosts, self.account()['amount']), ([], 0.3999))
        self.assertIn('your server 127.0.0.1 does not answer', self.account()['error'])

    def test_prices_are_those_of_the_hour_and_the_question_says_nothing_about_when(self):
        asked = []

        def answer(req, timeout=0):
            q = {k: v[0] for k, v in parse_qs(urlsplit(req.full_url).query).items()}
            start, end = (calendar.timegm(time.strptime(q[k], '%Y-%m-%dT%H:%M:%SZ')) for k in ('start', 'end'))
            asked.append((start, end, q['granularity']))
            self.assertLess((end - start) / 3600, 300)   # Coinbase answers at most 300 rows
            hours = [h for h in range(start, end + 1, 3600) if h <= time.time() and h != gap]
            return io.BytesIO(json.dumps([[h, 0, 0, 0, h / 3600, 0] for h in reversed(hours)]).encode())   # newest first; the close is the hour's own number
        now = int(time.time())
        old, new = (now - 70 * DAY) // 3600 * 3600 + 1234, now - 60
        gap = (now - 20 * DAY) // 3600 * 3600
        with mock.patch.object(self.m.urllib.request, 'urlopen', answer):
            got = self.real_prices([old, gap + 5, new])
            self.assertEqual(got, {old: old // 3600, gap + 5: gap // 3600 - 1, new: new // 3600})
            first = list(asked)
            asked.clear()
            self.real_prices([old + 2 * 3600])
        self.assertEqual(first[0][0] % (30 * DAY), 0)
        self.assertLessEqual(first[0][0], old)
        self.assertEqual([b[0] - a[1] for a, b in zip(first, first[1:])], [3600] * (len(first) - 1))   # no hour left out
        self.assertGreaterEqual(first[-1][1], now - 3600)
        if (old + 2 * 3600) // (30 * DAY) == old // (30 * DAY):
            self.assertEqual(asked, first)   # another payment, the same question

    def test_a_server_that_lags_is_asked_again(self):
        self.history()
        mid = self.add(); self.read()
        self.chain.tx([EMPLOYER], [(addr(0, 1), 1_000_000)], 600)
        real = self.chain.esplora
        self.chain.esplora = lambda path: [] if path.endswith('/txs') else real(path)   # counted, but not in the list yet
        self.read(mid)
        self.assertEqual((len(self.rows()), self.account()['amount'], self.account()['addresses']), (2, 0.4099, 3))
        self.chain.esplora = real
        self.read(mid)
        self.assertEqual(len(self.rows()), 3)

    def test_a_payment_without_an_address_can_be_named(self):
        self.chain.tx([], [(addr(0, 0), 2_000_000)])   # newly mined: nobody sent it
        self.add(); self.read()
        r, = self.rows()
        self.m.update({'source': r['source'], 'id': r['id'], 'merchant': 'Mining pool'})
        self.assertEqual((r['chain']['address'], self.rows()[0]['merchant'], self.m.overview()['to_review']), (None, 'Mining pool', 1))

    def test_paid_through_a_shared_transaction(self):
        pay, sent = self.history()
        stranger = self.chain.tx([], [(SHOP, 5_000_000)], 100 * DAY)
        self.chain.tx([(sent, 1), (stranger, 0)], [(addr(0, 1), 44_980_000)], DAY)   # he put coins in, and got more back
        self.add(); self.read()
        self.assertEqual((self.rows()[0]['amount'], self.account()['amount']), (2495.0, 0.4498))

    def test_without_past_prices_the_balance_counts_and_payments_wait(self):
        self.history()
        prices, self.m._btc_prices = self.m._btc_prices, lambda stamps: (_ for _ in ()).throw(OSError())
        mid = self.add(); self.read()
        a = self.account()
        self.assertEqual((a['amount'], a['stale'], a['payments_waiting'], self.rows()), (0.3999, False, True, []))
        self.m._btc_prices = prices
        self.read(mid)
        self.assertEqual((len(self.rows()), self.account()['payments_waiting']), (2, False))

    @unittest.skipUnless(shutil.which('openssl'), 'needs openssl')
    def test_own_server_with_its_own_certificate(self):
        def certificate():
            f = Path(self.tmp.name, f'cert{time.time_ns()}.pem')
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                            '-keyout', f, '-out', f'{f}.crt'], check=True, capture_output=True)
            f.write_bytes(f.read_bytes() + Path(f'{f}.crt').read_bytes())
            return f
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        first = certificate()
        ctx.load_cert_chain(first)

        class Web(ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                s, a = super().get_request()
                return ctx.wrap_socket(s, server_side=True, do_handshake_on_connect=False), a

            def handle_error(self, *a):   # a refused certificate ends the handshake
                pass
        chain = self.chain

        class Page(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                b = json.dumps(chain.esplora(self.path)).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
        web = Web(('127.0.0.1', 0), Page)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close); self.addCleanup(web.shutdown)
        self.history()
        server = f'https://127.0.0.1:{web.server_address[1]}'
        mid = self.add(server=server); self.read(); self.read(mid)   # self-signed: remembered, and fine again
        self.assertEqual((self.account()['error'], self.account()['amount']), (None, 0.3999))
        ctx.load_cert_chain(certificate())
        self.read(mid)
        self.assertIn('has a new certificate', self.account()['error'])
        self.assertEqual(self.account()['amount'], 0.3999)
        self.read(mid)
        self.assertIn('has a new certificate', self.account()['error'])   # trying again alone never accepts it
        self.assertTrue(self.m.manual_save({'id': mid, 'kind': 'btcwallet', 'server': server})['reading'])   # he does
        self.read()
        self.assertIsNone(self.account()['error'])
        # a properly signed certificate before, a self-signed one now: refused too
        pins = {}
        trusted = ssl.create_default_context
        with mock.patch.object(ssl, 'create_default_context', lambda: trusted(cafile=f'{first}.crt')):
            ctx.load_cert_chain(first)
            btc._own(btc.server(server), None, pins).close()
        self.assertEqual(list(pins.values()), ['verified'])
        with self.assertRaises(btc.NewCertificate):
            btc._own(btc.server(server), None, pins)

    def test_converting_a_typed_account_keeps_its_id(self):
        self.history()
        mid = self.m.manual_save({'name': 'Trezor', 'kind': 'btc', 'amount': 0.4})['id']
        self.assertEqual(self.add(id=mid, name='Trezor'), mid)
        self.assertEqual((self.account()['amount'], self.account()['reading']), (0.4, True))   # what he typed, until the first read
        self.read()
        self.assertEqual((self.account()['id'], self.account()['amount']), (mid, 0.3999))
        self.m.manual_save({'id': mid, 'kind': 'btcwallet', 'name': 'Renamed', 'key': ''})
        self.assertEqual((self.account()['name'], self.account()['amount'], self.rows()[0]['account_name']), ('Renamed', 0.3999, 'Renamed'))
        self.m.manual_save({'id': mid, 'kind': 'btc', 'name': 'Typed', 'amount': 1})
        self.assertEqual((self.account()['kind'], self.rows()), ('btc', []))
        self.assertNotIn(ZPUB.encode(), Path(self.tmp.name, 'money.sqlite3').read_bytes())   # gone from the file too

    def test_single_address(self):
        self.history()
        self.add(addr(0, 0)); self.read()
        a = self.account()
        self.assertEqual((a['key_type'], a['amount'], a['addresses']), ('address', 0, 1))
        self.assertEqual(sorted(r['amount'] for r in self.rows()), [-25000.0, 25000.0])

    def test_the_same_wallet_twice_is_refused(self):
        self.add()
        with self.assertRaises(self.m.Problem) as e:
            self.add(f'wpkh({ZPUB}/0/*)')
        self.assertIn('already here as Cold storage', e.exception.message)

    def test_naming_rules_own_wallets_and_alerts(self):
        self.add(); self.read()
        self.m.check_alerts()
        mid = self.account()['id']
        self.history()
        for t in self.chain.txs.values():
            t['ts'] = self.chain.now - 3600 if t['ts'] > self.chain.now - 20 * DAY else t['ts']
        self.read(mid)
        self.assertEqual(len(self.posts), 1)
        self.assertIn('2 large transactions', self.posts[0][0])
        self.read(mid); self.m.check_alerts()
        self.assertEqual(len(self.posts), 1)
        out = next(r for r in self.rows() if r['amount'] < 0)
        self.m.update({'source': out['source'], 'id': out['id'], 'merchant': 'Bike shop'})
        self.m.rules_change({'action': 'add', 'match': SHOP, 'category': 'Shopping'})
        coin = next(t for t, x in self.chain.txs.items() if (btc.script_of(addr(1, 0)), 39_990_000) in x['outs'])
        self.chain.tx([(coin, 1)], [(SHOP, 1_000_000), (addr(1, 1), 38_980_000)], 1800)
        self.read(mid)
        self.assertEqual([(r['merchant'], r['category']) for r in self.rows() if r['amount'] < 0], [('Bike shop', 'Shopping')] * 2)
        # paying another tracked wallet is moving money, not spending it
        other = btc.Wallet(f'tr({XPUB86})')
        self.add(f'tr({XPUB86})', name='Second')
        coin = next(t for t, x in self.chain.txs.items() if (btc.script_of(addr(1, 1)), 38_980_000) in x['outs'])
        self.chain.tx([(coin, 1)], [(btc.address_of(other.branches[0][0].script(0)), 38_970_000)], 900)
        self.read(mid)
        self.assertEqual([r['category'] for r in self.rows() if abs(r['amount']) > 19000 and r['amount'] != 25000], ['Transfer', 'Transfer'])

    def test_the_key_appears_nowhere(self):
        self.history()
        body = ZPUB[10:60]
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            mid = self.add(); self.read()
            self.chain.down = True
            self.read(mid)
            call = lambda tool, **a: self.m.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': tool, 'arguments': a}})
            answers = [call('money_overview'), call('money_net_worth'), call('money_transactions'), call('money_spending'), self.m.overview(), self.m.networth(), self.m.inbox(),
                       self.m.manual_save({'id': mid, 'kind': 'btcwallet'}), self.m.manual_refresh(mid)]
            refused = call('money_manual_account', kind='btcwallet', key=XPUB86)
            kept = call('money_manual_account', id=mid, kind='btc', name='x', amount=1)
        for a in answers:
            self.assertNotIn(body, json.dumps(a))
        self.assertIn(btc.Wallet(ZPUB).fingerprint, json.dumps(answers[0]))
        for r in (refused, kept):
            self.assertTrue(r['result']['isError'])
            self.assertIn("account's own screen", r['result']['content'][0]['text'])
        self.assertNotIn(XPUB86[10:60], json.dumps(refused))
        self.assertNotIn(body, err.getvalue() + out.getvalue())
        db = Path(self.tmp.name, 'money.sqlite3')
        self.assertEqual(oct(os.stat(db).st_mode & 0o777), '0o600')
        c = sqlite3.connect(db)   # one column of one table, which nothing but the reader selects
        where = [(t, col[1]) for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() for col in c.execute(f'PRAGMA table_info({t})').fetchall()
                 if c.execute(f'SELECT 1 FROM {t} WHERE CAST("{col[1]}" AS TEXT) LIKE ?', (f'%{body}%',)).fetchone()]
        c.close()
        self.assertEqual(where, [('btc_wallet', 'key')])

    def test_switched_off_while_reading_stops_at_once(self):
        self.add()
        real = self.chain.esplora

        def once(path):
            self.switch(False)
            return real(path)
        self.chain.esplora = once
        self.read()
        self.assertLessEqual(len(self.chain.asked), 2 * btc.TOR_WORKERS)
        self.assertIsNone(self.account()['error'])

    def test_read_a_few_times_a_day_at_odd_moments(self):
        self.add(); self.read()
        c = self.m.db()
        nxt = json.loads(c.execute('SELECT data FROM btc_wallet').fetchone()[0])['next'] - time.time()
        c.close()
        self.assertTrue(4.9 * 3600 < nxt < 7.1 * 3600, nxt)
        self.chain.asked.clear()
        self.read()
        self.assertEqual(self.chain.asked, [])


if __name__ == '__main__':
    unittest.main()
