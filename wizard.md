---
wizard: 0.2
id: finances
renamed_from: [money]
name: Finances
type: view
category: app
version: 0.16.24
summary: Review transactions, set categories and rules, and see spending and net worth over your bank connection.
personal_data: reads your bank accounts and spending   # holds the owner's personal data (wizard-os spec/WIZARD_MD.md "Personal data"); a label only
tags: [finance]
license: MIT
source: https://github.com/oscarhenrycollins/money
runtime:
  package: source
  kind: runtipi
  config: runtipi/config.json
  compose: runtipi/docker-compose.yml
api:
  port: 8809
  path: /api
  spec: openapi.json
mcp:
  path: /mcp
  port: 8809
  transport: streamable-http
skill: skill/SKILL.md
view:
  path: /
  port: 8809
  source:
    path: web
    build: python3 app/build_view.py
    dist: web
provides: [money]
system: false
uses: [wizard-simplefin, wizard-monarch, notifications]
needs: []
health: /healthz
switches:
  contract: wizard.app-switches/1
  path: /api/switches
  cloud:
    bitcoin-wallet:
      sends: your Bitcoin wallet's addresses, each asked for separately and without your network address
      to: mempool.space, mempool.emzy.de or blockstream.info through Tor, or only your own server when you enter one
---

# Finances

A simple money app over your bank connection. Review new transactions with one tap, give them a category and a clearer name, add a note, and tick "always use this" to make a rule for next time. See spending by category for any month, and every account's balance.

Add manual accounts for things no bank sees, like a cold-storage Bitcoin wallet (enter the BTC amount; it's valued at the live price). Bring over past history from another money app once, and every row says where it came from.

Finances reads from a bank-connection app on your box: SimpleFIN by default, or Monarch or Teller if you have those. It never changes the bank's data. Your reviews, categories, names, notes and rules live in Finances' own database, so a fresh sync never overwrites them, and switching connections keeps each connection's edits.

Crypto wallets: with the "Crypto wallets" switch on, a manual account can be a public 0x wallet address instead of a number. Finances reads its coins and tokens on Ethereum, Base, Arbitrum, Optimism, Polygon, Linea, Gnosis, BNB, Avalanche, Scroll, zkSync and Unichain over public networks (no keys, no sign-in), values them in dollars on every sync and counts them in net worth.

Crypto wallet transactions: with the "Crypto wallet transactions" switch on, payments in and out of those wallets show up as transactions to review, in dollars at the time of the payment, with the token, network, network fee and a link to the block explorer. The first time it reads the last 90 days. Name an address once ("James") and later payments from it carry the name. It reads known tokens everywhere, and a network's own coin where a keyless source answers; BNB's public servers only keep the last hours.

Live Bitcoin wallet: with the "Live Bitcoin wallet" switch on, a Bitcoin account can be read live instead of typed in. Paste the wallet's watch-only key (xpub, ypub, zpub or an output descriptor) or one public address on the account's own screen; seed phrases and private keys are refused. Finances finds the wallet's addresses, adds up the confirmed balance a few times a day, values it at the live Bitcoin price, and puts payments in and out in review (never the change). The addresses are looked up through Tor, one by one, or on your own Esplora or Electrum server; when that doesn't work the last good balance stays, marked as such. The key never leaves the app: not to your agent, Actual Budget or an export.

No bank connection yet? With the "Use Finances without a bank" switch on, import a CSV, OFX or QFX file downloaded from any bank's website (columns are remembered per bank, and importing again skips what's already there), or add spending by hand. Those transactions get the same review, categories, rules and monthly spending.

Reply: open a transaction (or an alert at the top) and tap Reply to start a new chat with your agent about it. It opens an unsent Chats draft with the item attached; Finances never sends anything.
