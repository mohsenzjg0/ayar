#!/usr/bin/env python3
"""Find `data-act` buttons in «عیار» that no branch of the dispatcher answers.

`public/gold.html` routes almost every tap through one delegated listener:
the markup carries `data-act="save-item"`, and a long chain of
`if(a==='save-item'){…}` decides what that means. Nothing connects the two
halves, so a typo in either one is a button that looks completely normal and
does absolutely nothing when pressed — no error, no toast, no console line.

That has happened: «انصراف» in the support card shipped as
`data-act="sheet-close"` while the branch is called `close-sheet`, so the only
way out of that card was its ✕.

Reported both ways round:
  • an action in the markup with no branch — a dead button;
  • a branch with no literal markup — usually fine (the markup builds the name
    from a variable), so it is printed as a note and never fails the run.

Run: python3 scripts/check-dead-actions.py [public/gold.html ...]
See also scripts/check-shadowed-globals.py, for the other way a button in
these pages goes quiet.
"""
import re
import sys

DEFAULT = ["public/gold.html"]

# `data-act="x"` in plain markup, and `data-act=\"x\"` inside a JS string.
MARKUP = re.compile(r"data-act=(?:\"|\\\"|')([a-z0-9][a-z0-9\-]*)(?:\"|\\\"|')")
# `a==='x'` / `a === "x"`, the dispatcher's own spelling.
BRANCH = re.compile(r"\ba\s*===\s*(?:'|\")([a-z0-9][a-z0-9\-]*)(?:'|\")")


def audit(path):
    src = open(path, encoding="utf-8").read()
    used = set(MARKUP.findall(src))
    handled = set(BRANCH.findall(src))
    dead = sorted(used - handled)
    only_dynamic = sorted(handled - used)
    print(("  ✗ " if dead else "  ✓ ") + path
          + "  (%d actions, %d branches)" % (len(used), len(handled)))
    for act in dead:
        line = next((i + 1 for i, text in enumerate(src.splitlines())
                     if "data-act=" in text and act in text), 0)
        print("      %s:%d  «%s» is on a button and in no branch — that tap "
              "does nothing" % (path, line, act))
    if only_dynamic:
        print("      note: %d branch(es) whose markup builds the name at "
              "runtime: %s" % (len(only_dynamic), ", ".join(only_dynamic)))
    return dead


def main():
    targets = sys.argv[1:] or DEFAULT
    dead = []
    for path in targets:
        dead.extend(audit(path))
    if dead:
        print("\nFAILED: %d button(s) with no handler." % len(dead))
        return 1
    print("\nEvery button reaches a branch.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
