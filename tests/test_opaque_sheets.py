"""Every Finances pop-up and its close button is opaque, hosted in Wizard and on its own (#53).

Runs tests/opaque_sheets_browser.cjs in a real browser. Locally it uses PLAYWRIGHT_MODULE (or a `playwright`
node can resolve); on GitHub Actions it installs playwright-core and drives the runner's Google Chrome.
Without node or a browser it is skipped.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'tests' / 'opaque_sheets_browser.cjs'


def _resolves(node, mod):
    return subprocess.run([node, '-e', f'require.resolve({mod!r})'], cwd=ROOT, capture_output=True).returncode == 0


class OpaqueSheets(unittest.TestCase):
    def test_sheets_and_close_button_are_opaque(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        env = dict(os.environ)
        tmp = None
        if not env.get('PLAYWRIGHT_MODULE') and not _resolves(node, 'playwright'):
            chrome = shutil.which('google-chrome') or shutil.which('chromium') or shutil.which('chromium-browser')
            if not (os.environ.get('GITHUB_ACTIONS') and chrome and shutil.which('npm')):
                self.skipTest('no playwright here (set PLAYWRIGHT_MODULE)')
            tmp = tempfile.mkdtemp(prefix='money-opaque-')
            subprocess.run(['npm', 'install', '--silent', '--no-audit', '--no-fund', '--prefix', tmp, 'playwright-core@1.56.1'],
                           check=True, capture_output=True, env={**env, 'PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD': '1'})
            env['PLAYWRIGHT_MODULE'] = str(Path(tmp) / 'node_modules' / 'playwright-core')
            env['CHROME'] = chrome
        try:
            run = subprocess.run([node, str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(run.returncode, 0, run.stdout[-4000:] + run.stderr[-4000:])
        self.assertIn('PASS opaque sheets', run.stdout)


if __name__ == '__main__':
    unittest.main()
