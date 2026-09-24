"""Read back what a `gold_pdf` document actually PRINTED.

Test helper, not part of the app. A receipt can be wrong in a way no assertion
about the generator would ever catch — the numbers can all be correct in the
model and come out of the page reversed, or shaped into letterforms that no
longer spell the word. So the tests go the long way round: they take the
finished PDF, walk its content stream, look every glyph id back up through the
document's own ToUnicode map, and compare the RESULT.

That map is also what makes the receipt searchable in a reader, so a test that
depends on it is a test that keeps Ctrl+F working too.
"""

import os
import re
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gold_pdf                                    # noqa: E402

_OBJ = re.compile(rb"(\d+)\s+0\s+obj\b(.*?)\bendobj", re.S)
_STREAM_HEAD = re.compile(rb"stream\r?\n")
_LENGTH = re.compile(rb"/Length\s+(\d+)")
_BFCHAR = re.compile(rb"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]+)>")
_SHOW = re.compile(
    rb"BT\s+[\d.]+\s+[\d.]+\s+[\d.]+\s+rg\s+/(\w+)\s+([\d.]+)\s+Tf\s+"
    rb"(-?[\d.]+)\s+(-?[\d.]+)\s+Td\s+<([0-9A-Fa-f]*)>\s*Tj\s+ET")


def _objects(blob):
    out = {}
    for m in _OBJ.finditer(blob):
        out[int(m.group(1))] = m.group(2)
    return out


def _stream_of(body):
    """The bytes between `stream` and `endstream`, taken by /Length.

    NOT by matching up to «endstream», which is how this used to do it and is
    a trap: compressed bytes are arbitrary, and the regex's `\\r?\\n` before
    the keyword happily eats a 0x0D that belonged to the deflate stream. The
    result was a reader that worked on almost every receipt and threw
    «incomplete or truncated stream» on whichever one happened to end in that
    byte — a draft-stamped one, as it turned out. The PDF was fine; every real
    reader uses /Length, and so does this one now.
    """
    m = _STREAM_HEAD.search(body)
    if not m:
        return None
    start = m.end()
    n = _LENGTH.search(body)
    if n:
        raw = body[start:start + int(n.group(1))]
    else:
        raw = body[start:body.find(b"endstream", start)].rstrip(b"\r\n")
    if b"/FlateDecode" in body:
        return zlib.decompress(raw)
    return raw


def _fonts(objs):
    """Resource name (F1/F2) → {glyph id: the characters it stands for}."""
    fonts = {}
    for body in objs.values():
        if b"/Subtype /Type0" not in body:
            continue
        name = re.search(rb"/BaseFont\s*/(\w+)", body)
        tou = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", body)
        if not (name and tou):
            continue
        cmap = _stream_of(objs.get(int(tou.group(1)), b"")) or b""
        table = {}
        for gid, dst in _BFCHAR.findall(cmap):
            hexes = dst.decode("ascii")
            table[int(gid, 16)] = "".join(
                chr(int(hexes[i:i + 4], 16)) for i in range(0, len(hexes), 4))
        fonts[name.group(1).decode("ascii")] = table
    return fonts


def runs(pdf_bytes):
    """Every text run the document draws, as `(page, x, y, size, text)`.

    `text` is in LOGICAL order — the glyphs come off the page left to right,
    and the ToUnicode map turns each back into the character it came from, so
    a right-to-left run reads back reversed. It is un-reversed here, because a
    test that had to assert against reversed Persian would be a test nobody
    could read.
    """
    objs = _objects(pdf_bytes)
    fonts = _fonts(objs)
    pages = []
    for num in sorted(objs):
        body = objs[num]
        if b"/Type /Page" not in body or b"/Type /Pages" in body:
            continue
        ref = re.search(rb"/Contents\s+(\d+)\s+0\s+R", body)
        if ref:
            pages.append(_stream_of(objs.get(int(ref.group(1)), b"")) or b"")

    out = []
    for pno, content in enumerate(pages, start=1):
        for m in _SHOW.finditer(content):
            name = m.group(1).decode("ascii")
            table = fonts.get(name, {})
            hexes = m.group(5).decode("ascii")
            glyphs = [table.get(int(hexes[i:i + 4], 16), "�")
                      for i in range(0, len(hexes), 4)]
            out.append((pno, float(m.group(3)), float(m.group(4)),
                        float(m.group(2)), _logical(glyphs)))
    return out


def _logical(glyphs):
    """Undo the visual reordering, so a Persian run reads as Persian again.

    Not a bidi implementation in reverse — it does not need to be. A drawn run
    is one line, and reversing it puts right-to-left text the right way round;
    the digit groups inside it are then reversed back, which is enough to
    compare against a source string.

    Two things it must NOT do, both of which it did at first and both of which
    looked like bugs in the receipt rather than in this reader:
      * reverse a run that was drawn left-to-right in the first place. Persian
        digits sit inside the Arabic block, so «is there an Arabic character
        in here» says yes to a pure number. The question is whether there is a
        strong right-to-left LETTER.
      * reverse the two characters INSIDE a ligature. لا is one glyph standing
        for two letters, so the list of glyphs is what gets reversed — never
        the string they flatten into, which would spell it «ال».
    """
    flat = "".join(glyphs)
    if gold_pdf._has_strong_rtl(flat) is not True:
        return flat
    flipped = glyphs[::-1]
    out, i = [], 0
    while i < len(flipped):
        if _isnum(flipped[i]):
            j = i
            while j < len(flipped) and _isnum(flipped[j]):
                j += 1
            out.extend(flipped[i:j][::-1])
            i = j
        else:
            out.append(flipped[i])
            i += 1
    return "".join(out)


def _isnum(g):
    return len(g) == 1 and (g.isdigit() or g in "٬٫,.:/-")


def text(pdf_bytes, page=None):
    """Everything printed, joined — for a plain «does this word appear» check."""
    return "\n".join(r[4] for r in runs(pdf_bytes)
                     if page is None or r[0] == page)
