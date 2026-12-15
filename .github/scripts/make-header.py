#!/usr/bin/env python3
"""Draw .github/assets/header.svg: one screen of a WezTerm + starship terminal
in the "noir" theme (pure black, grays, one lavender accent).

The command output in the picture is real. The script runs eza and bat on a
throwaway folder holding PROJECTS and STACK, then turns their ANSI colours into
SVG with the same palette as wezterm.lua. Box-drawing characters are drawn as
lines, the way WezTerm draws them, so the bat frame joins up at any zoom.

Run from the repo root after changing PROJECTS or STACK:

    python3 .github/scripts/make-header.py             # header.svg
    python3 .github/scripts/make-header.py --no-mask   # without the corner mask

Needs eza and bat on PATH. The fonts in .github/assets/fonts are subsets of
JetBrainsMono Nerd Font Mono (SIL Open Font License 1.1, see OFL.txt there).
"""

import argparse
import base64
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / ".github" / "assets"

PROJECTS = ["Guardrail-MCP", "IPOPilot", "meshery", "opengap", "recon_cli", "Resona", "timer_buddy"]
STACK = """\
langs = ["javascript", "typescript", "python", "kotlin", "rust", "bash", "lua"]
web   = ["react", "next.js", "node", "django"]
tools = ["git", "neovim", "arch linux"]
"""

# wezterm.lua, colour scheme "Noir"
FG = "#d4d4d4"
BG = "#000000"
ANSI = ["#1c1c1c", "#c4746e", "#8a9a7b", "#c4b28a", "#8ba4b0", "#a99bc9", "#8ea4a2", "#c8c8c8",
        "#5f5f5f", "#e08e86", "#a6b896", "#dccaa4", "#a8c0cc", "#c5b8e6", "#a8c2bf", "#f2f2f2"]
# starship.toml, palette "noir"
TEXT = "#e6e6e6"    # folder
ACCENT = "#b4a7d6"  # ❯ and the cursor

# eza's colours from .bashrc (only the long-listing keys are set, so the grid uses eza's defaults)
EZA_COLORS = ("xx=38;5;238:da=38;5;244:uu=38;5;245:un=38;5;241:gu=38;5;245:gn=38;5;241:sn=38;5;250:"
              "sb=38;5;244:lc=38;5;244:ur=38;5;246:uw=38;5;246:ux=38;5;246:ue=38;5;246:gr=38;5;243:"
              "gw=38;5;243:gx=38;5;243:tr=38;5;240:tw=38;5;240:tx=38;5;240")

# Geometry: 12 pt JetBrains Mono as in wezterm.lua; one cell is 0.6 em wide, 1.32 em tall.
FONT = 16
CW = FONT * 0.6
LH = FONT * 1.32
ASCENT = FONT * 1.02
PAD_X, PAD_Y = 20, 18
WIDTH = 1000
PAD_RIGHT = 120  # wezterm window_padding.right: text never runs under the mask
COLS = int((WIDTH - PAD_X - PAD_RIGHT) // CW)

# The corner mask: wezterm's corner.gif, 97x117, 100 ms a frame, forward then back,
# 85% opacity, 10 px in from the top-right corner. The strip holds the 19 unique
# frames, each with a 1 px black gutter on both sides.
MASK_W, MASK_H, MASK_INSET, MASK_OPACITY = 97, 117, 10, 0.85
MASK_FRAMES, MASK_PITCH, MASK_FRAME_S = 19, 99, 0.1

# Typing rhythm, in seconds.
KEY = 0.08        # per character
FIRST_IDLE = 0.9  # before typing the first command
IDLE = 0.7        # at each later prompt
ENTER = 0.45      # between the last key and Enter
REDRAW = 0.12     # starship draws the next prompt a moment after the output

SGR = re.compile(r"\x1b\[([0-9;]*)m")
BOX = {"─": "h", "│": "v", "┬": "hd", "┼": "hv", "┴": "hu", "┌": "rd", "┐": "ld", "└": "ru", "┘": "lu",
       "├": "vr", "┤": "vl"}


def xterm256(n):
    if n < 16:
        return n
    if n < 232:
        n -= 16
        levels = [0, 95, 135, 175, 215, 255]
        return "#%02x%02x%02x" % (levels[n // 36], levels[n // 6 % 6], levels[n % 6])
    v = 8 + (n - 232) * 10
    return "#%02x%02x%02x" % (v, v, v)


def resolve(fg, bold):
    """WezTerm's default bold_brightens_ansi_colors: bold shifts palette 0-7 to the bright row."""
    if fg is None:
        return FG
    if isinstance(fg, int):
        return ANSI[fg + 8] if bold and fg < 8 else ANSI[fg]
    return fg


def parse_ansi(text):
    """ANSI text -> rows of (char, colour, bold) cells. Colour state carries across lines, as in a terminal."""
    rows, fg, bold = [], None, False
    for line in text.rstrip("\n").split("\n"):
        row, pos = [], 0
        for m in list(SGR.finditer(line)) + [None]:
            end = m.start() if m else len(line)
            row += [(ch, resolve(fg, bold), bold) for ch in line[pos:end]]
            if not m:
                break
            params = [int(p) if p else 0 for p in m.group(1).split(";")] if m.group(1) else [0]
            i = 0
            while i < len(params):
                p = params[i]
                if p == 0:
                    fg, bold = None, False
                elif p == 1:
                    bold = True
                elif p == 22:
                    bold = False
                elif 30 <= p <= 37:
                    fg = p - 30
                elif 90 <= p <= 97:
                    fg = p - 90 + 8
                elif p == 39:
                    fg = None
                elif p == 38 and params[i + 1:i + 2] == [5]:
                    fg = xterm256(params[i + 2])
                    i += 2
                elif p == 38 and params[i + 1:i + 2] == [2]:
                    fg = "#%02x%02x%02x" % tuple(params[i + 2:i + 5])
                    i += 4
                i += 1
            pos = m.end()
        rows.append(row)
    return rows


def run(cmd, cwd, env=None):
    exe = shutil.which(cmd[0])
    if not exe:
        sys.exit(f"{cmd[0]} is not on PATH; it is needed for the real output in the header.")
    return subprocess.run([exe] + cmd[1:], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def capture_session():
    with tempfile.TemporaryDirectory() as home:
        for name in PROJECTS:
            os.makedirs(os.path.join(home, "code", name))
        Path(home, "stack.toml").write_text(STACK)
        env = {k: v for k, v in os.environ.items() if k != "LS_COLORS"}
        env.update(EZA_COLORS=EZA_COLORS, BAT_THEME="ansi")
        ls = run(["eza", "--icons=always", "--group-directories-first", "--color=always", f"--width={COLS}", "code"],
                 home, env)
        cat = run(["bat", "--paging=never", "--color=always", "--decorations=always", f"--terminal-width={COLS}",
                   "stack.toml"], home, env)
    # `ls` and `cat` are the aliases from .bashrc (eza and bat).
    return [("ls code", parse_ansi(ls)), ("cat stack.toml", parse_ansi(cat)), (None, None)]


def build_timeline(session):
    """Lay the session out row by row, with the second at which each row appears."""
    rows, typing, t, final_cursor = [], [], 0.0, None
    for i, (cmd, output) in enumerate(session):
        if i:
            rows.append(([], t))  # starship's blank line before each prompt
        rows.append(([("~", TEXT, True)], t))
        prompt = [("❯", ACCENT, False), (" ", FG, False)] + [(ch, FG, False) for ch in cmd or ""]
        rows.append((prompt, t))
        row = len(rows) - 1
        if cmd is None:
            final_cursor = (row, 2, t)
            break
        start = t + (FIRST_IDLE if i == 0 else IDLE)
        enter = start + len(cmd) * KEY + ENTER
        typing.append(dict(row=row, col=2, n=len(cmd), start=start, enter=enter))
        rows += [(cells, enter) for cells in output]
        t = enter + REDRAW
    return rows, typing, final_cursor


def font_face(weight, name):
    data = base64.b64encode((ASSETS / "fonts" / name).read_bytes()).decode()
    return (f'@font-face{{font-family:"JBM";font-weight:{weight};'
            f'src:url(data:font/woff2;base64,{data}) format("woff2")}}')


def fmt(n):
    return f"{n:.2f}".rstrip("0").rstrip(".")


def render(session, with_mask, at=0.0):
    rows, typing, final_cursor = build_timeline(session)
    height = round(PAD_Y * 2 + len(rows) * LH)
    x_of = lambda col: PAD_X + col * CW
    y_of = lambda row: PAD_Y + row * LH

    classes = {}

    def cls(colour, bold):
        key = (colour, bold)
        if key not in classes:
            classes[key] = f"c{len(classes)}"
        return classes[key]

    # Rows that appear at the same moment share one group.
    groups = {}
    for r, (cells, shown) in enumerate(rows):
        out = groups.setdefault(shown, [])
        y_top = y_of(r)
        base = fmt(y_top + ASCENT)
        col = 0
        while col < len(cells):
            ch, colour, bold = cells[col]
            if ch == " ":
                col += 1
                continue
            if ch in BOX:
                start = col
                while col < len(cells) and cells[col][0] in BOX and cells[col][1] == colour:
                    col += 1
                out.append(box_paths(cells[start:col], start, y_top, colour))
                continue
            start, text = col, []
            while col < len(cells) and cells[col][1:] == (colour, bold) and cells[col][0] not in BOX:
                text.append(cells[col][0])
                col += 1
            body = "".join(text).rstrip(" ")
            out.append(f'<text x="{fmt(x_of(start))}" y="{base}" class="{cls(colour, bold)}">'
                       f'{html.escape(body.replace(" ", chr(0xA0)), quote=False)}</text>')

    # Each command is hidden under a black cover that slides right one cell per key,
    # with the caret riding on its left edge. Both live in their prompt's group, so
    # they stay hidden until that prompt is drawn.
    keyframes = []
    for i, ty in enumerate(typing):
        n, dur = ty["n"], ty["n"] * KEY
        dx = fmt(n * CW)
        keyframes.append(f"@keyframes cover{i}{{from{{opacity:1;transform:none}}"
                         f"to{{opacity:1;transform:translateX({dx}px)}}}}")
        keyframes.append(f"@keyframes caret{i}{{from{{transform:none}}to{{transform:translateX({dx}px)}}}}")
        x, y = fmt(x_of(ty["col"])), fmt(y_of(ty["row"]))
        steps = f"steps({n})"
        groups[rows[ty["row"]][1]] += [
            f'<rect class="cover" x="{x}" y="{y}" width="{dx}" height="{fmt(LH)}" '
            f'style="animation:cover{i} {fmt(dur)}s {steps} {fmt(ty["start"] - at)}s both"/>',
            f'<rect class="caret" x="{x}" y="{y}" width="{fmt(CW)}" height="{fmt(LH)}" '
            f'style="animation:caret{i} {fmt(dur)}s {steps} {fmt(ty["start"] - at)}s both,'
            f'off .01s linear {fmt(ty["enter"] - at)}s both"/>']

    # The resting caret: a steady block, as wezterm.lua sets it.
    row, col, shown = final_cursor
    groups[shown].append(f'<rect x="{fmt(x_of(col))}" y="{fmt(y_of(row))}" width="{fmt(CW)}" '
                         f'height="{fmt(LH)}" fill="{ACCENT}"/>')

    parts = []
    for shown in sorted(groups):
        body = "".join(groups[shown])
        if shown <= 0:
            parts.append(f"<g>{body}</g>")
        else:
            parts.append(f'<g class="on" style="animation-delay:{fmt(shown - at)}s">{body}</g>')

    if with_mask:
        parts.append(mask_svg(keyframes, at))

    styles = [font_face(400, "jbm-nerd-mono-regular.woff2"), font_face(700, "jbm-nerd-mono-bold.woff2"),
              f'text{{font-family:"JBM",ui-monospace,"SF Mono",Menlo,Consolas,monospace;font-size:{FONT}px;'
              f'font-kerning:none;font-variant-ligatures:none}}',
              ".on{animation:on .01s linear both}",
              "@keyframes on{from{opacity:0}to{opacity:1}}",
              "@keyframes off{from{opacity:1}to{opacity:0}}",
              f".cover{{fill:{BG};opacity:0}}",
              f".caret{{fill:{ACCENT};opacity:0}}"]
    styles += [f".{name}{{fill:{colour}{';font-weight:700' if bold else ''}}}" for (colour, bold), name in classes.items()]
    styles += keyframes
    styles.append("@media (prefers-reduced-motion:reduce){.on,.cover,.caret,.mask{animation:none!important}}")

    label = describe(session)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" '
            f'height="{height}" role="img" aria-label="{html.escape(label)}">\n'
            f"<title>{html.escape(label)}</title>\n"
            f"<style>{''.join(styles)}</style>\n"
            f'<rect width="{WIDTH}" height="{height}" fill="{BG}"/>\n'
            + "\n".join(parts) + "\n</svg>\n")


def box_paths(cells, start_col, y_top, colour):
    """Draw a run of box-drawing cells as 1 px lines, centred in each cell like WezTerm's own glyphs."""
    x0 = PAD_X + start_col * CW
    mid_y = round(y_top + LH / 2) + 0.5
    horizontal, vertical = [], []  # horizontal: [from, to] spans, merged while they touch
    for i, (ch, _, _) in enumerate(cells):
        kind = BOX[ch]
        left, right = x0 + i * CW, x0 + (i + 1) * CW
        mid_x = round(left + CW / 2) + 0.5
        if "h" in kind or "l" in kind or "r" in kind:
            a = mid_x if ("r" in kind and "h" not in kind) else left
            b = mid_x if ("l" in kind and "h" not in kind) else right
            if horizontal and abs(horizontal[-1][1] - a) < 0.01:
                horizontal[-1][1] = b
            else:
                horizontal.append([a, b])
        if "v" in kind:
            vertical.append(f"M{fmt(mid_x)} {fmt(y_top)}V{fmt(y_top + LH)}")
        elif "d" in kind:
            vertical.append(f"M{fmt(mid_x)} {fmt(mid_y)}V{fmt(y_top + LH)}")
        elif "u" in kind:
            vertical.append(f"M{fmt(mid_x)} {fmt(y_top)}V{fmt(mid_y)}")
    d = [f"M{fmt(a)} {fmt(mid_y)}H{fmt(b)}" for a, b in horizontal] + vertical
    return f'<path d="{"".join(d)}" stroke="{colour}" stroke-width="1" fill="none"/>'


def mask_svg(keyframes, at):
    strip = base64.b64encode((ASSETS / "src" / "mask-strip.png").read_bytes()).decode()
    order = list(range(MASK_FRAMES)) + list(range(MASK_FRAMES - 2, 0, -1))  # forward, then back
    steps = []
    for i, frame in enumerate(order + [0]):
        steps.append(f"{fmt(100 * i / len(order))}%{{transform:translateX(-{frame * MASK_PITCH}px)}}")
    keyframes.append("@keyframes mask{" + "".join(steps) + "}")
    period = len(order) * MASK_FRAME_S
    x = WIDTH - MASK_INSET - MASK_W
    return (f'<svg x="{x}" y="{MASK_INSET}" width="{MASK_W}" height="{MASK_H}" viewBox="0 0 {MASK_W} {MASK_H}" '
            f'opacity="{MASK_OPACITY}"><image class="mask" x="-1" width="{MASK_FRAMES * MASK_PITCH}" '
            f'height="{MASK_H}" style="animation:mask {fmt(period)}s step-end {fmt(-at)}s infinite" '
            f'href="data:image/png;base64,{strip}"/></svg>')


def describe(session):
    projects = ", ".join(PROJECTS)
    stack = "; ".join(line.replace('"', "").replace("[", "").replace("]", "").replace("  ", " ").strip()
                      for line in STACK.strip().splitlines())
    return f"Terminal. ls code: {projects}. cat stack.toml: {stack}."


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--no-mask", action="store_true", help="leave out the animated corner mask")
    ap.add_argument("--out", type=Path, default=ASSETS / "header.svg")
    ap.add_argument("--at", type=float, default=0.0, help=argparse.SUPPRESS)  # preview: start the animation N s in
    args = ap.parse_args()
    svg = render(capture_session(), not args.no_mask, args.at)
    args.out.write_text(svg)
    print(f"wrote {args.out} ({len(svg.encode()) / 1024:.0f} KiB)")


if __name__ == "__main__":
    main()
