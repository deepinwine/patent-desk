import datetime as dt
import io
import re
import zipfile
from xml.sax.saxutils import escape, quoteattr


XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
MAIN = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PACKAGE_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
EPOCH = dt.date(1899, 12, 30)
COLUMNS = (
    ('number', '案号', 20), ('name', '案件名称', 45), ('inventors', '发明人', 24),
    ('department', '部门', 21), ('assignee', '处理人', 16), ('type', '专利类型', 14),
    ('received_date', '接收日', 15), ('filed_date', '立案日', 15), ('search_date', '检索完成日', 17),
    ('claims_date', '权要完成日', 17), ('description_date', '说明书完成日', 18),
    ('application_date', '申请日', 15), ('application_number', '申请号', 22),
    ('custom_progress', '当前进度', 15), ('rating', '评级', 10),
)
ESCAPED_TEXT = re.compile(r'_[xX][0-9a-fA-F]{4}_|[\x00-\x08\x0b-\x1f\ufffe\uffff]')

PARTS = {
    '[Content_Types].xml': '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
      <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
      <Default Extension="xml" ContentType="application/xml"/>
      <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
      <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
      <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
    </Types>''',
    '_rels/.rels': f'''<Relationships xmlns="{PACKAGE_REL}">
      <Relationship Id="rId1" Type="{REL}/officeDocument" Target="xl/workbook.xml"/>
    </Relationships>''',
    'xl/workbook.xml': f'''<workbook xmlns="{MAIN}" xmlns:r="{REL}">
      <bookViews><workbookView/></bookViews>
      <sheets><sheet name="专利案件总览" sheetId="1" r:id="rId1"/></sheets>
    </workbook>''',
    'xl/_rels/workbook.xml.rels': f'''<Relationships xmlns="{PACKAGE_REL}">
      <Relationship Id="rId1" Type="{REL}/worksheet" Target="worksheets/sheet1.xml"/>
      <Relationship Id="rId2" Type="{REL}/styles" Target="styles.xml"/>
    </Relationships>''',
    'xl/styles.xml': f'''<styleSheet xmlns="{MAIN}">
      <numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/></numFmts>
      <fonts count="3"><font><sz val="11"/><name val="Calibri"/></font>
        <font><b/><sz val="11"/><name val="Calibri"/></font>
        <font><u/><sz val="11"/><color rgb="FF0563C1"/><name val="Calibri"/></font></fonts>
      <fills count="2"><fill><patternFill patternType="none"/></fill>
        <fill><patternFill patternType="gray125"/></fill></fills>
      <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
      <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
      <cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
        <xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
        <xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
        <xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>
      <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
    </styleSheet>''',
}


def spreadsheet_text(value):
    # Preserve literal _xHHHH_ sequences and encode characters disallowed in XML.
    return ESCAPED_TEXT.sub(
        lambda match: '_x005F_' + match[0][1:] if len(match[0]) > 1 else f'_x{ord(match[0]):04X}_', value)


def inline_cell(ref, value, style=''):
    return f'<c r="{ref}"{style} t="inlineStr"><is><t xml:space="preserve">{escape(spreadsheet_text(value))}</t></is></c>'


def data_cell(ref, key, value):
    if not value:
        return ''
    if key.endswith('_date'):
        try:
            date = dt.date.fromisoformat(value)
        except ValueError:
            return inline_cell(ref, value)
        if date >= dt.date(1900, 1, 1):
            serial = (date - EPOCH).days - (date < dt.date(1900, 3, 1))
            return f'<c r="{ref}" s="2"><v>{serial}</v></c>'
    if key == 'rating' and value in '012345' and len(value) == 1:
        return f'<c r="{ref}"><v>{value}</v></c>'
    return inline_cell(ref, value)


def write_sheet(archive, number, fields, rows):
    columns = [(chr(ord('A') + index), key, title, width) for index, (key, title, width) in enumerate(fields)]
    hyperlinks = []
    with archive.open(f'xl/worksheets/sheet{number}.xml', 'w') as sheet:
        def write(text):
            sheet.write(text.encode('utf-8'))

        write(f'<worksheet xmlns="{MAIN}" xmlns:r="{REL}"><sheetViews><sheetView workbookViewId="0">'
              '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
              '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews><cols>')
        for index, (_, _, _, width) in enumerate(columns, 1):
            write(f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>')
        write('</cols><sheetData><row r="1">')
        write(''.join(inline_cell(f'{letter}1', title, ' s="1"') for letter, _, title, _ in columns))
        write('</row>')
        last_row = 1
        for last_row, (case, target) in enumerate(rows, 2):
            write(f'<row r="{last_row}">')
            for letter, key, _, _ in columns:
                ref = f'{letter}{last_row}'
                if target and key == 'application_file':
                    write(inline_cell(ref, case[key], ' s="3"'))
                    hyperlinks.append((ref, target))
                else:
                    write(data_cell(ref, key, case[key]))
            write('</row>')
        write(f'</sheetData><autoFilter ref="A1:{columns[-1][0]}{last_row}"/>')
        if hyperlinks:
            write('<hyperlinks>')
            for index, (ref, _) in enumerate(hyperlinks, 1):
                write(f'<hyperlink ref="{ref}" r:id="rId{index}"/>')
            write('</hyperlinks>')
        write('</worksheet>')
    if hyperlinks:
        relationships = []
        for index, (_, target) in enumerate(hyperlinks, 1):
            path = quoteattr(target.replace('/', '\\').replace('%', '%25').replace('#', '%23'))
            relationships.append(
                f'<Relationship Id="rId{index}" Type="{REL}/hyperlink" Target={path} TargetMode="External"/>')
        archive.writestr(f'xl/worksheets/_rels/sheet{number}.xml.rels',
                         f'<Relationships xmlns="{PACKAGE_REL}">{"".join(relationships)}</Relationships>')


def ledger_workbook(cases, application_files=None):
    out = io.BytesIO()
    parts = dict(PARTS)
    if application_files is not None:
        parts['[Content_Types].xml'] = parts['[Content_Types].xml'].replace('</Types>',
            '<Override PartName="/xl/worksheets/sheet2.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        parts['xl/workbook.xml'] = parts['xl/workbook.xml'].replace('</sheets>',
            '<sheet name="申请文件" sheetId="2" r:id="rId3"/></sheets>')
        parts['xl/_rels/workbook.xml.rels'] = parts['xl/_rels/workbook.xml.rels'].replace('</Relationships>',
            f'<Relationship Id="rId3" Type="{REL}/worksheet" Target="worksheets/sheet2.xml"/></Relationships>')
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, body in parts.items():
            archive.writestr(path, body)
        if application_files is None:
            write_sheet(archive, 1, COLUMNS, ((case, '') for case in cases))
        else:
            overview = []
            details = []
            for case in cases:
                files = application_files.get(case['id'], ())
                name, target = files[0] if files else ('未上传', '')
                overview.append(({**case, 'application_file': name}, target))
                for filename, path in files:
                    details.append(({'number': case['number'], 'name': case['name'], 'application_file': filename}, path))
            write_sheet(archive, 1, (*COLUMNS, ('application_file', '申请文件链接', 36)), overview)
            write_sheet(archive, 2, (COLUMNS[0], COLUMNS[1], ('application_file', '申请文件链接', 50)), details)
    return out.getvalue()
