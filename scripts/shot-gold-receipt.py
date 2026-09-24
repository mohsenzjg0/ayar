#!/usr/bin/env python3
"""Photograph a receipt PDF, page by page, so a person can LOOK at it.

`scripts/test-gold-receipt.py` reads the finished PDF back through its own
ToUnicode map and proves every number and every word is the one the ledger
holds. It cannot see a header clipped to «بد…», a column of numbers touching
its neighbour's rule, or a شرح squeezed to nothing — those are questions about
WIDTH, and the only honest answer to a width question is a picture.

So: pdf.js renders the document in a headless chromium and each page comes
back as a PNG. There is no PDF rasteriser on this box and pdf.js is the one
renderer that reads the file the same way a phone's viewer does.

Run: python3 scripts/shot-gold-receipt.py <file.pdf> [out-dir]
"""
import base64
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium   # noqa: E402

PDFJS = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.min.js"
WORKER = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js"

PAGE = """<!doctype html><meta charset="utf-8">
<body style="margin:0;background:#fff">
<script src="%s"></script>
<script>
window.pdfjsLib.GlobalWorkerOptions.workerSrc = %s;
window.renderAll = function(b64, scale){
  var raw = atob(b64), arr = new Uint8Array(raw.length);
  for(var i=0;i<raw.length;i++) arr[i] = raw.charCodeAt(i);
  return window.pdfjsLib.getDocument({data:arr}).promise.then(function(doc){
    var out = [], chain = Promise.resolve();
    for(var n=1;n<=doc.numPages;n++){
      (function(n){
        chain = chain.then(function(){
          return doc.getPage(n).then(function(page){
            var vp = page.getViewport({scale:scale});
            var c = document.createElement('canvas');
            c.width = Math.ceil(vp.width); c.height = Math.ceil(vp.height);
            var ctx = c.getContext('2d');
            ctx.fillStyle = '#fff'; ctx.fillRect(0,0,c.width,c.height);
            return page.render({canvasContext:ctx, viewport:vp}).promise
              .then(function(){ out.push(c.toDataURL('image/png')); });
          });
        });
      })(n);
    }
    return chain.then(function(){ return out; });
  });
};
</script></body>""" % (PDFJS, json.dumps(WORKER))


def shoot(pdf_path, out_dir, scale=2.0):
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # A shorter document must not leave the previous run's extra pages lying
    # around to be read as this one's.
    for stale in out_dir.glob("page-*.png"):
        stale.unlink()
    b64 = base64.b64encode(pathlib.Path(pdf_path).read_bytes()).decode()
    host = out_dir / "_viewer.html"
    host.write_text(PAGE, encoding="utf-8")
    with HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1200, 1600)
        tab.navigate("file://" + str(host))
        # pdf.js arrives over the network; wait for the global rather than
        # guessing at a sleep.
        for _ in range(80):
            if tab.eval_js("!!(window.pdfjsLib && window.renderAll)"):
                break
            tab.eval_js("new Promise(r=>setTimeout(r,250))", await_promise=True)
        else:
            raise SystemExit("pdf.js never loaded")
        joined = tab.eval_js(
            "window.renderAll(%s, %s).then(function(a){ return a.join('|'); })"
            % (json.dumps(b64), scale), await_promise=True, timeout=180) or ""
        files = []
        for i, data in enumerate(joined.split("|"), 1):
            if not data.startswith("data:image/png;base64,"):
                continue
            png = base64.b64decode(data.split(",", 1)[1])
            f = out_dir / ("page-%02d.png" % i)
            f.write_bytes(png)
            files.append(str(f))
        tab.close()
    return files


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else "/tmp/receipt.pdf"
    dst = sys.argv[2] if len(sys.argv) > 2 else "/tmp/receipt-shots"
    for f in shoot(src, dst):
        print(f)
