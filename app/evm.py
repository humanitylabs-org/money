"""Live balances of a public EVM wallet address across the common networks (issue #57, switch crypto-wallets).

Keyless: public JSON-RPC (eth_getBalance + ERC-20 balanceOf on a built-in token list, the dependable path), Blockscout
token lists where a host answers (discovery, a bonus), DefiLlama for USD prices. Only a public address is ever used.
"""
import json
import re
import threading
import time
import urllib.request

UA = 'finances-wallet/1'
ADDR_RE = re.compile(r'^0x[0-9a-fA-F]{40}$')
WORKERS = 6   # networks read at once
STABLE = {'USDC', 'USDT', 'DAI', 'USDS', 'USDC.e', 'USDbC', 'xDAI', 'DAI.e', 'USDT.e'}

# One list for every network: RPCs in the order tried (first answer wins), the native coin and its price key, the
# DefiLlama chain key for token prices, the Blockscout host for discovery (None = none that answers server requests),
# and the main tokens as (symbol, contract, decimals).
CHAINS = [
    {'id': 'ethereum', 'name': 'Ethereum', 'llama': 'ethereum', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://ethereum-rpc.publicnode.com', 'https://eth.drpc.org', 'https://cloudflare-eth.com'],
     'blockscout': 'eth.blockscout.com',
     'tokens': [('USDC', '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48', 6), ('USDT', '0xdAC17F958D2ee523a2206206994597C13D831ec7', 6),
                ('DAI', '0x6B175474E89094C44Da98b954EedeAC495271d0F', 18), ('USDS', '0xdC035D45d973E3EC169d2276DDab16f1e407384F', 18),
                ('sDAI', '0x83F20F44975D03b1b09e64809B757c47f942BEeA', 18), ('WETH', '0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2', 18),
                ('WBTC', '0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599', 8), ('cbBTC', '0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf', 8),
                ('stETH', '0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84', 18), ('wstETH', '0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0', 18)]},
    {'id': 'base', 'name': 'Base', 'llama': 'base', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://mainnet.base.org', 'https://base-rpc.publicnode.com', 'https://base.drpc.org'],
     'blockscout': 'base.blockscout.com',
     'tokens': [('USDC', '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913', 6), ('USDbC', '0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA', 6),
                ('DAI', '0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb', 18), ('WETH', '0x4200000000000000000000000000000000000006', 18),
                ('cbBTC', '0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf', 8), ('wstETH', '0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452', 18)]},
    {'id': 'arbitrum', 'name': 'Arbitrum', 'llama': 'arbitrum', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://arb1.arbitrum.io/rpc', 'https://arbitrum-one-rpc.publicnode.com', 'https://arbitrum.drpc.org'],
     'blockscout': 'arbitrum.blockscout.com',
     'tokens': [('USDC', '0xaf88d065e77c8cC2239327C5EDb3A432268e5831', 6), ('USDC.e', '0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8', 6),
                ('USDT', '0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9', 6), ('DAI', '0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1', 18),
                ('WETH', '0x82aF49447D8a07e3bd95BD0d56f35241523fBab1', 18), ('WBTC', '0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f', 8),
                ('ARB', '0x912CE59144191C1204E64559FE8253a0e49E6548', 18), ('wstETH', '0x5979D7b546E38E414F7E9822514be443A4800529', 18)]},
    {'id': 'optimism', 'name': 'Optimism', 'llama': 'optimism', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://mainnet.optimism.io', 'https://optimism-rpc.publicnode.com', 'https://optimism.drpc.org'],
     'blockscout': 'optimism.blockscout.com',
     'tokens': [('USDC', '0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85', 6), ('USDC.e', '0x7F5c764cBc14f9669B88837ca1490cCa17c31607', 6),
                ('USDT', '0x94b008aA00579c1307B0EF2c499aD98a8ce58e58', 6), ('DAI', '0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1', 18),
                ('WETH', '0x4200000000000000000000000000000000000006', 18), ('WBTC', '0x68f180fcCe6836688e9084f035309E29Bf0A2095', 8),
                ('OP', '0x4200000000000000000000000000000000000042', 18), ('wstETH', '0x1F32b1c2345538c0c6f582fCB022739c4A194Ebb', 18)]},
    {'id': 'polygon', 'name': 'Polygon', 'llama': 'polygon', 'native': ('POL', 'coingecko:polygon-ecosystem-token'),
     'rpc': ['https://polygon-bor-rpc.publicnode.com', 'https://polygon.drpc.org', 'https://polygon.llamarpc.com'],
     'blockscout': 'polygon.blockscout.com',
     'tokens': [('USDC', '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359', 6), ('USDC.e', '0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174', 6),
                ('USDT', '0xc2132D05D31c914a87C6611C10748AEb04B58e8F', 6), ('DAI', '0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063', 18),
                ('WETH', '0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619', 18), ('WBTC', '0x1BFD67037B42Cf73acF2047067bd4F2C47D9BfD6', 8)]},
    {'id': 'linea', 'name': 'Linea', 'llama': 'linea', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://rpc.linea.build', 'https://linea-rpc.publicnode.com', 'https://linea.drpc.org'],
     'blockscout': None,
     'tokens': [('USDC', '0x176211869cA2b568f2A7D4EE941E073a821EE1ff', 6), ('USDT', '0xA219439258ca9da29E9Cc4cE5596924745e12B93', 6),
                ('DAI', '0x4AF15ec2A0BD43Db75dd04E62FAA3B8EF36b00d5', 18), ('WETH', '0xe5D7C2a44FfDDf6b295A15c148167daaAf5Cf34f', 18),
                ('WBTC', '0x3aAB2285ddcDdaD8edf438C1bAB47e1a9D05a9b4', 8)]},
    {'id': 'gnosis', 'name': 'Gnosis', 'llama': 'xdai', 'native': ('xDAI', 'coingecko:xdai'),
     'rpc': ['https://rpc.gnosischain.com', 'https://gnosis-rpc.publicnode.com', 'https://gnosis.drpc.org'],
     'blockscout': 'gnosis.blockscout.com',
     'tokens': [('USDC', '0xDDAfbb505ad214D7b80b1f830fcCc89B60fb7A83', 6), ('USDC.e', '0x2a22f9c3b484c3629090FeED35F17Ff8F88f76F0', 6),
                ('USDT', '0x4ECaBa5870353805a9F068101A40E0f32ed605C6', 6), ('sDAI', '0xaf204776c7245bF4147c2612BF6e5972Ee483701', 18),
                ('WETH', '0x6A023CCd1ff6F2045C3309768eAd9E68F978f6e1', 18), ('GNO', '0x9C58BAcC331c9aa871AFD802DB6379a98e80CEdb', 18)]},
    {'id': 'bnb', 'name': 'BNB Chain', 'llama': 'bsc', 'native': ('BNB', 'coingecko:binancecoin'),
     'rpc': ['https://bsc-dataseed.bnbchain.org', 'https://bsc-rpc.publicnode.com', 'https://bsc.drpc.org'],
     'blockscout': None,
     'tokens': [('USDC', '0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d', 18), ('USDT', '0x55d398326f99059fF775485246999027B3197955', 18),
                ('DAI', '0x1AF3F329e8BE154074D8769D1FFa4eE058B1DBc3', 18), ('ETH', '0x2170Ed0880ac9A755fd29B2688956BD959F933F8', 18),
                ('BTCB', '0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c', 18)]},
    {'id': 'avalanche', 'name': 'Avalanche', 'llama': 'avax', 'native': ('AVAX', 'coingecko:avalanche-2'),
     'rpc': ['https://api.avax.network/ext/bc/C/rpc', 'https://avalanche-c-chain-rpc.publicnode.com', 'https://avalanche.drpc.org'],
     'blockscout': None,
     'tokens': [('USDC', '0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E', 6), ('USDT', '0x9702230A8Ea53601f5cD2dc00fDBc13d4dF4A8c7', 6),
                ('DAI.e', '0xd586E7F844cEa2F87f50152665BCbc2C279D8d70', 18), ('WETH.e', '0x49D5c2BdFfac6CE2BFdB6640F4F80f226bc10bAB', 18),
                ('BTC.b', '0x152b9d0FdC40C096757F570A51E494bd4b943E50', 8), ('WAVAX', '0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7', 18)]},
    {'id': 'scroll', 'name': 'Scroll', 'llama': 'scroll', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://rpc.scroll.io', 'https://scroll-rpc.publicnode.com', 'https://scroll.drpc.org'],
     'blockscout': None,
     'tokens': [('USDC', '0x06eFdBFf2a14a7c8E15944D1F4A48F9F95F663A4', 6), ('USDT', '0xf55BEC9cafDbE8730f096Aa55dad6D22d44099Df', 6),
                ('WETH', '0x5300000000000000000000000000000000000004', 18), ('wstETH', '0xf610A9dfB7C89644979b4A0f27063E9e7d7Cda32', 18)]},
    {'id': 'zksync', 'name': 'zkSync', 'llama': 'era', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://mainnet.era.zksync.io', 'https://zksync.drpc.org'],
     'blockscout': 'zksync.blockscout.com',
     'tokens': [('USDC', '0x1d17CBcF0D6D143135aE902365D2E5e2A16538D4', 6), ('USDC.e', '0x3355df6D4c9C3035724Fd0e3914dE96A5a83aaf4', 6),
                ('USDT', '0x493257fD37EDB34451f62EDf8D2a0C418852bA4C', 6), ('WETH', '0x5AEa5775959fBC2557Cc8789bC1bf90A239D9a91', 18),
                ('ZK', '0x5A7d6b2F92C77FAD6CCaBd7EE0624E64907Eaf3E', 18)]},
    {'id': 'unichain', 'name': 'Unichain', 'llama': 'unichain', 'native': ('ETH', 'coingecko:ethereum'),
     'rpc': ['https://mainnet.unichain.org', 'https://unichain-rpc.publicnode.com', 'https://unichain.drpc.org'],
     'blockscout': 'unichain.blockscout.com',
     'tokens': [('USDC', '0x078D782b760474a361dDA0AF3839290b0EF57AD6', 6), ('WETH', '0x4200000000000000000000000000000000000006', 18)]},
]
BY_ID = {ch['id']: ch for ch in CHAINS}


class ChainError(Exception):
    pass


def valid_address(a):
    a = str(a or '').strip()
    return a if ADDR_RE.match(a) else None


def short(a):
    return f'{a[:6]}…{a[-4:]}'


def http_json(url, payload=None, timeout=8):
    """POST payload as JSON (or GET when None) and return the decoded answer. Tests replace this."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={'User-Agent': UA, 'Accept': 'application/json',
                                                           **({'Content-Type': 'application/json'} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _hex_int(v):
    if not isinstance(v, str) or not v.startswith('0x'):
        raise ValueError('not hex')
    return int(v, 16) if len(v) > 2 else 0


def chain_balances(ch, addr):
    """Native coin + listed tokens held by addr on one network. One batched JSON-RPC request; next RPC on failure."""
    calldata = '0x70a08231' + addr[2:].lower().rjust(64, '0')   # balanceOf(address)
    batch = [{'jsonrpc': '2.0', 'id': 0, 'method': 'eth_getBalance', 'params': [addr, 'latest']}]
    batch += [{'jsonrpc': '2.0', 'id': i + 1, 'method': 'eth_call', 'params': [{'to': t[1], 'data': calldata}, 'latest']}
              for i, t in enumerate(ch['tokens'])]
    last = 'no RPC answered'
    for url in ch['rpc']:
        try:
            ans = http_json(url, batch)
            if not isinstance(ans, list):
                raise ValueError('RPC refused the batch')
            got = {a.get('id'): a for a in ans if isinstance(a, dict)}
            native = _hex_int((got.get(0) or {}).get('result'))
        except (OSError, ValueError, KeyError, TypeError) as e:
            last = f'{url.split("/")[2]}: {str(e)[:80] or type(e).__name__}'
            continue
        out = []
        if native:
            out.append({'symbol': ch['native'][0], 'token': None, 'decimals': 18, 'raw': native})
        for i, (sym, ctr, dec) in enumerate(ch['tokens']):
            try:
                raw = _hex_int((got.get(i + 1) or {}).get('result'))
            except ValueError:
                raw = 0   # a token call that reverts is not held
            if raw:
                out.append({'symbol': sym, 'token': ctr.lower(), 'decimals': dec, 'raw': raw})
        return out
    raise ChainError(last)


def discover(ch, addr):
    """Other ERC-20 tokens Blockscout lists for addr (a bonus: many hosts refuse server requests)."""
    if not ch.get('blockscout'):
        return []
    try:
        ans = http_json(f"https://{ch['blockscout']}/api/v2/addresses/{addr}/tokens?type=ERC-20", timeout=6)
    except (OSError, ValueError):
        return []
    out = []
    for it in (ans.get('items') or []) if isinstance(ans, dict) else []:
        try:
            tok = it.get('token') or {}
            raw, dec = int(it.get('value') or 0), int(tok.get('decimals') or 0)
            ctr = str(tok.get('address_hash') or tok.get('address') or '').lower()
            # Only tokens with a market listing on Blockscout and no scam flag: airdropped spam often carries a
            # thin DEX price somewhere (OPP on Optimism showed as $4,600), but never an exchange rate here.
            if not tok.get('exchange_rate') or tok.get('reputation') not in (None, 'ok'):
                continue
            if raw > 0 and ADDR_RE.match(ctr) and 0 <= dec <= 36:
                out.append({'symbol': str(tok.get('symbol') or '?')[:16], 'token': ctr, 'decimals': dec, 'raw': raw, 'found': True})
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def prices(keys):
    """{key: (price, confidence)} from DefiLlama for keys like 'base:0x…' or 'coingecko:ethereum'."""
    keys, out = sorted(set(keys)), {}
    for i in range(0, len(keys), 60):
        ans = http_json('https://coins.llama.fi/prices/current/' + ','.join(keys[i:i + 60]), timeout=10)
        for k, v in ((ans or {}).get('coins') or {}).items():
            if isinstance(v, dict) and isinstance(v.get('price'), (int, float)) and v['price'] > 0:
                out[k.lower()] = (float(v['price']), float(v.get('confidence') or 1))
    return out


def price_key(ch, h):
    return (f"{ch['llama']}:{h['token']}" if h['token'] else ch['native'][1]).lower()


def scan(addr, previous=None, chains=None):
    """Read every network in parallel. previous = the last scan: a network that fails keeps its last good holdings
    (marked stale, never 0), and a price that can't be fetched keeps its last known value."""
    previous = previous or {}
    chains = chains or CHAINS
    live_found, live_errors = {}, {}

    def one(ch):
        try:
            held = chain_balances(ch, addr)
        except ChainError as e:
            live_errors[ch['id']] = str(e)
            return
        have = {h['token'] for h in held}
        held += [h for h in discover(ch, addr) if h['token'] not in have]
        live_found[ch['id']] = held

    todo = list(chains)
    lock = threading.Lock()

    def worker():
        while True:
            with lock:
                if not todo:
                    return
                ch = todo.pop(0)
            one(ch)

    # A few workers, not one thread per network: the app container runs with pids_limit 64.
    ts = [threading.Thread(target=worker, daemon=True) for _ in range(min(WORKERS, len(chains)))]
    for t in ts:
        t.start()
    deadline = time.time() + 90
    for t in ts:
        t.join(max(0.1, deadline - time.time()))
    found, errors = dict(live_found), dict(live_errors)   # a straggler may still write; work on a snapshot
    for ch in chains:   # a thread still running past the wait counts as a failure this time
        if ch['id'] not in found and ch['id'] not in errors:
            errors[ch['id']] = 'timed out'
    old_prices = {}
    for net in (previous.get('networks') or {}).values():
        for h in net.get('holdings') or []:
            if h.get('key') and h.get('price'):
                old_prices[h['key']] = h['price']
    keys = [price_key(BY_ID[cid], h) for cid, held in found.items() for h in held]
    try:
        live = prices(keys) if keys else {}
        price_error = None
    except (OSError, ValueError) as e:
        live, price_error = {}, str(e)[:80] or 'price lookup failed'
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    nets = {}
    for ch in chains:
        cid = ch['id']
        if cid in errors:
            old = (previous.get('networks') or {}).get(cid)
            if old and old.get('holdings'):
                nets[cid] = dict(old, stale=True, error=errors[cid])
            else:
                nets[cid] = {'name': ch['name'], 'holdings': [], 'at': None, 'stale': True, 'error': errors[cid]}
            continue
        rows = []
        for h in found[cid]:
            key = price_key(ch, h)
            amount = h['raw'] / 10 ** h['decimals']
            p, conf = live.get(key, (None, 0))
            if p is not None and h.get('found') and conf < 0.8:
                p = None   # a discovered token with a shaky price is likely spam
            if p is None and key in old_prices:
                p = old_prices[key]
            if p is None and h['symbol'] in STABLE:
                p = 1.0
            if p is None:
                continue   # no price: an airdrop or spam token; never invent value
            usd = round(amount * p, 2)
            if usd < 0.01:
                continue
            rows.append({'symbol': h['symbol'], 'token': h['token'], 'key': key, 'amount': round(amount, 8), 'price': p, 'usd': usd})
        rows.sort(key=lambda r: -r['usd'])
        nets[cid] = {'name': ch['name'], 'holdings': rows, 'at': now, 'stale': False}
    total = round(sum(r['usd'] for n in nets.values() for r in n['holdings']), 2)
    return {'address': addr, 'at': now, 'networks': nets, 'total': total, 'failed': sorted(errors),
            'price_error': price_error}


def breakdown(data):
    """Flat rows for the page and the agent: network, token, amount, USD (+ stale and as-of per network)."""
    rows = []
    for cid, net in (data.get('networks') or {}).items():
        for h in net.get('holdings') or []:
            rows.append({'network': net.get('name') or cid, 'token': h['symbol'], 'amount': h['amount'], 'usd': h['usd'],
                         'stale': bool(net.get('stale')), 'as_of': net.get('at')})
    rows.sort(key=lambda r: -r['usd'])
    return rows


def failed_names(data):
    return [(data.get('networks') or {}).get(cid, {}).get('name') or cid for cid in data.get('failed') or []]
