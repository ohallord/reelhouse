"""The docs-site hooks (scripts/docs_hooks.py): llms.txt and structured data."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("docs_hooks", ROOT / "scripts" / "docs_hooks.py")
hooks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hooks)


def page(uri, title, description=""):
    meta = {"description": description} if description else {}
    return SimpleNamespace(file=SimpleNamespace(src_uri=uri), title=title, meta=meta)


class DocsHooksTest(unittest.TestCase):
    def test_build_writes_llms_files_in_nav_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = {"site_dir": tmp, "site_name": "Cinebarn", "site_description": "Summary.",
                      "site_url": "https://example.test/", "nav": [
                          {"Home": "index.md"}, {"Admin": [{"Mover": "admin/mover.md"}]}]}
            hooks.on_pre_build(config)
            hooks.on_page_markdown("Move it.\n", page("admin/mover.md", "Mover"), config, None)
            hooks.on_page_markdown("---\ntitle: x\n---\n# Home\n",
                                   page("index.md", "Home", "Start here."), config, None)
            hooks.on_post_build(config)
            index = (Path(tmp) / "llms.txt").read_text()
            self.assertIn("> Summary.", index)
            self.assertIn("- [Home](https://example.test/index.md): Start here.", index)
            self.assertLess(index.index("index.md)"), index.index("admin/mover.md)"))
            self.assertEqual((Path(tmp) / "index.md").read_text(), "# Home\n")
            self.assertIn("Move it.", (Path(tmp) / "llms-full.txt").read_text())

    def test_faq_jsonld_is_plain_text_and_script_safe(self):
        faq = page("faq.md", "FAQ")
        hooks.on_page_markdown("# FAQ\n\n## Is it **safe**?\n\nSee [the mover](m.md) "
                               "and `</script>`.\n", faq, {}, None)
        raw = faq.meta["faq_jsonld"]
        self.assertNotIn("<", raw)
        answer = json.loads(raw)["mainEntity"][0]["acceptedAnswer"]["text"]
        self.assertEqual(answer, "See the mover and </script>.")


if __name__ == "__main__":
    unittest.main()
