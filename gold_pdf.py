"""A Persian-capable PDF writer with no dependencies at all.

Part of the «عیار» module (docs/GOLD-SHOP-REMOVAL.md) — see `gold_receipt.py`
for the receipt this draws and `gold_shop.py` for the ledger it draws from.

Why hand-rolled. A receipt a shopkeeper hands to a customer has to be right in
three ways at once, and every off-the-shelf answer here fails at least one:

  * the letters must JOIN. Persian is a cursive script; «مشتری» printed as six
    isolated letterforms is not a spelling mistake, it is unreadable. Nothing
    in the standard library shapes Arabic script, and neither reportlab nor
    fpdf does it without `arabic-reshaper` + `python-bidi` bolted on.
  * the NUMBERS must survive. A right-to-left line with a price in it is a
    bidirectional line, and getting that wrong does not look wrong — it looks
    like a different, plausible number. «۱۰ دلار» printed as «دلار ۱۰» is a
    cosmetic bug; ۱٬۲۰۰ printed as ۰۰۲٬۱ is a financial one.
  * it must not add a dependency. This whole module is temporary and has to
    come out cleanly; a receipt feature that puts reportlab in the image
    leaves reportlab in the image.

So: the TrueType font is parsed and subset here, the script is shaped here,
the bidirectional reordering is done here, and the PDF is assembled here.
Four things, each small, and together about the size of one wrapper around a
library that would still need the first two.

The font is Sahel (SIL OFL), vendored in `gold-fonts/`.
"""

import os
import struct
import zlib

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gold-fonts")
REGULAR = os.path.join(FONT_DIR, "Sahel.ttf")
BOLD = os.path.join(FONT_DIR, "Sahel-Bold.ttf")


# ══ TrueType ════════════════════════════════════════════════════════════════

class TrueType(object):
    """Just enough of a .ttf to measure text and to re-emit a subset of it.

    Six tables are read and none are interpreted beyond what a PDF needs:
    where a glyph is (`loca`), what it looks like (`glyf`), how wide it is
    (`hmtx`), which glyph a character means (`cmap`), and the two headers that
    say how big an em is and how many glyphs there are.
    """

    def __init__(self, path):
        with open(path, "rb") as fh:
            self.data = fh.read()
        d = self.data
        count = struct.unpack(">H", d[4:6])[0]
        self.tables = {}
        for i in range(count):
            o = 12 + 16 * i
            tag = d[o:o + 4].decode("latin-1")
            _, off, length = struct.unpack(">III", d[o + 4:o + 16])
            self.tables[tag] = (off, length)

        head = self.tables["head"][0]
        self.upem = struct.unpack(">H", d[head + 18:head + 20])[0]
        self.bbox = struct.unpack(">hhhh", d[head + 36:head + 44])
        self.index_to_loc = struct.unpack(">h", d[head + 50:head + 52])[0]

        hhea = self.tables["hhea"][0]
        self.ascent, self.descent = struct.unpack(">hh", d[hhea + 4:hhea + 8])
        self.num_hmetrics = struct.unpack(">H", d[hhea + 34:hhea + 36])[0]

        maxp = self.tables["maxp"][0]
        self.num_glyphs = struct.unpack(">H", d[maxp + 4:maxp + 6])[0]

        self._loca = self._read_loca()
        self.cmap = self._read_cmap()
        self._adv = {}

    # ── the three tables that need real parsing ──────────────────────────

    def _read_loca(self):
        off, _ = self.tables["loca"]
        n = self.num_glyphs + 1
        if self.index_to_loc:
            return list(struct.unpack(">%dI" % n, self.data[off:off + 4 * n]))
        raw = struct.unpack(">%dH" % n, self.data[off:off + 2 * n])
        return [v * 2 for v in raw]

    def _read_cmap(self):
        """Unicode → glyph id, from whichever format-4 subtable is Unicode.

        Format 4 is the only one this font (and every other sane Persian font)
        uses for the BMP, and the BMP is the whole of what a receipt needs —
        Arabic, its presentation forms, Latin and punctuation all live there.
        """
        d = self.data
        base, _ = self.tables["cmap"]
        n = struct.unpack(">H", d[base + 2:base + 4])[0]
        chosen = None
        for i in range(n):
            pid, eid, sub = struct.unpack(">HHI", d[base + 4 + 8 * i:base + 12 + 8 * i])
            if (pid, eid) in ((3, 1), (0, 3), (0, 4), (3, 10), (0, 6)):
                fmt = struct.unpack(">H", d[base + sub:base + sub + 2])[0]
                if fmt == 4:
                    chosen = base + sub
                    if (pid, eid) == (3, 1):
                        break
        if chosen is None:
            raise ValueError("font has no usable Unicode cmap")

        seg2 = struct.unpack(">H", d[chosen + 6:chosen + 8])[0]
        seg = seg2 // 2
        p = chosen + 14
        ends = struct.unpack(">%dH" % seg, d[p:p + seg2])
        p += seg2 + 2
        starts = struct.unpack(">%dH" % seg, d[p:p + seg2])
        dp = p + seg2
        deltas = struct.unpack(">%dh" % seg, d[dp:dp + seg2])
        rp = dp + seg2
        ranges = struct.unpack(">%dH" % seg, d[rp:rp + seg2])

        out = {}
        for i in range(seg):
            if starts[i] > ends[i]:
                continue
            for c in range(starts[i], min(ends[i], 0xFFFF) + 1):
                if c == 0xFFFF:
                    continue
                if ranges[i] == 0:
                    g = (c + deltas[i]) & 0xFFFF
                else:
                    gp = rp + 2 * i + ranges[i] + 2 * (c - starts[i])
                    if gp + 2 > len(d):
                        continue
                    g = struct.unpack(">H", d[gp:gp + 2])[0]
                    if g:
                        g = (g + deltas[i]) & 0xFFFF
                if g:
                    out[c] = g
        return out

    def advance(self, gid):
        """Glyph width in 1/1000 em — the unit PDF measures text in."""
        if gid in self._adv:
            return self._adv[gid]
        off, _ = self.tables["hmtx"]
        i = min(gid, self.num_hmetrics - 1)
        aw = struct.unpack(">H", self.data[off + 4 * i:off + 4 * i + 2])[0]
        val = aw * 1000.0 / self.upem
        self._adv[gid] = val
        return val

    def gid(self, cp):
        return self.cmap.get(cp, 0)

    # ── subsetting ───────────────────────────────────────────────────────

    def _components(self, gid, seen):
        """Composite glyphs point at other glyphs; those have to come too.

        «آ» is an alef with a maddah drawn on top of it, stored as two
        references rather than one outline. Subset the alef and forget the
        reference and the receipt prints a letter with a piece missing — but
        only for that one letter, in that one font, which is exactly the kind
        of bug that ships.
        """
        if gid in seen or gid + 1 >= len(self._loca):
            return
        seen.add(gid)
        start, end = self._loca[gid], self._loca[gid + 1]
        if end - start < 10:
            return
        goff = self.tables["glyf"][0] + start
        ncont = struct.unpack(">h", self.data[goff:goff + 2])[0]
        if ncont >= 0:
            return
        p = goff + 10
        while True:
            flags, sub = struct.unpack(">HH", self.data[p:p + 4])
            p += 4
            self._components(sub, seen)
            p += 4 if (flags & 1) else 2          # ARG_1_AND_2_ARE_WORDS
            if flags & 8:                          # WE_HAVE_A_SCALE
                p += 2
            elif flags & 0x40:                     # X_AND_Y_SCALE
                p += 4
            elif flags & 0x80:                     # TWO_BY_TWO
                p += 8
            if not (flags & 0x20):                 # MORE_COMPONENTS
                break

    def subset(self, gids):
        """A font with only the glyphs this document actually prints.

        Glyph ids are deliberately NOT renumbered. Keeping them means the
        content stream, the /W array and the ToUnicode map all keep talking
        about the same numbers as the original font, so there is no mapping to
        get wrong; the cost is a `loca` table with a run of zero-length entries
        in it, which is four bytes per unused glyph and compresses to nothing.
        """
        keep = set([0])
        for g in gids:
            self._components(g, keep)

        glyf_off = self.tables["glyf"][0]
        parts, loca, cursor = [], [], 0
        for g in range(self.num_glyphs):
            loca.append(cursor)
            if g in keep:
                start, end = self._loca[g], self._loca[g + 1]
                blob = self.data[glyf_off + start:glyf_off + end]
                if len(blob) % 4:
                    blob += b"\0" * (4 - len(blob) % 4)
                parts.append(blob)
                cursor += len(blob)
        loca.append(cursor)

        out = {
            "glyf": b"".join(parts),
            "loca": struct.pack(">%dI" % len(loca), *loca),
            "head": self._head_long_loca(),
            "hhea": self._slice("hhea"),
            "maxp": self._slice("maxp"),
            "hmtx": self._slice("hmtx"),
            "cmap": self._slice("cmap"),
        }
        for opt in ("cvt ", "fpgm", "prep"):
            if opt in self.tables:
                out[opt] = self._slice(opt)
        return _build_sfnt(out)

    def _slice(self, tag):
        off, length = self.tables[tag]
        return self.data[off:off + length]

    def _head_long_loca(self):
        """`loca` is re-emitted in long format, so `head` has to say so."""
        head = bytearray(self._slice("head"))
        struct.pack_into(">h", head, 50, 1)
        struct.pack_into(">I", head, 8, 0)        # checkSumAdjustment
        return bytes(head)


def _checksum(blob):
    if len(blob) % 4:
        blob += b"\0" * (4 - len(blob) % 4)
    total = 0
    for i in range(0, len(blob), 4):
        total += struct.unpack(">I", blob[i:i + 4])[0]
    return total & 0xFFFFFFFF


def _build_sfnt(tables):
    tags = sorted(tables)
    n = len(tags)
    search = 1
    entry = 0
    while search * 2 <= n:
        search *= 2
        entry += 1
    header = struct.pack(">IHHHH", 0x00010000, n, search * 16, entry,
                         n * 16 - search * 16)
    offset = 12 + 16 * n
    dirent, body = [], []
    for tag in tags:
        blob = tables[tag]
        dirent.append(struct.pack(">4sIII", tag.encode("latin-1"),
                                  _checksum(blob), offset, len(blob)))
        pad = (4 - len(blob) % 4) % 4
        body.append(blob + b"\0" * pad)
        offset += len(blob) + pad
    return header + b"".join(dirent) + b"".join(body)


# ══ shaping ═════════════════════════════════════════════════════════════════
#
# Arabic script is cursive: every letter has up to four shapes depending on
# what it is standing next to. Unicode keeps those shapes in the Arabic
# Presentation Forms blocks, and Sahel maps all of them in its cmap — so
# picking the right shape is a table lookup, and no OpenType feature
# processing is needed to make a receipt read like Persian.
#
# Columns are (isolated, final, initial, medial). A zero means the letter has
# no such shape, which for the right-joining letters — ا د ذ ر ز ژ و — is not
# an omission: they never connect to the letter on their left, which is why
# «رود» has a visible gap in the middle of it and «مدرسه» does not.

_FORMS = {
    0x0621: (0xFE80, 0, 0, 0),
    0x0622: (0xFE81, 0xFE82, 0, 0),
    0x0623: (0xFE83, 0xFE84, 0, 0),
    0x0624: (0xFE85, 0xFE86, 0, 0),
    0x0625: (0xFE87, 0xFE88, 0, 0),
    0x0626: (0xFE89, 0xFE8A, 0xFE8B, 0xFE8C),
    0x0627: (0xFE8D, 0xFE8E, 0, 0),
    0x0628: (0xFE8F, 0xFE90, 0xFE91, 0xFE92),
    0x0629: (0xFE93, 0xFE94, 0, 0),
    0x062A: (0xFE95, 0xFE96, 0xFE97, 0xFE98),
    0x062B: (0xFE99, 0xFE9A, 0xFE9B, 0xFE9C),
    0x062C: (0xFE9D, 0xFE9E, 0xFE9F, 0xFEA0),
    0x062D: (0xFEA1, 0xFEA2, 0xFEA3, 0xFEA4),
    0x062E: (0xFEA5, 0xFEA6, 0xFEA7, 0xFEA8),
    0x062F: (0xFEA9, 0xFEAA, 0, 0),
    0x0630: (0xFEAB, 0xFEAC, 0, 0),
    0x0631: (0xFEAD, 0xFEAE, 0, 0),
    0x0632: (0xFEAF, 0xFEB0, 0, 0),
    0x0633: (0xFEB1, 0xFEB2, 0xFEB3, 0xFEB4),
    0x0634: (0xFEB5, 0xFEB6, 0xFEB7, 0xFEB8),
    0x0635: (0xFEB9, 0xFEBA, 0xFEBB, 0xFEBC),
    0x0636: (0xFEBD, 0xFEBE, 0xFEBF, 0xFEC0),
    0x0637: (0xFEC1, 0xFEC2, 0xFEC3, 0xFEC4),
    0x0638: (0xFEC5, 0xFEC6, 0xFEC7, 0xFEC8),
    0x0639: (0xFEC9, 0xFECA, 0xFECB, 0xFECC),
    0x063A: (0xFECD, 0xFECE, 0xFECF, 0xFED0),
    0x0641: (0xFED1, 0xFED2, 0xFED3, 0xFED4),
    0x0642: (0xFED5, 0xFED6, 0xFED7, 0xFED8),
    0x0643: (0xFED9, 0xFEDA, 0xFEDB, 0xFEDC),
    0x0644: (0xFEDD, 0xFEDE, 0xFEDF, 0xFEE0),
    0x0645: (0xFEE1, 0xFEE2, 0xFEE3, 0xFEE4),
    0x0646: (0xFEE5, 0xFEE6, 0xFEE7, 0xFEE8),
    0x0647: (0xFEE9, 0xFEEA, 0xFEEB, 0xFEEC),
    0x0648: (0xFEED, 0xFEEE, 0, 0),
    0x0649: (0xFEEF, 0xFEF0, 0, 0),
    0x064A: (0xFEF1, 0xFEF2, 0xFEF3, 0xFEF4),
    0x0671: (0xFB50, 0xFB51, 0, 0),
    0x0679: (0xFB66, 0xFB67, 0xFB68, 0xFB69),
    0x067E: (0xFB56, 0xFB57, 0xFB58, 0xFB59),      # پ
    0x0686: (0xFB7A, 0xFB7B, 0xFB7C, 0xFB7D),      # چ
    0x0688: (0xFB88, 0xFB89, 0, 0),
    0x0698: (0xFB8A, 0xFB8B, 0, 0),                # ژ
    0x06A9: (0xFB8E, 0xFB8F, 0xFB90, 0xFB91),      # ک
    0x06AF: (0xFB92, 0xFB93, 0xFB94, 0xFB95),      # گ
    0x06BA: (0xFB9E, 0xFB9F, 0, 0),
    0x06BE: (0xFBAA, 0xFBAB, 0xFBAC, 0xFBAD),
    0x06C0: (0xFBA4, 0xFBA5, 0, 0),
    0x06C1: (0xFBA6, 0xFBA7, 0xFBA8, 0xFBA9),
    0x06CC: (0xFBFC, 0xFBFD, 0xFBFE, 0xFBFF),      # ی
    0x06D2: (0xFBAE, 0xFBAF, 0, 0),
    0x06D3: (0xFBB0, 0xFBB1, 0, 0),
}

# لام + الف is a single glyph, not two — «لا» written as two letters is the
# one shaping mistake a Persian reader notices instantly.
_LAM_ALEF = {
    0x0622: (0xFEF5, 0xFEF6),
    0x0623: (0xFEF7, 0xFEF8),
    0x0625: (0xFEF9, 0xFEFA),
    0x0627: (0xFEFB, 0xFEFC),
}

_ZWNJ, _ZWJ = 0x200C, 0x200D


def _transparent(cp):
    """Combining marks sit ON a letter and are invisible to the joining rules."""
    return (0x064B <= cp <= 0x065F or cp == 0x0670
            or 0x06D6 <= cp <= 0x06ED or 0x0610 <= cp <= 0x061A
            or 0x0300 <= cp <= 0x036F or cp == 0xFE00)


def _joining(cp):
    """'D' both sides, 'R' right side only, 'C' a joiner, 'U' neither."""
    if cp == _ZWJ:
        return "C"
    if cp in _FORMS:
        return "D" if _FORMS[cp][2] else "R"
    return "U"


def shape(text):
    """Persian in, glyph-shaped codepoints out.

    Returns `[(codepoint, [source codepoints], logical_index), ...]` in logical
    order. The source list is what the character MEANT rather than what is
    drawn, and it is carried all the way into the PDF's ToUnicode map so that
    selecting a line of the receipt and copying it yields ordinary Persian
    instead of a string of presentation forms nothing can search for.

    Zero-width joiners are consumed here: they exist only to steer the choice
    of shape, and once the shape is chosen they have no glyph to contribute.
    """
    cps = [ord(c) for c in text]
    out = []
    i = 0
    n = len(cps)

    def prev_real(k):
        k -= 1
        while k >= 0 and _transparent(cps[k]):
            k -= 1
        return cps[k] if k >= 0 else None

    def next_real(k):
        k += 1
        while k < n and _transparent(cps[k]):
            k += 1
        return cps[k] if k < n else None

    while i < n:
        cp = cps[i]
        if cp in (_ZWNJ, _ZWJ):
            i += 1
            continue

        # لا, before the lam is asked what shape it would have taken alone.
        if cp == 0x0644 and next_real(i) in _LAM_ALEF:
            j = i + 1
            while j < n and _transparent(cps[j]):
                j += 1
            back = prev_real(i)
            linked = back is not None and _joining(back) in ("D", "C")
            iso, fin = _LAM_ALEF[cps[j]]
            out.append((fin if linked else iso, [0x0644, cps[j]], i))
            i = j + 1
            continue

        jt = _joining(cp)
        if jt in ("D", "R"):
            back, fwd = prev_real(i), next_real(i)
            joins_back = back is not None and _joining(back) in ("D", "C")
            joins_fwd = (jt == "D" and fwd is not None
                         and (_joining(fwd) in ("D", "R", "C")))
            iso, fin, ini, med = _FORMS[cp]
            if joins_back and joins_fwd:
                form = med or fin or iso
            elif joins_back:
                form = fin or iso
            elif joins_fwd:
                form = ini or iso
            else:
                form = iso
            out.append((form or cp, [cp], i))
        else:
            out.append((cp, [cp], i))
        i += 1
    return out


# ══ bidirectional reordering ════════════════════════════════════════════════
#
# UAX #9, reduced to the rules a receipt exercises: no explicit embedding
# controls (nothing here emits them), no paragraph splitting (every string is
# one line by construction). What is left — W1-W7, N1-N2, I1-I2, L2, L4 — is
# the part that decides whether a price inside a Persian sentence comes out
# forwards or backwards, and it is not optional.

_MIRROR = {0x0028: 0x0029, 0x0029: 0x0028, 0x005B: 0x005D, 0x005D: 0x005B,
           0x007B: 0x007D, 0x007D: 0x007B, 0x003C: 0x003E, 0x003E: 0x003C,
           0x00AB: 0x00BB, 0x00BB: 0x00AB, 0x2039: 0x203A, 0x203A: 0x2039}


def _bidi_class(cp):
    if 0x0041 <= cp <= 0x005A or 0x0061 <= cp <= 0x007A:
        return "L"
    if cp == 0x200E:
        return "L"
    if cp == 0x200F or 0x0590 <= cp <= 0x05FF or 0xFB1D <= cp <= 0xFB4F:
        return "R"
    if 0x0030 <= cp <= 0x0039 or 0x06F0 <= cp <= 0x06F9:
        # The Persian digits really are «European» to this algorithm: they run
        # left to right inside a right-to-left line, which is why ۱٬۲۰۰ reads
        # the same way on a Persian receipt as 1,200 does on an English one.
        return "EN"
    if 0x0660 <= cp <= 0x0669 or cp in (0x066B, 0x066C) or 0x0600 <= cp <= 0x0605:
        return "AN"
    if _transparent(cp):
        return "NSM"
    if cp in (_ZWNJ, _ZWJ, 0x200B, 0x00AD, 0xFEFF):
        return "BN"
    if (0x0620 <= cp <= 0x064A or 0x066D <= cp <= 0x066F or 0x0671 <= cp <= 0x06D5
            or cp in (0x06E5, 0x06E6, 0x06EE, 0x06EF, 0x061B, 0x061F, 0x06D4)
            or 0x06FA <= cp <= 0x06FF or 0xFB50 <= cp <= 0xFDFF
            or 0xFE70 <= cp <= 0xFEFF):
        return "AL"
    if cp in (0x002B, 0x002D, 0x2212, 0x00B1):
        return "ES"
    if cp in (0x0023, 0x0024, 0x0025, 0x00B0, 0x066A, 0x2030, 0x00A2, 0x00A3,
              0x00A5, 0xFDFC):
        return "ET"
    if cp in (0x002C, 0x002E, 0x003A, 0x002F, 0x00A0, 0x060C, 0x202F, 0x2044):
        return "CS"
    if cp in (0x0009, 0x000B, 0x001F):
        return "S"
    if cp in (0x000A, 0x000D, 0x001C, 0x001D, 0x001E, 0x0085, 0x2029):
        return "B"
    if cp == 0x0020 or cp == 0x000C or 0x2000 <= cp <= 0x200A or cp in (0x3000, 0x1680):
        return "WS"
    if 0x0080 <= cp <= 0x02FF or 0x0370 <= cp <= 0x058F or cp > 0x2100:
        return "L"
    return "ON"


def _levels(cps, base_rtl):
    """The embedding level of every character — even is LTR, odd is RTL."""
    n = len(cps)
    if not n:
        return []
    base = 1 if base_rtl else 0
    cls = [_bidi_class(c) for c in cps]

    # W1 — a combining mark takes the type of what it sits on.
    for i in range(n):
        if cls[i] == "NSM":
            cls[i] = cls[i - 1] if i else ("R" if base_rtl else "L")
    # BN is removed from the algorithm (X9); giving it its neighbour's type is
    # the same thing for our purposes and keeps the indices lined up.
    for i in range(n):
        if cls[i] == "BN":
            cls[i] = cls[i - 1] if i else "ON"

    # W2 — a digit that follows an Arabic letter is an Arabic number.
    strong = "R" if base_rtl else "L"
    for i in range(n):
        if cls[i] in ("L", "R", "AL"):
            strong = cls[i]
        elif cls[i] == "EN" and strong == "AL":
            cls[i] = "AN"
    # W3 — Arabic letters are simply right-to-left from here on.
    for i in range(n):
        if cls[i] == "AL":
            cls[i] = "R"
    # W4 — one separator BETWEEN two numbers joins them: the dot in ۱۲.۵.
    for i in range(1, n - 1):
        if cls[i] == "ES" and cls[i - 1] == "EN" and cls[i + 1] == "EN":
            cls[i] = "EN"
        elif cls[i] == "CS" and cls[i - 1] == cls[i + 1] and cls[i - 1] in ("EN", "AN"):
            cls[i] = cls[i - 1]
    # W5 — a run of terminators next to a number is part of the number: ٪۲۰.
    i = 0
    while i < n:
        if cls[i] == "ET":
            j = i
            while j < n and cls[j] == "ET":
                j += 1
            before = cls[i - 1] if i else None
            after = cls[j] if j < n else None
            if before == "EN" or after == "EN":
                for k in range(i, j):
                    cls[k] = "EN"
            i = j
        else:
            i += 1
    # W6 — whatever separators are left are just neutral.
    for i in range(n):
        if cls[i] in ("ES", "ET", "CS"):
            cls[i] = "ON"
    # W7 — a digit in a Latin context is Latin.
    strong = "R" if base_rtl else "L"
    for i in range(n):
        if cls[i] in ("L", "R"):
            strong = cls[i]
        elif cls[i] == "EN" and strong == "L":
            cls[i] = "L"

    # N1/N2 — neutrals take the surrounding direction if both sides agree,
    # and the paragraph's direction if they do not.
    def as_dir(c):
        return "R" if c in ("R", "EN", "AN") else ("L" if c == "L" else None)

    i = 0
    while i < n:
        if cls[i] in ("B", "S", "WS", "ON"):
            j = i
            while j < n and cls[j] in ("B", "S", "WS", "ON"):
                j += 1
            before = as_dir(cls[i - 1]) if i else ("R" if base_rtl else "L")
            after = as_dir(cls[j]) if j < n else ("R" if base_rtl else "L")
            fill = before if before == after and before else ("R" if base_rtl else "L")
            for k in range(i, j):
                cls[k] = fill
            i = j
        else:
            i += 1

    # I1/I2 — turn types into levels.
    lv = []
    for c in cls:
        if base % 2 == 0:
            lv.append(base + (1 if c == "R" else (2 if c in ("AN", "EN") else 0)))
        else:
            lv.append(base + (1 if c in ("L", "AN", "EN") else 0))
    return lv


def _reorder(items, levels, base_rtl):
    """L2 — reverse each level's runs, deepest first."""
    order = list(range(len(items)))
    if not order:
        return order
    highest = max(levels)
    lowest_odd = min([l for l in levels if l % 2] or [highest + 1])
    for level in range(highest, lowest_odd - 1, -1):
        i = 0
        while i < len(order):
            if levels[order[i]] >= level:
                j = i
                while j < len(order) and levels[order[j]] >= level:
                    j += 1
                order[i:j] = order[i:j][::-1]
                i = j
            else:
                i += 1
    return order


def _has_strong_rtl(text):
    for ch in text:
        c = _bidi_class(ord(ch))
        if c in ("R", "AL"):
            return True
        if c == "L":
            return False
    return None


def layout(text, rtl=None):
    """One string → the codepoints to draw, left to right, already shaped.

    `rtl` forces the base direction; left alone it is taken from the first
    strong character, defaulting to right-to-left because everything on this
    receipt is Persian unless it happens not to be.
    """
    if not text:
        return []
    if rtl is None:
        found = _has_strong_rtl(text)
        rtl = True if found is None else found
    shaped = shape(text)
    if not shaped:
        return []
    levels_all = _levels([ord(c) for c in text], rtl)
    levels = [levels_all[idx] for (_, _, idx) in shaped]
    order = _reorder(shaped, levels, rtl)
    out = []
    for k in order:
        cp, src, _ = shaped[k]
        if levels[k] % 2 and cp in _MIRROR:
            # L4 — a bracket in a right-to-left run points the other way.
            cp = _MIRROR[cp]
        out.append((cp, src))
    return out


# ══ the PDF itself ══════════════════════════════════════════════════════════

class _Font(object):
    def __init__(self, name, path):
        self.name = name
        self.ttf = TrueType(path)
        self.used = {}                 # gid → tuple of source codepoints

    def run(self, text, rtl=None):
        """Shaped, reordered, and turned into (hex glyph string, width/1000)."""
        hexes, width = [], 0.0
        for cp, src in layout(text, rtl):
            gid = self.ttf.gid(cp)
            if not gid:
                gid = self.ttf.gid(0xFFFD) or self.ttf.gid(0x003F)
                if not gid:
                    continue
            self.used.setdefault(gid, tuple(src))
            hexes.append("%04X" % gid)
            width += self.ttf.advance(gid)
        return "".join(hexes), width / 1000.0

    def width(self, text, size, rtl=None):
        return self.run(text, rtl)[1] * size


class Page(object):
    """A drawing surface. Origin is bottom-left; sizes are PDF points."""

    def __init__(self, doc, width, height):
        self.doc = doc
        self.w = width
        self.h = height
        self.ops = []

    # ── vectors ──────────────────────────────────────────────────────────

    def rect(self, x, y, w, h, color=None, radius=0, border=None, bw=0.7):
        if color:
            self.ops.append("%s rg" % _rgb(color))
        if border:
            self.ops.append("%s RG" % _rgb(border))
            self.ops.append("%.2f w" % bw)
        self._path(x, y, w, h, radius)
        if color and border:
            self.ops.append("B")
        elif color:
            self.ops.append("f")
        elif border:
            self.ops.append("S")
        return self

    def _path(self, x, y, w, h, r):
        if r <= 0:
            self.ops.append("%.2f %.2f %.2f %.2f re" % (x, y, w, h))
            return
        r = min(r, w / 2.0, h / 2.0)
        k = r * 0.5523
        self.ops.append("%.2f %.2f m" % (x + r, y))
        self.ops.append("%.2f %.2f l" % (x + w - r, y))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (x + w - r + k, y, x + w, y + r - k, x + w, y + r))
        self.ops.append("%.2f %.2f l" % (x + w, y + h - r))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (x + w, y + h - r + k, x + w - r + k, y + h,
                           x + w - r, y + h))
        self.ops.append("%.2f %.2f l" % (x + r, y + h))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (x + r - k, y + h, x, y + h - r + k, x, y + h - r))
        self.ops.append("%.2f %.2f l" % (x, y + r))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (x, y + r - k, x + r - k, y, x + r, y))
        self.ops.append("h")

    def line(self, x1, y1, x2, y2, color=(0.8, 0.8, 0.8), w=0.7, dash=None):
        self.ops.append("q")
        self.ops.append("%s RG" % _rgb(color))
        self.ops.append("%.2f w" % w)
        if dash:
            self.ops.append("[%s] 0 d" % " ".join("%.1f" % d for d in dash))
        self.ops.append("%.2f %.2f m %.2f %.2f l S" % (x1, y1, x2, y2))
        self.ops.append("Q")
        return self

    def circle(self, cx, cy, r, color=None, border=None, bw=0.7):
        k = r * 0.5523
        if color:
            self.ops.append("%s rg" % _rgb(color))
        if border:
            self.ops.append("%s RG" % _rgb(border))
            self.ops.append("%.2f w" % bw)
        self.ops.append("%.2f %.2f m" % (cx + r, cy))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (cx + r, cy + k, cx + k, cy + r, cx, cy + r))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (cx - k, cy + r, cx - r, cy + k, cx - r, cy))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (cx - r, cy - k, cx - k, cy - r, cx, cy - r))
        self.ops.append("%.2f %.2f %.2f %.2f %.2f %.2f c"
                        % (cx + k, cy - r, cx + r, cy - k, cx + r, cy))
        self.ops.append("h")
        self.ops.append("B" if (color and border) else ("f" if color else "S"))
        return self

    def image(self, img_key, x, y, w, h):
        """Draw an image registered in doc._images at (x, y) with size (w, h)."""
        img = self.doc.image(img_key)
        self.ops.append("q")
        self.ops.append("%.2f 0 0 %.2f %.2f %.2f cm" % (w, h, x, y))
        self.ops.append("/%s Do" % img.name)
        self.ops.append("Q")
        return self

    # ── text ─────────────────────────────────────────────────────────────

    def text(self, s, x, y, size=10, font="R", color=(0, 0, 0),
             align="right", rtl=None, max_width=None):
        """Draw one line, anchored at `x` by `align`. Returns its width.

        `align='right'` is the default because this is a right-to-left
        document: a Persian column is laid out from its right edge inwards,
        and passing the left edge of every cell would mean every caller doing
        the same subtraction.
        """
        f = self.doc.font(font)
        if max_width:
            s = self._ellipsize(f, s, size, max_width, rtl)
        glyphs, w = f.run(s, rtl)
        w *= size
        if not glyphs:
            return 0.0
        if align == "right":
            tx = x - w
        elif align == "center":
            tx = x - w / 2.0
        else:
            tx = x
        self.ops.append("BT %s rg /%s %.2f Tf %.2f %.2f Td <%s> Tj ET"
                        % (_rgb(color), f.name, size, tx, y, glyphs))
        return w

    def _ellipsize(self, f, s, size, max_width, rtl):
        if f.width(s, size, rtl) <= max_width:
            return s
        cut = s
        while cut and f.width(cut + "…", size, rtl) > max_width:
            cut = cut[:-1]
        return (cut + "…") if cut else ""

    def wrap_lines(self, s, width, size=10, font="R", rtl=None,
                   max_lines=None):
        """Greedy word wrap, as a list of lines — the measurement half of
        `wrap`, so a caller can ask how tall a block will be BEFORE deciding
        where to put it. Both halves must agree, so there is one algorithm.
        """
        f = self.doc.font(font)
        lines, cur = [], ""
        for word in str(s).split():
            trial = (cur + " " + word).strip()
            if cur and f.width(trial, size, rtl) > width:
                lines.append(cur)
                cur = word
            else:
                cur = trial
        if cur:
            lines.append(cur)
        if max_lines and len(lines) > max_lines:
            lines = lines[:max_lines]
            # Say that something was dropped — a last line that happens to FIT
            # gets no ellipsis from `_ellipsize`, so a cut paragraph ended on a
            # comma and read as a complete one. Make room for the «…» by
            # dropping whole WORDS: chopping characters cut «۸۶٬۶۳۶٬۰۰۰» to
            # «۸۶٬۶۳۶٬۰۰…», which is a number that looks like a number and is
            # not one.
            last = lines[-1].split()
            while last and f.width(" ".join(last) + " …", size, rtl) > width:
                last.pop()
            lines[-1] = (" ".join(last) + " …") if last else "…"
        return lines

    def wrap(self, s, x, y, width, size=10, font="R", color=(0, 0, 0),
             leading=None, align="right", rtl=None, max_lines=None):
        """Greedy word wrap. Returns the y of the line below the last one."""
        leading = leading or size * 1.65
        for line in self.wrap_lines(s, width, size, font, rtl, max_lines):
            self.text(line, x, y, size, font, color, align, rtl, width)
            y -= leading
        return y


def _rgb(c):
    return "%.3f %.3f %.3f" % (c[0], c[1], c[2])


class _Image(object):
    """An embedded raster image."""

    def __init__(self, name, w, h, rgb, alpha=None):
        self.name = name
        self.w = w
        self.h = h
        self.rgb = rgb
        self.alpha = alpha


def _load_image(path_or_bytes):
    """Load a PNG image and return (w, h, rgb_bytes, alpha_bytes_or_None)."""
    if isinstance(path_or_bytes, (str, bytes, os.PathLike)) and not isinstance(path_or_bytes, (bytes, bytearray)):
        with open(str(path_or_bytes), "rb") as f:
            raw = f.read()
    else:
        raw = bytes(path_or_bytes)

    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Unsupported image format (PNG required)")

    pos, idat, hdr = 8, bytearray(), None
    while pos < len(raw):
        (length,) = struct.unpack(">I", raw[pos:pos + 4])
        tag = raw[pos + 4:pos + 8]
        body = raw[pos + 8:pos + 8 + length]
        if tag == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body)
        elif tag == b"IDAT":
            idat += body
        elif tag == b"IEND":
            break
        pos += 12 + length
    if not hdr:
        raise ValueError("Invalid PNG: missing IHDR")
    w, h, depth, colour, _, _, interlace = hdr
    if depth != 8 or interlace or colour not in (2, 6):
        try:
            from PIL import Image as _PIL
            import io
            im = _PIL.open(io.BytesIO(raw)).convert("RGBA")
            w, h = im.size
            data = im.tobytes()
            n = 4
        except Exception:
            raise ValueError("Unsupported PNG: depth=%d colour=%d interlace=%d"
                             % (depth, colour, interlace))
    else:
        n = 4 if colour == 6 else 3
        data = zlib.decompress(bytes(idat))
        stride = w * n
        out = bytearray(h * stride)
        prev = bytearray(stride)
        p = 0
        for y in range(h):
            filt = data[p]
            p += 1
            line = bytearray(data[p:p + stride])
            p += stride
            if filt == 1:
                for i in range(n, stride):
                    line[i] = (line[i] + line[i - n]) & 0xFF
            elif filt == 2:
                for i in range(stride):
                    line[i] = (line[i] + prev[i]) & 0xFF
            elif filt == 3:
                for i in range(stride):
                    left = line[i - n] if i >= n else 0
                    line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
            elif filt == 4:
                for i in range(stride):
                    a = line[i - n] if i >= n else 0
                    b = prev[i]
                    c = prev[i - n] if i >= n else 0
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    line[i] = (line[i] + pr) & 0xFF
            out[y * stride:(y + 1) * stride] = line
            prev = line
        data = out

    if n == 4:
        rgb = bytearray(w * h * 3)
        alpha = bytearray(w * h)
        p, prgb = 0, 0
        for i in range(w * h):
            rgb[prgb:prgb + 3] = data[p:p + 3]
            alpha[i] = data[p + 3]
            p += 4
            prgb += 3
        return w, h, bytes(rgb), bytes(alpha)
    else:
        return w, h, bytes(data), None


class Document(object):
    """A whole PDF: pages, two fonts, images, and the object table that ties them."""

    A4 = (595.28, 841.89)
    A5 = (419.53, 595.28)

    def __init__(self, size=None, title="", author="", subject=""):
        self.size = size or self.A4
        self.pages = []
        self.title, self.author, self.subject = title, author, subject
        self._fonts = {
            "R": _Font("F1", REGULAR),
            "B": _Font("F2", BOLD),
        }
        self._images = {}

    def font(self, key):
        return self._fonts.get(key, self._fonts["R"])

    def image(self, key_or_path):
        if key_or_path in self._images:
            return self._images[key_or_path]
        name = "Im%d" % (len(self._images) + 1)
        w, h, rgb, alpha = _load_image(key_or_path)
        img = _Image(name, w, h, rgb, alpha)
        self._images[key_or_path] = img
        return img

    def page(self):
        p = Page(self, self.size[0], self.size[1])
        self.pages.append(p)
        return p

    # ── serialisation ────────────────────────────────────────────────────

    def build(self):
        # `add` returns the object NUMBER, which is the 1-based position in
        # this list. It used to start with a placeholder entry, which made the
        # first real object number 2 and left object 1 declared in the xref at
        # offset 0 — pointing at the file header. Readers repair that quietly,
        # which is the worst way for it to be wrong.
        objs = []

        def add(payload):
            objs.append(payload)
            return len(objs)

        font_refs = {}
        for key, f in sorted(self._fonts.items()):
            font_refs[f.name] = self._emit_font(f, add)

        image_refs = {}
        for key, img in sorted(self._images.items(), key=lambda kv: kv[1].name):
            image_refs[img.name] = self._emit_image(img, add)

        res_parts = ["/Font << %s >>" % " ".join(
            "/%s %d 0 R" % (name, ref) for name, ref in sorted(font_refs.items()))]
        if image_refs:
            res_parts.append("/XObject << %s >>" % " ".join(
                "/%s %d 0 R" % (name, ref) for name, ref in sorted(image_refs.items())))
        res = "<< %s >>" % " ".join(res_parts)

        pages_id = add(None)                # patched once the kids are known
        kids = []
        for p in self.pages:
            stream = "\n".join(p.ops).encode("utf-8")
            packed = zlib.compress(stream, 9)
            content = add(("stream",
                           "<< /Length %d /Filter /FlateDecode >>" % len(packed),
                           packed))
            kids.append(add(
                "<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.2f %.2f] "
                "/CropBox [0 0 %.2f %.2f] /TrimBox [0 0 %.2f %.2f] "
                "/Resources %s /Contents %d 0 R >>"
                % (pages_id, p.w, p.h, p.w, p.h, p.w, p.h, res, content)))
        objs[pages_id - 1] = ("<< /Type /Pages /Kids [%s] /Count %d >>"
                              % (" ".join("%d 0 R" % k for k in kids), len(kids)))

        root = add("<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
        info = add("<< /Title %s /Author %s /Subject %s /Producer "
                   "(zargar) /Creator (zargar) >>"
                   % (_utf16(self.title), _utf16(self.author),
                      _utf16(self.subject)))

        return self._serialise(objs, root, info)

    def _emit_font(self, f, add):
        gids = sorted(f.used)
        if not gids:
            gids = [0]
        sub = f.ttf.subset(gids)
        packed = zlib.compress(sub, 9)
        file_id = add(("stream",
                       "<< /Length %d /Filter /FlateDecode /Length1 %d >>"
                       % (len(packed), len(sub)), packed))

        bb = [v * 1000.0 / f.ttf.upem for v in f.ttf.bbox]
        desc = add("<< /Type /FontDescriptor /FontName /%s /Flags 4 "
                   "/FontBBox [%.0f %.0f %.0f %.0f] /ItalicAngle 0 "
                   "/Ascent %.0f /Descent %.0f /CapHeight %.0f /StemV 80 "
                   "/FontFile2 %d 0 R >>"
                   % (f.name, bb[0], bb[1], bb[2], bb[3],
                      f.ttf.ascent * 1000.0 / f.ttf.upem,
                      f.ttf.descent * 1000.0 / f.ttf.upem,
                      f.ttf.ascent * 700.0 / f.ttf.upem, file_id))

        widths = " ".join("%d [%.0f]" % (g, f.ttf.advance(g)) for g in gids)
        tounicode = add(("stream", "<< /Length %d >>", _to_unicode(f)))
        cid = add("<< /Type /Font /Subtype /CIDFontType2 /BaseFont /%s "
                  "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) "
                  "/Supplement 0 >> /FontDescriptor %d 0 R /DW 1000 "
                  "/W [%s] /CIDToGIDMap /Identity >>" % (f.name, desc, widths))
        return add("<< /Type /Font /Subtype /Type0 /BaseFont /%s "
                   "/Encoding /Identity-H /DescendantFonts [%d 0 R] "
                   "/ToUnicode %d 0 R >>" % (f.name, cid, tounicode))

    def _emit_image(self, img, add):
        smask_ref = None
        if img.alpha:
            packed_a = zlib.compress(bytes(img.alpha), 9)
            smask_ref = add(("stream",
                             "<< /Type /XObject /Subtype /Image /Width %d /Height %d "
                             "/ColorSpace /DeviceGray /BitsPerComponent 8 "
                             "/Length %d /Filter /FlateDecode >>" % (img.w, img.h, len(packed_a)),
                             packed_a))
        packed_rgb = zlib.compress(bytes(img.rgb), 9)
        dict_parts = [
            "/Type /XObject",
            "/Subtype /Image",
            "/Width %d" % img.w,
            "/Height %d" % img.h,
            "/ColorSpace /DeviceRGB",
            "/BitsPerComponent 8",
            "/Length %d" % len(packed_rgb),
            "/Filter /FlateDecode",
        ]
        if smask_ref:
            dict_parts.append("/SMask %d 0 R" % smask_ref)
        return add(("stream", "<< %s >>" % " ".join(dict_parts), packed_rgb))

    def _serialise(self, objs, root, info):
        out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0] * (len(objs) + 1)
        for i, payload in enumerate(objs, start=1):
            if payload is None:
                continue
            offsets[i] = len(out)
            out += ("%d 0 obj\n" % i).encode("ascii")
            if isinstance(payload, tuple):
                _, header, blob = payload
                if "%d" in header:
                    header = header % len(blob)
                out += header.encode("ascii") + b"\nstream\n" + blob + b"\nendstream"
            else:
                # latin-1, not ascii: /Info carries UTF-16BE text strings whose
                # bytes were widened one-per-char by `_utf16`.
                out += payload.encode("latin-1")
            out += b"\nendobj\n"

        xref = len(out)
        n = len(objs) + 1
        out += ("xref\n0 %d\n" % n).encode("ascii")
        out += b"0000000000 65535 f \n"
        for i in range(1, n):
            out += ("%010d 00000 n \n" % offsets[i]).encode("ascii")
        out += ("trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\n"
                "startxref\n%d\n%%%%EOF\n" % (n, root, info, xref)).encode("ascii")
        return bytes(out)


def _utf16(s):
    """A PDF text string, as a HEX string of UTF-16BE with a BOM.

    Hex rather than a literal `(...)` string on purpose. A literal has to
    escape `\\`, `(` and `)` — and those are only the ones that break the
    syntax. UTF-16BE also emits bare 0x0D and 0x0A bytes for any character
    whose code unit ends in one (U+060D is a Persian punctuation mark that
    does), and a reader normalises those as line endings inside a literal
    string: the shop's own name would come back out of the file altered.
    """
    if not s:
        return "()"
    return "<FEFF" + "".join("%04X" % ord(ch) for ch in s
                             if ord(ch) < 0x10000) + ">"


def _to_unicode(f):
    """The map that makes the receipt selectable, searchable and copyable.

    Without it a PDF reader knows the shape of every letter and the meaning of
    none: «Ctrl+F مشتری» finds nothing, and copying a line out gives mojibake.
    It maps back to the ORIGINAL characters, not the presentation forms that
    were actually drawn, which is why لا comes back out as two letters.
    """
    rows = []
    for gid, srcs in sorted(f.used.items()):
        dst = "".join("%04X" % c for c in srcs
                      if c < 0x10000) or "0020"
        rows.append("<%04X> <%s>" % (gid, dst))
    body = []
    for i in range(0, len(rows), 100):
        chunk = rows[i:i + 100]
        body.append("%d beginbfchar\n%s\nendbfchar"
                    % (len(chunk), "\n".join(chunk)))
    return ("/CIDInit /ProcSet findresource begin\n"
            "12 dict begin\nbegincmap\n"
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) "
            "/Supplement 0 >> def\n"
            "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
            "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            + "\n".join(body) + "\nendcmap\n"
            "CMapName currentdict /CMap defineresource pop\nend\nend"
            ).encode("latin-1")
