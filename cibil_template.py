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
"""
import datetime as _dt
import re
import zipfile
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
    zin = zipfile.ZipFile(template_path)
    sheet = zin.read(SHEET).decode("utf-8")
    old_si = _split_sst(zin.read(SST).decode("utf-8"))

    sd_start = sheet.index("<sheetData>") + len("<sheetData>")
    r11 = sheet.index('<row r="11"')
    head_rows = sheet[sd_start:r11]
    tail = sheet[sheet.index("</sheetData>"):]
    r12 = sheet.find('<row r="12"', r11)
    row11 = sheet[r11:r12]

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
    sheet2 = _remap_sheet_refs(zin.read(SHEET2).decode("utf-8"), sst)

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
    out_rows = []
    rowname = {c: n for n, c in colname.items()}
    for i, r in enumerate(rows):
        rn = FIRST_DATA_ROW + i
        cells = []
        for col in order:
            v = r.get(rowname[col])
            c = fmt_cell(col, "%s%d" % (col, rn), v)
            if c:
                cells.append(c)
        out_rows.append('<row r="%d"%s>%s</row>' % (rn, row_attrs, "".join(cells)))
    last = max(FIRST_DATA_ROW - 1, FIRST_DATA_ROW + len(rows) - 1)

    # hyperlinks on data rows belong to the OLD file's customers (mailto: e-mails, CRM profile links) -> drop them
    # and their relationships, so no previous customer data rides along in the new file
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

    new_sheet = (sheet[:sd_start] + hr + "".join(out_rows) + tail)
    new_sheet = re.sub(r'<dimension ref="([A-Z]+\d+):([A-Z]+)\d+"/>',
                       lambda m: '<dimension ref="%s:%s%d"/>' % (m.group(1), m.group(2), last),
                       new_sheet, count=1)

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
        SHEET: new_sheet, SHEET2: sheet2, SST: sst.xml(),
        "xl/workbook.xml": wb, "xl/comments1.xml": comments,
        "docProps/core.xml": core,
    }
    if rels is not None:
        replace[rels_name] = rels
    with zipfile.ZipFile(out_path, "w") as zout:
        for info in zin.infolist():
            if info.filename in replace:
                data = replace[info.filename].encode("utf-8")
            elif info.filename == "xl/drawings/vmlDrawing1.vml":
                data = vml.encode("latin-1")
            else:
                data = zin.read(info.filename)
            ni = zipfile.ZipInfo(info.filename, info.date_time)
            ni.compress_type = info.compress_type
            ni.external_attr = info.external_attr
            zout.writestr(ni, data)
    zin.close()
