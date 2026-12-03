import datetime as dt
import io
import posixpath
import re
import unicodedata
import zipfile
from urllib.parse import unquote
from xml.etree import ElementTree as xml


ALIASES = {
    'number': ('案件编号', '案件号'), 'name': ('名称', '专利名称', '发明创造名称', '专利标题'),
    'filed_date': ('立案日期',), 'application_date': ('申请日期', '实际申请日', '实际申请日期'),
    'received_date': ('接收日期', '交底书接收日', '交底书接收日期'),
    'search_date': ('检索完成日期',), 'claims_date': ('权利要求书完成日', '权利要求书完成日期'),
    'description_date': ('说明书完成日期',), 'type': ('类型',),
    'custom_progress': ('办理进度',), 'rating': ('专利评级',), 'disclosure_text': ('交底书内容',),
}
MAX_XML_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 5000


def read_part(workbook, name):
    part = workbook.getinfo(name)
    if part.file_size > MAX_XML_BYTES:
        raise ValueError('Excel 工作表过大，请拆分后上传')
    data = workbook.read(part)
    text = data.decode('utf-8-sig')
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)', text, re.I):
        raise ValueError('Excel 文件包含不支持的 XML 声明')
    return xml.fromstring(text)


def cell_text(cell, strings):
    value = cell.findtext('{*}v', default='')
    kind = cell.get('t')
    if kind == 's':
        return strings[int(value)]
    if kind == 'inlineStr':
        return ''.join(node.text or '' for node in cell.findall('{*}is//{*}t'))
    if kind == 'e':
        return ''
    return value


def import_date(value, date_1904, numeric):
    if not value:
        return ''
    text_date = re.fullmatch(r'(\d{4})([-/.年])(\d{1,2})([-/.月])(\d{1,2})(日)?', value)
    if text_date:
        year, first, month, second, day, suffix = text_date.groups()
        if (first == second and not suffix) or (first, second) == ('年', '月'):
            return dt.date(int(year), int(month), int(day)).isoformat()
    if numeric and re.fullmatch(r'[0-9]{1,7}(?:\.[0-9]+)?', value):
        serial = int(value.partition('.')[0])
        if date_1904:
            return (dt.date(1904, 1, 1) + dt.timedelta(days=serial)).isoformat()
        if serial and serial != 60:
            return (dt.date(1899, 12, 30) + dt.timedelta(days=serial + (serial < 60))).isoformat()
    if re.match(r'\d{4}-\d{2}-\d{2}T', value):
        return dt.datetime.fromisoformat(value).date().isoformat()
    raise ValueError('无效日期')


def header_name(value):
    return ''.join(unicodedata.normalize('NFKC', value).split()).casefold()


def read_cases(content, field_labels, aliases=None):
    aliases = ALIASES if aliases is None else aliases
    headers = {}
    for key, label in field_labels.items():
        for title in (label, *aliases.get(key, ())):
            headers.setdefault(header_name(title), key)
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as workbook:
            workbook_xml = read_part(workbook, 'xl/workbook.xml')
            properties = workbook_xml.find('{*}workbookPr')
            date_1904 = properties is not None and properties.get('date1904') in ('1', 'true')
            sheet = workbook_xml.find('{*}sheets/{*}sheet')
            if sheet is None:
                raise ValueError('Excel 没有工作表')
            relation_id = next((value for key, value in sheet.attrib.items() if key.endswith('}id')), '')
            relations = read_part(workbook, 'xl/_rels/workbook.xml.rels')
            link = next((node for node in relations if node.get('Id') == relation_id), None)
            if link is None or link.get('TargetMode') == 'External' or not link.get('Type', '').endswith('/worksheet'):
                raise ValueError('无法读取第一个工作表')
            target = unquote(link.attrib['Target'])
            part = posixpath.normpath(target.lstrip('/') if target.startswith('/') else 'xl/'+target)
            if not part.startswith('xl/'):
                raise ValueError('Excel 工作表路径无效')
            strings = []
            if 'xl/sharedStrings.xml' in workbook.namelist():
                shared = read_part(workbook, 'xl/sharedStrings.xml')
                strings = [''.join(node.text or '' for node in item.findall('.//{*}t')) for item in shared]
            rows = read_part(workbook, part).findall('{*}sheetData/{*}row')
            columns = {}
            ignored = []
            entries = []
            for index, row in enumerate(rows, 1):
                row_cells = {ref[0]: cell for cell in row.findall('{*}c')
                             if (ref := re.match(r'[A-Z]+', cell.get('r', '')))}
                cells = {key: cell_text(cell, strings).strip() for key, cell in row_cells.items()}
                if not columns:
                    matched = [(column, headers.get(header_name(value))) for column, value in cells.items() if value]
                    keys = [key for _, key in matched if key]
                    if 'name' in keys:
                        if len(keys) != len(set(keys)):
                            raise ValueError('Excel 表头有重复的案件栏目，请每个栏目只保留一列')
                        columns = {column: key for column, key in matched if key}
                        ignored = [cells[column] for column, key in matched if not key and cells[column] != '序号']
                    continue
                values = {key: cells.get(column, '') for column, key in columns.items()}
                if any(values.values()):
                    invalid_dates = []
                    for column, key in columns.items():
                        if not key.endswith('_date'):
                            continue
                        cell = row_cells.get(column)
                        numeric = cell is not None and cell.get('t', 'n') == 'n'
                        try:
                            values[key] = import_date(values[key], date_1904, numeric)
                        except (ValueError, OverflowError):
                            invalid_dates.append(field_labels[key])
                    entries.append((row.get('r', str(index)), values, '、'.join(invalid_dates)))
                    if len(entries) > MAX_ENTRIES:
                        raise ValueError('一次最多导入 5000 条，请拆分后上传')
            if not columns:
                raise ValueError('首个工作表未找到「案件名称」列，可使用「案件名称」或「专利名称」作为表头')
            return set(columns.values()), ignored, entries
    except (zipfile.BadZipFile, KeyError, IndexError, xml.ParseError, UnicodeError, OSError, RuntimeError) as error:
        raise ValueError('无法读取文件，请在 Excel 中另存为 .xlsx 后重试') from error
