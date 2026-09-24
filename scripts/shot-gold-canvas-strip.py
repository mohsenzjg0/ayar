#!/usr/bin/env python3
"""Prove the strip a phone leaves under the dock is the PAGE's colour.

A browser paints a canvas outside the viewport — the band kept for the home
indicator or the gesture bar — and takes its colour from the ROOT element.
Chromium leaves no such band on a desktop, so one is staged: the page is laid
out in a short viewport and then photographed BEYOND it. Whatever fills the
overshoot is exactly what an iPhone or an Android phone puts under the dock.

It must be `--bg` (the page) and never `--body-bg` (the sheet backdrop), in
both themes — while <body> keeps the backdrop colour so the card presentation
still reads.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-canvas-strip.py [outdir]
"""
import base64
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

VIEW_W, VIEW_H = 393, 760
OVERSHOOT = 92          # the band a phone keeps for itself


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-canvas")
    out.mkdir(parents=True, exist_ok=True)
    bad = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(VIEW_W, VIEW_H)

        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)
        seed_tab(srv, tab)
        tab.drain_events(2.2)

        def rgb(var):
            return tab.eval_js(
                "(function(){var d=document.createElement('span');"
                "d.style.color='var(%s)';document.body.appendChild(d);"
                "var c=getComputedStyle(d).color;d.remove();return c;})()" % var)

        def check(theme):
            tab.eval_js("localStorage.setItem('goldTheme','%s');"
                        "applyTheme('%s',false);S.view='home';render()"
                        % (theme, theme))
            tab.drain_events(1.2)
            page = rgb("--bg")
            backdrop = rgb("--body-bg")
            root = tab.eval_js(
                "getComputedStyle(document.documentElement).backgroundColor")
            body = tab.eval_js("getComputedStyle(document.body).backgroundColor")
            shot = tab.send("Page.captureScreenshot", {
                "format": "png", "captureBeyondViewport": True,
                "clip": {"x": 0, "y": 0, "width": VIEW_W,
                         "height": VIEW_H + OVERSHOOT, "scale": 1},
            }, timeout=20)["data"]
            path = out / ("canvas-%s.png" % theme)
            path.write_bytes(base64.b64decode(shot))
            print("  ▸ %-6s  page=%-18s backdrop=%-18s canvas=%s"
                  % (theme, page, backdrop, root))
            print("           %s" % path)
            if root != page:
                bad.append("%s: the canvas under the dock is %s, the page is %s"
                           % (theme, root, page))
            if body != backdrop:
                bad.append("%s: <body> must keep the sheet backdrop %s, found %s"
                           % (theme, backdrop, body))
            return path

        for theme in ("light", "dark"):
            path = check(theme)
            # And read the overshoot back out of the PNG, so this is the real
            # pixels a phone would show and not a computed-style promise.
            px = strip_colour(path, VIEW_H + OVERSHOOT // 2, VIEW_W // 2)
            want = css_rgb(rgb("--bg"))
            if px[:3] != want:
                bad.append("%s: the photographed band is rgb%s, the page is rgb%s"
                           % (theme, px[:3], want))
            else:
                print("           band photographed at y=%d is rgb%s ✓"
                      % (VIEW_H + OVERSHOOT // 2, px[:3]))

    if bad:
        for b in bad:
            print("✗", b)
        return 1
    print("✓ the page runs off the bottom of the screen; no backdrop band")
    return 0


def css_rgb(text):
    nums = [int(float(n)) for n in
            text.replace("rgba(", "").replace("rgb(", "").rstrip(")").split(",")[:3]]
    return tuple(nums)


def strip_colour(png_path, y, x):
    """Read one pixel out of a PNG without an image library."""
    import zlib
    import struct
    data = png_path.read_bytes()
    pos, idat, w, h, bpp = 8, b"", 0, 0, 4
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            w, h, _, colour = struct.unpack(">IIBB", body[:10])
            bpp = 4 if colour == 6 else 3
        elif typ == b"IDAT":
            idat += body
        pos += ln + 12
    raw = zlib.decompress(idat)
    stride = w * bpp
    prev = bytearray(stride)
    for row in range(h):
        off = row * (stride + 1)
        filt = raw[off]
        line = bytearray(raw[off + 1:off + 1 + stride])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if filt == 1:
                line[i] = (line[i] + a) & 255
            elif filt == 2:
                line[i] = (line[i] + b) & 255
            elif filt == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif filt == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        if row == y:
            return tuple(line[x * bpp:x * bpp + bpp])
        prev = line
    raise SystemExit("row %d not in the %dx%d image" % (y, w, h))


if __name__ == "__main__":
    sys.exit(main())
