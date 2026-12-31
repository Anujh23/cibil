"""Write data into the official TransUnion CIBIL consumer Excel template by
editing the zip's XML directly (openpyxl would drop images/comments/etc).

    write_cibil_template(template_path, out_path, header, rows)

Column typing (derived from the template's own data rows):
  * Numeric columns in the template (C, P, Z, AQ, AR, AS, AT, BH, BJ, BK, BL):
    written as numbers; numeric-looking strings are coerced to numbers unless
    they have a leading zero (kept text).
  * Columns the template types as mixed (BB, BG): follow the Python type
    (str -> text, int/float -> number).
  * Everything else: text (non-str values are stringified).
  * Any column whose header contains "Date" is always TEXT (ints are
    zero-padded to 8 digits, so 1122026 -> "01122026").

Memory: `rows` can be any iterable (a list, or a generator reading rows from
disk) and is read once, row by row. The data rows are written to a temp file
next to `out_path` and streamed into the zip; the template's own sheet and
shared strings (the previous CIBIL file: every old customer) are scanned as a
stream, keeping only rows 1-11 and the strings those rows and the
Instruction sheet use. Output is byte-for-byte the same XML as before.
"""
import codecs
import datetime as _dt
import re
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

SHEET = "xl/worksheets/sheet1.xml"
SHEET2 = "xl/worksheets/sheet2.xml"
SST = "xl/sharedStrings.xml"
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
FIRST_DATA_ROW = 11
NUMERIC_COLS = {"C", "P", "Z", "AQ", "AR", "AS", "AT", "BH", "BJ", "BK", "BL"}
MIXED_COLS = {"BB", "BG"}


def _col_letters(n):  # 1-based
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _col_index(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def _split_sst(xml):
    return re.findall(r"<si>.*?</si>|<si/>", xml, flags=re.S)


def _si_text(si):
    return "".join(re.findall(r"<t[^>]*>(.*?)</t>", si, flags=re.S))


def _unescape(s):
    return (s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
            .replace("&apos;", "'").replace("&amp;", "&"))


def _make_si(text):
    attr = ' xml:space="preserve"' if (text != text.strip() or "\n" in text) else ""
    return "<si><t%s>%s</t></si>" % (attr, escape(text))


class _SST:
    """Rebuilds the shared string table with only used strings."""

    def __init__(self, old_si):
        self.old = old_si
        self.new = []
        self.index = {}
        self.refs = 0

    def add_xml(self, si):
        self.refs += 1
        if si not in self.index:
            self.index[si] = len(self.new)
            self.new.append(si)
        return self.index[si]

    def add_old(self, i):
        return self.add_xml(self.old[i])

    def add_text(self, text):
        return self.add_xml(_make_si(text))

    def xml(self):
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<sst xmlns="%s" count="%d" uniqueCount="%d">%s</sst>'
                % (MAIN_NS, self.refs, len(self.new), "".join(self.new)))

    def xml_parts(self):
        """xml() as encoded pieces (no single big string): (head, [si...], foot) -> bytes chunks + total size."""
        head = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<sst xmlns="%s" count="%d" uniqueCount="%d">' % (MAIN_NS, self.refs, len(self.new))).encode("utf-8")
        foot = b"</sst>"
        size = len(head) + len(foot) + sum(len(si.encode("utf-8")) for si in self.new)

        def chunks():
            yield head
            buf, n = [], 0
            for si in self.new:
                b = si.encode("utf-8")
                buf.append(b)
                n += len(b)
                if n >= _CHUNK:
                    yield b"".join(buf)
                    buf, n = [], 0
            if buf:
                yield b"".join(buf)
            yield foot
        return chunks(), size


# ------------------------------------------------------------------ streaming reads of the template
_CHUNK = 1 << 20
_REF_RE = re.compile(r'<c((?:\s[^>]*?)?\st="s"[^>]*?)><v>(\d+)</v></c>')     # same as _remap_sheet_refs
_REF10_RE = re.compile(r'<c r="([A-Z]+)10"[^>]*?t="s"[^>]*><v>(\d+)</v></c>')


def _iter_text(zin, name):
    """A zip entry as decoded UTF-8 text pieces (strict, like .decode('utf-8'))."""
    dec = codecs.getincrementaldecoder("utf-8")()
    with zin.open(name) as f:
        while True:
            b = f.read(_CHUNK)
            if not b:
                t = dec.decode(b"", final=True)
                if t:
                    yield t
                return
            t = dec.decode(b)
            if t:
                yield t


def _sheet_parts(zin):
    """The template sheet as (prefix through <sheetData>, rows before row 11, row 11, tail from </sheetData>)
    without holding its data rows (rows 12+ are skipped while reading). Same slices as the old whole-string code:
    prefix = sheet[:sd_start], head = sheet[sd_start:r11], row11 = sheet[r11:r12], tail = sheet[</sheetData>:]."""
    SD, R11, R12, END = "<sheetData>", '<row r="11"', '<row r="12"', "</sheetData>"
    prefix = head = row11 = None
    buf, state, tail_parts = "", 0, []
    no_row12 = False
    for t in _iter_text(zin, SHEET):
        if state == 4:
            tail_parts.append(t)
            continue
        buf += t
        while True:
            if state == 0:
                i = buf.find(SD)
                if i < 0:
                    break
                prefix, buf, state = buf[:i + len(SD)], buf[i + len(SD):], 1
            elif state == 1:
                i = buf.find(R11)
                if i < 0:
                    break
                head, buf, state = buf[:i], buf[i:], 2
            elif state == 2:
                i, j = buf.find(R12, 1), buf.find(END)
                if i >= 0 and (j < 0 or i < j):
                    row11, buf, state = buf[:i], buf[i:], 3
                elif j >= 0:                       # no row 12: the old code took sheet[r11:-1] (row 11 .. end)
                    row11, buf, state, no_row12 = buf[:j], buf[j:], 4, True
                    tail_parts.append(buf)
                    buf = ""
                    break
                else:
                    break
            elif state == 3:                      # skip the old data rows
                j = buf.find(END)
                if j < 0:
                    buf = buf[-(len(END) - 1):]
                    break
                state = 4
                tail_parts.append(buf[j:])
                buf = ""
                break
            else:
                break
    if state < 4:
        if state == 0:
            raise ValueError("substring not found")          # what sheet.index("<sheetData>") raised
        if state == 1:
            raise ValueError("substring not found")          # sheet.index('<row r="11"')
        raise ValueError("substring not found")              # sheet.index("</sheetData>")
    tail = "".join(tail_parts)
    if no_row12:
        row11 = (row11 + tail)[:-1]
    return prefix, head, row11, tail


def _old_si(zin, needed):
    """{index: <si> xml} of the template's shared strings, only for `needed` indices (streamed, stops early)."""
    pat = re.compile(r"<si>.*?</si>|<si/>", re.S)               # same as _split_sst
    out, idx, buf = {}, 0, ""
    top = max(needed) if needed else -1
    if top < 0:
        return out
    for t in _iter_text(zin, SST):
        buf += t
        pos = 0
        while True:
            m = pat.search(buf, pos)
            if not m:
                break
            if idx in needed:
                out[idx] = m.group(0)
            idx += 1
            pos = m.end()
        buf = buf[pos:]
        if idx > top:
            break
    return out


def _remap_sheet_refs(xml, sst):
    """Re-point every t="s" cell in `xml` to the new SST."""
    def cell(m):
        attrs, v = m.group(1), int(m.group(2))
        return "<c%s><v>%d</v></c>" % (attrs, sst.add_old(v))
    return re.sub(r'<c((?:\s[^>]*?)?\st="s"[^>]*?)><v>(\d+)</v></c>', cell, xml)


def _num_text(v):
    if isinstance(v, bool):
        raise ValueError("bool not supported")
    if isinstance(v, int):
        return str(v)
    r = repr(float(v))
    if r.endswith(".0"):
        r = r[:-2]
    return r


def _to_number(v):
    """Return numeric text for v if it should be a number, else None."""
    if isinstance(v, (int, float)):
        return _num_text(v)
    t = v.strip()
    if re.fullmatch(r"-?[1-9]\d*|0", t):
        return t
    if re.fullmatch(r"-?(0|[1-9]\d*)\.\d+", t):
        return _num_text(float(t))
    return None


def write_cibil_template(template_path, out_path, header, rows):
    """rows: any iterable of row mappings (read once, in order). A list/tuple is checked for unknown columns up
    front as before; other iterables are checked row by row while writing (nothing is written to out_path
    unless every row is fine)."""
    zin = zipfile.ZipFile(template_path)
    try:
        _write(zin, out_path, header, rows)
    finally:
        zin.close()


def _write(zin, out_path, header, rows):
    prefix, head_rows, row11, tail = _sheet_parts(zin)
    sheet2_xml = zin.read(SHEET2).decode("utf-8")
    needed = {int(m.group(2)) for m in _REF_RE.finditer(head_rows)}
    needed |= {int(m.group(2)) for m in _REF10_RE.finditer(head_rows)}
    needed |= {int(m.group(2)) for m in _REF_RE.finditer(sheet2_xml)}
    old_si = _old_si(zin, needed)

    # row-10 header text -> column letter
    m10 = re.search(r'<row r="10".*?</row>', head_rows, flags=re.S).group(0)
    colname = {}
    for m in re.finditer(r'<c r="([A-Z]+)10"[^>]*?t="s"[^>]*><v>(\d+)</v></c>', m10):
        colname[_unescape(_si_text(old_si[int(m.group(2))]))] = m.group(1)
    if len(colname) < 72:
        raise RuntimeError("template row 10 not recognised")
    date_cols = {c for n, c in colname.items() if "date" in n.lower()}

    # row 11 attributes + per-column styles
    row_attrs = re.match(r'<row r="11"([^>]*)>', row11).group(1)
    styles = {}
    for m in re.finditer(r'<c r="([A-Z]+)11"([^>]*?)/?>', row11):
        s = re.search(r's="(\d+)"', m.group(2))
        if s:
            styles[m.group(1)] = s.group(1)
    row_style = (re.search(r's="(\d+)"', row_attrs) or [None, None])[1]

    # validate input
    header = dict(header)
    need = {"member_id", "short_name", "cycle", "date_reported"}
    if set(header) != need:
        raise ValueError("header keys must be exactly %s" % sorted(need))
    checked = isinstance(rows, (list, tuple))
    if checked:
        for i, r in enumerate(rows):
            bad = [k for k in r if k not in colname]
            if bad:
                raise ValueError("row %d: unknown column(s) %r" % (i, bad))

    # header block: A6..D6 via placeholders, remap all other strings
    sst = _SST(old_si)
    m6 = re.search(r'<row r="6".*?</row>', head_rows, flags=re.S)
    row6 = m6.group(0)
    for ref, key in (("A6", "member_id"), ("B6", "short_name"),
                     ("C6", "cycle"), ("D6", "date_reported")):
        pat = re.compile(r'<c r="%s"((?:\s[^>]*?)?)(?:/>|>.*?</c>)' % ref, flags=re.S)
        m = pat.search(row6)
        s = re.search(r's="\d+"', m.group(1))
        new = '<c r="%s"%s t="inl"><v>%s</v></c>' % (
            ref, (" " + s.group(0)) if s else "", "@@%s@@" % key)
        row6 = row6[:m.start()] + new + row6[m.end():]
    hr = head_rows[:m6.start()] + row6 + head_rows[m6.end():]
    hr = _remap_sheet_refs(hr, sst)
    for key in ("member_id", "short_name", "cycle", "date_reported"):
        idx = sst.add_text(str(header[key]))
        hr = re.sub(r't="inl"><v>@@%s@@</v>' % key, 't="s"><v>%d</v>' % idx, hr)

    # Instruction sheet
    sheet2 = _remap_sheet_refs(sheet2_xml, sst)
    del sheet2_xml

    # data rows
    def fmt_cell(col, ref, v):
        st = styles.get(col, row_style)
        sa = ' s="%s"' % st if st else ""
        if v is None or (isinstance(v, str) and v == ""):
            return '<c r="%s"%s/>' % (ref, sa) if col in styles else ""
        if isinstance(v, bool):
            raise ValueError("bool not allowed (%s)" % col)
        if isinstance(v, (_dt.date, _dt.datetime)):
            raise ValueError("pass dates as DDMMYYYY strings (%s)" % col)
        if col in date_cols:
            if isinstance(v, (int, float)):
                v = str(int(v)).zfill(8)
            as_num = None
        elif col in NUMERIC_COLS:
            as_num = _to_number(v)
        elif col in MIXED_COLS:
            as_num = _num_text(v) if isinstance(v, (int, float)) else None
        else:
            as_num = None
        if as_num is not None:
            return '<c r="%s"%s><v>%s</v></c>' % (ref, sa, as_num)
        text = v if isinstance(v, str) else _num_text(v)
        return '<c r="%s"%s t="s"><v>%d</v></c>' % (ref, sa, sst.add_text(text))

    order = sorted(colname.values(), key=_col_index)
    rowname = {c: n for n, c in colname.items()}
    tmp_dir = Path(out_path).resolve().parent
    with tempfile.TemporaryFile(dir=tmp_dir) as body:
        n, pend, pend_n = 0, [], 0
        for i, r in enumerate(rows):
            if not checked:
                bad = [k for k in r if k not in colname]
                if bad:
                    raise ValueError("row %d: unknown column(s) %r" % (i, bad))
            rn = FIRST_DATA_ROW + i
            cells = []
            for col in order:
                v = r.get(rowname[col])
                c = fmt_cell(col, "%s%d" % (col, rn), v)
                if c:
                    cells.append(c)
            line = '<row r="%d"%s>%s</row>' % (rn, row_attrs, "".join(cells))
            pend.append(line)
            pend_n += len(line)
            n += 1
            if pend_n >= _CHUNK:
                body.write("".join(pend).encode("utf-8"))
                pend, pend_n = [], 0
        if pend:
            body.write("".join(pend).encode("utf-8"))
        del pend
        body_size = body.tell()
        last = max(FIRST_DATA_ROW - 1, FIRST_DATA_ROW + n - 1)

        # hyperlinks on data rows belong to the OLD file's customers (mailto: e-mails, CRM profile links) -> drop
        # them and their relationships, so no previous customer data rides along in the new file
        dropped_ids = set()

        def keep_link(m):
            row = int(re.search(r'ref="[A-Z]+(\d+)', m.group(0)).group(1))
            if row < FIRST_DATA_ROW:
                return m.group(0)
            rid = re.search(r'r:id="([^"]+)"', m.group(0))
            if rid:
                dropped_ids.add(rid.group(1))
            return ""
        tail = re.sub(r"<hyperlink\s[^>]*?(?:/>|>.*?</hyperlink>)", keep_link, tail, flags=re.S)
        tail = re.sub(r"<hyperlinks>\s*</hyperlinks>", "", tail)
        rels_name = "xl/worksheets/_rels/sheet1.xml.rels"
        rels = zin.read(rels_name).decode("utf-8") if rels_name in zin.namelist() else None
        if rels is not None:
            rels = re.sub(r'<Relationship\s[^>]*Id="([^"]+)"[^>]*/>',
                          lambda m: "" if m.group(1) in dropped_ids else m.group(0), rels)

        # <dimension>: the old code fixed the first one in the whole sheet (it sits in the prefix)
        dim_re = re.compile(r'<dimension ref="([A-Z]+\d+):([A-Z]+)\d+"/>')
        dim_fix = lambda m: '<dimension ref="%s:%s%d"/>' % (m.group(1), m.group(2), last)  # noqa: E731
        prefix, k = dim_re.subn(dim_fix, prefix, count=1)
        if not k:
            hr, k = dim_re.subn(dim_fix, hr, count=1)
        if not k:
            tail = dim_re.sub(dim_fix, tail, count=1)

        # workbook defined name
        wb = zin.read("xl/workbook.xml").decode("utf-8")
        wb = re.sub(r"(\$A\$10:\$BU\$)\d+", lambda m: m.group(1) + str(last), wb)

        # comments: drop those on rows >= 11 (and matching VML shapes)
        comments = zin.read("xl/comments1.xml").decode("utf-8")

        def keep_comment(m):
            row = int(re.search(r'ref="[A-Z]+(\d+)"', m.group(0)).group(1))
            return m.group(0) if row < FIRST_DATA_ROW else ""
        comments = re.sub(r"<comment\s.*?</comment>", keep_comment, comments, flags=re.S)
        vml = zin.read("xl/drawings/vmlDrawing1.vml").decode("latin-1")

        def keep_shape(m):
            rm = re.search(r"<x:Row>(\d+)</x:Row>", m.group(0))
            return m.group(0) if (not rm or int(rm.group(1)) + 1 < FIRST_DATA_ROW) else ""
        vml = re.sub(r"<v:shape\s.*?</v:shape>", keep_shape, vml, flags=re.S)

        # core props
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        core = zin.read("docProps/core.xml").decode("utf-8")
        core = re.sub(r"(<cp:lastModifiedBy>).*?(</cp:lastModifiedBy>)", r"\g<1>cibil.py\g<2>", core)
        core = re.sub(r"(<dcterms:modified[^>]*>).*?(</dcterms:modified>)",
                      lambda m: m.group(1) + now + m.group(2), core)

        replace = {
            SHEET2: sheet2, "xl/workbook.xml": wb, "xl/comments1.xml": comments,
            "docProps/core.xml": core,
        }
        if rels is not None:
            replace[rels_name] = rels
        sheet_head = (prefix + hr).encode("utf-8")
        sheet_tail = tail.encode("utf-8")

        def sheet_chunks():
            yield sheet_head
            body.seek(0)
            while True:
                b = body.read(_CHUNK)
                if not b:
                    break
                yield b
            yield sheet_tail

        with zipfile.ZipFile(out_path, "w") as zout:
            for info in zin.infolist():
                ni = zipfile.ZipInfo(info.filename, info.date_time)
                ni.compress_type = info.compress_type
                ni.external_attr = info.external_attr
                if info.filename == SHEET:
                    _write_stream(zout, ni, sheet_chunks(), len(sheet_head) + body_size + len(sheet_tail))
                    continue
                if info.filename == SST:
                    chunks, size = sst.xml_parts()
                    _write_stream(zout, ni, chunks, size)
                    continue
                if info.filename in replace:
                    data = replace[info.filename].encode("utf-8")
                elif info.filename == "xl/drawings/vmlDrawing1.vml":
                    data = vml.encode("latin-1")
                else:
                    data = zin.read(info.filename)
                zout.writestr(ni, data)


def _write_stream(zout, zinfo, chunks, size):
    """zout.writestr(zinfo, b"".join(chunks)) without joining: same entry header (file_size known up front)."""
    zinfo.file_size = size
    with zout.open(zinfo, mode="w") as w:
        for b in chunks:
            w.write(b)
