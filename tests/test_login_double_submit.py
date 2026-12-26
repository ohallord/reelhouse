"""One sign-in attempt must send one request.

A second POST /login while the first was in flight issued a second emailed code; the page
kept one token and the user typed the other code, so sign-in never succeeded.
"""
import os
import shutil
import subprocess
import unittest

AUTH_JS = os.path.join(os.path.dirname(__file__), "..", "media_manager", "web", "static", "js", "auth.js")

# A just-big-enough DOM: elements remember their listeners, fetch never answers until told to.
HARNESS = r"""
const fs = require('fs');
const els = {}, ready = [], calls = [];
const el = () => ({
  listeners: {}, value: '', hidden: false, textContent: '', style: {},
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  emit(type) { (this.listeners[type] || []).forEach(fn => fn({ preventDefault() {} })); },
  setAttribute() {}, removeAttribute() {}, focus() {},
});
global.window = global;
global.document = {
  getElementById: id => els[id] || (els[id] = el()),
  addEventListener: (type, fn) => { if (type === 'DOMContentLoaded') ready.push(fn); },
  querySelector: () => null, querySelectorAll: () => [], body: el(),
};
global.addEventListener = () => {};
global.location = { hash: '', pathname: '/', search: '' };
global.history = { replaceState() {} };
global.showToast = () => {};
global.parseApiJson = async r => r.body;
let answer;
global.fetch = url => {
  calls.push(url);
  return new Promise(resolve => { answer = body => resolve({ ok: false, status: 400, body }); });
};
(0, eval)(fs.readFileSync(process.argv[1], 'utf8'));
ready.forEach(fn => fn());
const count = url => calls.filter(u => u === url).length;
const settle = () => new Promise(r => setImmediate(r));
(async () => {
  const [formId, url] = [process.argv[2], process.argv[3]];
  if (formId === 'login-2fa-step') els['login-2fa-code'].value = '123456';
  els[formId].emit('submit');
  els[formId].emit('submit');
  await settle();
  const concurrent = count(url);
  answer({ detail: 'nope' });
  await settle();
  if (formId === 'login-2fa-step') els['login-2fa-code'].value = '123456';
  els[formId].emit('submit');
  await settle();
  console.log(concurrent + ',' + count(url));
  process.exit(0);
})();
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TestLoginSubmitsOnce(unittest.TestCase):
    def _counts(self, form_id, url):
        out = subprocess.run(["node", "-e", HARNESS, AUTH_JS, form_id, url],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    def test_password_form_sends_one_login_while_in_flight_and_retries_after(self):
        self.assertEqual(self._counts("login-form", "/api/v1/auth/login"), "1,2")

    def test_code_form_sends_one_verify_while_in_flight_and_retries_after(self):
        self.assertEqual(self._counts("login-2fa-step", "/api/v1/auth/verify-2fa"), "1,2")


if __name__ == "__main__":
    unittest.main()
