"""MkDocs hooks that make the docs readable by search engines and LLM agents.

Writes llms.txt (an index), llms-full.txt (every page in one file) and a plain
Markdown copy of each page into the built site, and builds FAQ structured data.
No imports from MkDocs, so the tests run without the docs toolchain.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)
_pages: dict = {}


def faq_jsonld(markdown: str) -> str:
    """schema.org FAQPage for a page whose questions are level-two headings."""
    questions = []
    for block in re.split(r"^## ", markdown, flags=re.M)[1:]:
        question, _, answer = block.partition("\n")
        answer = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", answer)
        answer = " ".join(answer.replace("`", "").replace("**", "").split())
        questions.append({
            "@type": "Question",
            "name": question.strip(),
            "acceptedAnswer": {"@type": "Answer", "text": answer},
        })
    data = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": questions}
    # "<" is escaped so no text can close the surrounding <script> element.
    return json.dumps(data).replace("<", "\\u003c")


def llms_index(name: str, summary: str, site_url: str, pages: list) -> str:
    """The llms.txt index (https://llmstxt.org). `pages` are (title, src_uri, description)."""
    lines = [f"# {name}", "", f"> {summary}", "",
             f"Every page in one file: {site_url}llms-full.txt", "", "## Docs", ""]
    for title, src_uri, description in pages:
        suffix = f": {description}" if description else ""
        lines.append(f"- [{title}]({site_url}{src_uri}){suffix}")
    return "\n".join(lines) + "\n"


def on_pre_build(config, **kwargs):
    _pages.clear()


def on_page_markdown(markdown, page, config, files, **kwargs):
    body = _FRONT_MATTER.sub("", markdown).strip() + "\n"
    _pages[page.file.src_uri] = (page.meta.get("title") or page.title,
                                 page.meta.get("description", ""), body)
    if page.file.src_uri == "faq.md":
        page.meta["faq_jsonld"] = faq_jsonld(body)
    return markdown


def _nav_order(items):
    for item in items:
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            for value in item.values():
                yield from _nav_order(value if isinstance(value, list) else [value])


def on_post_build(config, **kwargs):
    site = Path(config["site_dir"])
    ordered = [uri for uri in _nav_order(config["nav"] or []) if uri in _pages]
    ordered += sorted(set(_pages) - set(ordered))
    for uri in ordered:
        target = site / uri
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_pages[uri][2], encoding="utf-8")
    index = [(_pages[u][0], u, _pages[u][1]) for u in ordered]
    (site / "llms.txt").write_text(
        llms_index(config["site_name"], config["site_description"], config["site_url"], index),
        encoding="utf-8")
    full = "\n\n".join(f"<!-- {config['site_url']}{u} -->\n\n{_pages[u][2]}" for u in ordered)
    (site / "llms-full.txt").write_text(full, encoding="utf-8")
