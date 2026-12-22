import csv
import html
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

MAX_PREVIEW_ROWS = 250
MAX_PREVIEW_COLS = 30
MAX_TEXT_CHARS = 120_000
MAX_EDIT_BYTES = 512_000
EDITABLE_TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml", ".ini", ".xml", ".log",
}


def is_editable_text_filename(filename: str) -> bool:
    return Path(filename or "").suffix.lower() in EDITABLE_TEXT_EXTS


def read_editable_text(file_obj) -> str:
    if not file_obj:
        return ""
    try:
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        data = file_obj.read(MAX_EDIT_BYTES + 1)
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        if len(data) > MAX_EDIT_BYTES:
            return ""
        return _decode_bytes(data)
    except Exception:
        return ""


def _decode_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="ignore")


def _render_table(rows: list[list[str]], title: str = "") -> str:
    if not rows:
        return ""
    out = []
    if title:
        out.append(f'<h6 class="fw-bold mt-3 mb-2">{html.escape(title)}</h6>')
    out.append('<div class="table-responsive border rounded mb-3"><table class="table table-sm table-striped table-hover align-middle mb-0 text-start">')
    for idx, row in enumerate(rows[:MAX_PREVIEW_ROWS]):
        tag = "th" if idx == 0 else "td"
        cells = "".join(f"<{tag}>{html.escape(str(c or ''))}</{tag}>" for c in row[:MAX_PREVIEW_COLS])
        if idx == 0:
            out.append(f"<thead><tr>{cells}</tr></thead><tbody>")
        else:
            out.append(f"<tr>{cells}</tr>")
    out.append("</tbody></table></div>")
    if len(rows) > MAX_PREVIEW_ROWS:
        out.append(f'<div class="small text-muted mb-2">… weitere {len(rows) - MAX_PREVIEW_ROWS} Zeilen gekürzt</div>')
    return "".join(out)


def _preview_docx(data: bytes) -> str:
    try:
        import docx  # optional open-source python-docx
        doc = docx.Document(BytesIO(data))
        parts = []
        for p in doc.paragraphs:
            txt = (p.text or "").strip()
            if not txt:
                continue
            style_name = (p.style.name or "").lower() if p.style else ""
            if "heading 1" in style_name or "überschrift 1" in style_name:
                parts.append(f'<h5 class="fw-bold mt-3">{html.escape(txt)}</h5>')
            elif "heading" in style_name or "überschrift" in style_name:
                parts.append(f'<h6 class="fw-bold mt-2">{html.escape(txt)}</h6>')
            else:
                parts.append(f'<p class="mb-2">{html.escape(txt)}</p>')
        for tbl in doc.tables:
            rows = [[cell.text.strip() for cell in r.cells] for r in tbl.rows]
            parts.append(_render_table(rows))
        if parts:
            return f'<div class="text-start">{"".join(parts)}</div>'
    except Exception:
        pass

    parts = []
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            if "word/document.xml" in zf.namelist():
                root = ET.fromstring(zf.read("word/document.xml"))
                ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                body = root.find("w:body", ns)
                if body is not None:
                    for child in body:
                        tag = child.tag.rsplit("}", 1)[-1]
                        if tag == "p":
                            txt = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t")).strip()
                            if txt:
                                parts.append(f'<p class="mb-2">{html.escape(txt)}</p>')
                        elif tag == "tbl":
                            rows = []
                            for tr in child.findall("w:tr", ns):
                                row = []
                                for tc in tr.findall("w:tc", ns):
                                    cell_txt = " ".join(
                                        t.text.strip() for t in tc.iter() if t.tag.endswith("}t") and t.text and t.text.strip()
                                    )
                                    row.append(cell_txt)
                                if row:
                                    rows.append(row)
                            parts.append(_render_table(rows))
    except Exception:
        return ""
    return f'<div class="text-start">{"".join(parts)}</div>' if parts else ""


def _preview_xlsx(data: bytes) -> str:
    try:
        import openpyxl  # optional open-source openpyxl
        wb = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=True)
        out = []
        for sheet_name in wb.sheetnames[:10]:
            ws = wb[sheet_name]
            rows = []
            for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= MAX_PREVIEW_ROWS:
                    break
                rows.append(["" if v is None else str(v) for v in row[:MAX_PREVIEW_COLS]])
            if rows:
                out.append(_render_table(rows, title=sheet_name))
        if out:
            return "".join(out)
    except Exception:
        pass

    out = []
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            shared = []
            if "xl/sharedStrings.xml" in zf.namelist():
                s_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in s_root:
                    shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
            sheets = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            for s_idx, s_name in enumerate(sheets[:10], start=1):
                root = ET.fromstring(zf.read(s_name))
                rows = []
                for row_el in root.iter():
                    if not row_el.tag.endswith("}row"):
                        continue
                    row_vals = []
                    for c_el in row_el:
                        if not c_el.tag.endswith("}c"):
                            continue
                        ctype = c_el.attrib.get("t", "")
                        v_el = next((x for x in c_el if x.tag.endswith("}v")), None)
                        if v_el is not None and v_el.text is not None:
                            if ctype == "s" and v_el.text.isdigit() and int(v_el.text) < len(shared):
                                row_vals.append(shared[int(v_el.text)])
                            else:
                                row_vals.append(v_el.text)
                        else:
                            row_vals.append("".join(x.text or "" for x in c_el.iter() if x.tag.endswith("}t")))
                    if any(row_vals):
                        rows.append(row_vals)
                if rows:
                    out.append(_render_table(rows, title=f"Tabellenblatt {s_idx}"))
    except Exception:
        return ""
    return "".join(out)


def _preview_pptx(data: bytes) -> str:
    slides_html = []
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            slide_files = sorted(n for n in zf.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml"))
            for idx, sfile in enumerate(slide_files[:50], start=1):
                root = ET.fromstring(zf.read(sfile))
                texts = [t.text.strip() for t in root.iter() if t.tag.endswith("}t") and t.text and t.text.strip()]
                if texts:
                    body = "".join(f'<div class="mb-1">{html.escape(t)}</div>' for t in texts)
                    slides_html.append(
                        f'<div class="card mb-2 text-start"><div class="card-header py-1 fw-bold small">Folie {idx}</div>'
                        f'<div class="card-body py-2 small">{body}</div></div>'
                    )
    except Exception:
        return ""
    return "".join(slides_html)


def _preview_odf(data: bytes, ext: str) -> str:
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            if "content.xml" not in zf.namelist():
                return ""
            root = ET.fromstring(zf.read("content.xml"))
            if ext == ".ods":
                rows = []
                for tr in root.iter():
                    if not tr.tag.endswith("}table-row"):
                        continue
                    row = []
                    for tc in tr:
                        if tc.tag.endswith("}table-cell"):
                            txt = " ".join(t.strip() for t in tc.itertext() if t and t.strip())
                            row.append(txt)
                    if any(row):
                        rows.append(row)
                return _render_table(rows, title="Tabelle")
            paras = []
            for p in root.iter():
                if p.tag.endswith("}p") or p.tag.endswith("}h"):
                    txt = "".join(p.itertext()).strip()
                    if txt:
                        tag = "h6" if p.tag.endswith("}h") else "p"
                        paras.append(f'<{tag} class="mb-2">{html.escape(txt)}</{tag}>')
            return f'<div class="text-start">{"".join(paras)}</div>' if paras else ""
    except Exception:
        return ""


def _preview_csv(data: bytes, delimiter: str = ",") -> str:
    txt = _decode_bytes(data)
    try:
        sample = txt[:2048]
        if delimiter == "," and ";" in sample and sample.count(";") >= sample.count(","):
            delimiter = ";"
        rows = list(csv.reader(StringIO(txt), delimiter=delimiter))
        return _render_table(rows)
    except Exception:
        return f'<pre class="text-start small p-3 rounded border bg-body-tertiary mb-0">{html.escape(txt[:MAX_TEXT_CHARS])}</pre>'


def _is_safe_md_url(url: str, *, allow_mailto: bool = True) -> bool:
    u = (url or "").strip()
    if not u or any(ch.isspace() for ch in u):
        return False
    low = u.lower()
    if low.startswith(("https://", "http://")):
        return True
    if allow_mailto and low.startswith("mailto:"):
        return True
    if u.startswith("/") and not u.startswith("//"):
        return True
    if u.startswith(("./", "../", "#")):
        return True
    return False


def _render_safe_md_img_tag(match: re.Match) -> str:
    raw_attrs = match.group(1) or ""
    attrs: dict[str, str] = {}
    for m in re.finditer(r"([a-zA-Z][a-zA-Z0-9_-]*)\s*=\s*(?:&quot;([^&]*?)&quot;|&#x27;([^&]*?)&#x27;|([^\s&]+))", raw_attrs):
        key = m.group(1).lower()
        val = (m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))) or ""
        attrs[key] = val.strip()

    src = attrs.get("src", "")
    if not _is_safe_md_url(src, allow_mailto=False):
        return attrs.get("alt", "")

    out_attrs = [f'src="{src}"']
    alt = attrs.get("alt", "")
    out_attrs.append(f'alt="{alt}"')
    if attrs.get("title"):
        out_attrs.append(f'title="{attrs["title"]}"')

    w_raw = attrs.get("width", "")
    h_raw = attrs.get("height", "")
    w_num = None
    if w_raw and re.match(r"^\d{1,4}(?:px|%)?$", w_raw):
        out_attrs.append(f'width="{w_raw}"')
        if w_raw.isdigit() or w_raw.endswith("px"):
            w_num = int(re.sub(r"\D", "", w_raw))
    if h_raw and re.match(r"^\d{1,4}(?:px|%)?$", h_raw):
        out_attrs.append(f'height="{h_raw}"')

    valign = (attrs.get("valign") or "").lower()
    align = (attrs.get("align") or "").lower()
    is_inline = valign in ("top", "middle", "bottom") or (w_num is not None and w_num <= 96)
    cls = "ds-md-inline-img" if is_inline else "img-fluid rounded my-2"
    if align == "left":
        cls += " float-start me-3 mb-2"
    elif align == "right":
        cls += " float-end ms-3 mb-2"
    out_attrs.append(f'class="{cls}"')
    if valign in ("top", "middle", "bottom"):
        out_attrs.append(f'style="vertical-align: {valign};"')
    out_attrs.append('loading="lazy"')
    return f"<img {' '.join(out_attrs)}>"


def _md_inline(escaped_text: str) -> str:
    code_tokens: list[str] = []

    def _stash_code(match: re.Match) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{match.group(1)}</code>")
        return f"\x00CODE{idx}\x00"

    txt = re.sub(r"`([^`\n]+)`", _stash_code, escaped_text)

    img_tokens: list[str] = []

    def _stash_safe_img(match: re.Match) -> str:
        idx = len(img_tokens)
        img_tokens.append(_render_safe_md_img_tag(match))
        return f"\x00IMG{idx}\x00"

    txt = re.sub(r"&lt;img\s+((?:(?!&lt;|&gt;)[^\n])+?)\s*/?&gt;", _stash_safe_img, txt, flags=re.IGNORECASE)

    def _repl_img(match: re.Match) -> str:
        alt, url = match.group(1), match.group(2).strip()
        if _is_safe_md_url(url, allow_mailto=False):
            return f'<img src="{url}" alt="{alt}" class="img-fluid rounded my-2" loading="lazy">'
        return alt

    def _repl_link(match: re.Match) -> str:
        label, url = match.group(1), match.group(2).strip()
        if _is_safe_md_url(url, allow_mailto=True):
            if url.lower().startswith(("http://", "https://")):
                return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{label}</a>'
            return f'<a href="{url}">{label}</a>'
        return label

    txt = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", _repl_img, txt)
    txt = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _repl_link, txt)
    txt = re.sub(r"\*\*\*([^*\n]+?)\*\*\*", r"<strong><em>\1</em></strong>", txt)
    txt = re.sub(r"\*\*([^*\n]+?)\*\*", r"<strong>\1</strong>", txt)
    txt = re.sub(r"(?<!\w)__([^_\n]+?)__(?!\w)", r"<strong>\1</strong>", txt)
    txt = re.sub(r"\*([^*\n]+?)\*", r"<em>\1</em>", txt)
    txt = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<em>\1</em>", txt)
    txt = re.sub(r"~~([^~\n]+?)~~", r"<del>\1</del>", txt)

    for idx, img_html in enumerate(img_tokens):
        txt = txt.replace(f"\x00IMG{idx}\x00", img_html)
    for idx, code_html in enumerate(code_tokens):
        txt = txt.replace(f"\x00CODE{idx}\x00", code_html)
    return txt


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _is_md_table_sep(line: str) -> bool:
    s = line.strip()
    if "|" not in s:
        return False
    cells = _split_md_table_row(s)
    if not cells:
        return False
    return all(bool(re.match(r"^:?-{3,}:?$", c)) for c in cells)


def _preview_markdown(data: bytes) -> str:
    raw = _decode_bytes(data)[:MAX_TEXT_CHARS]
    if not raw.strip():
        return ""
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    escaped = html.escape(raw, quote=True)
    lines = escaped.split("\n")
    n = len(lines)
    i = 0
    out: list[str] = []

    re_fence = re.compile(r"^\s*(```|~~~)([a-zA-Z0-9_+-]*)\s*$")
    re_heading = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
    re_hr = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
    re_bq = re.compile(r"^\s*&gt;\s?(.*)$")
    re_ul = re.compile(r"^\s*[-*+]\s+(.*)$")
    re_ol = re.compile(r"^\s*\d+\.\s+(.*)$")
    re_task = re.compile(r"^\[([ xX])\]\s+(.*)$")

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        m_fence = re_fence.match(line)
        if m_fence:
            fence_char = m_fence.group(1)
            code_lines: list[str] = []
            i += 1
            while i < n and not re.match(rf"^\s*{re.escape(fence_char)}\s*$", lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_body = "\n".join(code_lines)
            out.append(f'<pre class="ds-md-code"><code>{code_body}</code></pre>')
            continue

        m_head = re_heading.match(stripped)
        if m_head:
            lvl = len(m_head.group(1))
            out.append(f"<h{lvl}>{_md_inline(m_head.group(2))}</h{lvl}>")
            i += 1
            continue

        if re_hr.match(line):
            out.append("<hr>")
            i += 1
            continue

        if "|" in line and (i + 1) < n and _is_md_table_sep(lines[i + 1]):
            header_cells = _split_md_table_row(line)
            i += 2
            body_rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                body_rows.append(_split_md_table_row(lines[i]))
                i += 1
            col_count = min(len(header_cells), MAX_PREVIEW_COLS)
            thead = "".join(f"<th>{_md_inline(c)}</th>" for c in header_cells[:col_count])
            tbody_parts = []
            for row in body_rows[:MAX_PREVIEW_ROWS]:
                padded = (row + [""] * col_count)[:col_count]
                tbody_parts.append("<tr>" + "".join(f"<td>{_md_inline(c)}</td>" for c in padded) + "</tr>")
            out.append(
                '<div class="table-responsive my-3">'
                '<table class="table table-sm table-striped table-bordered align-middle mb-0 text-start">'
                f"<thead><tr>{thead}</tr></thead><tbody>{''.join(tbody_parts)}</tbody></table></div>"
            )
            continue

        m_bq = re_bq.match(line)
        if m_bq:
            bq_lines: list[str] = []
            while i < n:
                mb = re_bq.match(lines[i])
                if not mb:
                    break
                bq_lines.append(mb.group(1))
                i += 1
            bq_html = "<br>".join(_md_inline(b) for b in bq_lines)
            out.append(f"<blockquote>{bq_html}</blockquote>")
            continue

        if re_ul.match(line):
            items: list[str] = []
            is_task_list = False
            while i < n:
                mu = re_ul.match(lines[i])
                if not mu:
                    break
                item_txt = mu.group(1)
                mt = re_task.match(item_txt)
                if mt:
                    is_task_list = True
                    checked = " checked" if mt.group(1).lower() == "x" else ""
                    items.append(
                        f'<li class="ds-md-task"><input type="checkbox" class="form-check-input me-2" disabled{checked}>'
                        f'{_md_inline(mt.group(2))}</li>'
                    )
                else:
                    items.append(f"<li>{_md_inline(item_txt)}</li>")
                i += 1
            cls = ' class="list-unstyled"' if is_task_list else ""
            out.append(f"<ul{cls}>{''.join(items)}</ul>")
            continue

        if re_ol.match(line):
            items = []
            while i < n:
                mo = re_ol.match(lines[i])
                if not mo:
                    break
                items.append(f"<li>{_md_inline(mo.group(1))}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        para_lines: list[str] = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if not cur_s:
                break
            if (
                re_fence.match(cur)
                or re_heading.match(cur_s)
                or re_hr.match(cur)
                or re_bq.match(cur)
                or re_ul.match(cur)
                or re_ol.match(cur)
                or ("|" in cur and (i + 1) < n and _is_md_table_sep(lines[i + 1]))
            ):
                break
            para_lines.append(cur)
            i += 1
        rendered_parts: list[str] = []
        for idx_p, pl in enumerate(para_lines):
            hard_br = pl.endswith("  ")
            rendered_parts.append(_md_inline(pl.strip()))
            if idx_p < len(para_lines) - 1:
                rendered_parts.append("<br>" if hard_br else " ")
        out.append(f"<p>{''.join(rendered_parts)}</p>")

    return f'<article class="ds-md-preview text-start">{"".join(out)}</article>'


def render_document_preview(file_obj, filename: str = "", fallback_text: str = "") -> dict:
    ext = Path(filename or getattr(file_obj, "name", "")).suffix.lower()
    data = b""
    if file_obj:
        try:
            if hasattr(file_obj, "seek"):
                file_obj.seek(0)
            data = file_obj.read()
        except Exception:
            data = b""

    html_out = ""
    if ext == ".docx" and data:
        html_out = _preview_docx(data)
    elif ext == ".xlsx" and data:
        html_out = _preview_xlsx(data)
    elif ext == ".pptx" and data:
        html_out = _preview_pptx(data)
    elif ext in (".odt", ".ods", ".odp") and data:
        html_out = _preview_odf(data, ext)
    elif ext in (".csv", ".tsv") and data:
        html_out = _preview_csv(data, delimiter="\t" if ext == ".tsv" else ",")
    elif ext == ".json" and data:
        raw = _decode_bytes(data)
        try:
            raw = json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
        except Exception:
            pass
        html_out = f'<pre class="text-start small p-3 rounded border bg-body-tertiary mb-0" style="white-space: pre-wrap;">{html.escape(raw[:MAX_TEXT_CHARS])}</pre>'
    elif ext in (".md", ".markdown") and data:
        html_out = _preview_markdown(data)
    elif ext in (".txt", ".log", ".ini", ".xml", ".yaml", ".yml") and data:
        raw = _decode_bytes(data)
        html_out = f'<pre class="text-start small p-3 rounded border bg-body-tertiary mb-0" style="white-space: pre-wrap;">{html.escape(raw[:MAX_TEXT_CHARS])}</pre>'

    if not html_out and fallback_text:
        html_out = f'<pre class="text-start small p-3 rounded border bg-body-tertiary mb-0" style="white-space: pre-wrap;">{html.escape(fallback_text[:MAX_TEXT_CHARS])}</pre>'

    if not html_out:
        html_out = '<div class="text-muted py-4">Für dieses Dateiformat ist keine direkte Vorschau verfügbar.</div>'

    return {"ext": ext, "html": html_out}
