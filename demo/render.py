"""Render demo/pangram-gate-demo.mp4: a Claude Code session where pangram-gate blocks an AI apology.

The hook output shown is produced live by scripts/pangram_gate.py in mock mode.
Needs: pip install playwright && playwright install chromium; ffmpeg on PATH.
"""

import html
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import pangram_gate as pg  # noqa: E402

FPS, SECONDS, W, H = 30, 14, 1600, 900


def hook(text):
    cache = tempfile.mkdtemp()
    ev = {"hook_event_name": "PreToolUse", "tool_name": "mcp__slack__post_message",
          "tool_input": {"channel": "#customers", "text": text}}
    env = dict(os.environ, PANGRAM_GATE_MOCK="1", PANGRAM_GATE_CACHE_DIR=cache)
    out = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "pangram_gate.py")],
                         input=json.dumps(ev), capture_output=True, text=True, env=env).stdout
    shutil.rmtree(cache)
    return json.loads(out) if out.strip() else None


def page():
    blocked = hook(pg.DEMO_APOLOGY)
    assert blocked and blocked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert hook(pg.DEMO_HUMAN) is None
    v = pg.summarize(pg.mock_detect(pg.DEMO_APOLOGY))
    flagged = "".join('<div class="flag">▍ <span class="q">"%s"</span></div>' % html.escape(w["text"][:92].rstrip() + "…")
                      for w in v["flagged"][:3])
    e = html.escape
    return TEMPLATE % {
        "prompt": "reply to the #customers thread about this morning's outage",
        "ai": e(pg.DEMO_APOLOGY), "human": e(pg.DEMO_HUMAN), "flagged": flagged,
        "score": round(v["score"] * 100), "words": pg.word_count(pg.DEMO_APOLOGY),
        "hwords": pg.word_count(pg.DEMO_HUMAN),
    }


TEMPLATE = r"""<!doctype html><html><head><meta charset="utf-8"><style>
@font-face{font-family:JB;src:local("JetBrains Mono")}
*{box-sizing:border-box;margin:0}
body{width:1600px;height:900px;background:#0b0b0c;font-family:"JetBrains Mono","DejaVu Sans Mono","DejaVu Sans",monospace;color:#d8d8d4;overflow:hidden;
 display:flex;align-items:center;justify-content:center}
.win{width:1480px;height:820px;background:#141415;border:1px solid #2a2a2c;border-radius:14px;overflow:hidden;
 box-shadow:0 40px 120px rgba(0,0,0,.6)}
.bar{position:relative;z-index:2;height:44px;display:flex;align-items:center;padding:0 18px;gap:9px;border-bottom:1px solid #222224;background:#18181a}
.dot{width:13px;height:13px;border-radius:50%%;background:#3a3a3d}
.title{flex:1;text-align:center;color:#6d6d70;font-size:15px;margin-right:60px}
.body{padding:30px 40px;font-size:19px;line-height:1.55}
.el{opacity:0}
.user{color:#8a8a8e}.user b{color:#f2f2ee;font-weight:500}
.tool{margin-top:22px}.tool .g{color:#d8d8d4}.tool .n{color:#f2f2ee;font-weight:700}.tool .a{color:#8a8a8e}
.msg{margin:8px 0 0 28px;padding-left:16px;border-left:2px solid #2e2e31;color:#a9a9ac;font-size:17px;max-height:140px;overflow:hidden}
.block{margin-top:22px;border:1.5px solid #ff4b2b;border-radius:10px;overflow:hidden}
.bhead{background:#ff4b2b;color:#0b0b0c;font-weight:800;font-size:20px;padding:10px 18px;display:flex;justify-content:space-between;letter-spacing:.02em}
.bbody{padding:12px 18px;font-size:16.5px;color:#d8d8d4;background:#1d1210}
.flag{color:#ff8a70}.q{color:#e8c9c1}
.think{margin-top:22px;color:#e8875c}
.ok{margin-top:8px;margin-left:28px;color:#7fd99a;font-size:18px}
.cur{display:inline-block;width:11px;height:22px;background:#d8d8d4;vertical-align:-4px;margin-left:2px}
.spin{color:#ff4b2b}
</style></head><body><div class="win">
<div class="bar"><span class="dot"></span><span class="dot"></span><span class="dot"></span><span class="title">claude — ~/support</span></div>
<div class="body">
<div class="el user" id="u">&gt; <b id="ut"></b><span class="cur" id="c1"></span></div>
<div class="el tool" id="t1"><span class="g">● </span><span class="n">slack - post_message</span> <span class="a">(MCP)(channel: "#customers")</span>
 <div class="msg">%(ai)s</div></div>
<div class="el" id="chk" style="margin:10px 0 0 28px;color:#8a8a8e;font-size:17px"><span class="spin" id="sp">⠋</span> pangram-gate · scoring %(words)s words</div>
<div class="el block" id="bl"><div class="bhead"><span>■ BLOCKED BY PANGRAM-GATE</span><span>%(score)s%% AI · threshold 50%%</span></div>
 <div class="bbody">%(flagged)s<div style="margin-top:8px;color:#8a8a8e">rewrite it the way the user would actually write it. plain words, concrete facts.</div></div></div>
<div class="el think" id="th">✻ rewriting in plain words…</div>
<div class="el tool" id="t2"><span class="g">● </span><span class="n">slack - post_message</span> <span class="a">(MCP)(channel: "#customers")</span>
 <div class="msg" style="color:#d8d8d4">%(human)s</div></div>
<div class="el ok" id="ok">✓ pangram-gate · human · sent</div>
</div></div>
<script>
const P="%(prompt)s";
const S="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏";
function show(id,t,at,d){const e=document.getElementById(id);const k=Math.max(0,Math.min(1,(t-at)/(d||.25)));
 e.style.opacity=k;e.style.transform="translateY("+(1-k)*6+"px)";}
window.setT=function(t){
 const n=Math.floor(Math.max(0,Math.min(1,(t-.4)/1.6))*P.length);
 document.getElementById("ut").textContent=P.slice(0,n);
 document.getElementById("c1").style.opacity=(t<2.4&&Math.floor(t*2.2)%%2==0)?1:0;
 show("u",t,0,.01);show("t1",t,2.6);show("chk",t,3.6,.15);
 document.getElementById("sp").textContent=S[Math.floor(t*12)%%S.length];
 document.getElementById("chk").style.display=t<5.0?"block":"none";
 show("bl",t,5.0,.12);
 const b=document.getElementById("bl");const p=t-5.0;b.style.boxShadow=(p>0&&p<1.2)?"0 0 "+(40*(1.2-p))+"px rgba(255,75,43,.55)":"none";
 show("th",t,8.2);show("t2",t,9.4);show("ok",t,10.6);
 const sh=t>9.2?Math.min(1,(t-9.2)/.5):0;document.querySelector(".body").style.transform="translateY("+(-sh*300)+"px)";
};
setT(0);
</script></body></html>"""


def main():
    from playwright.sync_api import sync_playwright
    frames = tempfile.mkdtemp()
    with open(os.path.join(frames, "index.html"), "w") as f:
        f.write(page())
    with sync_playwright() as p:
        b = p.chromium.launch()
        pgx = b.new_page(viewport={"width": W, "height": H}, device_scale_factor=1.2)
        pgx.goto("file://" + os.path.join(frames, "index.html"))
        pgx.wait_for_timeout(300)
        for i in range(FPS * SECONDS):
            pgx.evaluate("setT(%f)" % (i / FPS))
            pgx.screenshot(path=os.path.join(frames, "f%04d.png" % i))
        for t, name in ((6.0, "pangram-gate-block.png"), (3.9, "check.png"), (12.5, "after.png")):
            pgx.evaluate("setT(%f)" % t)
            pgx.screenshot(path=os.path.join(HERE if t == 6.0 else frames, name))
            if t != 6.0:
                shutil.copy(os.path.join(frames, name), "/tmp/pg-" + name)
        b.close()
    out = os.path.join(HERE, "pangram-gate-demo.mp4")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS), "-i", os.path.join(frames, "f%04d.png"),
                    "-vf", "scale=1920:1080:flags=lanczos", "-c:v", "libx264", "-preset", "slow", "-crf", "16",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", out], check=True)
    shutil.rmtree(frames)
    print(out)


if __name__ == "__main__":
    main()
