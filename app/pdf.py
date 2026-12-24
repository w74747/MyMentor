"""PDF export of a summary (Arabic, right-to-left), for sharing by WhatsApp or e-mail."""
import html
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, db

FONTS = Path(__file__).parent / "fonts"


def rich(text):
    out, in_list = [], False
    for line in (text or "").splitlines():
        line = html.escape(line.strip())
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"\[(\d+)\]", r"<sup>[\1]</sup>", line)
        line = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', line)
        m = re.match(r"^(?:[•\-–*]|\d+[.)])\s+(.*)", line)
        if m:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{m.group(1)}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line:
            out.append(f"<p>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _date(d):
    d = d.astimezone(ZoneInfo(config.TIMEZONE))
    return f"{d.day}/{d.month}/{d.year}"


CSS = f"""
@font-face {{ font-family: PlexAr; src: url('file://{FONTS}/plex-arabic-400.ttf'); font-weight: 400; }}
@font-face {{ font-family: PlexAr; src: url('file://{FONTS}/plex-arabic-700.ttf'); font-weight: 700; }}
@font-face {{ font-family: PlexLa; src: url('file://{FONTS}/plex-latin-400.ttf'); font-weight: 400; }}
@font-face {{ font-family: PlexLa; src: url('file://{FONTS}/plex-latin-700.ttf'); font-weight: 700; }}
@page {{ size: A4; margin: 18mm 16mm 20mm;
  @bottom-center {{ content: counter(page) " / " counter(pages); font: 9pt PlexLa; color: #8a9293; }} }}
html {{ direction: rtl; font-family: PlexAr, PlexLa, sans-serif; font-size: 11.5pt; color: #1d2324; line-height: 1.85; }}
.brand {{ color: #0f3d3e; font-weight: 700; font-size: 10pt; border-bottom: 2px solid #d9822b; padding-bottom: 4pt; margin-bottom: 14pt; }}
h1 {{ font-size: 19pt; line-height: 1.5; margin: 0 0 6pt; color: #0f3d3e; }}
h2 {{ font-size: 14pt; color: #0f3d3e; margin: 18pt 0 6pt; border-right: 4px solid #d9822b; padding-right: 8pt; }}
.meta {{ color: #6b7375; font-size: 9.5pt; margin-bottom: 12pt; }}
.quote {{ border-right: 3px solid #d9822b; padding: 2pt 10pt; color: #4b5355; margin: 10pt 0; }}
ul {{ padding-right: 16pt; margin: 4pt 0 10pt; }} li {{ margin-bottom: 4pt; }}
p {{ margin: 0 0 8pt; }} sup {{ color: #0f3d3e; font-size: 7.5pt; }}
a {{ color: #0f3d3e; word-break: break-all; }}
.sources li {{ font-size: 9.5pt; }}
"""


def _sources(item_ids):
    rows = [db.get_item(i) for i in item_ids]
    lis = "".join(f'<li>{html.escape(r["title"])} — <a href="{html.escape(r["url"])}">{html.escape(r["url"])}</a></li>'
                  for r in rows if r)
    return f'<h2>المصادر</h2><ul class="sources">{lis}</ul>' if lis else ""


def build(kind, ref_id):
    """Return (pdf_bytes, filename) or None."""
    from weasyprint import HTML
    if kind == "item":
        r = db.get_item(ref_id)
        if not r:
            return None
        title, meta = r["title"], f"{r['topic']} · {r['author']} · {_date(r['created_at'])}"
        body = (f'<div class="quote">{html.escape(r["one_line"])}</div>' if r["one_line"] else "") + rich(r["summary"]) \
            + f'<h2>المصدر</h2><p><a href="{html.escape(r["url"])}">{html.escape(r["url"])}</a></p>'
    elif kind == "digest":
        d = db.get_digest(ref_id)
        if not d:
            return None
        title, meta = f"ملخص {d['topic']}", _date(d["created_at"])
        body = rich(d["text"])
    else:
        e = db.get_edition(ref_id)
        if not e:
            return None
        title = ("ملخص اليوم" if e["kind"] == "daily" else "ملخص إضافي")
        meta = _date(e["created_at"]) + " · " + "، ".join(d["topic"] for d in e["digests"])
        body = rich(e["brief"])
        for d in e["digests"]:
            body += f"<h2>{html.escape(d['topic'])}</h2>" + rich(d["text"])
        body += _sources([i for d in e["digests"] for i in d["item_ids"]])
    doc = f"""<html lang="ar" dir="rtl"><head><meta charset="utf-8"><style>{CSS}</style></head><body>
      <div class="brand">مدار — المتابعة والتحليل اليومي</div>
      <h1>{html.escape(title)}</h1><div class="meta">{html.escape(meta)}</div>{body}</body></html>"""
    pdf = HTML(string=doc, base_url=str(FONTS)).write_pdf()
    safe = re.sub(r"[^\w\s-]", "", title).strip().replace(" ", "-")[:40] or "summary"
    return pdf, f"{safe}.pdf"
