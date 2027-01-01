"""변환 시험에 쓰는 합성 파일. 실물은 저장소에 두지 않음."""
import hashlib
import io
import zipfile

W = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
     'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
     'xmlns:cx="http://schemas.microsoft.com/office/drawing/2014/chartex" xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
     'xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" '
     'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"')
HP = ('xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" '
      'xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head"')


def packed(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return out.getvalue()


# ---- Word

def run(text, props=""):
    return f'<w:r>{props}<w:t xml:space="preserve">{text}</w:t></w:r>'


def p(inner, props=""):
    return f"<w:p>{f'<w:pPr>{props}</w:pPr>' if props else ''}{run(inner) if not inner.startswith('<') else inner}</w:p>"


def tc(inner, props=""):
    return f"<w:tc><w:tcPr>{props}</w:tcPr>{inner if inner.startswith('<') else p(inner)}</w:tc>"


def tbl(*rows):
    return "<w:tbl>" + "".join(f"<w:tr>{''.join(cell if cell.startswith('<w:tc') else tc(cell) for cell in row)}</w:tr>" for row in rows) + "</w:tbl>"


def word_part(root, inner):
    return f'<?xml version="1.0" encoding="UTF-8"?><w:{root} {W}>{inner}</w:{root}>'


def docx(*body, **parts):
    """`parts` 는 부분의 이름(footnotes · styles · numbering · header1 · comments)과 그 안쪽 XML."""
    roots = {"header1": "hdr"}
    return packed({"word/document.xml": word_part("document", f"<w:body>{''.join(b if b.startswith('<') else p(b) for b in body)}<w:sectPr/></w:body>"),
                   **{f"word/{name}.xml": word_part(roots.get(name, name.split("/")[-1]), inner) for name, inner in parts.items()}})


# ---- 한글

def hrun(inner):
    return f"<hp:run>{inner if inner.startswith('<') else f'<hp:t>{inner}</hp:t>'}</hp:run>"


def hp(inner, shape="0"):
    return f'<hp:p paraPrIDRef="{shape}">{inner if inner.startswith("<hp:run") else hrun(inner)}</hp:p>'


def htbl(*cells):
    """cells: (줄, 열, 합친 줄, 합친 열, 글이나 문단)"""
    rows = {}
    for row, column, height, width, inner in cells:
        rows.setdefault(row, []).append(
            f'<hp:tc><hp:subList>{inner if inner.startswith("<") else hp(inner)}</hp:subList><hp:cellAddr colAddr="{column}" rowAddr="{row}"/>'
            f'<hp:cellSpan colSpan="{width}" rowSpan="{height}"/></hp:tc>')
    return "<hp:tbl>" + "".join(f"<hp:tr>{''.join(row)}</hp:tr>" for row in rows.values()) + "</hp:tbl>"


def hwpx(*body, header="", **parts):
    section = "".join(b if b.startswith("<hp:p") else hp(b) for b in body)
    return packed({"mimetype": "application/hwp+zip", "Contents/header.xml": f"<hh:head {HP}><hh:refList>{header}</hh:refList></hh:head>",
                   "Contents/section0.xml": f"<hs:sec {HP}>{section}</hs:sec>", **{name.replace("__", "/") + ".xml": text for name, text in parts.items()}})


# ---- PDF (글꼴을 싣지 않은 손수 만든 파일. 글 뽑기에는 충분)

def text(x, y, s, font="KO", size=10):
    codes = s.encode("utf-16-be").hex() if font == "KO" else "".join(f"{(ord(c) * 7) % 60000 + 1:04x}" for c in s)
    return f"BT /{font} {size} Tf {x} {y} Td <{codes}> Tj ET\n"


def lines(*texts, x=60, top=760, gap=16):
    return "".join(text(x, top - i * gap, s) for i, s in enumerate(texts))


def sideways(x, y, s, size=10):
    """왼쪽으로 90도 돌린 글."""
    return f"BT /KO {size} Tf 0 1 -1 0 {x} {y} Tm <{s.encode('utf-16-be').hex()}> Tj ET\n"


def words(x, y, s, gap, size=10):
    """빈칸 글자를 쓰지 않고 낱말 사이를 글자 크기의 `gap` 만큼 벌린 글."""
    out = ""
    for word in s.split():
        out += text(x, y, word, size=size)
        x += (len(word) + gap) * size
    return out


def rule(x0, y0, x1, y1):
    return f"{x0} {y0} m {x1} {y1} l S\n"


def grid(x, y, widths, rows, sides=True, height=20):
    """선이 있는 표. `sides` 가 거짓이면 왼쪽 · 오른쪽 선을 긋지 않음."""
    out, total = "", sum(widths)
    out += "".join(rule(x, y - i * height, x + total, y - i * height) for i in range(len(rows) + 1))
    for j in range(0 if sides else 1, len(widths) + (1 if sides else 0)):
        out += rule(x + sum(widths[:j]), y, x + sum(widths[:j]), y - len(rows) * height)
    return out + "".join(text(x + sum(widths[:j]) + 3, y - i * height - 14, cell) for i, row in enumerate(rows) for j, cell in enumerate(row))


def merged_sides(x, y, height=20):
    """왼쪽 · 오른쪽 선이 없고 첫 열과 끝 열의 두 줄이 합쳐진 표. 합친 자리의 가로선은 가운데 열에만 있음."""
    lines_at = [(x, 240, 0), (x, 240, 1), (x + 80, 80, 2), (x, 240, 3)]
    out = "".join(rule(left, y - i * height, left + width, y - i * height) for left, width, i in lines_at)
    out += "".join(rule(x + at, y, x + at, y - 3 * height) for at in (80, 160))
    cells = [(0, 0, "구분"), (0, 1, "품목"), (0, 2, "비고"), (1.5, 0, "금지"), (1, 1, "담배"), (2, 1, "의약품"), (1.5, 2, "판매 금지")]
    return out + "".join(text(x + column * 80 + 3, y - row * height - 14, s) for row, column, s in cells)


def _rc4(key, data):
    box, j, out = list(range(256)), 0, bytearray()
    for i in range(256):
        j = (j + box[i] + key[i % len(key)]) % 256
        box[i], box[j] = box[j], box[i]
    i = j = 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + box[i]) % 256
        box[i], box[j] = box[j], box[i]
        out.append(byte ^ box[(box[i] + box[j]) % 256])
    return bytes(out)


def _permissions(allowed, number):
    """여는 암호가 없고 할 수 있는 일(`/P`)만 적은 보안 사전(표준 보안 4판, 글은 잠그지 않는 `Identity`)."""
    padding, owner = bytes.fromhex("28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a"), b"o" * 32
    key = hashlib.md5(padding + owner + (allowed % 2 ** 32).to_bytes(4, "little") + number).digest()
    for _ in range(50):
        key = hashlib.md5(key).digest()
    user = hashlib.md5(padding + number).digest()
    for i in range(20):
        user = _rc4(bytes(c ^ i for c in key), user)
    return (f"<< /Filter /Standard /V 4 /R 4 /Length 128 /CF << >> /StmF /Identity /StrF /Identity /P {allowed} /O <{owner.hex()}> /U <{user.hex()}{'00' * 16}> >>")


NO_COPY, COPY_ONLY = -3904 & ~16, -3904 | 16  # 32비트의 5번째가 "글과 그림을 꺼내도 됨"


def pdf(*pages, permissions=None):
    """pages: 내용, 또는 (내용, 그림의 폭과 높이, 주석 [(종류, 글) 또는 주석 그대로], 쪽에 더 적을 것). `permissions` 는 `NO_COPY` · `COPY_ONLY`."""
    objects = [b""]

    def add(body):
        objects.append(body if isinstance(body, bytes) else body.encode("latin-1"))
        return len(objects) - 1

    def font(encoding, order):
        inner = add(f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Batang /CIDSystemInfo << /Registry (Adobe) /Ordering ({order}) /Supplement 0 >> /DW 1000 >>")
        return add(f"<< /Type /Font /Subtype /Type0 /BaseFont /Batang /Encoding /{encoding} /DescendantFonts [{inner} 0 R] >>")

    ko, broken = font("UniKS-UCS2-H", "Korea1"), font("Identity-H", "Identity")
    image = add(b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream")
    tree, kids = add(b""), []
    for page in pages:
        content, picture, notes, *more = page if isinstance(page, tuple) else (page, None, [])
        data = (content + (f"q {picture[0]} 0 0 {picture[1]} 0 0 cm /Im1 Do Q\n" if picture else "")).encode("latin-1")
        stream = add(b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
        marks = []
        marks += [add(note) for note in notes if isinstance(note, str)]
        for kind, s in (note for note in notes if isinstance(note, tuple)):
            value = "<feff" + s.encode("utf-16-be").hex() + ">"
            marks.append(add(f"<< /Type /Annot /Subtype /{'Widget /FT /Tx /T (f1) /V' if kind == 'Widget' else 'FreeText /Contents'} {value} /Rect [100 400 300 420] >>"))
        kids.append(add(f"<< /Type /Page /Parent {tree} 0 R /MediaBox [0 0 595 842] /Contents {stream} 0 R /Resources << /Font << /KO {ko} 0 R /CID {broken} 0 R >> "
                        f"/XObject << /Im1 {image} 0 R >> >> /Annots [{' '.join(f'{i} 0 R' for i in marks)}] {' '.join(more)} >>"))
    objects[tree] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    root = add(f"<< /Type /Catalog /Pages {tree} 0 R >>")
    number, lock = b"0123456789abcdef", ""
    if permissions is not None:
        lock = f" /Encrypt {add(_permissions(permissions, number))} 0 R /ID [<{number.hex()}> <{number.hex()}>]"
    out, offsets = b"%PDF-1.7\n", []
    for i, body in enumerate(objects[1:], 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    table = b"xref\n0 %d\n0000000000 65535 f \n" % len(objects) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + table + b"trailer << /Size %d /Root %d 0 R%s >>\nstartxref\n%d\n%%%%EOF" % (len(objects), root, lock.encode(), len(out))
