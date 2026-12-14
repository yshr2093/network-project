"""설계문서.md → 설계문서.pdf (제출용) + 설계문서.pptx (편집용, 사진 넣기 가능).

    pip install python-pptx                    # 한 번만
    python3 docs/build_docs.py [--out <폴더>]  # 기본 출력: 저장소 옆 '제출물' 폴더 (저장소에는 올리지 않는다)

- 캡처를 <출력 폴더>/captures/1.png … 8.png (jpg 도 됨) 로 저장해 두면 두 파일 모두 자동으로 들어간다.
  없는 번호는 빈 틀로 남고, PPTX 에서 직접 그림을 넣으면 된다 (삽입 → 그림, 틀 상자는 지우기).
- PDF 는 Google Chrome(헤드리스)로 인쇄한다. 다른 경로면 CHROME 환경 변수로 지정.
- md 의 '<!-- page -->' 는 쪽 나눔, '<!-- cols: 15,15,… -->' 는 바로 다음 표의 열 너비 비율.
"""
import html
import math
import os
import pathlib
import re
import subprocess
import sys
import tempfile

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.parts.image import Image as PptxImage
from pptx.util import Emu, Inches, Pt

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "설계문서.md")
# 결과물은 저장소 밖(LMS 제출용 폴더)에 만든다: 기본 = 저장소 옆의 '제출물' 폴더, --out <폴더> 로 바꿀 수 있다
OUT_DIR = os.path.abspath(sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv
                          else os.path.join(HERE, "..", "..", "제출물"))
OUT_PDF = os.path.join(OUT_DIR, "설계문서.pdf")
OUT_PPTX = os.path.join(OUT_DIR, "설계문서.pptx")
CAPS = os.path.join(OUT_DIR, "captures")
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

# ── 쪽 · 글꼴 · 색 (PDF 와 PPTX 가 같은 값을 쓴다) ──
PAGE_W, PAGE_H = 8.27, 11.69                 # A4, inch
MX, MT, MB = 0.75, 0.65, 0.7                 # 좌우 · 위 · 아래 여백
CW = PAGE_W - 2 * MX                         # 본문 폭
FONT = "Apple SD Gothic Neo"
MONO = "Menlo"
SZ = {"title": 17, "meta": 8.5, "h2": 12.5, "p": 9.5, "table": 8, "cap": 9.5, "foot": 7.5}
INK, ACCENT, MUTED, LINE, HEAD_BG = "1F2A30", "0E6E74", "6B7780", "B9C3C9", "E6EEF0"
DOC_TITLE = "스마트 캠퍼스 IoT 서비스 설계 문서"


# ═════════════════════════ md 읽기 ═════════════════════════
def parse(md):
    """블록 목록: (kind, data). kind = title | p | h2 | table | arch | page"""
    blocks, lines, i, cols = [], md.splitlines(), 0, None
    while i < len(lines):
        s = lines[i].rstrip()
        if not s.strip() or s.strip() == "---":
            i += 1
            continue
        if s.startswith("<!--"):
            m = re.match(r"<!--\s*cols:\s*([\d,\s]+)-->", s)
            if m:
                cols = [float(x) for x in m.group(1).split(",")]
            elif re.match(r"<!--\s*page\s*-->", s):
                blocks.append(("page", None))
            while "-->" not in lines[i]:
                i += 1
            i += 1
            continue
        if s.startswith("```"):
            kind = s[3:].strip() or "code"
            body = []
            i += 1
            while not lines[i].startswith("```"):
                body.append(lines[i])
                i += 1
            i += 1
            blocks.append((kind, "\n".join(body)))
            continue
        if s.startswith("# "):
            blocks.append(("title", s[2:].strip()))
        elif s.startswith("## "):
            blocks.append(("h2", s[3:].strip()))
        elif s.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            blocks.append(("table", {"rows": rows, "cols": cols}))
            cols = None
            continue
        else:
            para = [s.lstrip("> ").strip()]
            i += 1
            while i < len(lines) and lines[i].strip() and not re.match(r"(#|\||```|<!--|---)", lines[i]):
                para.append(lines[i].lstrip("> ").strip())
                i += 1
            blocks.append(("p", "\n".join(para)))
            continue
        i += 1
    return blocks


def runs(text):
    """인라인 서식 → [(글자, bold, code)]"""
    out = []
    for part in re.split(r"(\*\*.+?\*\*|`[^`]+`)", text):
        if not part:
            continue
        if part.startswith("**"):
            out.append((part[2:-2], True, False))
        elif part.startswith("`"):
            out.append((part[1:-1], False, True))
        else:
            out.append((part, False, False))
    return out


def plain(text):
    return "".join(t for t, _, _ in runs(text))


# ═════════════════════════ 글자 폭 추정 (PPTX 배치용) ═════════════════════════
def _w(ch):
    o = ord(ch)
    if o >= 0x1100:
        return 1.0
    if ch == " ":
        return 0.3
    if ch in "il.,:;'|!()[]`":
        return 0.32
    if ch.isupper() or ch in "mwMW@%":
        return 0.72
    return 0.56


def n_lines(text, size, width_in):
    cap = width_in * 72 / size                        # 한 줄에 들어가는 em
    total = 0
    for line in plain(text).split("\n"):
        cur, n = 0.0, 1
        for word in re.split(r"(?<= )", line):
            w = sum(_w(c) for c in word)
            if cur + w > cap and cur > 0:
                n += 1
                cur = 0.0
                while w > cap:                        # 한 단어가 한 줄보다 길 때
                    n += 1
                    w -= cap
            cur += w
        total += n
    return total


LH = 1.38                                             # 줄 간격 (글자 크기 배수)


def text_h(text, size, width_in):
    return n_lines(text, size, width_in) * size * LH / 72


# ═════════════════════════ 구성도 (두 출력이 같은 도형을 쓴다) ═════════════════════════
FIG_H = 3.55
FIG = {
    "group": (0.0, 0.0, CW, 2.62, "docker compose 내부 네트워크 internal — 호스트에서 보이지 않음"),
    "boxes": [
        (0.15, 0.42, 2.25, 0.95, "E4F1F0", ["sim  (sensor-sim v1.3)", "기기 10대 = MQTT 클라이언트 10개", "client_id s9a44-<기기> · LWT"]),
        (CW - 2.4, 0.42, 2.25, 0.95, "FFF0DD", ["mosquitto  (eclipse-mosquitto:2)", "1883 · 익명 금지 · 계정 + ACL", "passwd 는 시작할 때 생성"]),
        (CW - 2.4, 1.72, 2.25, 0.75, "E6ECF7", ["app  (FastAPI + uvicorn :8000)", "검증 · 중복 제거 · 상태 · 경보 · 명령"]),
        (0.15, 1.72, 2.25, 0.75, "EEEEEE", ["SQLite  /data/app.db", "WAL · 볼륨 appdata"]),
        (CW - 2.4, 2.95, 2.25, 0.52, "FFFFFF", ["브라우저 (viewer · manager)"]),
    ],
    # (x1, y1, x2, y2, 양쪽 화살표?, 라벨, 라벨 x, 라벨 y, 라벨 폭, 정렬)
    "arrows": [
        (2.4, 0.72, CW - 2.4, 0.72, False, "데이터 · status · ack (계정 sim)", 2.45, 0.5, CW - 4.9, "c"),
        (CW - 2.4, 1.12, 2.4, 1.12, False, "cmd (vent) — QoS 1", 2.45, 1.15, CW - 4.9, "c"),
        (CW - 1.62, 1.37, CW - 1.62, 1.72, False, "구독 QoS 1 (계정 bridge)", CW - 4.0, 1.44, 2.33, "r"),
        (CW - 0.95, 1.72, CW - 0.95, 1.37, False, "cmd 발행", CW - 0.88, 1.44, 0.85, "l"),
        (CW - 2.4, 2.1, 2.4, 2.1, False, "SQL (파일 I/O, 쓰기 스레드 1개)", 2.45, 1.88, CW - 4.9, "c"),
        (CW - 1.27, 2.47, CW - 1.27, 2.95, True, "HTTP :8000 — 화면 · REST · SSE  (호스트에 연 유일한 포트)", 0.15, 2.7, CW - 1.5, "r"),
    ],
}


# ═════════════════════════ HTML → PDF ═════════════════════════
def h_inline(text):
    out = []
    for t, b, c in runs(text):
        t = html.escape(t).replace("\n", "<br>")
        out.append(f"<code>{t}</code>" if c else f"<b>{t}</b>" if b else t)
    return "".join(out)


def h_figure():
    s = [f'<svg width="{CW}in" height="{FIG_H}in" viewBox="0 0 {CW * 96} {FIG_H * 96}" xmlns="http://www.w3.org/2000/svg">',
         '<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
         f'<path d="M0,0 L10,5 L0,10 z" fill="#{INK}"/></marker></defs>']
    D = 96
    gx, gy, gw, gh, gl = FIG["group"]
    s.append(f'<rect x="{gx * D + 1}" y="{gy * D + 1}" width="{gw * D - 2}" height="{gh * D}" rx="10" fill="#FAFBFB" '
             f'stroke="#{MUTED}" stroke-dasharray="6 4"/>')
    s.append(f'<text x="{gx * D + 12}" y="{gy * D + 20}" font-size="11.5" fill="#{MUTED}">{html.escape(gl)}</text>')
    for x, y, w, h, fill, lines in FIG["boxes"]:
        s.append(f'<rect x="{x * D}" y="{y * D}" width="{w * D}" height="{h * D}" rx="7" fill="#{fill}" stroke="#{INK}" stroke-width="1"/>')
        top = y * D + h * D / 2 - (len(lines) - 1) * 8.5
        for k, ln in enumerate(lines):
            wt = "700" if k == 0 else "400"
            s.append(f'<text x="{(x + w / 2) * D}" y="{top + k * 17 + 4}" text-anchor="middle" font-size="{11.5 if k == 0 else 10.5}" '
                     f'font-weight="{wt}" fill="#{INK}">{html.escape(ln)}</text>')
    for x1, y1, x2, y2, both, lab, lx, ly, lw, al in FIG["arrows"]:
        st = ' marker-start="url(#ah)"' if both else ""
        s.append(f'<line x1="{x1 * D}" y1="{y1 * D}" x2="{x2 * D}" y2="{y2 * D}" stroke="#{INK}" stroke-width="1.3" marker-end="url(#ah)"{st}/>')
        anchor, tx = {"c": ("middle", lx + lw / 2), "r": ("end", lx + lw), "l": ("start", lx)}[al]
        s.append(f'<text x="{tx * D}" y="{(ly + 0.13) * D}" text-anchor="{anchor}" font-size="10" fill="#{ACCENT}">{html.escape(lab)}</text>')
    s.append("</svg>")
    return "".join(s)


def h_table(t):
    rows, cols = t["rows"], t["cols"] or [1] * len(t["rows"][0])
    tot = sum(cols)
    out = ['<table><colgroup>' + "".join(f'<col style="width:{c / tot * 100:.2f}%">' for c in cols) + "</colgroup>"]
    for r, row in enumerate(rows):
        tag = "th" if r == 0 else "td"
        out.append("<tr>" + "".join(f"<{tag}>{h_inline(c)}</{tag}>" for c in row) + "</tr>")
    out.append("</table>")
    return "".join(out)


def cap_path(n):
    for ext in ("png", "jpg", "jpeg", "PNG", "JPG"):
        p = os.path.join(CAPS, f"{n}.{ext}")
        if os.path.exists(p):
            return p
    return None


def appendix_plan(blocks):
    """부록 블록 → (소개 문단들, [(번호, 이름, 설명)])"""
    intro, caps = [], []
    for kind, data in blocks:
        if kind == "p":
            intro.append(data)
        elif kind == "table":
            caps = [tuple(r[:3]) for r in data["rows"][1:]]
    return intro, caps


CAP_FRAME_H = 3.95


def split_pages(blocks):
    pages, cur = [], []
    for b in blocks:
        if b[0] == "page":
            pages.append(cur)
            cur = []
        else:
            cur.append(b)
    pages.append(cur)
    return pages


def build_html(pages, appendix):
    css = f"""
@page {{ size: A4; margin: 0; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: "{FONT}", sans-serif; color: #{INK}; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
.page {{ width: {PAGE_W}in; height: {PAGE_H}in; padding: {MT}in {MX}in {MB}in; position: relative; page-break-after: always; overflow: hidden; }}
.page:last-child {{ page-break-after: auto; }}
h1 {{ font-size: {SZ['title']}pt; margin: 0 0 4pt; color: #{INK}; }}
.meta {{ font-size: {SZ['meta']}pt; color: #{MUTED}; margin: 0 0 12pt; }}
h2 {{ font-size: {SZ['h2']}pt; color: #{ACCENT}; margin: 12pt 0 6pt; }}
.page > h2:first-child {{ margin-top: 0; }}
p {{ font-size: {SZ['p']}pt; line-height: {LH}; margin: 0 0 7pt; }}
code {{ font-family: {MONO}, monospace; font-size: 0.92em; background: #EEF2F3; padding: 0 2px; border-radius: 2px; }}
table {{ width: 100%; border-collapse: collapse; table-layout: fixed; margin: 2pt 0 9pt; font-size: {SZ['table']}pt; line-height: 1.34; }}
th, td {{ border: 0.6pt solid #{LINE}; padding: 3pt 4pt; vertical-align: top; text-align: left; word-break: keep-all; overflow-wrap: anywhere; }}
th {{ background: #{HEAD_BG}; font-weight: 700; }}
.fig {{ margin: 2pt 0 8pt; }}
.foot {{ position: absolute; left: {MX}in; right: {MX}in; bottom: 0.32in; font-size: {SZ['foot']}pt; color: #{MUTED}; display: flex; justify-content: space-between; }}
.cap {{ margin: 0 0 14pt; }}
.cap .t {{ font-size: {SZ['cap']}pt; font-weight: 700; margin: 0 0 2pt; }}
.cap .d {{ font-size: {SZ['p']}pt; color: #{MUTED}; margin: 0 0 5pt; }}
.frame {{ width: 100%; height: {CAP_FRAME_H}in; border: 1pt dashed #{LINE}; display: flex; align-items: center; justify-content: center;
          font-size: {SZ['p']}pt; color: #{MUTED}; }}
.frame.has {{ border: 0.6pt solid #{LINE}; }}
.frame img {{ max-width: 100%; max-height: 100%; object-fit: contain; }}
"""
    out = [f"<!DOCTYPE html><html lang='ko'><head><meta charset='utf-8'><title>{DOC_TITLE}</title><style>{css}</style></head><body>"]
    total = len(pages) + math.ceil(len(appendix[1]) / 2)
    pno = 0

    def foot():
        return f'<div class="foot"><span>{DOC_TITLE} · 이선우 (202401666)</span><span>{pno} / {total}</span></div>'

    for blocks in pages:
        pno += 1
        out.append('<div class="page">')
        first_meta = False
        for kind, data in blocks:
            if kind == "title":
                out.append(f"<h1>{html.escape(data)}</h1>")
                first_meta = True
            elif kind == "p" and first_meta:
                out.append(f'<p class="meta">{h_inline(data)}</p>')
                first_meta = False
            elif kind == "p":
                out.append(f"<p>{h_inline(data)}</p>")
            elif kind == "h2":
                out.append(f"<h2>{h_inline(data)}</h2>")
            elif kind == "arch":
                out.append(f'<div class="fig">{h_figure()}</div>')
            elif kind == "table":
                out.append(h_table(data))
            elif kind == "code":
                out.append(f"<pre>{html.escape(data)}</pre>")
        out.append(foot() + "</div>")

    heading, (intro, caps) = appendix_heading, appendix
    for k in range(0, len(caps), 2):
        pno += 1
        out.append('<div class="page">')
        out.append(f"<h2>{h_inline(heading)}{'' if k == 0 else ' (계속)'}</h2>")
        if k == 0:
            out += [f"<p>{h_inline(x)}</p>" for x in intro]
        for n, name, desc in caps[k:k + 2]:
            p = cap_path(n)
            inner = f'<img src="{html.escape(pathlib.Path(p).as_uri())}">' if p else f"캡처 {n} — captures/{n}.png 로 저장하면 여기에 들어간다"
            out.append(f'<div class="cap"><p class="t">캡처 {n}. {h_inline(name)}</p><p class="d">{h_inline(desc)}</p>'
                       f'<div class="frame{" has" if p else ""}">{inner}</div></div>')
        out.append(foot() + "</div>")
    out.append("</body></html>")
    return "".join(out)


# ═════════════════════════ PPTX ═════════════════════════
def rgb(h):
    return RGBColor.from_string(h)


def style_run(run, size, bold=False, color=INK, mono=False):
    f = run.font
    f.size = Pt(size * (0.92 if mono else 1))
    f.bold = bold
    f.color.rgb = rgb(color)
    name = MONO if mono else FONT
    f.name = name
    rpr = run._r.get_or_add_rPr()
    for tag in ("a:ea", "a:cs"):
        el = rpr.find(qn(tag))
        if el is None:
            el = rpr.makeelement(qn(tag), {})
            rpr.append(el)
        el.set("typeface", FONT if tag == "a:ea" else name)


def fill_tf(tf, text, size, color=INK, bold_all=False, align=None, space_after=0):
    tf.word_wrap = True
    for k, line in enumerate(text.split("\n")):
        para = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
        para.line_spacing = LH * 0.87                 # PowerPoint 의 줄 간격 1.0 ≈ 글자 크기 × 1.2
        if align:
            para.alignment = align
        if space_after:
            para.space_after = Pt(space_after)
        for t, b, c in runs(line):
            r = para.add_run()
            r.text = t
            style_run(r, size, bold=b or bold_all, color=color, mono=c)


def textbox(slide, x, y, w, h, text, size, color=INK, bold=False, align=None, name=None):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    fill_tf(tf, text, size, color=color, bold_all=bold, align=align)
    if name:
        tb.name = name
    return tb


def arrowhead(conn, both=False):
    ln = conn.line._get_or_add_ln()
    for tag in (["a:headEnd"] if both else []) + ["a:tailEnd"]:
        el = ln.makeelement(qn(tag), {"type": "triangle", "w": "med", "len": "med"})
        ln.append(el)


def p_figure(slide, y0):
    gx, gy, gw, gh, gl = FIG["group"]
    g = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(MX + gx), Inches(y0 + gy), Inches(gw), Inches(gh))
    g.adjustments[0] = 0.04
    g.fill.solid()
    g.fill.fore_color.rgb = rgb("FAFBFB")
    g.line.color.rgb = rgb(MUTED)
    g.line.width = Pt(0.9)
    g.line.dash_style = 4                             # dash
    g.shadow.inherit = False
    g.name = "구성도 — 내부 네트워크"
    g.text_frame.text = ""
    textbox(slide, MX + gx + 0.12, y0 + gy + 0.08, gw - 0.3, 0.2, gl, 8.5, color=MUTED)
    for x, y, w, h, fill, lines in FIG["boxes"]:
        b = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(MX + x), Inches(y0 + y), Inches(w), Inches(h))
        b.adjustments[0] = 0.1
        b.fill.solid()
        b.fill.fore_color.rgb = rgb(fill)
        b.line.color.rgb = rgb(INK)
        b.line.width = Pt(0.75)
        b.shadow.inherit = False
        b.name = "구성도 — " + lines[0].split("  ")[0]
        tf = b.text_frame
        tf.margin_left = tf.margin_right = Inches(0.05)
        tf.margin_top = tf.margin_bottom = Inches(0.02)
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        tf.word_wrap = True
        for k, ln in enumerate(lines):
            para = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
            para.alignment = PP_ALIGN.CENTER
            r = para.add_run()
            r.text = ln
            style_run(r, 8.6 if k == 0 else 7.9, bold=(k == 0))
    for x1, y1, x2, y2, both, lab, lx, ly, lw, al in FIG["arrows"]:
        c = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(MX + x1), Inches(y0 + y1), Inches(MX + x2), Inches(y0 + y2))
        c.line.color.rgb = rgb(INK)
        c.line.width = Pt(1)
        arrowhead(c, both)
        align = {"c": PP_ALIGN.CENTER, "r": PP_ALIGN.RIGHT, "l": PP_ALIGN.LEFT}[al]
        textbox(slide, MX + lx, y0 + ly, lw, 0.18, lab, 7.6, color=ACCENT, align=align)


def p_table(slide, y, t):
    rows, cols = t["rows"], t["cols"] or [1] * len(t["rows"][0])
    tot = sum(cols)
    widths = [CW * c / tot for c in cols]
    pad_x, pad_y = 0.05, 0.035
    heights = []
    for r, row in enumerate(rows):
        h = max(text_h(cell, SZ["table"], w - 2 * pad_x - 0.02) for cell, w in zip(row, widths)) + 2 * pad_y + 0.01
        heights.append(h)
    gf = slide.shapes.add_table(len(rows), len(cols), Inches(MX), Inches(y), Inches(CW), Inches(sum(heights)))
    tbl = gf.table
    tblpr = tbl._tbl.tblPr
    for el in tblpr.findall(qn("a:tableStyleId")):
        tblpr.remove(el)
    sid = tblpr.makeelement(qn("a:tableStyleId"), {})
    sid.text = "{5940675A-B579-460E-94D1-54222C63F5DA}"   # No Style, Table Grid
    tblpr.append(sid)
    tbl.first_row = True
    tbl.horz_banding = False
    for k, w in enumerate(widths):
        tbl.columns[k].width = Inches(w)
    for r, row in enumerate(rows):
        tbl.rows[r].height = Inches(heights[r])
        for k, cell_text in enumerate(row):
            cell = tbl.cell(r, k)
            cell.margin_left = cell.margin_right = Inches(pad_x)
            cell.margin_top = cell.margin_bottom = Inches(pad_y)
            cell.fill.solid()
            cell.fill.fore_color.rgb = rgb(HEAD_BG if r == 0 else "FFFFFF")
            tf = cell.text_frame
            tf.text = ""
            fill_tf(tf, cell_text, SZ["table"], bold_all=(r == 0))
            _cell_borders(cell)
    return sum(heights)


def _cell_borders(cell):
    tcpr = cell._tc.get_or_add_tcPr()
    for tag in ("a:lnL", "a:lnR", "a:lnT", "a:lnB"):
        for el in tcpr.findall(qn(tag)):
            tcpr.remove(el)
        ln = tcpr.makeelement(qn(tag), {"w": "7620", "cap": "flat", "cmpd": "sng", "algn": "ctr"})
        sf = ln.makeelement(qn("a:solidFill"), {})
        clr = sf.makeelement(qn("a:srgbClr"), {"val": LINE})
        sf.append(clr)
        ln.append(sf)
        tcpr.append(ln)
    # solidFill(셀 배경)은 선 정의 뒤에 와야 한다 → 다시 맨 뒤로
    for el in tcpr.findall(qn("a:solidFill")):
        tcpr.remove(el)
        tcpr.append(el)


def p_footer(slide, pno, total):
    y = PAGE_H - 0.32 - 0.14
    textbox(slide, MX, y, CW * 0.7, 0.16, f"{DOC_TITLE} · 이선우 (202401666)", SZ["foot"], color=MUTED)
    textbox(slide, MX + CW * 0.7, y, CW * 0.3, 0.16, f"{pno} / {total}", SZ["foot"], color=MUTED, align=PP_ALIGN.RIGHT)


def build_pptx(pages, appendix):
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(PAGE_W), Inches(PAGE_H)
    blank = prs.slide_layouts[6]
    total = len(pages) + math.ceil(len(appendix[1]) / 2)
    warnings, pno = [], 0
    pt = lambda v: v / 72                             # noqa: E731

    for blocks in pages:
        pno += 1
        s = prs.slides.add_slide(blank)
        y, first_meta = MT, False
        for idx, (kind, data) in enumerate(blocks):
            if kind == "title":
                textbox(s, MX, y, CW, 0.32, data, SZ["title"], bold=True)
                y += pt(SZ["title"]) * 1.3 + pt(4)
                first_meta = True
            elif kind == "p":
                size, color = (SZ["meta"], MUTED) if first_meta else (SZ["p"], INK)
                h = text_h(data, size, CW)
                textbox(s, MX, y, CW, h, data, size, color=color)
                y += h + pt(12 if first_meta else 7)
                first_meta = False
            elif kind == "h2":
                if idx > 0:
                    y += pt(12)
                h = pt(SZ["h2"]) * 1.3
                textbox(s, MX, y, CW, h, data, SZ["h2"], color=ACCENT, bold=True)
                y += h + pt(6)
            elif kind == "arch":
                p_figure(s, y + pt(2))
                y += FIG_H + pt(10)
            elif kind == "table":
                y += pt(2)
                y += p_table(s, y, data) + pt(9)
        if y > PAGE_H - MB:
            warnings.append(f"{pno}쪽: 내용이 아래 여백을 {y - (PAGE_H - MB):.2f}인치 넘을 수 있음")
        p_footer(s, pno, total)

    intro, caps = appendix
    for k in range(0, len(caps), 2):
        pno += 1
        s = prs.slides.add_slide(blank)
        y = MT
        h = pt(SZ["h2"]) * 1.3
        textbox(s, MX, y, CW, h, appendix_heading + ("" if k == 0 else " (계속)"), SZ["h2"], color=ACCENT, bold=True)
        y += h + pt(6)
        if k == 0:
            for para in intro:
                hh = text_h(para, SZ["p"], CW)
                textbox(s, MX, y, CW, hh, para, SZ["p"])
                y += hh + pt(7)
        for n, name, desc in caps[k:k + 2]:
            textbox(s, MX, y, CW, 0.2, f"캡처 {n}. {name}", SZ["cap"], bold=True)
            y += pt(SZ["cap"]) * LH + pt(2)
            hd = text_h(desc, SZ["p"], CW)
            textbox(s, MX, y, CW, hd, desc, SZ["p"], color=MUTED)
            y += hd + pt(5)
            p = cap_path(n)
            if p:
                iw, ih = PptxImage.from_file(p).size
                scale = min(CW / iw, CAP_FRAME_H / ih)
                w, hh = iw * scale, ih * scale
                pic = s.shapes.add_picture(p, Inches(MX + (CW - w) / 2), Inches(y + (CAP_FRAME_H - hh) / 2), Inches(w), Inches(hh))
                pic.name = f"캡처 {n}"
                pic.line.color.rgb = rgb(LINE)
                pic.line.width = Pt(0.5)
            else:
                fr = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(MX), Inches(y), Inches(CW), Inches(CAP_FRAME_H))
                fr.name = f"캡처 {n} 자리 (그림을 넣은 뒤 이 상자는 삭제)"
                fr.fill.background()
                fr.line.color.rgb = rgb(LINE)
                fr.line.width = Pt(1)
                fr.line.dash_style = 4
                fr.shadow.inherit = False
                tf = fr.text_frame
                tf.vertical_anchor = MSO_ANCHOR.MIDDLE
                fill_tf(tf, f"캡처 {n} 넣는 자리\n삽입 → 그림 으로 넣고, 이 점선 상자는 지우세요", SZ["p"], color=MUTED,
                        align=PP_ALIGN.CENTER)
            y += CAP_FRAME_H + pt(14)
        if y > PAGE_H - MB + 0.05:
            warnings.append(f"{pno}쪽(부록): 아래 여백 초과 {y - (PAGE_H - MB):.2f}인치")
        p_footer(s, pno, total)

    prs.core_properties.title = DOC_TITLE
    prs.core_properties.author = "이선우 (202401666)"
    prs.save(OUT_PPTX)
    return warnings


# ═════════════════════════ 실행 ═════════════════════════
appendix_heading = "부록. 실행 화면"


def main():
    global appendix_heading
    blocks = parse(open(SRC, encoding="utf-8").read())
    pages = split_pages(blocks)
    app_i = next((i for i, pg in enumerate(pages) if pg and pg[0][0] == "h2" and pg[0][1].startswith("부록")), None)
    appendix = ([], [])
    if app_i is not None:
        appendix_heading = pages[app_i][0][1]
        appendix = appendix_plan(pages[app_i][1:])
        pages = pages[:app_i] + pages[app_i + 1:]

    os.makedirs(CAPS, exist_ok=True)
    warnings = build_pptx(pages, appendix)
    print("PPTX →", OUT_PPTX)

    with tempfile.TemporaryDirectory() as tmp:
        hp = os.path.join(tmp, "doc.html")
        open(hp, "w", encoding="utf-8").write(build_html(pages, appendix))
        if "--html" in sys.argv:                      # 확인용 사본: --html <경로>
            dst = sys.argv[sys.argv.index("--html") + 1]
            open(dst, "w", encoding="utf-8").write(open(hp, encoding="utf-8").read())
        if os.path.exists(CHROME):
            subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-pdf-header-footer", "--allow-file-access-from-files",
                            f"--print-to-pdf={OUT_PDF}", "file://" + hp], capture_output=True, timeout=120)
            print("PDF  →", OUT_PDF)
        else:
            print("Chrome 이 없어 PDF 를 만들지 못했다 — PPTX 를 PowerPoint 에서 'PDF 로 내보내기' 하면 된다")
    caps_in = [n for n, _, _ in appendix[1] if cap_path(n)]
    print(f"캡처 {len(caps_in)}/{len(appendix[1])}장 포함" + (f" ({', '.join(caps_in)})" if caps_in else ""))
    for w in warnings:
        print("주의:", w)


if __name__ == "__main__":
    main()
