import contextlib
import datetime
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import security_audit as sa

ADVISORY = {
    "aliases": ["CVE-1"],
    "affected": [{"package": {"ecosystem": "PyPI", "name": "PyJWT"},
                  "ranges": [{"events": [{"introduced": "0"}, {"fixed": "2.15.0"}]}]}],
}


def fake_osv(vulns_by_name, advisories):
    def request(path, body=None):
        if path == "querybatch":
            return {"results": [{"vulns": [{"id": i} for i in vulns_by_name.get(q["package"]["name"], [])]}
                                for q in body["queries"]]}
        return advisories[path.split("/", 1)[1]]
    return request


class SecurityAuditTest(unittest.TestCase):
    def run_main(self, freeze, request, ignore=""):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "f.txt").write_text(freeze)
            Path(tmp, "i.txt").write_text(ignore)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = sa.main(["--python", f"{tmp}/f.txt", "--ignore-file", f"{tmp}/i.txt"], request)
            return code, out.getvalue() + err.getvalue()

    def test_fixable_advisory_fails(self):
        code, out = self.run_main("PyJWT==2.13.0\n", fake_osv({"pyjwt": ["A"]}, {"A": ADVISORY}))
        self.assertEqual(code, 1)
        self.assertIn("FIXABLE pyjwt 2.13.0 -> 2.15.0 (A)", out)

    def test_advisory_without_fix_passes(self):
        code, out = self.run_main("pillow==13.0.0\n", fake_osv({"pillow": ["B"]}, {"B": {}}))
        self.assertEqual(code, 0)
        self.assertIn("1 advisories with no fix yet", out)

    def test_ignore_by_alias_until_it_expires(self):
        request = fake_osv({"pyjwt": ["A"]}, {"A": ADVISORY})
        self.assertEqual(self.run_main("pyjwt==2.13.0\n", request, "CVE-1 2999-01-01 not reachable\n")[0], 0)
        self.assertEqual(self.run_main("pyjwt==2.13.0\n", request, "CVE-1 2000-01-01 not reachable\n")[0], 1)

    def test_ignore_entry_needs_a_reason(self):
        with self.assertRaises(sa.AuditError):
            sa.load_ignores("CVE-1 2999-01-01", datetime.date.today())

    def test_empty_package_list_is_not_a_pass(self):
        self.assertEqual(self.run_main("", fake_osv({}, {}))[0], 2)

    def test_debian_files_and_paging(self):
        def request(path, body=None):
            if path == "querybatch":
                return {"results": [{"vulns": [{"id": "A"}], "next_page_token": "t"}]}
            if path == "query":
                return {"vulns": [{"id": "B"}]}
            return {}
        self.assertEqual(sa.parse_dpkg("zlib\t1.3\nzlib\t1.3\njunk\n"), [("zlib", "1.3")])
        self.assertEqual([f[2] for f in sa.audit([("zlib", "1.3")], "Debian:13", request)], ["A", "B"])

    def test_no_input_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            sa.main([])

    def test_request_retries_then_gives_up(self):
        with mock.patch.object(sa.time, "sleep"), \
                mock.patch.object(sa.urllib.request, "urlopen", side_effect=OSError("down")) as urlopen:
            with self.assertRaises(sa.AuditError):
                sa._request("querybatch", {})
        self.assertEqual(urlopen.call_count, 4)

    def test_request_returns_json(self):
        with mock.patch.object(sa.urllib.request, "urlopen", return_value=io.BytesIO(b'{"a": 1}')):
            self.assertEqual(sa._request("vulns/A"), {"a": 1})


if __name__ == "__main__":
    unittest.main()
