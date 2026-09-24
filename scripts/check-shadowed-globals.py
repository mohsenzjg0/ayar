#!/usr/bin/env python3
"""Find locals that shadow a global helper for a whole function.

Twice now a one-line `var` inside ONE branch of a giant delegated listener has
silently killed unrelated features in these PWAs:

  * 2026-09-07 — `var h = pwBtn.querySelector('.eye-hide')` shadowed the global
    `h()` HTML-escaper, so «💰 قیمت امروز» and the coin rate calculator threw
    «h is not a function» and did nothing at all.
  * 2026-09-08 — `var val = el.getAttribute('data-k')` in the ticket-category
    branch shadowed the global `val()` field reader, so choosing what is being
    traded in «ثبت سریع» and saving a «جنس جدید» both died the same way.

`var` is FUNCTION-scoped, so a declaration a thousand lines away in the same
listener wins over the global everywhere in it. Nothing catches this: the
syntax is valid, the exception is thrown inside a listener and swallowed, and
a tap simply goes nowhere.

This walks the inline scripts with a small scope-aware scanner and reports any
function that BOTH declares a name as a local AND calls that same name as a
function somewhere in the same scope, when the name is a real global helper.

Run: python3 scripts/check-shadowed-globals.py public/gold.html [more.html ...]
"""
import re
import sys


# ── tokenizer ─────────────────────────────────────────────────────────────
# Enough of one to know where code ISN'T: strings, template literals, comments
# and regex literals all hide braces and keywords that would derail the scan.
def strip_noncode(src):
    """Return src with every string/comment/regex body blanked to spaces.

    Positions are preserved so line numbers and offsets stay meaningful.
    """
    out = list(src)
    i, n = 0, len(src)
    # what may precede a `/` that starts a REGEX rather than a division
    prev_significant = ""
    while i < n:
        c = src[i]
        if c in "'\"`":
            quote = c
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == quote:
                    break
                if quote == "`" and src[j] == "$" and j + 1 < n and src[j + 1] == "{":
                    # a template placeholder is real code; keep it
                    depth = 1
                    out[j] = " "
                    out[j + 1] = " "
                    k = j + 2
                    while k < n and depth:
                        if src[k] == "{":
                            depth += 1
                        elif src[k] == "}":
                            depth -= 1
                        k += 1
                    j = k
                    continue
                out[j] = " "
                j += 1
            out[i] = " "
            if j < n:
                out[j] = " "
            i = j + 1
            prev_significant = "x"
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        if c == "/" and prev_significant in ("", "(", ",", "=", ":", "[", "!",
                                             "&", "|", "?", "{", "}", ";",
                                             "+", "-", "*", "~", "^", "%",
                                             "<", ">", "\n"):
            j = i + 1
            in_class = False
            ok = False
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "\n":
                    break
                if src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                elif src[j] == "/" and not in_class:
                    ok = True
                    break
                j += 1
            if ok:
                for k in range(i, j + 1):
                    out[k] = " "
                i = j + 1
                prev_significant = "x"
                continue
        if not c.isspace():
            prev_significant = c
        i += 1
    return "".join(out)


IDENT = r"[A-Za-z_$][A-Za-z0-9_$]*"
DECL_RE = re.compile(r"\b(var|let|const)\s+(" + IDENT + r")")
FUNC_RE = re.compile(r"\bfunction\b\s*(" + IDENT + r")?\s*\(")
CALL_RE = re.compile(r"(?<![.\w$])(" + IDENT + r")\s*\(")
GLOBAL_FN_RE = re.compile(r"^function\s+(" + IDENT + r")\s*\(", re.M)


class Scope:
    def __init__(self, start, kind, name, brace_depth):
        self.start = start
        self.kind = kind            # "function" | "arrow" | "program"
        self.name = name
        self.brace_depth = brace_depth
        self.end = None
        self.decls = {}             # name -> offset of first declaration


def scan(code):
    """Return the list of function scopes with the locals each declares."""
    n = len(code)
    program = Scope(0, "program", "<program>", 0)
    scopes = [program]
    stack = [program]
    depth = 0
    # a function/arrow head we have seen but whose `{` has not opened yet
    pending = None
    i = 0
    while i < n:
        c = code[i]
        if c == "{":
            depth += 1
            if pending:
                sc = Scope(i, pending[0], pending[1], depth)
                scopes.append(sc)
                stack.append(sc)
                pending = None
            i += 1
            continue
        if c == "}":
            if stack[-1].brace_depth == depth and stack[-1].kind != "program":
                stack[-1].end = i
                stack.pop()
            depth -= 1
            i += 1
            continue
        if c == "=" and code.startswith("=>", i):
            j = i + 2
            while j < n and code[j].isspace():
                j += 1
            if j < n and code[j] == "{":
                pending = ("arrow", "<arrow>")
            i += 2
            continue
        m = FUNC_RE.match(code, i)
        if m:
            # skip to the closing paren of the parameter list, then expect `{`
            j = m.end() - 1
            par = 0
            while j < n:
                if code[j] == "(":
                    par += 1
                elif code[j] == ")":
                    par -= 1
                    if par == 0:
                        break
                j += 1
            pending = ("function", m.group(1) or "<anonymous>")
            i = j + 1
            continue
        m = DECL_RE.match(code, i)
        if m:
            owner = stack[-1]
            if m.group(1) != "var":
                owner = stack[-1]          # block scope ≈ function scope here
            owner.decls.setdefault(m.group(2), i)
            i = m.end()
            continue
        i += 1
    for sc in scopes:
        if sc.end is None:
            sc.end = n
    return scopes


def inline_scripts(html):
    """(offset, source) for every inline <script> block."""
    for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                         html, re.S | re.I):
        yield m.start(1), m.group(1)


def line_of(text, off):
    return text.count("\n", 0, off) + 1


def audit(path):
    html = open(path, encoding="utf-8").read()
    findings = []
    for base, src in inline_scripts(html):
        code = strip_noncode(src)
        globals_ = set(GLOBAL_FN_RE.findall(code))
        if not globals_:
            continue
        scopes = scan(code)
        for sc in scopes:
            if sc.kind == "program":
                continue
            body = code[sc.start:sc.end]
            # calls made anywhere inside this function, including in the
            # nested functions that also see the shadow
            called = set(CALL_RE.findall(body))
            for name, off in sc.decls.items():
                if name not in globals_ or name not in called:
                    continue
                # a local FUNCTION of the same name is a deliberate override,
                # not a shadow accident; only value declarations are reported
                decl_line = line_of(src, off)
                findings.append({
                    "file": path,
                    "line": base and line_of(html, base + off) or decl_line,
                    "name": name,
                    "scope": sc.name,
                    "scope_line": line_of(html, base + sc.start),
                })
    return findings


def main():
    targets = sys.argv[1:]
    if not targets:
        print(__doc__)
        return 2
    bad = []
    for path in targets:
        found = audit(path)
        bad.extend(found)
        print(("  ✗ " if found else "  ✓ ") + path
              + (" — %d shadowed global(s)" % len(found) if found else ""))
        for f in found:
            print("      %s:%d  local «%s» shadows the global helper %s() "
                  "for all of the function opened at line %d"
                  % (f["file"], f["line"], f["name"], f["name"],
                     f["scope_line"]))
    if bad:
        print("\nFAILED: %d shadowed global helper(s)." % len(bad))
        return 1
    print("\nNo local shadows a global helper it also calls.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
