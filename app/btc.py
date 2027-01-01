"""A Bitcoin wallet read live and watch-only (issue #66, switch bitcoin-wallet).

Three parts, standard library only: the owner's watch-only key -> addresses (BIP32/49/84/86, output descriptors), the
two ways to look them up (Esplora through Tor, or his own Esplora/Electrum server), and the scan that turns the answers
into a balance and payments. The key reveals the whole wallet: no message, exception or return value here carries it,
and no look-up ever goes to a public server over a plain connection.
"""
import hashlib
import hmac
import http.client
import json
import random
import re
import secrets
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlsplit

GAP = 20             # unused addresses in a row that end a chain (the wallets' standard)
TOR_WORKERS = 2      # addresses looked up at once, each on its own Tor circuit
TOR_PAUSE = (1, 5)   # seconds, picked at random before each look-up
TIMEOUT = 30         # seconds without an answer; a stuck Tor circuit is given up and another one tried
MAX_ANSWER = 16 << 20
MAX_PAGES = 40       # of 25 payments per address and read
# Public Esplora servers, onion addresses only: the name itself proves the server, and nothing leaves the Tor network.
ONIONS = {'mempool.space': 'http://mempoolhqx4isw62xs7abwphsq7ldayuidyx2v2oethdhhj6mlo2r6ad.onion/api',
          'mempool.emzy.de': 'http://mempool4t6mypeemozyterviq3i5de4kpoua65r3qkn5i3kknu5l2cad.onion/api',
          'blockstream.info': 'http://explorerzydxu5ecjrkwceayqybizmpjjznk5izmitf2modhcusuqlid.onion/api'}


class KeyProblem(ValueError):
    """What is wrong with what he pasted, in plain words (never the text itself)."""


class LookupFailed(Exception):
    """Why a look-up did not work, in plain words."""


class NewCertificate(LookupFailed):
    """His own server shows another certificate than before: only he can say whether that is right."""


class TorDown(LookupFailed):
    """The Tor beside Finances does not answer: no server is worth trying."""


class Stopped(Exception):
    """The wallet was removed or the feature switched off while it was being read."""


# ---------------- curve and keys (public data only, so nothing here needs to be constant-time) ----------------

_P = 2 ** 256 - 2 ** 32 - 977
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _add(a, b):
    if a is None or b is None:
        return a or b
    if a[0] == b[0]:
        if (a[1] + b[1]) % _P == 0:
            return None
        m = 3 * a[0] * a[0] * pow(2 * a[1], -1, _P) % _P
    else:
        m = (b[1] - a[1]) * pow(b[0] - a[0], -1, _P) % _P
    x = (m * m - a[0] - b[0]) % _P
    return x, (m * (a[0] - x) - a[1]) % _P


_POWERS = [_G]
for _ in range(255):
    _POWERS.append(_add(_POWERS[-1], _POWERS[-1]))


def _mul_g(k):
    out = None
    for i in range(256):
        if k >> i & 1:
            out = _add(out, _POWERS[i])
    return out


def _lift_x(x, odd):
    y = pow(x ** 3 + 7, (_P + 1) // 4, _P)
    if x >= _P or y * y % _P != (x ** 3 + 7) % _P:
        raise KeyProblem('That key is damaged: copy it again.')
    return x, y if y % 2 == odd else _P - y


def _ser(pt):
    return bytes([2 + pt[1] % 2]) + pt[0].to_bytes(32, 'big')


def _child(node, i):
    """BIP32 public derivation: (chain code, public key) -> the same for child i."""
    cc, pub = node
    d = hmac.new(cc, pub + struct.pack('>I', i), hashlib.sha512).digest()
    return d[32:], _ser(_add(_mul_g(int.from_bytes(d[:32], 'big')), _lift_x(int.from_bytes(pub[1:], 'big'), pub[0] & 1)))


def _sha(b):
    return hashlib.sha256(b).digest()


def _h160(b):
    return hashlib.new('ripemd160', _sha(b)).digest()


# ---------------- address formats ----------------

_B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
_B32 = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'


def _b58check(text):
    """The bytes of a base58check string, or None."""
    n = 0
    for ch in text:
        if ch not in _B58:
            return None
        n = n * 58 + _B58.index(ch)
    raw = b'\0' * (len(text) - len(text.lstrip('1'))) + n.to_bytes((n.bit_length() + 7) // 8, 'big')
    return raw[:-4] if len(raw) > 4 and _sha(_sha(raw[:-4]))[:4] == raw[-4:] else None


def _b58enc(raw):
    raw += _sha(_sha(raw))[:4]
    n, out = int.from_bytes(raw, 'big'), ''
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return '1' * (len(raw) - len(raw.lstrip(b'\0'))) + out


def _polymod(values):
    c = 1
    for v in values:
        top = c >> 25
        c = (c & 0x1ffffff) << 5 ^ v
        for i, g in enumerate((0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)):
            c ^= g if top >> i & 1 else 0
    return c


_HRP = [3, 3, 0, 2, 3]   # "bc", expanded


def _bits(data, a, b, pad):
    acc = n = 0
    out = []
    for v in data:
        acc, n = acc << a | v, n + a
        while n >= b:
            n -= b
            out.append(acc >> n & (1 << b) - 1)
    if pad and n:
        out.append(acc << b - n & (1 << b) - 1)
    elif not pad and (n >= a or acc & (1 << n) - 1):
        return None
    return out


def _segwit(ver, prog):
    data = [ver] + _bits(prog, 8, 5, True)
    chk = _polymod(_HRP + data + [0] * 6) ^ (0x2bc830a3 if ver else 1)
    return 'bc1' + ''.join(_B32[v] for v in data + [chk >> 5 * (5 - i) & 31 for i in range(6)])


def address_of(spk):
    """The address of an output script, or None for one without (OP_RETURN, bare scripts)."""
    if len(spk) == 25 and spk[:3] == b'\x76\xa9\x14' and spk[23:] == b'\x88\xac':
        return _b58enc(b'\0' + spk[3:23])
    if len(spk) == 23 and spk[:2] == b'\xa9\x14' and spk[22] == 0x87:
        return _b58enc(b'\x05' + spk[2:22])
    if 4 <= len(spk) <= 42 and spk[1] == len(spk) - 2 and (spk[0] == 0 or 0x51 <= spk[0] <= 0x60):
        return _segwit(spk[0] and spk[0] - 0x50, spk[2:])
    return None


def script_of(addr):
    """The output script of a mainnet address, or None when it isn't one."""
    if re.fullmatch(r'(bc1[a-z0-9]{8,87}|BC1[A-Z0-9]{8,87})', addr):
        addr = addr.lower()
        if any(ch not in _B32 for ch in addr[3:]):
            return None
        data = [_B32.index(ch) for ch in addr[3:]]
        prog = _bits(data[1:-6], 5, 8, False)
        if data[0] > 16 or prog is None or not 2 <= len(prog) <= 40 or (data[0] == 0 and len(prog) not in (20, 32)) \
                or _polymod(_HRP + data) != (0x2bc830a3 if data[0] else 1):
            return None
        return bytes([data[0] and data[0] + 0x50, len(prog), *prog])
    raw = _b58check(addr) if 25 < len(addr) < 36 else None
    if raw and len(raw) == 21 and raw[0] in (0, 5):
        return b'\x76\xa9\x14' + raw[1:] + b'\x88\xac' if raw[0] == 0 else b'\xa9\x14' + raw[1:] + b'\x87'
    return None


# ---------------- what he pasted -> branches of addresses ----------------

_PUB = {'0488b21e': None, '049d7cb2': 'sh-wpkh', '04b24746': 'wpkh'}   # xpub says nothing about the address type
_TEST = {'043587cf', '044a5262', '045f1cf6', '024289ef', '02575483'}
_MULTI = {'0295b43f', '02aa7ed3'}
_ANY = ('wpkh', 'sh-wpkh', 'pkh', 'tr')
_PRIVATE = re.compile(r'[xyztuvYZUV]prv[1-9A-HJ-NP-Za-km-z]{8}|(?<![0-9A-Za-z])([5KL][1-9A-HJ-NP-Za-km-z]{50,51}|6P[1-9A-HJ-NP-Za-km-z]{56}|'
                      r'(0x)?[0-9a-fA-F]{64}|[mM][sS]1[0-9a-zA-Z]{40,})(?![0-9A-Za-z])')
_UNREADABLE = ("Can't read that. Paste the wallet's extended public key (it starts with xpub, ypub or zpub), its output descriptor, "
               'or one public address.')


def _refuse_private(text):
    # a word list is only words, numbered or not; keys, addresses and descriptors are not
    words = [w for w in re.split(r'[\s,;]+|\d{1,2}[.):]', text) if w and not w.isdigit()]
    if _PRIVATE.search(text) or (len(words) >= 3 and all(w.isalpha() for w in words)):
        raise KeyProblem('That looks like a seed phrase or private key: never paste those anywhere. Nothing was saved. '
                         'Finances only needs the public key (xpub, ypub or zpub).')


def _xpub(text):
    """An extended public key -> ((chain code, public key), address type or None)."""
    raw = _b58check(text)
    if not raw or len(raw) != 78:
        raise KeyProblem('That key is incomplete or has a typo: copy it again.')
    v = raw[:4].hex()
    if v in _TEST:
        raise KeyProblem('That key is for the Bitcoin test network, not real bitcoin.')
    if v in _MULTI:
        raise KeyProblem("That key is one part of a multi-signature wallet. Paste the wallet's output descriptor instead.")
    if v not in _PUB or raw[45] not in (2, 3):
        raise KeyProblem(_UNREADABLE)
    _lift_x(int.from_bytes(raw[46:], 'big'), raw[45] & 1)
    return (raw[13:45], raw[45:]), _PUB[v]


_CHECK_IN = '0123456789()[],\'/*abcdefgh@:$%{}IJKLMNOPQRSTUVWXYZ&+-.;<=>?!^_|~ijklmnopqrstuvwxyzABCDEFGH`#"\\ '


def descriptor_checksum(body):
    """BIP380."""
    def step(c, v):
        top = c >> 35
        c = (c & 0x7ffffffff) << 5 ^ v
        for i, g in enumerate((0xf5dee51989, 0xa9fdca3312, 0x1bab10e32d, 0x3706b1677a, 0x644d626ffd)):
            c ^= g if top >> i & 1 else 0
        return c
    c, cls, n = 1, 0, 0
    for ch in body:
        pos = _CHECK_IN.find(ch)
        if pos < 0:
            return None
        c, cls, n = step(c, pos & 31), cls * 3 + (pos >> 5), n + 1
        if n == 3:
            c, cls, n = step(c, cls), 0, 0
    if n:
        c = step(c, cls)
    for _ in range(8):
        c = step(c, 0)
    return ''.join(_B32[(c ^ 1) >> 5 * (7 - i) & 31] for i in range(8))


_KEY = r"(?:\[[0-9a-fA-F]{8}(?:/\d+['hH]?)*\])?([xyzYZtuv]pub[1-9A-HJ-NP-Za-km-z]+)((?:/[^,()/]+)*)"
_SHAPES = [(re.compile(rf'^{pre}{_KEY}{post}$'), kind) for pre, post, kind in (
    (r'pkh\(', r'\)', 'pkh'), (r'wpkh\(', r'\)', 'wpkh'), (r'sh\(wpkh\(', r'\)\)', 'sh-wpkh'), (r'tr\(', r'\)', 'tr'))]
_MULTISIG = re.compile(r'^(sh\(wsh\(|wsh\(|sh\()(sorted)?multi\((\d+),([^()]+)\)(\)+)$')


class _Branch:
    """One chain of addresses: the address type, its keys, and what makes a multi-signature script."""

    def __init__(self, kind, nodes, need=0, ordered=False):
        self.kind, self.nodes, self.need, self.ordered = kind, nodes, need, ordered

    def script(self, i):
        pubs = [_child(n, i)[1] for n in self.nodes]
        if self.need:
            pubs = pubs if self.ordered else sorted(pubs)
            inner = bytes([80 + self.need]) + b''.join(b'\x21' + p for p in pubs) + bytes([80 + len(pubs), 0xae])
            if self.kind == 'wsh':
                return b'\0\x20' + _sha(inner)
            return b'\xa9\x14' + _h160(inner if self.kind == 'sh' else b'\0\x20' + _sha(inner)) + b'\x87'
        pub = pubs[0]
        if self.kind == 'pkh':
            return b'\x76\xa9\x14' + _h160(pub) + b'\x88\xac'
        if self.kind == 'wpkh':
            return b'\0\x14' + _h160(pub)
        if self.kind == 'sh-wpkh':
            return b'\xa9\x14' + _h160(b'\0\x14' + _h160(pub)) + b'\x87'
        tag = _sha(b'TapTweak')   # taproot, key path only (BIP86)
        tweak = int.from_bytes(_sha(tag + tag + pub[1:]), 'big')
        return b'\x51\x20' + _add(_lift_x(int.from_bytes(pub[1:], 'big'), 0), _mul_g(tweak))[0].to_bytes(32, 'big')


def _paths(path):
    """A descriptor key's path -> the fixed steps of each chain: '/<0;1>/*' -> [[0], [1]]."""
    steps = path.split('/')[1:] or ['<0;1>', '*']
    if re.search(r"['hH]", path):
        raise KeyProblem('That descriptor needs the private key to make its addresses (a hardened step after the key), so it cannot be watched.')
    if steps[-1] != '*':
        raise KeyProblem('That descriptor is for one fixed address. Paste the one for the whole wallet, ending in /*.')
    out = [[]]
    for s in steps[:-1]:
        alts = s[1:-1].split(';') if re.fullmatch(r'<\d+(;\d+)+>', s) else [s]
        if not all(re.fullmatch(r'\d{1,10}', a) and int(a) < 2 ** 31 for a in alts) or (len(alts) > 1 and len(out) > 1):
            raise KeyProblem(_UNREADABLE)
        out = [o + [int(a)] for o in out for a in alts]
    return out


def _descriptor(text, alone):
    """One descriptor -> (its chains, its public keys). Many wallets export only the receive chain (/0/*): when that is
    all he pasted, the change chain (/1/*) is added."""
    body, _, check = text.partition('#')
    if check and descriptor_checksum(body) != check:
        raise KeyProblem('That descriptor has a typo (its checksum does not match): copy it again.')
    need, ordered, keys = 0, False, None
    multi = _MULTISIG.match(body)
    if multi and multi.group(5) == ')' * multi.group(1).count('('):
        kind = {'sh(wsh(': 'sh-wsh', 'wsh(': 'wsh', 'sh(': 'sh'}[multi.group(1)]
        need, ordered = int(multi.group(3)), not multi.group(2)
        keys = [m.groups() if (m := re.fullmatch(_KEY, k)) else None for k in multi.group(4).split(',')]
        if None in keys or not 1 <= need <= len(keys) <= 15:
            raise KeyProblem(_UNREADABLE)
    else:
        kind, m = next(((k, m) for rx, k in _SHAPES if (m := rx.match(body))), (None, None))
        if not m:
            raise KeyProblem("Finances can't read that kind of descriptor. It knows single-key wallets and multi-signature ones "
                             '(pkh, wpkh, sh, wsh, tr with a key).')
        keys = [m.groups()]
    nodes = [_xpub(k)[0] for k, _ in keys]
    paths = [_paths(p) for _, p in keys]
    if len({len(p) for p in paths}) > 1:
        raise KeyProblem(_UNREADABLE)
    if alone and all(len(p) == 1 and p[0][-1:] == [0] for p in paths):
        paths = [p + [p[0][:-1] + [1]] for p in paths]
    return [_Branch(kind, [_walk(n, steps) for n, steps in zip(nodes, chain)], need, ordered) for chain in zip(*paths)], [n[1] for n in nodes]


def _walk(node, steps):
    for s in steps:
        node = _child(node, s)
    return node


class Wallet:
    """What he pasted: its chains of addresses (or its one address) and a short fingerprint that reveals nothing."""

    def __init__(self, text):
        text = str(text or '').strip()
        if not text:
            raise KeyProblem('Paste the wallet\'s extended public key (xpub, ypub or zpub), its output descriptor, or one public address.')
        if len(text) > 8000:
            raise KeyProblem(_UNREADABLE)
        _refuse_private(text)
        self.address = self.guess = None
        if (spk := script_of(text)):
            self.address, self.branches = text.lower() if text[:3].lower() == 'bc1' else text, []
            self.text, self.label = self.address, 'address'
            self.fingerprint = _sha(spk).hex()[:8]
            return
        if re.fullmatch(r'[a-zA-Z]pub\w+', text):
            node, kind = _xpub(text)
            self.label, self.fingerprint = text[:4], _h160(node[1])[:4].hex()
            self.guess = kind is None   # the same xpub can stand for any address type: look at all, keep the ones in use
            self.branches = [[_Branch(k, [_child(node, ch)]) for ch in (0, 1)] for k in ([kind] if kind else _ANY)]
        elif '(' in text:
            parts = [re.sub(r'\s', '', t) for t in re.split(r'\s+(?=(?:pkh|wpkh|sh|wsh|tr)\()', text)]
            read = [_descriptor(t, len(parts) == 1) for t in parts]
            self.branches, pubs = [r[0] for r in read], [k for r in read for k in r[1]]
            self.label = 'descriptor'
            self.fingerprint = (_h160(pubs[0])[:4] if len(set(pubs)) == 1 else _sha(b''.join(sorted(set(pubs))))[:4]).hex()
        elif re.match(r'(tb1|bcrt1|[mn2][1-9A-HJ-NP-Za-km-z]{25,34}$)', text):
            raise KeyProblem('That address is for the Bitcoin test network, not real bitcoin.')
        else:
            raise KeyProblem(_UNREADABLE)
        self.text = text


# ---------------- his own server's address ----------------

def server(text):
    """What he typed for his own server -> {kind, host, port, tls, path, text}."""
    text = str(text or '').strip()
    m = re.fullmatch(r'([\w.-]+|\[[0-9a-fA-F:]+\]):(\d{1,5})(?::([ts]))?', text)
    if m:   # host:50001, host:50002:s as Electrum writes it
        text = f"{'ssl' if m.group(3) == 's' or (not m.group(3) and m.group(2) == '50002') else 'tcp'}://{m.group(1)}:{m.group(2)}"
    try:
        u = urlsplit(text)
        host, port = u.hostname, u.port
    except ValueError:
        u = host = port = None
    if not host or u.scheme not in ('http', 'https', 'tcp', 'ssl') or u.query or u.fragment or (u.scheme in ('tcp', 'ssl') and (not port or u.path.strip('/'))):
        raise KeyProblem("Type your server's address: http://… or https://… for Esplora or mempool, tcp://host:50001 or ssl://host:50002 for Electrum.")
    if u.username or u.password:
        raise KeyProblem('Leave the user name and password out of the server address.')
    if any(host == h or host.endswith('.' + h) for h in ONIONS):
        raise KeyProblem(f'{host} is a public server: asked directly it would see your whole wallet and where you are. Pick Tor to use it.')
    web = u.scheme.startswith('http')
    return {'kind': 'esplora' if web else 'electrum', 'host': host, 'port': port or (443 if u.scheme == 'https' else 80),
            'tls': u.scheme in ('https', 'ssl'), 'path': u.path.rstrip('/'), 'text': text}


# ---------------- connections ----------------

def _recv(s, n):
    out = b''
    while len(out) < n:
        b = s.recv(n - len(out))
        if not b:
            raise LookupFailed('Tor closed the connection')
        out += b
    return out


_SOCKS = {1: 'Tor could not connect', 3: 'the network is unreachable', 4: 'the server could not be reached through Tor',
          5: 'the server refused the connection', 6: 'the server took too long to answer through Tor'}


def _open(host, port, tor=None, timeout=TIMEOUT):
    """A TCP connection, through Tor (host:port of its SOCKS proxy) when given. Every call gets its own circuit: Tor
    keeps connections with different SOCKS user names apart, so the server can't tell two look-ups come from one wallet."""
    if not tor:
        if host.endswith('.onion'):   # no Tor set up: never ask the plain network for it
            raise TorDown('Tor is not running on this Wizard')
        try:
            return socket.create_connection((host, port), timeout=timeout)
        except socket.gaierror:
            raise LookupFailed(f"your server {host} can't be found") from None
        except OSError as e:
            raise LookupFailed(f'your server {host} does not answer ({e.strerror or "timed out"})') from None
    proxy, _, pport = tor.rpartition(':')
    try:
        s = socket.create_connection((proxy, int(pport)), timeout=10)
    except OSError:
        raise TorDown('Tor is not running on this Wizard') from None
    try:
        s.settimeout(timeout)
        who = secrets.token_hex(8).encode()
        s.sendall(b'\x05\x01\x02')
        if _recv(s, 2) != b'\x05\x02':
            raise LookupFailed('Tor refused the connection')
        s.sendall(b'\x01' + bytes([len(who)]) + who + b'\x01x')
        _recv(s, 2)
        name = host.encode('idna')
        s.sendall(b'\x05\x01\x00\x03' + bytes([len(name)]) + name + struct.pack('>H', port))   # Tor looks the name up, never this box
        _, code, _, kind = _recv(s, 4)
        if code:
            raise LookupFailed(_SOCKS.get(code, 'the server could not be reached through Tor'))
        _recv(s, {1: 4, 4: 16}.get(kind) or _recv(s, 1)[0])
        _recv(s, 2)
        return s
    except (TimeoutError, OSError) as e:
        s.close()
        raise LookupFailed('Tor took too long to connect' if isinstance(e, TimeoutError) else 'the connection through Tor broke') from None
    except LookupFailed:
        s.close()
        raise


def _own(srv, tor, pins):
    """A connection to his own server. Home servers mostly have a self-signed certificate: the first one seen is remembered
    in `pins`, and a different one later is refused. So is a self-signed one where a properly signed one was before."""
    via = tor if srv['host'].endswith('.onion') else None
    s = _open(srv['host'], srv['port'], via)
    if not srv['tls']:
        return s
    try:
        s = ssl.create_default_context().wrap_socket(s, server_hostname=srv['host'])
        pins[srv['text']] = 'verified'
        return s
    except ssl.SSLCertVerificationError:
        s.close()
    except OSError:
        s.close()
        raise LookupFailed(f"your server {srv['host']} does not answer with TLS") from None
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    try:
        s = ctx.wrap_socket(_open(srv['host'], srv['port'], via), server_hostname=srv['host'])
    except OSError:
        raise LookupFailed(f"your server {srv['host']} does not answer with TLS") from None
    seen = hashlib.sha256(s.getpeercert(binary_form=True)).hexdigest()
    if pins.setdefault(srv['text'], seen) != seen:
        s.close()
        raise NewCertificate(f"your server {srv['host']} has a new certificate. If you changed it, tap Save here to accept it")
    return s


def _http(sock, host, path):
    """GET over an open connection -> (status, body)."""
    c = http.client.HTTPConnection(host)
    c.sock = sock
    try:
        c.request('GET', path, headers={'Accept': 'application/json', 'Connection': 'close'})
        r = c.getresponse()
        body = r.read(MAX_ANSWER + 1)
    except (OSError, http.client.HTTPException) as e:
        raise LookupFailed('the server took too long to answer' if isinstance(e, TimeoutError) else 'the connection broke') from None
    finally:
        c.close()
    if len(body) > MAX_ANSWER:
        raise LookupFailed('the answer was too big')
    return r.status, body


# ---------------- Esplora ----------------
# Every source has: workers, pause, stat(addr, spk) -> [confirmed sats, confirmed payments, unconfirmed payments], and
# payments(addr, spk, since, known) -> transactions as {txid, height, ts, fee, ins: [(script or None, sats)], outs: [(script, sats)]}.

class Esplora:
    """Esplora's HTTP API: the public onion servers through Tor, or his own server."""
    lists_can_lag = True

    def __init__(self, tor, srv=None, pins=None):
        self.tor, self.srv, self.pins, self.base = tor, srv, pins, None
        self.workers, self.pause = (1, (0, 0)) if srv else (TOR_WORKERS, TOR_PAUSE)
        self.onions, self.lock = list(ONIONS.items()), threading.Lock()

    def get(self, path):
        if self.srv:
            return self._own(path)
        why = ''
        for _ in range(2 * len(ONIONS)):
            with self.lock:
                name, url = self.onions[0]
            u = urlsplit(url)
            try:
                status, body = _http(_open(u.hostname, 80, self.tor), u.hostname, u.path + path)
                if status == 200:
                    return json.loads(body)
                why = f'{name} is too busy right now' if status == 429 else f'{name} answered with error {status}'
            except ValueError:
                why = f'{name} gave an answer that makes no sense'
            except TorDown:
                raise
            except LookupFailed as e:
                why = str(e)
            with self.lock:
                if self.onions[0][0] == name:   # the next one first from here on
                    self.onions.append(self.onions.pop(0))
        raise LookupFailed(why)

    def _own(self, path):
        srv = self.srv
        # mempool and blockstream's site have the API under /api, a bare electrs at the root: see which one answers
        for base in ([srv['path'] + '/api', srv['path']] if self.base is None else [self.base]):
            host = f"[{srv['host']}]" if ':' in srv['host'] else srv['host']
            status, body = _http(_own(srv, self.tor, self.pins), f"{host}:{srv['port']}", base + ('/blocks/tip/height' if self.base is None else path))
            if self.base is None:
                if status == 200 and body.strip().isdigit():
                    self.base = base
                    return self._own(path)
                continue
            if status == 200:
                try:
                    return json.loads(body)
                except ValueError:
                    break
            raise LookupFailed(f"your server {srv['host']} answered with error {status}")
        raise LookupFailed(f"your server {srv['host']} does not answer like an Esplora server")

    def stat(self, addr, spk):
        d = self.get('/address/' + addr)
        try:
            c, m = d['chain_stats'], d['mempool_stats']
            return [int(c['funded_txo_sum']) - int(c['spent_txo_sum']), int(c['tx_count']), int(m['tx_count'])]
        except (KeyError, TypeError, ValueError):
            raise LookupFailed('the server gave an answer that makes no sense') from None

    def payments(self, addr, spk, since, known):
        out, path = [], f'/address/{addr}/txs'
        for _ in range(MAX_PAGES):
            page = self.get(path)
            try:
                got = [self._tx(t) for t in page]
            except (KeyError, TypeError, ValueError):
                raise LookupFailed('the server gave an answer that makes no sense') from None
            out += got
            done = [t for t in got if t['height']]
            if not done or min(t['ts'] for t in done) < since or all(t['txid'] in known for t in done):
                break
            path = f"/address/{addr}/txs/chain/{done[-1]['txid']}"
        return out

    @staticmethod
    def _tx(t):
        st = t['status']
        ins = [(bytes.fromhex(i['prevout']['scriptpubkey']), int(i['prevout']['value'])) if i.get('prevout') else (None, 0) for i in t['vin']]
        return {'txid': str(t['txid']), 'height': int(st['block_height']) if st.get('confirmed') else None, 'ts': int(st.get('block_time') or time.time()),
                'fee': int(t['fee']), 'ins': ins, 'outs': [(bytes.fromhex(o['scriptpubkey']), int(o['value'])) for o in t['vout']]}


# ---------------- Electrum ----------------

def parse_tx(raw):
    """A raw transaction -> ([(previous txid, output number)], [(script, sats)])."""
    at = 4

    def take(n):
        nonlocal at
        at += n
        if at > len(raw):
            raise ValueError('short transaction')
        return raw[at - n:at]

    def count():
        n = take(1)[0]
        return n if n < 253 else int.from_bytes(take({253: 2, 254: 4, 255: 8}[n]), 'little')
    if raw[4:6] == b'\0\1':
        at = 6
    ins = []
    for _ in range(count()):
        ins.append((take(32)[::-1].hex(), int.from_bytes(take(4), 'little')))
        take(count() + 4)
    outs = []
    for _ in range(count()):
        sats = int.from_bytes(take(8), 'little')
        outs.append((take(count()), sats))
    return ins, outs


class Electrum:
    """His own Electrum server (electrs, ElectrumX, Fulcrum): JSON lines over one connection."""
    workers, pause, lists_can_lag = 1, (0, 0), False

    def __init__(self, tor, srv, pins):
        self.srv, self.n, self.history, self.txs, self.times = srv, 0, {}, {}, {}
        self.sock = _own(srv, tor, pins)
        self.f = self.sock.makefile('rwb')
        self.ask('server.version', 'Finances', '1.4')

    def ask(self, method, *params):
        self.n += 1
        try:
            self.f.write(json.dumps({'id': self.n, 'method': method, 'params': params}).encode() + b'\n')
            self.f.flush()
            while True:
                line = self.f.readline(MAX_ANSWER)
                d = json.loads(line) if line.endswith(b'\n') else None
                if not isinstance(d, dict):
                    raise ValueError
                if d.get('id') == self.n:
                    break
        except (OSError, ValueError):
            raise LookupFailed(f"your server {self.srv['host']} does not answer like an Electrum server") from None
        if d.get('error'):
            raise LookupFailed(f"your server {self.srv['host']} refused the look-up (it may still be catching up)")
        return d.get('result')

    def stat(self, addr, spk):
        key = _sha(spk)[::-1].hex()
        try:
            self.history[addr] = h = [(str(t['tx_hash']), int(t['height'])) for t in self.ask('blockchain.scripthash.get_history', key)]
            sats = int(self.ask('blockchain.scripthash.get_balance', key)['confirmed']) if h else 0
        except (KeyError, TypeError, ValueError):
            raise LookupFailed('the server gave an answer that makes no sense') from None
        return [sats, sum(1 for _, n in h if n > 0), sum(1 for _, n in h if n <= 0)]

    def _raw(self, txid):
        if txid not in self.txs:
            try:
                self.txs[txid] = parse_tx(bytes.fromhex(self.ask('blockchain.transaction.get', txid)))
            except (TypeError, ValueError, IndexError):
                raise LookupFailed('the server gave an answer that makes no sense') from None
        return self.txs[txid]

    def _time(self, height):
        if height not in self.times:
            try:
                self.times[height] = int.from_bytes(bytes.fromhex(self.ask('blockchain.block.header', height))[68:72], 'little')
            except (TypeError, ValueError):
                raise LookupFailed('the server gave an answer that makes no sense') from None
        return self.times[height]

    def payments(self, addr, spk, since, known):
        ours, out = {t for h in self.history.values() for t, _ in h}, []
        for txid, height in sorted(self.history[addr], key=lambda t: -t[1] if t[1] > 0 else -1 << 40):
            ts = self._time(height) if height > 0 else int(time.time())
            if ts < since - 7200:   # newest first; block times can be out of order by up to two hours
                break
            if height > 0 and txid in known:
                continue
            ins, outs = self._raw(txid)
            # only outputs of this wallet's own payments can be its own coins; of a stranger's inputs, the first names who paid
            full = []
            for k, (prev, n) in enumerate(ins):
                src = self._raw(prev)[1] if prev in ours or (k == 0 and prev != '00' * 32) else None
                full.append(src[n] if src and n < len(src) else (None, 0))
            fee = sum(v for _, v in full) - sum(v for _, v in outs) if all(s for s, _ in full) else 0
            out.append({'txid': txid, 'height': height if height > 0 else None, 'ts': ts, 'fee': max(0, fee), 'ins': full, 'outs': outs})
        return out

    def close(self):
        for x in (self.f, self.sock):
            try:
                x.close()
            except OSError:
                pass


def source(tor, srv, pins):
    if srv and srv['kind'] == 'electrum':
        return Electrum(tor, srv, pins)
    return Esplora(tor, srv, pins)


# ---------------- the scan ----------------

def payment(t, own):
    """What one transaction did to the wallet -> {out, sats, fee, other, more}, or None when it only moved its own coins
    (change is the wallet's own output, so it is never counted as paid)."""
    mine = [v for s, v in t['ins'] if s in own]
    back = sum(v for s, v in t['outs'] if s in own)
    if not mine:
        first = next((address_of(s) for s, _ in t['ins'] if s), None)
        return {'out': False, 'sats': back, 'fee': 0, 'other': first, 'more': 0} if back else None
    gone = sorted((o for o in t['outs'] if o[0] not in own and o[1] > 0), key=lambda o: -o[1])
    fee = t['fee'] if len(mine) == len(t['ins']) else 0   # in a shared transaction nobody can say who paid the fee
    net = sum(mine) - back - fee
    if net < 0:   # a shared transaction that paid him more than he put in
        return {'out': False, 'sats': -net, 'fee': 0, 'other': None, 'more': 0}
    if not gone or net == 0:
        return None
    return {'out': True, 'sats': net, 'fee': fee, 'other': address_of(gone[0][0]), 'more': len(gone) - 1}


def _pool(src, jobs, run, go):
    """run(job) for every job, src.workers at a time, in random order with a random pause before each."""
    random.shuffle(jobs)
    failed = []

    def worker():
        while not failed:
            try:
                job = jobs.pop()
            except IndexError:
                return
            try:
                time.sleep(random.uniform(*src.pause))
                if not go():
                    raise Stopped
                run(job)
            except Exception as e:  # noqa: BLE001 - raised again below, in the caller's thread
                failed.append(e)
    ts = [threading.Thread(target=worker, daemon=True) for _ in range(min(src.workers, len(jobs)))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    if failed:
        raise failed[0]


def scan(wallet, src, since, before=None, known=(), go=lambda: True, tell=lambda n: None):
    """Read the whole wallet -> {sats, addresses (in use), looked, seen: {address: [confirmed, unconfirmed payments]},
    payments}. `seen` from the last read says which addresses have something new; `known` are payments already settled."""
    before, stats, scripts = before or {}, {}, {}
    at, used = {}, {}   # (chain, number) -> address, and the last number in use per chain

    def look(job):
        addr, spk = job
        stats[addr] = src.stat(addr, spk)
        tell(len(stats))

    def chain_jobs(k, branch):
        """The addresses of one chain still to be looked up, as far as the gap limit after the last one in use."""
        jobs, last = [], used.get(k, -1)
        i = last + 1
        while i <= last + GAP:
            if (k, i) not in at:
                spk = branch.script(i)
                at[k, i] = address_of(spk)
                scripts[at[k, i]] = spk
            addr = at[k, i]
            if addr not in stats:
                jobs.append((addr, scripts[addr]))
            elif any(stats[addr][1:]):
                last = used[k] = i
            i += 1
        return jobs

    if wallet.address:
        scripts[wallet.address] = script_of(wallet.address)
        _pool(src, [(wallet.address, scripts[wallet.address])], look, go)
    else:
        while True:
            jobs = []
            for g, group in enumerate(wallet.branches):
                for n, branch in enumerate(group):
                    if wallet.guess and n and (g, 0) not in used:
                        continue   # no change addresses without a first payment to that address type
                    jobs += chain_jobs((g, n), branch)
            jobs = list(dict(jobs).items())
            if not jobs:
                break
            _pool(src, jobs, look, go)
    seen = {a: s[1:] for a, s in stats.items() if any(s[1:])}
    # unconfirmed payments can be replaced without the count changing, so those addresses are always read again
    fresh = [(a, scripts[a]) for a, s in seen.items() if s != before.get(a) or s[1]]
    found, late = {}, []

    def read(job):
        got = src.payments(*job, since, known)
        found.update({t['txid']: t for t in got})
        # a server that lags behind the one that counted can miss the newest payment: then look at this address again next time
        addr, had = job[0], before.get(job[0])
        settled = {t['txid'] for t in got if t['height']}
        if src.lists_can_lag and (len(settled - set(known)) < seen[addr][0] - had[0] if had else seen[addr][0] and not settled):
            late.append(addr)
    _pool(src, fresh, read, go)
    for addr in late:
        del seen[addr]
    own, out = set(scripts.values()), []
    for t in found.values():
        p = payment(t, own)
        if p and (not t['height'] or t['ts'] >= since):
            out.append(dict(p, txid=t['txid'], height=t['height'], ts=t['ts']))
    return {'sats': sum(s[0] for s in stats.values()), 'addresses': len(seen) + len(late), 'looked': len(stats), 'seen': seen, 'payments': out}
