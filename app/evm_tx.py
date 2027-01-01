"""Transfers in and out of a public EVM wallet address (issue #62, switch wallet-transactions).

Keyless, like evm.py: ERC-20 Transfer logs of the same known tokens from public RPCs (the dependable path), plus coin
transfers from logs on networks that write them (Polygon, zkSync) and from a keyless explorer elsewhere. Public nodes
limit how many blocks one request may span and how far back they look, so every read says which blocks it covered and the
caller keeps the blocks still unread. Only a public address is ever used.
"""
import json
import time
from urllib.parse import quote

import evm
from evm import ChainError

TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'   # Transfer(from, to, value)
POL_TRANSFER = '0xe6497e3ee548a3372136af2fcb0696db31fc6cf20260707645068bd3fe97f3c4'   # Polygon: LogTransfer(token, from, to, ...)
DUST_IN = 0.10        # a smaller deposit is airdrop or address-poisoning dust
PRICE_STEP = 900      # prices are looked up per quarter of an hour
EXPLORER_PAGE = 200

# Per network: log RPCs in the order tried as (url, blocks per query, block windows per request), as measured on
# 1 Jan 2027; confirmations before a transfer counts as posted; the explorer's transaction page; the Etherscan-style
# explorer API for coin transfers (None = the coin's transfers are in the logs).
_ROUTESCAN = 'https://api.routescan.io/v2/network/mainnet/evm/{}/etherscan/api'
NET = {
    'ethereum': {'logs': [('https://rpc.mevblocker.io', 10000, 10), ('https://ethereum-rpc.publicnode.com', 10000, 2),
                          ('https://mainnet.gateway.tenderly.co', 1000, 2)],
                 'confirm': 12, 'tx': 'https://etherscan.io/tx/', 'coin': _ROUTESCAN.format(1)},
    'base': {'logs': [('https://base-rpc.publicnode.com', 50000, 10), ('https://base.gateway.tenderly.co', 10000, 2),
                      ('https://mainnet.base.org', 2000, 2)],
             'confirm': 300, 'tx': 'https://basescan.org/tx/', 'coin': 'https://base.blockscout.com/api'},
    'arbitrum': {'logs': [('https://arb1.arbitrum.io/rpc', 100000, 4)],
                 'confirm': 300, 'tx': 'https://arbiscan.io/tx/', 'coin': 'https://arbitrum.blockscout.com/api'},
    'optimism': {'logs': [('https://mainnet.optimism.io', 10000, 2), ('https://optimism.gateway.tenderly.co', 2000, 2),
                          ('https://optimism-rpc.publicnode.com', 10000, 2)],
                 'confirm': 60, 'tx': 'https://optimistic.etherscan.io/tx/', 'coin': 'https://optimism.blockscout.com/api'},
    'polygon': {'logs': [('https://polygon.gateway.tenderly.co', 500000, 1), ('https://polygon-bor-rpc.publicnode.com', 1000, 2)],
                'confirm': 128, 'tx': 'https://polygonscan.com/tx/', 'coin': None},
    'linea': {'logs': [('https://rpc.linea.build', 1000, 10), ('https://linea.gateway.tenderly.co', 2000, 2)],
              'confirm': 12, 'tx': 'https://lineascan.build/tx/', 'coin': None},
    'gnosis': {'logs': [('https://rpc.gnosischain.com', 200000, 2), ('https://gnosis-rpc.publicnode.com', 10000, 4)],
               'confirm': 24, 'tx': 'https://gnosisscan.io/tx/', 'coin': 'https://gnosis.blockscout.com/api'},
    'bnb': {'logs': [('https://bsc-rpc.publicnode.com', 10000, 2)],
            'confirm': 150, 'tx': 'https://bscscan.com/tx/', 'coin': None},
    'avalanche': {'logs': [('https://avalanche-c-chain-rpc.publicnode.com', 50000, 6), ('https://avalanche.gateway.tenderly.co', 10000, 2)],
                  'confirm': 30, 'tx': 'https://snowtrace.io/tx/', 'coin': _ROUTESCAN.format(43114)},
    'scroll': {'logs': [('https://rpc.scroll.io', 500000, 1), ('https://scroll-rpc.publicnode.com', 50000, 2)],
               'confirm': 60, 'tx': 'https://scrollscan.com/tx/', 'coin': 'https://scroll.blockscout.com/api'},
    'zksync': {'logs': [('https://mainnet.era.zksync.io', 200000, 1)],
               'confirm': 30, 'tx': 'https://explorer.zksync.io/tx/', 'coin': None},
    'unichain': {'logs': [('https://unichain.gateway.tenderly.co', 10000, 2), ('https://mainnet.unichain.org', 1000, 2),
                          ('https://unichain-rpc.publicnode.com', 10000, 2)],
                 'confirm': 120, 'tx': 'https://uniscan.xyz/tx/', 'coin': 'https://unichain.blockscout.com/api'},
}
COIN_LOG = {'polygon': '0x0000000000000000000000000000000000001010', 'zksync': '0x000000000000000000000000000000000000800a'}
ZK_FEES = '0x0000000000000000000000000000000000008001'   # zkSync writes the gas paid (and its refund) as transfers too
NO_COIN = {'bnb', 'linea'}   # no keyless explorer answers for them: their coin's transfers can't be read without a key


def _rpc(url, calls):
    """One batched JSON-RPC request; every call must answer or the whole request counts as failed."""
    ans = evm.http_json(url, [{'jsonrpc': '2.0', 'id': i, 'method': m, 'params': p} for i, (m, p) in enumerate(calls)], timeout=15)
    if not isinstance(ans, list):
        raise ValueError('refused the batch')
    got = {a.get('id'): a for a in ans if isinstance(a, dict)}
    out = []
    for i in range(len(calls)):
        a = got.get(i) or {}
        if a.get('result') is None:
            raise ValueError(str((a.get('error') or {}).get('message') or 'no answer'))
        out.append(a['result'])
    return out


def _any(ch, calls):
    """The first public RPC of this network that answers every call."""
    last = 'no RPC answered'
    for url in dict.fromkeys([u for u, _, _ in NET[ch['id']]['logs']] + ch['rpc']):
        try:
            return _rpc(url, calls)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            last = f'{url.split("/")[2]}: {str(e)[:80] or type(e).__name__}'
    raise ChainError(last)


def head(ch):
    """The newest block to read, a little behind the tip so a slower node of the same RPC has it too."""
    return evm._hex_int(_any(ch, [('eth_blockNumber', [])])[0]) - NET[ch['id']]['confirm'] // 4


def _block_ts(ch, numbers):
    numbers, out = sorted(set(numbers)), {}
    for i in range(0, len(numbers), 10):
        part = numbers[i:i + 10]
        for n, b in zip(part, _any(ch, [('eth_getBlockByNumber', [hex(n), False]) for n in part])):
            out[n] = evm._hex_int(b['timestamp'])
    return out


def block_at(ch, ts, tip):
    """A block up to 12 hours before the time ts (block times change, so search by halves instead of guessing)."""
    lo, hi = 0, tip
    while hi - lo > 1:
        mid = (lo + hi) // 2
        at = _block_ts(ch, [mid])[mid]
        if at > ts:
            hi = mid
        else:
            lo = mid
            if ts - at <= 43200:
                break
    return lo


def _queries(ch, addr, lo, hi):
    pad = '0x' + addr[2:].lower().rjust(64, '0')
    span = {'fromBlock': hex(lo), 'toBlock': hex(hi)}
    tokens = [t[1] for t in ch['tokens']]
    if ch['id'] == 'zksync':
        tokens.append(COIN_LOG['zksync'])
    qs = [dict(span, address=tokens, topics=[TRANSFER, pad]), dict(span, address=tokens, topics=[TRANSFER, None, pad])]
    if ch['id'] == 'polygon':
        qs += [dict(span, address=COIN_LOG['polygon'], topics=[POL_TRANSFER, None, pad]),
               dict(span, address=COIN_LOG['polygon'], topics=[POL_TRANSFER, None, None, pad])]
    return [('eth_getLogs', [q]) for q in qs]


def read_logs(ch, addr, lo, hi):
    """Transfer logs of addr in the newest part of blocks lo..hi that one request can cover -> (first block read, logs)."""
    last = 'no RPC answered'
    for shrink in (1, 10):   # a busy wallet can pass an RPC's result limit: try once more with smaller windows
        if shrink > 1 and '429' in last:
            time.sleep(3)   # asked too fast: give it a moment
        for url, span, many in NET[ch['id']]['logs']:
            span, many = max(1, span // shrink), many if shrink == 1 else 1
            calls, top = [('eth_blockNumber', [])], hi
            while top >= lo and many:
                start = max(lo, top - span + 1)
                calls += _queries(ch, addr, start, top)
                top, many = start - 1, many - 1
            try:
                ans = _rpc(url, calls)
                if evm._hex_int(ans[0]) < hi:
                    raise ValueError('is behind')   # it would answer "no transfers" for blocks it hasn't seen
                return top + 1, [log for logs in ans[1:] for log in logs]
            except (OSError, ValueError, TypeError, AttributeError) as e:
                last = f'{url.split("/")[2]}: {str(e)[:80] or type(e).__name__}'
    raise ChainError(last)


def from_logs(ch, addr, logs):
    """Logs -> transfers of known tokens, without zero-value and to-itself ones."""
    me = addr.lower()
    tokens = {t[1].lower(): (t[0], t[2], t[1].lower()) for t in ch['tokens']}
    if ch['id'] in COIN_LOG:
        tokens[COIN_LOG[ch['id']]] = (ch['native'][0], 18, None)
    out = {}
    for g in logs:
        tok = tokens.get(str(g.get('address')).lower())
        topics = g.get('topics') or []
        if not tok or g.get('removed') or len(topics) < 3:
            continue
        a, b = (topics[2], topics[3]) if topics[0].lower() == POL_TRANSFER and len(topics) > 3 else (topics[1], topics[2])
        a, b = '0x' + a[-40:].lower(), '0x' + b[-40:].lower()
        raw = evm._hex_int(g['data'][:66])
        if not raw or a == b or me not in (a, b) or ZK_FEES in (a, b):
            continue
        n = evm._hex_int(g['logIndex'])
        out[(g['transactionHash'], n)] = {
            'hash': g['transactionHash'], 'log': n, 'block': evm._hex_int(g['blockNumber']), 'out': a == me, 'other': b if a == me else a,
            'symbol': tok[0], 'contract': tok[2], 'amount': raw / 10 ** tok[1],
            'ts': evm._hex_int(g['blockTimestamp']) if g.get('blockTimestamp') else None}
    return list(out.values())


def coin_transfers(ch, addr, start):
    """Plain coin transfers since block start from the network's explorer -> (transfers, newest block listed, all read).
    Coins a contract pays out (some exchange withdrawals) are not in this list."""
    url = (f"{NET[ch['id']]['coin']}?module=account&action=txlist&address={addr}&startblock={start}&endblock=999999999"
           f'&page=1&offset={EXPLORER_PAGE}&sort=asc')
    me = addr.lower()
    try:
        ans = evm.http_json(url, timeout=25)
        rows = ans.get('result')
        if not isinstance(rows, list) or (not rows and 'no ' not in str(ans.get('message')).lower() and str(ans.get('status')) != '1'):
            raise ValueError(str(ans.get('message') or 'no answer'))
        out = []
        for r in rows:
            raw, a, b = int(r.get('value') or 0), str(r.get('from')).lower(), str(r.get('to')).lower()
            if not raw or a == b or me not in (a, b) or str(r.get('isError') or '0') != '0':
                continue
            out.append({'hash': r['hash'], 'log': -1, 'block': int(r['blockNumber']), 'out': a == me, 'other': b if a == me else a,
                        'symbol': ch['native'][0], 'contract': None, 'amount': raw / 10 ** 18, 'ts': int(r['timeStamp'])})
        return out, max([int(r['blockNumber']) for r in rows] or [0]), len(rows) < EXPLORER_PAGE
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as e:
        raise ChainError(f'{url.split("/")[2]}: {str(e)[:80] or type(e).__name__}') from None


def _fees(ch, addr, hashes):
    """{hash: coins paid in gas} for the transactions addr itself sent (a relayed one costs it nothing)."""
    out, hashes = {}, sorted(set(hashes))
    for i in range(0, len(hashes), 5):
        part = hashes[i:i + 5]
        for h, r in zip(part, _any(ch, [('eth_getTransactionReceipt', [h]) for h in part])):
            if str(r.get('from')).lower() == addr.lower():
                wei = evm._hex_int(r['gasUsed']) * evm._hex_int(r.get('effectiveGasPrice') or '0x0') + evm._hex_int(r.get('l1Fee') or '0x0')
                out[h] = wei / 10 ** 18
    return out


def _prices_then(wanted):
    """{(key, time step): USD} at the time of each transfer, from DefiLlama's history."""
    wanted, out = sorted(wanted), {}
    for i in range(0, len(wanted), 40):
        ask = {}
        for key, step in wanted[i:i + 40]:
            ask.setdefault(key, []).append(step * PRICE_STEP)
        try:
            ans = evm.http_json('https://coins.llama.fi/batchHistorical?coins=' + quote(json.dumps(ask)) + '&searchWidth=6h', timeout=15)
            coins = {k.lower(): v.get('prices') or [] for k, v in ((ans or {}).get('coins') or {}).items()}
        except (OSError, ValueError, AttributeError) as e:
            raise ChainError(f'prices: {str(e)[:80]}') from None
        for key, step in wanted[i:i + 40]:
            near = min(coins.get(key) or [], key=lambda p: abs(p['timestamp'] - step * PRICE_STEP), default=None)
            if near:
                out[(key, step)] = float(near['price'])
    missing = {k for k in wanted if k not in out}
    if missing:   # no history for that moment: today's price, rather than losing the transfer
        try:
            now = evm.prices([k for k, _ in missing])
        except (OSError, ValueError) as e:
            raise ChainError(f'prices: {str(e)[:80]}') from None
        for k in missing:
            if k[0] not in now:
                raise ChainError(f'no price for {k[0]}')
            out[k] = now[k[0]][0]
    return out


def value(ch, addr, found):
    """Add time, dollars then (stablecoins $1) and the gas of his own sends; leave out dust."""
    if not found:
        return []
    need = [t['block'] for t in found if t['ts'] is None]
    times = _block_ts(ch, need) if need else {}
    fees = _fees(ch, addr, [t['hash'] for t in found if t['out']])
    coin = ch['native'][1].lower()
    coin_stable = ch['native'][0] in evm.STABLE
    wanted = set()
    for t in found:
        t['ts'] = t['ts'] or times[t['block']]
        t['key'] = None if t['symbol'] in evm.STABLE else evm.price_key(ch, {'token': t['contract']})
        t['step'] = t['ts'] // PRICE_STEP
        if t['key']:
            wanted.add((t['key'], t['step']))
        if t['out'] and fees.get(t['hash']) and not coin_stable:
            wanted.add((coin, t['step']))
    then = _prices_then(wanted) if wanted else {}
    out, charged = [], set()
    for t in sorted(found, key=lambda t: (t['block'], t['log'])):
        t['usd'] = t['amount'] * (then[(t['key'], t['step'])] if t['key'] else 1.0)
        t['fee'] = 0.0
        if t['usd'] < (0.005 if t['out'] else DUST_IN):
            continue
        if t['out'] and t['hash'] not in charged:   # one transaction pays its gas once, whatever it sends
            charged.add(t['hash'])
            t['fee'] = fees.get(t['hash'], 0) * (1.0 if coin_stable else then.get((coin, t['step']), 0))
        out.append(t)
    return out

