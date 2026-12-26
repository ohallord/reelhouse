#!/usr/bin/env python3
"""Check installed Python and Debian packages against the OSV database.

Standard library only, so no third-party scanner runs where this runs.

    pip list --format=freeze > freeze.txt
    dpkg-query -W -f '${source:Package}\\t${source:Version}\\n' > deb.txt
    python3 scripts/security_audit.py --python freeze.txt --debian deb.txt

Exit 0: nothing fixable. Exit 1: a fix is available. Exit 2: could not check.
Advisories with no fix yet are counted but do not fail. Accepted risks go in
scripts/security_ignore.txt and expire, so they get looked at again.
"""
import argparse
import datetime
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

OSV = "https://api.osv.dev/v1/"
IGNORE_FILE = Path(__file__).with_name("security_ignore.txt")
BATCH = 1000


class AuditError(Exception):
    pass


def _request(path, body=None, attempts=4):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(OSV + path, data, {"Content-Type": "application/json"})
    for n in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310 - fixed https URL
                return json.load(resp)
        except (OSError, ValueError) as exc:
            if n == attempts - 1:
                raise AuditError(f"OSV request {path} failed: {exc}") from exc
            time.sleep(2 ** n)


def normalize(name):
    return name.lower().replace("_", "-").replace(".", "-")


def parse_freeze(text):
    """`name==version` lines; anything else (editables, comments) is skipped."""
    out = set()
    for line in text.splitlines():
        name, sep, version = line.partition("==")
        if sep and not name.startswith("#"):
            out.add((normalize(name.strip()), version.split(";")[0].strip()))
    return sorted(out)


def parse_dpkg(text):
    """`source<TAB>version` lines."""
    return sorted({tuple(line.split("\t", 1)) for line in text.splitlines() if "\t" in line})


def load_ignores(text, today):
    """`ID YYYY-MM-DD reason` lines -> ids still accepted today."""
    out = set()
    for line in text.splitlines():
        parts = line.split(None, 2)
        if not parts or parts[0].startswith("#"):
            continue
        if len(parts) < 3:
            raise AuditError(f"ignore entry needs id, expiry date and reason: {line!r}")
        if datetime.date.fromisoformat(parts[1]) >= today:
            out.add(parts[0])
    return out


def fixed_version(advisory, ecosystem, name):
    """Newest fixed version the advisory lists for this package, or None."""
    fixes = []
    for affected in advisory.get("affected", []):
        pkg = affected.get("package", {})
        if pkg.get("ecosystem") != ecosystem or normalize(pkg.get("name", "")) != normalize(name):
            continue
        for rng in affected.get("ranges", []):
            fixes += [e["fixed"] for e in rng.get("events", []) if "fixed" in e]
    return fixes[-1] if fixes else None


def audit(packages, ecosystem, request=_request):
    """[(name, version, advisory_id, fixed_or_None, aliases)] for one ecosystem."""
    hits = []
    for start in range(0, len(packages), BATCH):
        chunk = packages[start:start + BATCH]
        queries = [{"package": {"ecosystem": ecosystem, "name": n}, "version": v} for n, v in chunk]
        results = request("querybatch", {"queries": queries})["results"]
        for (name, version), query, result in zip(chunk, queries, results):
            vulns = list(result.get("vulns", []))
            token = result.get("next_page_token")
            while token:
                page = request("query", {**query, "page_token": token})
                vulns += page.get("vulns", [])
                token = page.get("next_page_token")
            hits += [(name, version, v["id"]) for v in vulns]
    ids = sorted({h[2] for h in hits})
    with ThreadPoolExecutor(8) as pool:
        details = dict(zip(ids, pool.map(lambda i: request("vulns/" + i), ids)))
    return [
        (name, version, vid, fixed_version(details[vid], ecosystem, name),
         details[vid].get("aliases", []) + details[vid].get("upstream", []))
        for name, version, vid in hits
    ]


def report(findings, ignored, out=print):
    """Print one line per fixable package; return the number of fixable packages."""
    fixable, unfixed, accepted = {}, set(), set()
    for name, version, vid, fix, aliases in findings:
        if ignored.intersection([vid, *aliases]):
            accepted.add(vid)
        elif fix is None:
            unfixed.add((name, vid))
        else:
            fixable.setdefault((name, version), []).append((vid, fix))
    for (name, version), items in sorted(fixable.items()):
        fixes = ", ".join(sorted({f for _, f in items}))
        ids = ", ".join(sorted(i for i, _ in items))
        out(f"FIXABLE {name} {version} -> {fixes} ({ids})")
    out(f"{len(fixable)} package(s) need an update; "
        f"{len(unfixed)} advisories with no fix yet; {len(accepted)} accepted")
    return len(fixable)


def main(argv=None, request=_request):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--python", action="append", default=[], help="pip freeze file")
    ap.add_argument("--debian", action="append", default=[], help="dpkg source<TAB>version file")
    ap.add_argument("--debian-release", default="13")
    ap.add_argument("--ignore-file", default=str(IGNORE_FILE))
    args = ap.parse_args(argv)
    if not args.python and not args.debian:
        ap.error("give at least one --python or --debian file")
    try:
        ignore_path = Path(args.ignore_file)
        ignored = load_ignores(ignore_path.read_text() if ignore_path.exists() else "",
                               datetime.date.today())
        total = 0
        for files, parse, ecosystem in (
                (args.python, parse_freeze, "PyPI"),
                (args.debian, parse_dpkg, "Debian:" + args.debian_release)):
            for path in files:
                packages = parse(Path(path).read_text())
                if not packages:
                    # An empty list means collection failed, not that all is well.
                    raise AuditError(f"no packages found in {path}")
                print(f"== {path}: {len(packages)} {ecosystem} packages")
                total += report(audit(packages, ecosystem, request), ignored)
    except (AuditError, OSError, ValueError) as exc:
        print(f"audit failed: {exc}", file=sys.stderr)
        return 2
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
