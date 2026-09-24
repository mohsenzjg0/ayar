#!/usr/bin/env python3
"""Syntax-check every inline <script> block in an HTML page.

These apps are single files carrying several hundred kilobytes of script inside
<script> tags, and a stray brace does not fail loudly: the browser stops
executing that one block, so the app boots to a blank page or a dead button with
nothing to show for it but a single console line nobody is watching.

The check runs in chromium, NOT node — this host's node is v12 and cannot parse
optional chaining (`a?.b`), which every one of these pages uses heavily, so node
reports a syntax error on perfectly good code. Chromium is the engine that will
actually run it, which makes it the only honest judge.

    python3 scripts/check-inline-js.py public/accounts.html [more.html ...]

Exits non-zero if any block fails to parse.
"""

import json
import pathlib
import re
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _cdp_driver import HeadlessChromium

SCRIPT_RE = re.compile(
    r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S | re.I)


def blocks(path):
    """Every inline JS block in the file, as (first-line-number, source)."""
    html = pathlib.Path(path).read_text(encoding="utf-8")
    found = []
    for match in SCRIPT_RE.finditer(html):
        attrs = match.group("attrs")
        if re.search(r"\bsrc\s*=", attrs, re.I):
            continue      # external file — nothing inline to parse
        if re.search(r'\btype\s*=\s*"(?!text/javascript|module)', attrs, re.I):
            continue      # a template or JSON payload, not script
        body = match.group("body")
        if body.strip():
            found.append((html.count("\n", 0, match.start("body")) + 1, body))
    return found


def check(tab, path):
    failures = 0
    for line, source in blocks(path):
        # Compile without running: a parse error surfaces as exceptionDetails,
        # and nothing in the page's own script ever executes.
        result = tab.send("Runtime.compileScript", {
            "expression": source,
            "sourceURL": "%s#L%d" % (path, line),
            "persistScript": False,
        })
        # `Tab.send` already unwraps the CDP envelope and hands back the
        # `result` object, so `exceptionDetails` is a key of THIS dict. Reading
        # it one level deeper found nothing, ever — the check printed «OK» on a
        # file whose main block did not parse, and the app booted to a dead
        # page. A guard that cannot fail is not a guard.
        details = result.get("exceptionDetails")
        if not details:
            continue
        failures += 1
        # compileScript reports a 0-based line WITHIN the block; translate it
        # back to a line number in the file the author is actually editing.
        where = line + int(details.get("lineNumber") or 0)
        text = (details.get("exception") or {}).get("description") \
            or details.get("text") or "parse error"
        print("FAIL %s:%d  %s" % (path, where, text.splitlines()[0]))
    if not failures:
        print("OK   %s  (%d inline blocks)" % (path, len(blocks(path))))
    return failures


def self_test(tab):
    """Prove the checker can still fail before trusting it to say «OK».

    It could not, for an unknown number of months. One line of deliberately
    broken source costs a millisecond and makes that impossible to repeat.
    """
    result = tab.send("Runtime.compileScript", {
        "expression": "var x = 'unterminated", "sourceURL": "selftest",
        "persistScript": False})
    if not result.get("exceptionDetails"):
        print("FAIL  self-test: a syntax error was reported as valid — the "
              "checker itself is broken, do not trust its «OK».")
        return False
    return True


def main(argv):
    paths = argv[1:]
    if not paths:
        print(__doc__)
        return 2
    profile = tempfile.mkdtemp(prefix="jscheck-")
    with HeadlessChromium(profile_dir=profile) as chromium:
        tab = chromium.new_tab()
        if not self_test(tab):
            return 2
        failures = sum(check(tab, p) for p in paths)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
