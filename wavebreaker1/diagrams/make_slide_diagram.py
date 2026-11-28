"""Draws the simplified component diagram for slides (needs rsvg-convert for the PNGs)."""
import os, subprocess
OUT = os.path.dirname(os.path.abspath(__file__))
THEMES = {
    "dark":  dict(bg="#1e1f24", fg="#f2f2f2", sub="#a9adb6", box="#26282f", frame="#8a8f99", main="#5aa9ff", kill="#ff6b6b"),
    "light": dict(bg="#ffffff", fg="#1d1f24", sub="#5b616b", box="#f5f6f8", frame="#8a8f99", main="#1f6fd1", kill="#d43c3c"),
}
FONT = "Helvetica Neue, Helvetica, Arial, sans-serif"

def svg(t):
    o = []
    a = o.append
    a(f'<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="900" viewBox="0 0 1600 900" font-family="{FONT}">')
    a('<defs>')
    for name, col in (("fg", t["fg"]), ("main", t["main"]), ("kill", t["kill"])):
        a(f'<marker id="a-{name}" viewBox="0 0 12 12" refX="11" refY="6" markerWidth="11" markerHeight="11" orient="auto-start-reverse">'
          f'<path d="M1,1 L11,6 L1,11" fill="none" stroke="{col}" stroke-width="1.6"/></marker>')
    a('</defs>')
    a(f'<rect width="1600" height="900" fill="{t["bg"]}"/>')

    def box(x, y, w, h, title, lines, accent=None, extra=0):
        stroke = accent or t["fg"]
        a(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{t["box"]}" stroke="{stroke}" stroke-width="{2.5 if accent else 1.8}"/>')
        cy = y + h / 2 - (len(lines) * 13) + 6 + extra
        a(f'<text x="{x + w/2}" y="{cy}" text-anchor="middle" font-size="28" font-weight="700" fill="{t["fg"]}">{title}</text>')
        for i, ln in enumerate(lines):
            a(f'<text x="{x + w/2}" y="{cy + 34 + i*26}" text-anchor="middle" font-size="20" fill="{t["sub"]}">{ln}</text>')

    def path(d, kind="fg", dash=True, label=None, lx=0, ly=0, anchor="middle"):
        col = t[kind]
        da = ' stroke-dasharray="9 7"' if dash else ''
        a(f'<path d="{d}" fill="none" stroke="{col}" stroke-width="{2.6 if kind != "fg" else 2}"{da} marker-end="url(#a-{kind})"/>')
        if label:
            a(f'<text x="{lx}" y="{ly}" text-anchor="{anchor}" font-size="18" font-style="italic" fill="{col if kind != "fg" else t["sub"]}">{label}</text>')

    # frame
    a(f'<rect x="300" y="70" width="950" height="760" rx="14" fill="none" stroke="{t["frame"]}" stroke-width="2"/>')
    a(f'<text x="775" y="112" text-anchor="middle" font-size="30" font-weight="700" fill="{t["fg"]}">Wavebreaker</text>')
    a(f'<text x="775" y="140" text-anchor="middle" font-size="19" fill="{t["sub"]}">safety layer between every actor and the plant</text>')

    # actors
    box(40, 170, 230, 110, "Agent", ["untrusted LLM"])
    box(40, 395, 230, 110, "Human", ["supervisor"])
    box(40, 620, 230, 110, "Killswitch", ["emergency override"], accent=t["kill"])
    box(1320, 385, 240, 130, "Plant", ["data-center", "controller"])

    # inside
    box(420, 170, 320, 120, "Resolver", ["priority, then no-kill rules"], accent=t["main"])
    box(880, 170, 300, 120, "Actuator Guarantee", ["sends and verifies"], accent=t["main"])
    box(420, 395, 320, 115, "Claim Store", ["holds + pending requests"])
    box(420, 620, 320, 115, "Fail-safe", ["life-saving reflexes"])
    box(880, 620, 300, 115, "Model", ["reads and interprets the plant"])

    # main command path
    path("M270,230 L418,230", "main", dash=False, label="command", lx=362, ly=218)
    path("M418,258 L272,258", "main", dash=False, label="answer + why", lx=354, ly=284)
    path("M740,230 L878,230", "main", dash=False, label="safe target", lx=809, ly=218)
    path("M1180,230 L1440,230 L1440,383", "main", dash=False, label="commands", lx=1310, ly=218)
    # sensing
    path("M1440,515 L1440,677 L1182,677", label="readings", lx=1312, ly=666)
    path("M880,677 L742,677", label="belief", lx=811, ly=666)
    path("M1030,620 L1030,345 L700,345 L700,292", label="belief", lx=868, ly=335)
    path("M580,620 L580,512", label="reflexes", lx=592, ly=572, anchor="start")
    path("M580,395 L580,292", label="claims", lx=592, ly=358, anchor="start")
    path("M270,450 L418,450", label="hold", lx=362, ly=438)
    # killswitch bypass
    path("M270,700 L285,700 L285,790 L1215,790 L1215,265 L1182,265", "kill", label="bypass: direct commands", lx=767, ly=780)
    a('</svg>')
    return "\n".join(o)

for name, t in THEMES.items():
    p = f"{OUT}/components-simple-{name}.svg"
    open(p, "w").write(svg(t))
    subprocess.run(["rsvg-convert", "-w", "3200", "-o", p.replace(".svg", ".png"), p], check=True)
    print(p)
