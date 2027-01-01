"""wizard-os#2017: every item an agent tool returns carries a link that opens exactly that item in the app.
Run: cd tests && python3 -m unittest test_item_links"""
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from test_alerts import load


def place(link, app):
    """The place in the app a link names, as the shell hands it to the page."""
    u = urlsplit(link)
    q = parse_qs(u.query)
    assert u.path == '/wizard-os-home/' and q['open'] == [app], link
    assert not set(q['page'][0]) & set(' \\'), 'the shell refuses a place with a space: ' + link
    return q['page'][0]


class ItemLinks(unittest.TestCase):
    def test_every_transaction_links_to_its_own_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            m = load(tmp)

            def tool(name, **args):
                return m.rpc({'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}})['result']['structuredContent']
            made = tool('money_add_transaction', amount=-12.5, payee='Blue Cafe')['transaction']
            self.assertEqual(place(made['link'], 'finances'), f"#tx=local:{made['id']}")
            self.assertEqual([t['link'] for t in tool('money_transactions')['transactions']], [made['link']])
            self.assertNotIn('link', m.transactions({})['transactions'][0])


if __name__ == '__main__':
    unittest.main()
