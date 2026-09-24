#!/usr/bin/env python3
"""«عیار AI»: دکمهٔ ویس، روی آیفون هم.

Mohsen: on Android the mic button works; on iPhone — Safari and the installed
PWA alike — tapping it does nothing at all. Nothing is recorded and nothing is
said about why.

The cause was never the microphone. This screen's only voice engine was
`webkitSpeechRecognition`, and on an iPhone that object is a trap: it EXISTS
(so the button was drawn), but it is the one WebKit ships without a working
service in a home-screen app or an in-app webview, and it needs iOS Dictation
switched on even in Safari proper. Every one of those failures arrived as a
thrown `start()` or an `onerror` — and both were swallowed in silence by

    r.onerror = function(){ AI.listening = false; aiSyncMic(); };
    try{ r.start(); ... }catch(e){ AI.listening = false; }

so the button lit for a frame and went out. «هیچ اتفاقی نمی‌افتد» was literally
true: the page had already decided to say nothing.

So an iPhone now takes a second engine — `getUserMedia` + `MediaRecorder`, the
recording posted to `ai/voice` and transcribed by the same Gemini route the bot
has used for voice notes for a year. No library was added for it.

What this suite pins, in the order the bug is met:

  • the button is DRAWN on a phone that has no recogniser at all (every iOS
    webview) — it used to be omitted there, which is the «nothing happens» in
    its purest form;
  • the recording starts INSIDE the tap. `getUserMedia` has to be reached
    synchronously from the click handler or iOS drops the gesture and the
    permission prompt never appears — so the test dispatches a real click and
    asserts the call had already happened when `dispatchEvent` returned;
  • the MIME comes from `MediaRecorder.isTypeSupported`, whatever that browser
    answers — Safari (`audio/mp4` only), Chrome (`audio/webm;codecs=opus`), and
    a browser that refuses every candidate, which must yield a BARE
    `new MediaRecorder(stream)` rather than a forced Chrome string;
  • a refused permission, a missing API and an insecure page each get a
    sentence instead of silence;
  • stop → transcript → the text lands in the box and NOTHING is sent, which
    is exactly what dictation does on Android today;
  • the stream is released — every track stopped — and three starts and stops
    in a row leave no recorder, no live track and an unlocked button;
  • and the Android path is untouched: where the recogniser works it is still
    the engine, and `getUserMedia` is never reached.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-ai-voice.py
"""
import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

BAD = []

SEED = r"""
import sys
sys.path.insert(0, "/opt/mohsen-app")
sys.path.insert(0, "/opt/mohsen-app/scripts")
import _gold_demo_fixture
_gold_demo_fixture.seed(0)
print("seeded")
"""


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def val(tab, js, await_promise=False):
    got = tab.eval_js(js, await_promise=await_promise)
    if isinstance(got, dict):
        return (got.get("result") or {}).get("value")
    return got


def shape(tab, js):
    """A JS expression that returns an object, brought back as a dict.

    `Runtime.evaluate` hands an object back as a REFERENCE unless it is asked
    otherwise, and `result.value` is then absent — which reads as None and
    looks exactly like a failed assertion about a page that is fine. So
    everything with a shape goes through JSON, the way the other browser
    suites in this repo do.
    """
    raw = val(tab, "JSON.stringify(" + js + ")")
    return json.loads(raw) if raw else None


# ══════════════════════════════════════════════════════════════════════════
# The fake phone
# ══════════════════════════════════════════════════════════════════════════
# One installer, driven by a small options object, so every scenario below is
# one readable call instead of its own wall of stubs. It replaces exactly the
# four things the voice path touches — the recogniser, `mediaDevices`,
# `MediaRecorder` and `isSecureContext` — and records every one of them in
# `window.__V` for the assertions to read.
#
# Nothing here is a mock of OUR code: these are the browser's objects, with
# the behaviours a real iPhone and a real Android phone actually show.
STUBS = r"""
window.__installVoice = function(o){
  o = o || {};
  var V = window.__V = {
    gum: 0, gumSyncAtClick: false, recMade: 0, recOpts: [], started: 0,
    stopped: 0, tracksStopped: 0, tracksLive: 0, posted: [], toasts: [],
    recognizerStarted: 0, sent: 0
  };

  /* ── the recogniser ─────────────────────────────────────────────────────
     'working'  — an Android-shaped one that really produces a transcript.
     'throws'   — iOS Safari with Dictation off: start() raises at once.
     'errors'   — the installed PWA: start() returns, then onerror fires
                  'service-not-allowed' and no result ever comes.
     'none'     — every in-app webview on iOS: the object is not there. */
  var mode = o.speech || 'none';
  delete window.SpeechRecognition;
  delete window.webkitSpeechRecognition;
  if(mode !== 'none'){
    function Rec(){ this.lang=''; this.interimResults=false; this.continuous=false; }
    Rec.prototype.start = function(){
      V.recognizerStarted++;
      if(mode === 'throws') throw new Error('not allowed');
      var self = this;
      if(mode === 'errors'){
        setTimeout(function(){
          if(self.onerror) self.onerror({error:'service-not-allowed'});
          if(self.onend) self.onend();
        }, 0);
        return;
      }
      window.__speak = function(text){
        if(self.onresult) self.onresult({resultIndex:0,
          results:[[{transcript:text}]]});
        if(self.onend) self.onend();
      };
    };
    Rec.prototype.stop = function(){ if(this.onend) this.onend(); };
    Rec.prototype.abort = function(){ if(this.onend) this.onend(); };
    window.webkitSpeechRecognition = Rec;
  }

  /* ── the microphone ─────────────────────────────────────────────────── */
  var track = {
    kind:'audio', readyState:'live',
    stop: function(){ this.readyState='ended'; V.tracksStopped++; V.tracksLive--; }
  };
  var stream = { getTracks: function(){ return [track]; },
                 getAudioTracks: function(){ return [track]; } };
  window.__track = track;

  if(o.mediaDevices === false){ try{ delete navigator.mediaDevices; }catch(e){} }
  else {
    var gum = function(){
      V.gum++;
      if(o.gumError){
        var err = new Error(o.gumError);
        err.name = o.gumError;
        return Promise.reject(err);
      }
      V.tracksLive++;
      track.readyState = 'live';
      return Promise.resolve(stream);
    };
    try{
      Object.defineProperty(navigator, 'mediaDevices',
        {configurable:true, value:{getUserMedia: gum}});
    }catch(e){ navigator.mediaDevices = {getUserMedia: gum}; }
  }

  /* ── MediaRecorder ───────────────────────────────────────────────────
     `supports` is the list this fake browser admits to, and it is the ONLY
     thing the code under test may consult. An empty list is a real browser
     too — one that records in a container it will not name. */
  if(o.recorder === false){ try{ delete window.MediaRecorder; }catch(e){} }
  else {
    var supports = o.supports || [];
    function MR(stream, opts){
      V.recMade++;
      V.recOpts.push(opts === undefined ? null : JSON.parse(JSON.stringify(opts)));
      if(opts && opts.mimeType && supports.indexOf(opts.mimeType) < 0)
        throw new Error('NotSupportedError');
      this.stream = stream;
      this.mimeType = (opts && opts.mimeType) || (supports[0] || 'audio/webm');
      this.state = 'inactive';
      window.__rec = this;
    }
    MR.isTypeSupported = function(m){ return supports.indexOf(m) >= 0; };
    MR.prototype.start = function(){ V.started++; this.state = 'recording'; };
    MR.prototype.stop = function(){
      V.stopped++; this.state = 'inactive';
      var self = this;
      setTimeout(function(){
        if(self.ondataavailable)
          self.ondataavailable({data: new Blob([o.bytes || 'AUDIODATA'],
                                               {type: self.mimeType})});
        if(self.onstop) self.onstop({});
      }, 0);
    };
    window.MediaRecorder = MR;
  }

  try{ Object.defineProperty(window, 'isSecureContext',
        {configurable:true, value: o.secure === false ? false : true}); }catch(e){}

  /* ── the two exits we watch ──────────────────────────────────────────
     Every message this path shows a person, and every request it makes. */
  if(!window.__toastWrapped){
    window.__toastWrapped = true;
    var realToast = window.toast;
    window.toast = function(msg, bad){
      (window.__V ? window.__V.toasts : []).push(String(msg));
      return realToast.apply(this, arguments);
    };
    var realAsk = window.aiAsk;
    window.aiAsk = function(){ if(window.__V) window.__V.sent++;
                               return realAsk.apply(this, arguments); };
    var realFetch = window.fetch;
    window.fetch = function(url, opt){
      var u = String(url);
      if(u.indexOf('/api/gold/ai/voice') >= 0){
        var body = {};
        try{ body = JSON.parse((opt && opt.body) || '{}'); }catch(e){}
        window.__V.posted.push({audio: String(body.audio || '').slice(0, 64),
                                len: String(body.audio || '').length});
        return Promise.resolve(new Response(
          JSON.stringify({ok: true, said: window.__said === undefined
                          ? 'موجودی طلای امروز چقدر است' : window.__said}),
          {status:200, headers:{'Content-Type':'application/json'}}));
      }
      return realFetch.apply(this, arguments);
    };
  }
  return true;
};
"""


def install(tab, **opts):
    """A fresh fake phone, and the AI screen repainted for it."""
    tab.eval_js("typeof aiVoiceReset === 'function' && aiVoiceReset();")
    tab.eval_js("window.__installVoice(%s)" % json.dumps(opts))
    tab.eval_js("S.view='ai';render()")
    tab.drain_events(0.35)


def tap_mic(tab):
    """A real click on the real button, and a synchronous read after it.

    The return value is what `window.__V.gum` was the instant
    `dispatchEvent` came back — which is the only way to prove the recording
    was started INSIDE the gesture. A promise resolved a tick later would
    look identical here and be useless on an iPhone.
    """
    return shape(tab, """(function(){
      var b = document.getElementById('aiMic');
      if(!b) return {drawn:false};
      var before = window.__V.gum;
      b.click();
      return {drawn:true, gumBefore:before, gumAfterClick:window.__V.gum};
    })()""")


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir),
                   GOLD_RATE_ONLINE="0")
        out = subprocess.run([sys.executable, "-c", SEED], cwd="/opt/mohsen-app",
                             env=env, capture_output=True, text=True)
        if "seeded" not in out.stdout:
            raise SystemExit("seed failed: " + (out.stderr or "")[-600:])

        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})}).then(r=>r.json())"
            % (srv.username, srv.password), await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(2.0)
        tab.eval_js(STUBS)

        if val(tab, "!!(S.data.ai && S.data.ai.available)") is not True:
            raise SystemExit("this session cannot open «عیار AI» — nothing to test")

        # ── ۱. آیفون بدون تشخیص گفتار: دکمه باید باشد و ضبط شروع شود ──────
        # An iOS webview has no recogniser at all. The old page drew no button
        # here, which is «nothing happens» before a finger ever lands.
        print("\n── آیفون، بدون تشخیص گفتار ─────────────────────────────────")
        install(tab, speech='none', supports=['audio/mp4'])
        check("دکمهٔ ویس روی آیفون هم کشیده می‌شود",
              val(tab, "!!document.getElementById('aiMic')") is True)
        t = tap_mic(tab)
        check("ضبط، داخلِ همان tap شروع می‌شود (gesture حفظ می‌شود)",
              bool(t) and t.get("gumAfterClick") == 1 and t.get("gumBefore") == 0,
              t)
        tab.drain_events(0.4)
        v = shape(tab, "window.__V")
        check("MediaRecorder ساخته و استارت شد",
              v["recMade"] == 1 and v["started"] == 1, v)
        check("دکمه حالت «در حال ضبط» را نشان می‌دهد",
              val(tab, "!!(document.getElementById('aiMic')||{classList:{contains:function(){}}})"
                   ".classList.contains('on')") is True)
        check("حالت داخلی هم ضبط است", val(tab, "!!AI.listening") is True)

        # ── ۲. MIME از خودِ مرورگر پرسیده می‌شود ──────────────────────────
        print("\n── MIME واقعی همان مرورگر ──────────────────────────────────")
        check("سافاری: audio/mp4 انتخاب می‌شود",
              (v["recOpts"] and v["recOpts"][0]
               and v["recOpts"][0].get("mimeType") == "audio/mp4"), v["recOpts"])

        install(tab, speech='none', supports=['audio/webm;codecs=opus', 'audio/webm'])
        tap_mic(tab); tab.drain_events(0.4)
        v2 = shape(tab, "window.__V")
        check("کروم: audio/webm;codecs=opus انتخاب می‌شود",
              (v2["recOpts"] and v2["recOpts"][0]
               and v2["recOpts"][0].get("mimeType") == "audio/webm;codecs=opus"),
              v2["recOpts"])

        # A browser that answers `false` to every candidate still records —
        # in a container it declines to name. Forcing a string on it is how a
        # Chrome-shaped MIME ends up thrown at Safari.
        install(tab, speech='none', supports=[])
        tap_mic(tab); tab.drain_events(0.4)
        v3 = shape(tab, "window.__V")
        check("مرورگری که هیچ MIME را تأیید نمی‌کند، بدون options ضبط می‌کند",
              v3["recMade"] == 1 and v3["recOpts"][0] is None, v3["recOpts"])
        check("…و هیچ MIME مخصوص کروم به آن تحمیل نشده",
              all((o or {}).get("mimeType") != "audio/webm;codecs=opus"
                  for o in v3["recOpts"]), v3["recOpts"])

        # ── ۳. توقف: متن در جعبه می‌نشیند و چیزی فرستاده نمی‌شود ──────────
        print("\n── توقف، رونویسی، و هیچ ارسالِ خودکار ──────────────────────")
        install(tab, speech='none', supports=['audio/mp4'])
        tab.eval_js("window.__said='موجودی طلای امروز چقدر است'")
        tap_mic(tab); tab.drain_events(0.4)
        tap_mic(tab)                       # the second tap is the stop
        tab.drain_events(1.2)
        v4 = shape(tab, "window.__V")
        check("ضبط متوقف شد", v4["stopped"] == 1, v4)
        check("صدا به ai/voice پست شد", len(v4["posted"]) == 1, v4["posted"])
        check("…و به شکل data-URL صوتی فرستاده شد",
              bool(v4["posted"]) and v4["posted"][0]["audio"].startswith("data:audio/"),
              v4["posted"][0] if v4["posted"] else None)
        check("متن در جعبهٔ سؤال نشست",
              "موجودی طلای امروز چقدر است"
              in (val(tab, "(document.getElementById('aiInput')||{}).value||''") or ""),
              val(tab, "(document.getElementById('aiInput')||{}).value||''"))
        check("هیچ چیز خودش ارسال نشد (مثل اندروید)", v4["sent"] == 0, v4["sent"])
        check("استریم آزاد شد: هر track بسته شد",
              v4["tracksStopped"] == 1 and v4["tracksLive"] == 0, v4)
        check("میکروفون واقعاً خاموش است",
              val(tab, "window.__track.readyState") == "ended")
        check("دکمه دیگر روشن نیست", val(tab, "!!AI.listening") is False)

        # Text already typed is a person's sentence; a transcript joins it.
        install(tab, speech='none', supports=['audio/mp4'])
        tab.eval_js("window.__said='چقدر است'")
        tab.eval_js("AI.draft='موجودی طلا';"
                    "var b=document.getElementById('aiInput');"
                    "if(b)b.value='موجودی طلا'")
        tap_mic(tab); tab.drain_events(0.4)
        tap_mic(tab); tab.drain_events(1.2)
        typed = val(tab, "(document.getElementById('aiInput')||{}).value||''") or ""
        check("متنِ تایپ‌شده پاک نمی‌شود",
              "موجودی طلا" in typed and "چقدر است" in typed, typed)

        # ── ۴. سه بار پشت سر هم ────────────────────────────────────────────
        print("\n── سه شروع و توقف پیاپی ────────────────────────────────────")
        install(tab, speech='none', supports=['audio/mp4'])
        for _ in range(3):
            tap_mic(tab); tab.drain_events(0.4)
            tap_mic(tab); tab.drain_events(1.0)
        v5 = shape(tab, "window.__V")
        check("سه ضبط کامل انجام شد",
              v5["started"] == 3 and v5["stopped"] == 3, v5)
        check("هیچ استریمی باز نماند",
              v5["tracksLive"] == 0 and v5["tracksStopped"] == 3, v5)
        check("دکمه قفل نشد", val(tab, "!!AI.listening") is False)
        check("دکمه هنوز قابل زدن است",
              val(tab, "!(document.getElementById('aiMic')||{}).disabled") is True)

        # ── ۵. شکست‌ها حرف می‌زنند ────────────────────────────────────────
        print("\n── هر شکست، یک جمله ────────────────────────────────────────")
        install(tab, speech='none', gumError='NotAllowedError',
                supports=['audio/mp4'])
        tap_mic(tab); tab.drain_events(0.8)
        v6 = shape(tab, "window.__V")
        check("مجوز رد شد → پیام دارد، نه سکوت", len(v6["toasts"]) >= 1, v6["toasts"])
        check("پیام، میکروفون را نام می‌برد",
              any("میکروفون" in t for t in v6["toasts"]), v6["toasts"])
        check("دکمه بعد از رد شدن مجوز قفل نمی‌ماند",
              val(tab, "!!AI.listening") is False)

        # Cancelling before the permission sheet is answered. The rejection
        # lands AFTER the cancel, and a page that reports it tells a person
        # their microphone was denied when they are the one who said no.
        install(tab, speech='none', supports=['audio/mp4'])
        tab.eval_js("""(function(){
          var hold = null;
          var gum = function(){ window.__V.gum++;
            return new Promise(function(_, rej){ hold = rej; }); };
          Object.defineProperty(navigator, 'mediaDevices',
            {configurable:true, value:{getUserMedia: gum}});
          window.__refuse = function(){
            var e = new Error('NotAllowedError'); e.name='NotAllowedError';
            hold(e); };
        })()""")
        tap_mic(tab)                       # start — the sheet is now open
        tap_mic(tab)                       # …and the person cancels it
        tab.eval_js("window.__refuse()")   # the browser refuses afterwards
        tab.drain_events(0.8)
        vc = shape(tab, "window.__V")
        check("انصراف پیش از پاسخ به پنجرهٔ مجوز، پیام «رد شد» نمی‌دهد",
              len(vc["toasts"]) == 0, vc["toasts"])
        check("…و دکمه خاموش می‌ماند", val(tab, "!!AI.listening") is False)

        install(tab, speech='none', recorder=False)
        tap_mic(tab); tab.drain_events(0.6)
        v7 = shape(tab, "window.__V")
        check("بدون MediaRecorder هم ساکت نمی‌ماند", len(v7["toasts"]) >= 1,
              v7["toasts"])

        install(tab, speech='none', mediaDevices=False)
        tap_mic(tab); tab.drain_events(0.6)
        v8 = shape(tab, "window.__V")
        check("بدون mediaDevices هم ساکت نمی‌ماند", len(v8["toasts"]) >= 1,
              v8["toasts"])

        install(tab, speech='none', supports=['audio/mp4'], secure=False)
        tap_mic(tab); tab.drain_events(0.6)
        v9 = shape(tab, "window.__V")
        check("صفحهٔ ناامن: توضیح داده می‌شود و getUserMedia صدا نمی‌شود",
              len(v9["toasts"]) >= 1 and v9["gum"] == 0, v9)

        # ── ۶. آیفونی که recogniser دارد ولی کار نمی‌کند ──────────────────
        # This is the exact iPhone in the report: Safari, the object present,
        # and the engine dead behind it. Neither shape may end in silence.
        print("\n── آیفونِ گزارش: recogniser هست، کار نمی‌کند ────────────────")
        install(tab, speech='throws', supports=['audio/mp4'])
        t = tap_mic(tab)
        check("start() پرتاب کرد → همان tap به ضبط می‌رسد",
              bool(t) and t.get("gumAfterClick") == 1, t)
        tab.drain_events(0.5)
        v10 = shape(tab, "window.__V")
        check("…و واقعاً ضبط شروع شد", v10["started"] == 1, v10)

        install(tab, speech='errors', supports=['audio/mp4'])
        tap_mic(tab); tab.drain_events(0.8)
        v11 = shape(tab, "window.__V")
        check("service-not-allowed دیگر بی‌صدا رد نمی‌شود",
              len(v11["toasts"]) >= 1, v11["toasts"])
        check("دکمه بعدش خاموش است", val(tab, "!!AI.listening") is False)

        # ── ۷. اندروید دست‌نخورده ─────────────────────────────────────────
        print("\n── اندروید: همان مسیر قبلی، بی‌تغییر ───────────────────────")
        install(tab, speech='working', supports=['audio/webm;codecs=opus'])
        tab.eval_js("var b=document.getElementById('aiInput');if(b)b.value='';AI.draft=''")
        t = tap_mic(tab)
        tab.drain_events(0.4)
        v12 = shape(tab, "window.__V")
        check("تشخیص گفتار استارت شد", v12["recognizerStarted"] == 1, v12)
        check("و میکروفونِ خام اصلاً باز نشد",
              v12["gum"] == 0 and v12["recMade"] == 0, v12)
        check("دکمه در حال شنیدن است", val(tab, "!!AI.listening") is True)
        tab.eval_js("window.__speak('بدهکارهای بالای سی روز')")
        tab.drain_events(0.6)
        check("گفته در جعبه نشست",
              "بدهکارهای بالای سی روز"
              in (val(tab, "(document.getElementById('aiInput')||{}).value||''") or ""),
              val(tab, "(document.getElementById('aiInput')||{}).value||''"))
        v13 = shape(tab, "window.__V")
        check("اندروید هم چیزی را خودش نمی‌فرستد", v13["sent"] == 0, v13["sent"])
        check("و چیزی به ai/voice پست نشد", len(v13["posted"]) == 0, v13["posted"])
        check("شنیدن تمام شد", val(tab, "!!AI.listening") is False)

        print("\n── کنسول ───────────────────────────────────────────────────")
        # A path built out of rejected promises is exactly the kind that
        # passes every assertion above while throwing into the console on a
        # real phone, so the run is only clean if nothing was thrown.
        errs = [t for t in tab.exceptions if "favicon" not in t]
        check("هیچ استثنای بی‌صاحبی پرتاب نشد", not errs, errs[:3])

    print("\n" + ("همه درست است ✓" if not BAD
                  else "شکست‌ها:\n  - " + "\n  - ".join(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
