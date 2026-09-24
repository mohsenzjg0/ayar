#!/usr/bin/env python3
"""Turn the «عیار» artwork into every raster the product asks for.

Run once, by hand, when the artwork changes:

    python3 scripts/make-gold-icon.py full-tile.png public/icons mark.png

The first source is the full-bleed PWA tile.  The optional second source is
the same mark with a real alpha channel; it becomes the UI mark and the two
transparent favicons.  Keeping both jobs here means the tiny browser icon and
the installed app can never quietly become two different brands.

There is no Pillow on this box and adding it for six files would be a poor
trade, so the decode, the trim, the box-filter and the re-encode are all here —
about a hundred lines of zlib and arithmetic.

WHY the corners get filled. The source is a rounded card sitting on black —
and it is opaque, so that black is not «nothing», it is paint. Left alone, the
icon arrives at the home screen as a rounded card inside a rounded tile: two
sets of corners, one nested in the other, which is the tell-tale of an image
somebody forgot to prepare. So the black is flood-filled OUTWARDS-IN from the
four corners with the card's own navy, at full resolution and before the
downsample, which lets the box filter feather the join. What ships is a
full-bleed navy tile with the gold frame inside it, and whatever squircle iOS
or Android chooses to cut has nothing but navy to cut through.
"""
import collections
import pathlib
import struct
import sys
import zlib

TARGETS = {"ayar-192.png": 192, "ayar-512.png": 512, "ayar-apple-180.png": 180}
MARK_TARGETS = {"ayar-mark.png": (512, 0.055),
                "ayar-favicon-64.png": (64, 0.025),
                "ayar-favicon-32.png": (32, 0.015)}


def decode(path):
    """A minimal PNG reader: 8-bit, non-interlaced, colour type 2 or 6."""
    raw = pathlib.Path(path).read_bytes()
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit("not a PNG")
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
    w, h, depth, colour, _, _, interlace = hdr
    if depth != 8 or interlace or colour not in (2, 6):
        raise SystemExit("unsupported PNG: depth=%d colour=%d interlace=%d"
                         % (depth, colour, interlace))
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
    return w, h, n, out


def bbox(w, h, n, pix, floor=34):
    """Where the artwork actually is: everything darker than `floor` is margin.

    An alpha channel, when there is one, wins outright — a fully transparent
    pixel is margin whatever colour it claims to be.
    """
    x0, y0, x1, y1 = w, h, -1, -1
    for y in range(h):
        base = y * w * n
        for x in range(w):
            i = base + x * n
            if n == 4 and pix[i + 3] < 8:
                continue
            if pix[i] + pix[i + 1] + pix[i + 2] < floor:
                continue
            if x < x0:
                x0 = x
            if x > x1:
                x1 = x
            if y < y0:
                y0 = y
            if y > y1:
                y1 = y
    if x1 < 0:
        return 0, 0, w - 1, h - 1
    return x0, y0, x1, y1


def ground(w, n, pix, x0, y0, x1, y1):
    """The card's own background, read off a patch just inside its frame."""
    px = x0 + int((x1 - x0) * 0.14)
    py = y0 + int((y1 - y0) * 0.14)
    tot = [0, 0, 0]
    for y in range(py, py + 12):
        for x in range(px, px + 12):
            i = (y * w + x) * n
            for c in range(3):
                tot[c] += pix[i + c]
    return tuple(v // 144 for v in tot)


def resample(w, n, pix, box, size):
    """Box filter. At these ratios it is both the cheapest and the best answer:
    every destination pixel is the mean of the whole source region under it, so
    the gold hairlines in the frame survive instead of aliasing away."""
    x0, y0, x1, y1 = box
    sw, sh = x1 - x0 + 1, y1 - y0 + 1
    out = bytearray(size * size * 3)
    for dy in range(size):
        sy0 = y0 + dy * sh // size
        sy1 = max(sy0 + 1, y0 + (dy + 1) * sh // size)
        for dx in range(size):
            sx0 = x0 + dx * sw // size
            sx1 = max(sx0 + 1, x0 + (dx + 1) * sw // size)
            r = g = b = cnt = 0
            for sy in range(sy0, sy1):
                row = sy * w
                for sx in range(sx0, sx1):
                    i = (row + sx) * n
                    r += pix[i]
                    g += pix[i + 1]
                    b += pix[i + 2]
                    cnt += 1
            j = (dy * size + dx) * 3
            out[j] = r // cnt
            out[j + 1] = g // cnt
            out[j + 2] = b // cnt
    return out


def fill_corners(w, h, n, pix, box, bg, floor=52):
    """Paint the card's ground over the black it is standing on.

    A flood fill from the four corners rather than a threshold sweep, because
    a threshold cannot tell the black OUTSIDE the card from the shadow the
    engraved letters cast INSIDE it. Connectivity can: the outside is one
    region touching a corner, and the shadows are islands that do not.
    """
    x0, y0, x1, y1 = box
    seen = bytearray((x1 - x0 + 1) * (y1 - y0 + 1))
    span = x1 - x0 + 1
    q = collections.deque((cx, cy) for cx in (x0, x1) for cy in (y0, y1))
    filled = 0
    while q:
        x, y = q.popleft()
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            continue
        k = (y - y0) * span + (x - x0)
        if seen[k]:
            continue
        i = (y * w + x) * n
        if pix[i] + pix[i + 1] + pix[i + 2] > floor:
            continue
        seen[k] = 1
        pix[i], pix[i + 1], pix[i + 2] = bg
        filled += 1
        q.extend(((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)))
    return filled


def alpha_bbox(w, h, n, pix, floor=3):
    """The visible alpha bounds of a transparent mark."""
    if n != 4:
        return 0, 0, w - 1, h - 1
    x0, y0, x1, y1 = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if pix[(y * w + x) * n + 3] <= floor:
                continue
            x0, y0 = min(x0, x), min(y0, y)
            x1, y1 = max(x1, x), max(y1, y)
    return (0, 0, w - 1, h - 1) if x1 < 0 else (x0, y0, x1, y1)


def resample_mark(w, h, n, pix, size, padding):
    """Fit an alpha mark into a square and box-filter it without dark fringes.

    RGB is accumulated premultiplied by alpha.  Averaging straight RGBA would
    let the arbitrary RGB stored under transparent pixels bleed a black/navy
    rim around the gold at 32px — exactly where a favicon has no pixels to
    spare.
    """
    x0, y0, x1, y1 = alpha_bbox(w, h, n, pix)
    bw, bh = x1 - x0 + 1, y1 - y0 + 1
    room = size * (1 - 2 * padding)
    scale = min(room / bw, room / bh)
    dw, dh = bw * scale, bh * scale
    ox, oy = (size - dw) / 2, (size - dh) / 2
    out = bytearray(size * size * 4)
    for dy in range(size):
        fy0 = y0 + (dy - oy) / scale
        fy1 = y0 + (dy + 1 - oy) / scale
        sy0, sy1 = max(y0, int(fy0)), min(y1 + 1, int(fy1 + 0.999999))
        if sy0 >= sy1:
            continue
        for dx in range(size):
            fx0 = x0 + (dx - ox) / scale
            fx1 = x0 + (dx + 1 - ox) / scale
            sx0, sx1 = max(x0, int(fx0)), min(x1 + 1, int(fx1 + 0.999999))
            if sx0 >= sx1:
                continue
            pr = pg = pb = aa = count = 0
            for sy in range(sy0, sy1):
                for sx in range(sx0, sx1):
                    i = (sy * w + sx) * n
                    a = pix[i + 3] if n == 4 else 255
                    pr += pix[i] * a
                    pg += pix[i + 1] * a
                    pb += pix[i + 2] * a
                    aa += a
                    count += 1
            j = (dy * size + dx) * 4
            if aa:
                alpha = aa // count
                # Image extraction models leave a very soft one-pixel colour
                # haze around metal.  At UI size that haze reads as a red/orange
                # outline rather than antialiasing, so discard only the nearly
                # transparent tail and remap the useful edge to the full range.
                alpha = 0 if alpha < 18 else min(255, (alpha - 18) * 255 // 237)
                rr, gg, bb = pr // aa, pg // aa, pb // aa
                # The extractor also leaves a few saturated red matte pixels
                # outside the real metal edge.  They are never part of 24k
                # gold and only survive while semi-transparent, so remove that
                # narrow signature without touching coppery reflections inside.
                if alpha < 180 and rr > 160 and gg * 2 < rr and bb * 3 < rr:
                    alpha = 0
                out[j] = rr
                out[j + 1] = gg
                out[j + 2] = bb
                out[j + 3] = alpha
    return out


def rows_of(flat, size, channels=3):
    """Prefix every scanline with its filter byte — PNG's own row format."""
    out = bytearray()
    for y in range(size):
        out.append(0)
        out += flat[y * size * channels:(y + 1) * size * channels]
    return out


def encode(size, scanlines, channels=3):
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8,
                                           6 if channels == 4 else 2,
                                           0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(scanlines), 9))
            + chunk(b"IEND", b""))


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "/root/IMG_0584.PNG"
    out_dir = pathlib.Path(sys.argv[2] if len(sys.argv) > 2
                           else "/opt/mohsen-app/public/icons")
    out_dir.mkdir(parents=True, exist_ok=True)
    w, h, n, pix = decode(src)
    box = bbox(w, h, n, pix)
    bg = ground(w, n, pix, *box)
    filled = fill_corners(w, h, n, pix, box, bg)
    print("source %dx%d  trimmed to %s  ground rgb%s  corners filled %d px"
          % (w, h, box, bg, filled))
    for name, size in sorted(TARGETS.items()):
        png = encode(size, rows_of(resample(w, n, pix, box, size), size))
        (out_dir / name).write_bytes(png)
        print("  ▸ %s  %d×%d  %.1f KB" % (name, size, size, len(png) / 1024))

    if len(sys.argv) > 3:
        mark_src = sys.argv[3]
        mw, mh, mn, mpix = decode(mark_src)
        if mn != 4:
            raise SystemExit("the UI mark must have a real alpha channel")
        for name, (size, padding) in sorted(MARK_TARGETS.items()):
            flat = resample_mark(mw, mh, mn, mpix, size, padding)
            png = encode(size, rows_of(flat, size, 4), 4)
            (out_dir / name).write_bytes(png)
            print("  ▸ %s  %d×%d RGBA  %.1f KB"
                  % (name, size, size, len(png) / 1024))


if __name__ == "__main__":
    main()
