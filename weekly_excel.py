import datetime as dt
import io
import math
import unicodedata
import zipfile
from pathlib import Path
from xml.etree import ElementTree as xml

from personal_work import PERIODS
from xlsx_export import EPOCH, MAIN, spreadsheet_text


TEMPLATE = Path(__file__).resolve().with_name('weekly_report_template.xlsx')
SHEET = 'xl/worksheets/sheet1.xml'
NS = '{' + MAIN + '}'
xml.register_namespace('x', MAIN)


def row_height(values):
    widths = (14, 14, 41, 45, 34, 44)
    lines = max(sum(max(1, math.ceil(sum(
        2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1 for char in line) / width))
        for line in value.split('\n')) for value, width in zip(values, widths))
    return str(min(409, max(35.5, lines * 17 + 6)))


def weekly_workbook(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(TEMPLATE) as source, zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as result:
        sheet = xml.fromstring(source.read(SHEET))
        for column in sheet.find(NS + 'cols'):
            if int(column.attrib['min']) >= 7:
                column.set('hidden', '1')
        sheet_data = sheet.find(NS + 'sheetData')
        prototype = sheet_data.find(f'{NS}row[@r="4"]')
        styles = {cell.attrib['r'][0]: cell.attrib['s'] for cell in prototype}
        sheet_data.remove(prototype)
        for index, entry in enumerate(entries, 1):
            values = (f'A{index}', entry['work_category'] or PERIODS[entry['period']], entry['reference_number'],
                      entry['title'], entry['collaborators'], entry['content'])
            row_number = str(index + 3)
            row = xml.SubElement(sheet_data, NS + 'row', r=row_number, ht=row_height(values), customHeight='1')
            for letter, value in zip('ABCDEFGHIJKLM', (*values, entry['work_date'], *('',) * 6)):
                cell = xml.SubElement(row, NS + 'c', r=letter + row_number, s=styles[letter])
                if not value:
                    continue
                if letter == 'G':
                    date = dt.date.fromisoformat(value)
                    if date >= dt.date(1900, 1, 1):
                        serial = (date - EPOCH).days - (date < dt.date(1900, 3, 1))
                        xml.SubElement(cell, NS + 'v').text = str(serial)
                        continue
                cell.set('t', 'inlineStr')
                text = xml.SubElement(xml.SubElement(cell, NS + 'is'), NS + 't')
                text.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
                text.text = spreadsheet_text(value)
        result.writestr(SHEET, xml.tostring(sheet, encoding='utf-8', xml_declaration=True))
        for name in source.namelist():
            if name != SHEET:
                result.writestr(name, source.read(name))
    return out.getvalue()
