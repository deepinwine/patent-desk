import argparse
import datetime as dt
import getpass
import html
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unicodedata
import uuid
import webbrowser
import zipfile
from collections import Counter
from email.parser import BytesParser
from email.policy import default
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
# The bundled Windows runtime excludes the script directory from sys.path.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from accounts import AccountStore, REMEMBER_SECONDS, token_hash
import personal_projects
import project_features
import personal_work
import literature
import patent_research
import case_reading
from patent_notes.app import MountedHandler as NotesHandler, Runtime as NotesRuntime
from weekly_excel import weekly_workbook
from xlsx_export import COLUMNS as EXPORT_COLUMNS, XLSX_MIME, ledger_workbook
from xlsx_import import read_cases

DATA = Path(os.environ.get('PATENT_DESK_DATA', str(ROOT / 'data'))).resolve()
STEPS = [('received_date', '交底书接收'), ('filed_date', '立案'), ('search_date', '检索'), ('claims_date', '权利要求书撰写'), ('description_date', '说明书撰写'), ('application_date', '申请')]
STAGE_CATEGORIES = {
    'received_date': '交底书',
    'search_date': '对比文件',
    'claims_date': '权利要求书',
    'description_date': '说明书与附图',
}
CATEGORIES = [*STAGE_CATEGORIES.values(), '申请文件']
TYPES = ['发明', '实用新型', '外观设计']
PROGRESS_OPTIONS = ('待分配', '技术交底', '权要', '说明书', '已递交', '暂停')
RATINGS = tuple(str(value) for value in range(6))
UNRATED = '未评级'
LITHO_DEPARTMENT = '临港-LITHO'
FIELD_SUGGESTIONS = {
    'assignee': (),
    'department': ('临港-PIE', '临港-ETCH', '临港-WET', '临港-DIFF', '临港-CMP', LITHO_DEPARTMENT, '临港-TF', '工艺'),
}
DEFAULT_PROGRESS = PROGRESS_OPTIONS[0]
OA_TYPES = ('一通', '二通', '三通', '驳回', '补正', '其他通知')
OA_LEGACY_TYPES = ('审查意见通知书', '补正通知书')
OA_DATES = (('received_date','收到日期'), ('due_date','答复期限'), ('reply_date','实际答复日'))
POST_DATE_FIELDS = frozenset(('date', 'due', *(key for key, _ in STEPS), *(key for key, _ in OA_DATES)))
OA_DEFAULT_TITLES = {'一通':'第一次审查意见通知书', '二通':'第二次审查意见通知书',
                     '三通':'第三次审查意见通知书', '驳回':'驳回通知', '补正':'补正通知书'}
OA_STATES = {'待答复': 'wait', '即将到期': 'claims', '已逾期': 'overdue', '已答复': 'submitted'}
LEGACY_PROGRESS_LABELS = {
    '待办理': '待分配', '立案已完成': '待分配',
    '交底书接收已完成': '技术交底', '检索已完成': '技术交底',
    '权利要求书撰写已完成': '权要', '说明书撰写已完成': '说明书',
    '申请已完成': '已递交',
}
LEDGER_COLUMNS = [('number', '案号'), ('name', '案件名称'), ('filed_date', '立案日'),
                  ('application_date', '申请日'), ('department', '部门'), ('inventors', '发明人'),
                  ('assignee', '处理人'), ('type', '类型'), ('progress', '当前进度'), ('rating', '评级')]
CASE_SCHEMA = '''(id INTEGER PRIMARY KEY, number TEXT UNIQUE, name TEXT NOT NULL, type TEXT NOT NULL,
    received_date TEXT DEFAULT '', filed_date TEXT DEFAULT '', search_date TEXT DEFAULT '',
    claims_date TEXT DEFAULT '', description_date TEXT DEFAULT '', application_date TEXT DEFAULT '',
    application_number TEXT DEFAULT '', inventors TEXT NOT NULL DEFAULT '',
    department TEXT NOT NULL DEFAULT '', custom_progress TEXT NOT NULL DEFAULT '待分配',
    assignee TEXT NOT NULL DEFAULT '', deleted_at TEXT NOT NULL DEFAULT '', rating TEXT NOT NULL DEFAULT '',
    disclosure_text TEXT NOT NULL DEFAULT '', memo_text TEXT NOT NULL DEFAULT '')'''
OA_ACTION_SCHEMA = '''(id INTEGER PRIMARY KEY, case_id INTEGER REFERENCES cases(id),
    oa_case_id INTEGER REFERENCES oa_cases(id), kind TEXT NOT NULL, title TEXT NOT NULL,
    received_date TEXT NOT NULL DEFAULT '', due_date TEXT NOT NULL DEFAULT '',
    reply_date TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    CHECK ((case_id IS NULL) != (oa_case_id IS NULL)))'''

class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()

def connect(data=None):
    db = sqlite3.connect((data or DATA) / 'patents.sqlite3', timeout=30, factory=Connection)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db

def init(data=None):
    data = data or DATA
    data.mkdir(parents=True, exist_ok=True)
    (data / 'uploads').mkdir(exist_ok=True)
    with connect(data) as db:
        db.executescript(f'''
        CREATE TABLE IF NOT EXISTS cases {CASE_SCHEMA};
        CREATE TABLE IF NOT EXISTS personal_work_entries(
            id INTEGER PRIMARY KEY, period TEXT NOT NULL CHECK(period IN ('day', 'week')),
            work_date TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', content TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS personal_work_by_date ON personal_work_entries(work_date);
        CREATE TABLE IF NOT EXISTS personal_projects(
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,
            due TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS patent_research(
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, company TEXT NOT NULL DEFAULT '',
            technology TEXT NOT NULL DEFAULT '', publication TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '', filing_date TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS patent_research_files(
            id TEXT PRIMARY KEY NOT NULL, research_id INTEGER NOT NULL REFERENCES patent_research(id) ON DELETE CASCADE,
            name TEXT NOT NULL, content BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS patent_research_files_by_record ON patent_research_files(research_id);
        CREATE TABLE IF NOT EXISTS patent_research_pdf_text(
            file_id TEXT PRIMARY KEY NOT NULL REFERENCES patent_research_files(id) ON DELETE CASCADE,
            sha256 TEXT NOT NULL UNIQUE, body TEXT NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ledger_custom_columns(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS ledger_hidden_columns(column_key TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS ledger_preferences(name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ledger_groups(
            id TEXT PRIMARY KEY NOT NULL, label TEXT NOT NULL, field TEXT NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS ledger_imports(
            token TEXT PRIMARY KEY NOT NULL, entries TEXT NOT NULL, patent_type TEXT NOT NULL, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attachment_imports(
            token TEXT PRIMARY KEY NOT NULL, entries TEXT NOT NULL, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ledger_custom_values(
            case_id INTEGER NOT NULL REFERENCES cases(id),
            column_id INTEGER NOT NULL REFERENCES ledger_custom_columns(id),
            value TEXT NOT NULL, PRIMARY KEY(case_id, column_id)
        );
        CREATE TABLE IF NOT EXISTS personal_project_files(
            id TEXT PRIMARY KEY NOT NULL,
            project_id INTEGER NOT NULL REFERENCES personal_projects(id) ON DELETE CASCADE,
            name TEXT NOT NULL, content BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS personal_project_files_by_project ON personal_project_files(project_id);
        CREATE TABLE IF NOT EXISTS comparisons(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id), publication TEXT, title TEXT, relevant TEXT, differences TEXT);
        CREATE TABLE IF NOT EXISTS attachments(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id), comparison_id INTEGER REFERENCES comparisons(id), category TEXT NOT NULL, name TEXT NOT NULL, stored TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS final_application_files(case_id INTEGER PRIMARY KEY REFERENCES cases(id),
            attachment_id INTEGER NOT NULL REFERENCES attachments(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS records(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id), created TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS deadlines(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id), title TEXT NOT NULL, due TEXT NOT NULL, done INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS folders(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE, sort_index INTEGER);
        CREATE TABLE IF NOT EXISTS folder_cases(folder_id INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
            case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE, PRIMARY KEY(folder_id, case_id));
        CREATE INDEX IF NOT EXISTS folder_cases_by_case ON folder_cases(case_id);
        CREATE TABLE IF NOT EXISTS folder_hidden_attachments(folder_id INTEGER NOT NULL, case_id INTEGER NOT NULL,
            attachment_id INTEGER NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
            FOREIGN KEY(folder_id, case_id) REFERENCES folder_cases(folder_id, case_id) ON DELETE CASCADE,
            PRIMARY KEY(folder_id, attachment_id));
        CREATE TABLE IF NOT EXISTS oa_cases(id INTEGER PRIMARY KEY, number TEXT UNIQUE, name TEXT NOT NULL,
            application_number TEXT NOT NULL DEFAULT '', assignee TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS office_actions {OA_ACTION_SCHEMA};
        ''')
        literature.init(db)
        db.executemany('INSERT OR IGNORE INTO ledger_groups(id,label,field) VALUES(?,?,?)',
                       [('year', '申请年份', 'year'), ('inventor', '发明人', 'inventors'),
                        ('department', '部门', 'department')])
        folder_columns = {row['name'] for row in db.execute('PRAGMA table_info(folders)')}
        if 'parent_id' not in folder_columns:
            db.execute('ALTER TABLE folders ADD COLUMN parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE')
        if 'sort_index' not in folder_columns:
            db.execute('ALTER TABLE folders ADD COLUMN sort_index INTEGER')
        if any(row['unique'] and row['origin'] == 'u' for row in db.execute('PRAGMA index_list(folders)')):
            db.commit()
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE folders_new(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                        parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE, sort_index INTEGER)''')
            db.execute('INSERT INTO folders_new SELECT id,name,parent_id,sort_index FROM folders')
            db.execute('DROP TABLE folders')
            db.execute('ALTER TABLE folders_new RENAME TO folders')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise sqlite3.IntegrityError('文件夹数据库升级失败：关联检查未通过')
            db.commit()
            db.execute('PRAGMA foreign_keys=ON')
        db.execute('CREATE INDEX IF NOT EXISTS folders_by_parent ON folders(parent_id)')
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS root_folder_name ON folders(name) WHERE parent_id IS NULL')
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS sibling_folder_name ON folders(parent_id,name) WHERE parent_id IS NOT NULL')
        work_columns = {row['name'] for row in db.execute('PRAGMA table_info(personal_work_entries)')}
        for column, _ in personal_work.EXCEL_FIELDS:
            if column not in work_columns:
                db.execute(f"ALTER TABLE personal_work_entries ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        research_columns = {row['name'] for row in db.execute('PRAGMA table_info(patent_research)')}
        for column in ('importance', 'comment', 'folder'):
            if column not in research_columns:
                db.execute(f"ALTER TABLE patent_research ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        # Additive migration preserves existing case IDs and all related data.
        columns = {r['name'] for r in db.execute('PRAGMA table_info(cases)')}
        for column in ('inventors', 'department', 'custom_progress', 'assignee', 'deleted_at', 'rating',
                       'disclosure_text', 'memo_text'):
            if column not in columns:
                db.execute(f"ALTER TABLE cases ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if any(r['name'] == 'number' and r['notnull'] for r in db.execute('PRAGMA table_info(cases)')):
            db.commit()
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE cases_new '+CASE_SCHEMA)
            names = ','.join('"'+r['name'].replace('"', '""')+'"' for r in db.execute('PRAGMA table_info(cases)'))
            db.execute(f'INSERT INTO cases_new ({names}) SELECT {names} FROM cases')
            db.execute('DROP TABLE cases')
            db.execute('ALTER TABLE cases_new RENAME TO cases')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise sqlite3.IntegrityError('案件数据库升级失败：关联检查未通过')
        if 'oa_case_id' not in {row['name'] for row in db.execute('PRAGMA table_info(office_actions)')}:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE office_actions_new '+OA_ACTION_SCHEMA)
            columns = 'id,case_id,kind,title,received_date,due_date,reply_date,notes'
            db.execute(f'INSERT INTO office_actions_new ({columns}) SELECT {columns} FROM office_actions')
            db.execute('DROP TABLE office_actions')
            db.execute('ALTER TABLE office_actions_new RENAME TO office_actions')
            if db.execute('PRAGMA foreign_key_check(office_actions)').fetchone():
                raise sqlite3.IntegrityError('OA 数据库升级失败：关联检查未通过')
        departments = db.execute('SELECT DISTINCT department FROM cases WHERE department<>?', (LITHO_DEPARTMENT,)).fetchall()
        db.executemany('UPDATE cases SET department=? WHERE department=?',
                       ((LITHO_DEPARTMENT, row['department']) for row in departments
                        if canonical_department(row['department']) == LITHO_DEPARTMENT))
        for case in db.execute('SELECT * FROM cases').fetchall():
            old = case['custom_progress']
            if old in PROGRESS_OPTIONS:
                continue
            status = migrate_progress(case)
            db.execute('UPDATE cases SET custom_progress=? WHERE id=?', (status, case['id']))
            if old:
                record(db, case['id'], f'当前进度转换：{old} → {status}')
        project_features.init(db)
        db.execute(case_reading.SCHEMA)
        db.execute("""CREATE TABLE IF NOT EXISTS case_reading_comments(
            case_id INTEGER PRIMARY KEY REFERENCES cases(id), body TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS case_reading_stars(
            case_id INTEGER PRIMARY KEY REFERENCES cases(id))""")

def esc(value):
    return html.escape(str(value or ''), quote=True)

PENDING_NUMBER = '待补录'


def display_number(number):
    return number or PENDING_NUMBER

def now():
    return dt.datetime.now().isoformat(timespec='seconds')

def record(db, cid, text):
    db.execute('INSERT INTO records(case_id,created,detail) VALUES(?,?,?)', (cid, now(), text))

def migrate_progress(case):
    old = case['custom_progress'].strip()
    if old in PROGRESS_OPTIONS:
        return old
    if old in LEGACY_PROGRESS_LABELS:
        return LEGACY_PROGRESS_LABELS[old]
    if case['application_date']:
        return '已递交'
    if old == '撰写中':
        return '说明书' if case['claims_date'] or case['description_date'] else '权要'
    if case['description_date']:
        return '说明书'
    if case['claims_date']:
        return '权要'
    if case['search_date'] or case['received_date']:
        return '技术交底'
    return DEFAULT_PROGRESS


def progress(case):
    return case['custom_progress']

def suggestion_attribute(name):
    return f' list="{name}-suggestions"' if name in FIELD_SUGGESTIONS else ''


def field(name, label, value='', kind='text', required=False):
    attributes = suggestion_attribute(name)
    if name == 'department':
        attributes += ' autocomplete="off"'
    if required:
        attributes += ' required'
    return f'<label>{label}<input type="{kind}" name="{name}" value="{esc(value)}"{attributes}></label>'

def select(name, values, selected='', empty_label='', form=None, label=None, autofocus=False, *, labels=None):
    labels = labels or {}
    options = ''.join(
        f'<option value="{esc(value)}"{" selected" if value == selected else ""}>{esc(labels.get(value, value or empty_label))}</option>'
        for value in values
    )
    attributes = f' form="{esc(form)}" aria-label="{esc(label)}"' if form else ''
    if autofocus:
        attributes += ' autofocus'
    return f'<select name="{name}"{attributes}>{options}</select>'


LEDGER_TEXT_FILTERS = ('number', 'name', 'assignee')
HEADER_DATE_FILTERS = {'filed_date': ('filed_from', 'filed_to'),
                       'application_date': ('application_from', 'application_to')}
HEADER_SELECT_FILTERS = {'department': 'department', 'inventors': 'inventor', 'type': 'type', 'progress': 'status',
                         'rating': 'rating'}
BLANK_FILTER = '__blank__'
BLANK_FILTER_LABELS = {BLANK_FILTER: '空白'}
ATTACHMENT_FILTER_LABELS = {'交底书': '未上传交底书', '申请文件': '未上传申请文件'}
HEADER_BLANK_FIELDS = {'filed_date': 'filed_blank', 'application_date': 'application_blank'}
HEADER_FILTER_FIELDS = {'number': ('number',), 'name': ('missing_attachment',),
                        'assignee': ('assignee', 'assignees', 'assignee_blank'),
                        **{key: (*fields, HEADER_BLANK_FIELDS[key]) for key, fields in HEADER_DATE_FILTERS.items()},
                        **{key: (field,) for key, field in HEADER_SELECT_FILTERS.items()}}
HEADER_FILTER_FIELDS['application_date'] += ('year',)
HEADER_ONLY_FIELDS = ('name', 'missing_attachment', 'assignee', 'assignees', 'assignee_blank', 'rating', *HEADER_BLANK_FIELDS.values(),
                      *(field for fields in HEADER_DATE_FILTERS.values() for field in fields))
LEDGER_FILTER_FIELDS = ('q', 'number', 'department', 'inventor', 'type', 'status', 'year', 'folder', 'group_value', *HEADER_ONLY_FIELDS)
LEDGER_VIEW_FIELDS = (*LEDGER_FILTER_FIELDS, 'branch', 'sort', 'order', 'group', 'management', 'page_size', 'page', 'display', 'reading_starred')
CUSTOM_FILTER_FIELD = re.compile(r'filter_custom_[0-9]+')
LEDGER_PAGE_SIZES = ('25', '50', '100', 'all')
SHARED_CASE_ACTIONS = frozenset(('/save', '/ledger/save', '/stage', '/disclosure/save', '/memo/save', '/comparison',
                                 '/upload', '/attachment/final', '/deadline', '/toggle'))
WORKSPACE_ACTIONS = frozenset(('/folders/create', '/folders/rename', '/folders/delete', '/folders/reorder', '/folders/organize',
                               '/folders/choose', '/folders/transfer',
                               '/ledger/columns', '/ledger/columns/create', '/ledger/page-size', '/ledger/sort',
                               '/ledger/groups/save', '/ledger/groups/delete',
                               '/folders/remove/confirm', '/folders/remove',
                               '/folders/attachment/remove', '/folders/attachment/restore',
                               '/export/selected', '/export/selected-with-files',
                               '/cases/batch-edit', '/cases/batch-edit/apply')) | SHARED_CASE_ACTIONS
CASE_GROUPS = {'year': '申请年份', 'inventor': '发明人', 'department': '部门'}
FILTER_LABELS = {'q': '关键字', 'number': '案号', **CASE_GROUPS, 'type': '专利类型', 'status': '当前进度',
                 'name': '案件名称', 'missing_attachment': '缺少附件', 'assignee': '处理人', 'assignees': '处理人', 'filed_from': '立案日起', 'filed_to': '立案日止',
                 'application_from': '申请日起', 'application_to': '申请日止', 'rating': '评级',
                 'assignee_blank': '处理人', 'filed_blank': '立案日', 'application_blank': '申请日',
                 'group_value': '分组筛选'}
STATUS_STYLE = dict(zip(PROGRESS_OPTIONS, ('wait', 'disclosure', 'claims', 'description', 'submitted', 'paused')))


def person_names(value):
    return {name.strip() for name in re.split(r'[、,，;；\n]+', value or '') if name.strip()}


def filter_values(value):
    return (value,) if isinstance(value, str) and value else value or ()


def canonical_department(value):
    value = value or ''
    normalized = unicodedata.normalize('NFKC', value).strip().upper()
    return LITHO_DEPARTMENT if re.fullmatch(r'临港\s*[-‐‑‒–—−]\s*LITHO', normalized) else value


def department_filters(values):
    return tuple(dict.fromkeys(canonical_department(value) for value in values if value))


def rating_filters(values):
    return tuple(dict.fromkeys(BLANK_FILTER if value == UNRATED else value for value in values if value))


def assignee_filters(view):
    if view.get('assignee_blank') == '1':
        return (BLANK_FILTER,)
    return filter_values(view.get('assignees'))


def ledger_groups(db):
    return {row['id']: row for row in db.execute('SELECT * FROM ledger_groups WHERE deleted=0 ORDER BY rowid')}


def group_values(case, field_name, custom_values):
    if field_name == 'inventors':
        return person_names(case['inventors'])
    if field_name == 'year':
        return ((case['application_date'] or '')[:4],)
    if field_name == 'department':
        return (canonical_department(case['department']),)
    if field_name == 'progress':
        return (progress(case),)
    if field_name.startswith('custom_'):
        return (custom_values.get(case['id'], ''),)
    return (case[field_name],)


def custom_group_values(db, field_name):
    if not field_name.startswith('custom_'):
        return {}
    return dict(db.execute('SELECT case_id, value FROM ledger_custom_values WHERE column_id=?', (field_name[7:],)).fetchall())


FOLDER_SUBTREE = '''
    WITH RECURSIVE subtree(id) AS (
        SELECT id FROM folders WHERE id=?1
        UNION ALL SELECT f.id FROM folders f JOIN subtree s ON f.parent_id=s.id
    )
'''


def visible_case_attachments(db, folder_id):
    return {tuple(row) for row in db.execute('''
        SELECT DISTINCT a.case_id, a.category FROM attachments a
        LEFT JOIN folder_hidden_attachments h ON h.folder_id=? AND h.attachment_id=a.id
        WHERE a.category IN (?, ?) AND h.attachment_id IS NULL
    ''', (folder_id, *ATTACHMENT_FILTER_LABELS))}


def ledger_cases(db, query):
    folder = query.get('folder')
    if folder:
        rows = db.execute(FOLDER_SUBTREE + """
            SELECT c.* FROM cases c WHERE c.deleted_at='' AND c.id IN (
                SELECT m.case_id FROM folder_cases m JOIN subtree s ON s.id=m.folder_id
            ) ORDER BY c.id DESC""", (folder,))
    elif query.get('management') == '1':
        rows = db.execute("SELECT c.* FROM cases c WHERE c.deleted_at='' AND EXISTS (SELECT 1 FROM folder_cases m WHERE m.case_id=c.id) ORDER BY c.id DESC")
    else:
        rows = db.execute("SELECT * FROM cases WHERE deleted_at='' ORDER BY id DESC")
    keyword = query.get('q', '').casefold()
    departments = set(filter_values(query.get('department')))
    blank_fields = {key for key, flag in HEADER_BLANK_FIELDS.items() if query.get(flag) == '1'}
    text_filters = [(key, query[key].casefold()) for key in LEDGER_TEXT_FILTERS
                    if query.get(key) and (key != 'assignee' or query.get('assignee_blank') != '1')]
    date_filters = [(key, query.get(start, ''), query.get(end, ''))
                    for key, (start, end) in HEADER_DATE_FILTERS.items()
                    if key not in blank_fields and (query.get(start) or query.get(end))]
    inventors = set(filter_values(query.get('inventor')))
    assignees = set(assignee_filters(query))
    ratings = set(rating_filters(filter_values(query.get('rating'))))
    statuses = set(filter_values(query.get('status')))
    years = set(filter_values(query.get('year')))
    missing = set(filter_values(query.get('missing_attachment'))) & ATTACHMENT_FILTER_LABELS.keys()
    uploaded = visible_case_attachments(db, folder or 0) if missing else set()
    custom_filters = [(custom_group_values(db, key), set(filter_values(query['filter_'+key])))
                      for key in custom_ledger_columns(db) if query.get('filter_'+key)]
    group_value = query.get('group_value')
    group = ledger_groups(db).get(query.get('group')) if group_value else None
    if group_value and not group:
        return []
    group_field = group['field'] if group else ''
    grouped_values = custom_group_values(db, group_field)
    search_fields = ('number', 'name', 'application_number', 'inventors', 'department', 'assignee')
    return [c for c in rows if
            (not keyword or any(keyword in (c[k] or '').casefold() for k in search_fields))
            and (not group_value or group_value in group_values(c, group_field, grouped_values))
            and all(not (c[key] or '').strip() for key in blank_fields)
            and all(value in (display_number(c[key]) if key == 'number' else (c[key] or '')).casefold()
                    for key, value in text_filters)
            and all(c[key] and start <= c[key] and (not end or c[key] <= end)
                    for key, start, end in date_filters)
            and (not departments or canonical_department(c['department']) in departments
                 or (BLANK_FILTER in departments and not (c['department'] or '').strip()))
            and (not inventors or (person_names(c['inventors']) or {BLANK_FILTER}) & inventors)
            and (not assignees or (person_names(c['assignee']) or {BLANK_FILTER}) & assignees)
            and (not query.get('type') or c['type'] == query['type'])
            and (not statuses or progress(c) in statuses)
            and (not ratings or ((c['rating'] or '').strip() or BLANK_FILTER) in ratings)
            and (not missing or any((c['id'], category) not in uploaded for category in missing))
            and all(('='+values[c['id']] if values.get(c['id'], '').strip() else BLANK_FILTER) in selected
                    for values, selected in custom_filters)
            and (not years or ((c['application_date'] or '')[:4] or BLANK_FILTER) in years)]


def final_application_files(db, folder_id):
    rows = db.execute('''WITH final_files AS (
            SELECT a.case_id, COALESCE(p.attachment_id, MAX(a.id)) AS attachment_id
            FROM attachments a LEFT JOIN final_application_files p ON p.case_id=a.case_id
            WHERE a.category=? GROUP BY a.case_id
        )
        SELECT f.case_id, f.attachment_id FROM final_files f
        LEFT JOIN folder_hidden_attachments h ON h.folder_id=? AND h.attachment_id=f.attachment_id
        WHERE h.attachment_id IS NULL''', ('申请文件', folder_id))
    return {row['case_id']: row['attachment_id'] for row in rows}


def hidden_fields(fields):
    return ''.join(f'<input type="hidden" name="{esc(key)}" value="{esc(value)}">'
                   for key, values in fields.items()
                   for value in (values if isinstance(values, (list, tuple)) else (values,)))


def ledger_context(view):
    return hidden_fields({'view_'+key: value for key, value in view.items()})


def submitted_view(fields):
    view = {key: fields['view_'+key] for key in (*LEDGER_VIEW_FIELDS, 'edit') if 'view_'+key in fields}
    view.update({name[5:]: value for name, value in fields.items()
                 if name.startswith('view_') and CUSTOM_FILTER_FIELD.fullmatch(name[5:])})
    return view


def case_view(fields):
    return {key: fields[key] for key in ('folder', 'management', 'branch') if fields.get(key)}


def is_workspace(view):
    return bool(view.get('folder')) or view.get('management') == '1'


def case_url(cid, view, anchor=''):
    return '/case?'+urlencode({'id':cid, **case_view(view)})+anchor


def attachment_url(attachment_id, view):
    return '/attachment?'+urlencode({'id': attachment_id, **case_view(view)})


def export_application_name(case_name, original_name, version):
    suffix = Path(original_name).suffix
    if not re.fullmatch(r'\.[A-Za-z0-9]{1,15}', suffix):
        suffix = ''
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', case_name).rstrip(' .')
    stem = stem.encode('utf-16-le')[:192].decode('utf-16-le', errors='ignore').rstrip(' .') or '案件'
    version_label = f'（版本 {version}）' if version > 1 else ''
    filename = stem + version_label + suffix
    reserved = filename.split('.', 1)[0].rstrip().upper()
    if re.fullmatch(r'CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]', reserved):
        filename = '_' + filename
    return filename


def workspace_membership(db, cid, view):
    if not view.get('folder'):
        if view.get('management') == '1' and not db.execute(
                'SELECT 1 FROM folder_cases WHERE case_id=?', (cid,)).fetchone():
            raise ValueError('案件尚未加入工作空间')
        return None
    folder_id = int(view['folder'])
    folder = db.execute(FOLDER_SUBTREE + '''
        SELECT f.*, EXISTS (SELECT 1 FROM folder_cases WHERE folder_id=f.id AND case_id=?2) AS direct_member
        FROM folders f WHERE f.id=?1 AND EXISTS (
            SELECT 1 FROM folder_cases m JOIN subtree s ON s.id=m.folder_id WHERE m.case_id=?2
        )''', (folder_id, cid)).fetchone()
    if not folder:
        raise ValueError('案件已不在此工作空间文件夹')
    return folder


def require_main_ledger(view):
    if is_workspace(view):
        raise ValueError('整案删除只能在案件总览操作。工作空间文件夹中可以移出案件。')


def ledger_selection(case, index, selectable):
    checkbox = ''
    if selectable:
        checkbox = (f'<input type="checkbox" class="case-checkbox" form="case-selection" name="case_ids" '
                    f'value="{case["id"]}" aria-label="选择第 {index} 行：{esc(case["name"])}">')
    return f'<td class="ledger-pick">{checkbox}</td><td class="ledger-index">{index}</td>'


def selected_cases(db, submitted_ids):
    ids = list(dict.fromkeys(int(value) for value in submitted_ids))
    if not ids:
        raise ValueError('请先勾选案件')
    if any(cid <= 0 or cid >= 2**63 for cid in ids):
        raise ValueError('案件编号无效，请重新勾选')
    cases = []
    for cid in ids:
        case = db.execute("SELECT * FROM cases WHERE id=? AND deleted_at=''", (cid,)).fetchone()
        if not case:
            raise ValueError('有案件已不存在或已移入回收站，请重新筛选并勾选')
        cases.append(case)
    return cases


def selected_ledger_cases(db, view, submitted_ids):
    cases = selected_cases(db, submitted_ids)
    eligible = {case['id'] for case in ledger_cases(db, view)}
    if any(case['id'] not in eligible for case in cases):
        raise ValueError('筛选范围已变化，请返回列表重新勾选案件')
    return cases


BATCH_CASE_FIELDS = {'rating': '评级', 'department': '部门', 'assignee': '处理人',
                     'custom_progress': '当前进度', 'type': '专利类型', 'inventors': '发明人',
                     'filed_date': '立案日', 'application_date': '申请日', 'received_date': '交底书接收日',
                     'search_date': '检索完成日', 'claims_date': '权利要求书完成日', 'description_date': '说明书完成日'}
BATCH_CASE_OPTIONS = {'rating': (*RATINGS, BLANK_FILTER), 'custom_progress': PROGRESS_OPTIONS, 'type': TYPES}


def batch_case_form(cases, view, columns, options):
    keys = tuple(columns)
    inputs = []
    for key, label in columns.items():
        label = esc(label)
        if key in options:
            control = '<label>新'+label+select(
                key, ('', *options[key]), empty_label='请选择', labels={BLANK_FILTER: '清空'})+'</label>'
        else:
            control = field(key, '新'+label+'（留空则清空）', kind='date' if key.endswith('_date') else 'text')
        visibility = '' if key == keys[0] else ' hidden'
        inputs.append(f'<div data-batch-value="{key}"{visibility}>{control}</div>')
    items = ''.join(f'<li>{esc(display_number(case["number"]))} · {esc(case["name"])}</li>' for case in cases)
    ids = hidden_fields({'case_ids': [case['id'] for case in cases]})
    sync_notice = '<p>保存后会同步到案件总览及包含这些案件的其他工作空间文件夹。</p>' if is_workspace(view) else ''
    return (f'<section><p>将以下 {len(cases)} 件案件的同一栏目改为指定值。</p>{sync_notice}<ul>{items}</ul>'
            '<form id="case-batch-edit" method="post" action="/cases/batch-edit/apply">'
            +ledger_context(view)+ids+'<label>要修改的栏目'
            +select('batch_field', keys, keys[0], labels=columns)+'</label>'+''.join(inputs)
            +f'<a href="{esc(ledger_url(view))}">取消</a><button>确认修改 {len(cases)} 件</button></form></section>'
            """<script>
            const batchForm = document.getElementById('case-batch-edit');
            const batchField = batchForm.elements.batch_field;
            function syncBatchField() {
                for (const group of batchForm.querySelectorAll('[data-batch-value]')) {
                    group.hidden = group.dataset.batchValue !== batchField.value;
                    group.querySelector('input, select').disabled = group.hidden;
                }
            }
            batchField.addEventListener('change', syncBatchField);
            syncBatchField();
            </script>""")


def workspace_removal(db, view, submitted_ids):
    if not is_workspace(view):
        raise ValueError('请从工作空间选择要移出的案件')
    folder = None
    if view.get('folder'):
        folder = db.execute('SELECT id,name FROM folders WHERE id=?', (int(view['folder']),)).fetchone()
        if not folder:
            raise ValueError('工作空间文件夹不存在')
    cases = selected_cases(db, submitted_ids)
    members = {case['id'] for case in ledger_cases(db, case_view(view))}
    if any(case['id'] not in members for case in cases):
        raise ValueError('有案件已不在当前工作空间范围，请返回列表重新勾选')
    return folder, cases


def confirm_case_selection(cases, view, folder=None, *, render):
    items = ''.join(f'<li>{esc(display_number(case["number"]))} · {esc(case["name"])}</li>' for case in cases)
    ids = ''.join(f'<input type="hidden" name="case_ids" value="{case["id"]}">' for case in cases)
    back = esc(ledger_url(view))
    count = len(cases)
    if folder:
        title = '移出文件夹'
        question = f'将以下 {count} 件案件从“{esc(folder["name"])}”移出？'
        effect = '会同时移出该文件夹及其子文件夹中的所选案件。案件总览的数据会保留。'
        action, button, style = '/folders/remove', f'确认移出 {count} 件案件', 'button-secondary'
    elif is_workspace(view):
        title = '移出工作空间'
        question = f'将以下 {count} 件案件从工作空间的所有文件夹移出？'
        effect = '这些案件及其附件仍可在案件总览查看。'
        action, button, style = '/folders/remove', f'确认移出 {count} 件案件', 'button-secondary'
    else:
        title = '删除所选案件'
        question = f'将以下 {count} 件案件移到回收站？'
        effect = '案件会从案件总览和所有文件夹中移除。可在回收站恢复。'
        action, button, style = '/cases/delete', f'确认删除 {count} 件案件', 'button-danger'
    body = (f'<section><p>{question}</p><ul>{items}</ul><p>{effect}</p>'
            f'<form action="{action}" method="post">'+ledger_context(view)+ids+
            f'<a href="{back}">取消</a><button class="{style}">{button}</button></form></section>')
    return render(title, body, active_nav='workspace' if is_workspace(view) else 'ledger')


def trash_cases(db, cases):
    deleted_at = now()
    for cid in cases:
        db.execute('UPDATE cases SET deleted_at=? WHERE id=?', (deleted_at, cid))
        record(db, cid, '案件移入回收站')


FOLDER_ORDER = 'ORDER BY sort_index IS NULL, sort_index, name, id'


def workspace_folders(db):
    return db.execute('''WITH RECURSIVE tree(root, id) AS (
        SELECT id, id FROM folders
        UNION ALL SELECT t.root, f.id FROM folders f JOIN tree t ON f.parent_id=t.id
    ), totals AS (
        SELECT t.root, COUNT(DISTINCT m.case_id) AS case_count FROM tree t
        JOIN folder_cases m ON m.folder_id=t.id JOIN cases c ON c.id=m.case_id
        WHERE c.deleted_at='' GROUP BY t.root
    ) SELECT f.*, COALESCE(t.case_count, 0) AS case_count FROM folders f
    LEFT JOIN totals t ON t.root=f.id
    ORDER BY f.sort_index IS NULL, f.sort_index, f.name, f.id''').fetchall()


def folder_navigation(folders, active, view):
    branch = int(view.get('branch') or 0)
    by_parent = {}
    for folder in folders:
        by_parent.setdefault(folder['parent_id'], []).append(folder)
    first = {siblings[0]['id'] for siblings in by_parent.values()}
    last = {siblings[-1]['id'] for siblings in by_parent.values()}
    links = [] if branch else [({'id': 0, 'name': '空间内全部案件', 'parent_id': None, 'case_count': 0}, 0)]
    roots = [folder for folder in folders if folder['id'] == branch] if branch else by_parent.get(None, [])
    pending = [(folder, 0) for folder in reversed(roots)]
    while pending:
        folder, depth = pending.pop()
        links.append((folder, depth))
        pending.extend((child, depth+1) for child in reversed(by_parent.get(folder['id'], [])))
    items = []
    for folder, depth in links:
        folder_id, name = folder['id'], folder['name']
        href = ledger_url({'management': '1'}, folder=folder_id, branch=branch)
        current = ' aria-current="page"' if folder_id == active else ''
        rename_hint = (f' title="双击修改名称，长按拖动文件夹" aria-keyshortcuts="F2" aria-expanded="false" '
                       f'aria-controls="folder-rename-{folder_id}"') if folder_id else ''
        actions = ''
        tree_control = '<span class="folder-leaf" aria-hidden="true"></span>'
        if folder_id:
            if folder_id in by_parent:
                tree_control = (f'<button class="folder-branch-toggle" type="button" hidden aria-expanded="true" '
                                f'aria-label="收起子文件夹 {esc(name)}"><span aria-hidden="true">▾</span></button>')
            controls = []
            for step, text, disabled in (('up', '上移', folder_id in first), ('down', '下移', folder_id in last)):
                hint = f'{text}文件夹 {esc(name)}'
                controls.append(f'<button form="folder-order-form" name="folder_step" value="{folder_id}:{step}" '
                                f'aria-label="{hint}"{" disabled" if disabled else ""}>{text}</button>')
            actions = ('<details class="folder-actions"><summary '
                       f'aria-label="{esc(name)}的操作" title="文件夹操作"><span aria-hidden="true">▾</span></summary>'
                       '<div class="folder-action-menu">'
                       f'<a class="folder-menu-edit" href="/folders/rename?folder_id={folder_id}">编辑</a>'
                       f'<a href="/folders/create-child?folder_id={folder_id}">新建子文件夹</a>'
                       f'<a href="/folders/organize?folder_id={folder_id}&amp;action=move">移动</a>'
                       f'<a href="/folders/organize?folder_id={folder_id}&amp;action=copy">复制</a>'
                       +''.join(controls)+f'<a class="folder-delete" href="/folders/delete?folder_id={folder_id}">删除</a>'
                       '</div></details>'+folder_rename_form(folder_id, name, inline=True, branch=branch))
        indent = f' style="--folder-indent:{min(depth, 6)*12}px"' if depth else ''
        count = (f' data-count="{folder["case_count"]}" aria-label="{esc(name)}，{folder["case_count"]} 件案件"'
                 if folder_id else '')
        count_text = f'<span class="folder-count" aria-hidden="true">（{folder["case_count"]} 件）</span>' if folder_id else ''
        parent = 0 if folder_id == branch else folder['parent_id'] or 0
        items.append(f'<li class="folder-entry" data-folder="{folder_id}" data-parent="{parent}"{indent}>{tree_control}'
                     f'<a class="folder-name" href="{href}"{current}{rename_hint}{count}>'
                     f'<span class="folder-label">{esc(name)}</span>{count_text}</a>{actions}</li>')
    create_label = '新建子文件夹' if branch else '新建文件夹'
    create_context = hidden_fields({'parent_id': branch, 'view_branch': branch}) if branch else ''
    return ('<section class="folder-navigation" aria-labelledby="folder-navigation-title">'
            '<div class="folder-search" hidden><input type="search" aria-label="搜索文件夹" placeholder="输入文件夹名称" '
            'autocomplete="off" aria-controls="workspace-folder-tree"></div>'
            '<div class="folder-navigation-heading"><h2 id="folder-navigation-title">案件文件夹</h2>'
            f'<details class="folder-create"><summary class="button button-secondary" aria-label="{create_label}" title="{create_label}">＋</summary>'
            f'<form action="/folders/create" method="post">{create_context}'
            '<label>文件夹名称<input name="folder_name" maxlength="80" required></label><button>创建文件夹</button></form></details></div>'
            '<p class="folder-search-empty muted" role="status" hidden>没有找到匹配的文件夹。</p>'
            +'<nav id="workspace-folder-tree" aria-label="案件文件夹"><ul>'+''.join(items)+'</ul></nav>'
            +'<form id="folder-order-form" action="/folders/reorder" method="post" hidden>'
            +ledger_context(view)+hidden_fields({'drag_source': '', 'drag_target': '', 'drop_position': ''})
            +'</form></section>')


def sidebar_menu(new_url):
    return f'<div class="sidebar-create"><a class="button" href="{esc(new_url)}">新建立案</a></div>'


def validate_folder_name(db, name, parent_id=None, folder_id=0):
    if not 1 <= len(name) <= 80:
        raise ValueError('请输入新文件夹名称（最多 80 字）')
    if db.execute('SELECT 1 FROM folders WHERE name=? AND parent_id IS ? AND id<>?',
                  (name, parent_id, folder_id)).fetchone():
        raise ValueError('目标位置已有同名文件夹，请换一个名称或选择其他位置')


def create_folder(db, name, parent_id=None):
    validate_folder_name(db, name, parent_id)
    if parent_id and not db.execute('SELECT 1 FROM folders WHERE id=?', (parent_id,)).fetchone():
        raise ValueError('父文件夹不存在')
    return db.execute('''INSERT INTO folders(name,parent_id,sort_index)
                         SELECT ?, ?, MAX(sort_index)+1 FROM folders WHERE parent_id IS ?''',
                      (name, parent_id, parent_id)).lastrowid


def move_folder_in_order(db, folder_id, step):
    folder = db.execute('SELECT parent_id FROM folders WHERE id=?', (folder_id,)).fetchone()
    if not folder:
        raise ValueError('案件文件夹不存在')
    siblings = [row['id'] for row in db.execute(f'SELECT id FROM folders WHERE parent_id IS ? {FOLDER_ORDER}',
                                                (folder['parent_id'],))]
    index = siblings.index(folder_id)
    neighbor = index + step
    if 0 <= neighbor < len(siblings):
        siblings[index], siblings[neighbor] = siblings[neighbor], siblings[index]
        db.executemany('UPDATE folders SET sort_index=? WHERE id=?', enumerate(siblings))


def place_folder(db, source_id, target_id, position):
    if position not in ('before', 'after', 'inside') or target_id in {source_id, *folder_descendants(db, source_id)}:
        raise ValueError('不能把文件夹移到自身或其下级')
    source = db.execute('SELECT name,parent_id FROM folders WHERE id=?', (source_id,)).fetchone()
    target = db.execute('SELECT parent_id FROM folders WHERE id=?', (target_id,)).fetchone()
    if not source or not target:
        raise ValueError('源文件夹或目标文件夹已不存在')
    if position == 'inside':
        organize_folder(db, source_id, target_id, 'move')
        return
    parent = target['parent_id']
    if parent != source['parent_id']:
        validate_folder_name(db, source['name'], parent, source_id)
        db.execute('UPDATE folders SET parent_id=? WHERE id=?', (parent, source_id))
    siblings = [row['id'] for row in db.execute(
        f'SELECT id FROM folders WHERE parent_id IS ? AND id<>? {FOLDER_ORDER}', (parent, source_id))]
    siblings.insert(siblings.index(target_id) + (position == 'after'), source_id)
    db.executemany('UPDATE folders SET sort_index=? WHERE id=?', enumerate(siblings))


def folder_descendants(db, folder_id):
    return tuple(row[0] for row in db.execute('''
        WITH RECURSIVE descendants(id) AS (
            SELECT id FROM folders WHERE parent_id=?
            UNION ALL SELECT f.id FROM folders f JOIN descendants d ON f.parent_id=d.id
        ) SELECT id FROM descendants ORDER BY id''', (folder_id,)))


def folder_paths(folders):
    by_id = {row['id']: row for row in folders}
    paths = {}
    for folder in folders:
        parts = []
        current = folder
        while current:
            parts.append(current['name'])
            current = by_id.get(current['parent_id'])
        paths[folder['id']] = ' / '.join(reversed(parts))
    return paths


def workspace_folder_url(layout='list', folder_id=None):
    query = urlencode({key: value for key, value in
                       {'layout': layout if layout == 'cards' else '', 'folder': folder_id}.items() if value})
    return '/workspace/folders'+('?' + query if query else '')


def workspace_view_switch(layout, folder_id=None):
    choices = (
        ('list', '文件夹列表', workspace_folder_url('list', folder_id)),
        ('cards', '文件夹卡片', workspace_folder_url('cards', folder_id)),
        ('cases', '案件列表', '/workspace'),
    )
    links = []
    for key, label, url in choices:
        current = ' aria-current="page"' if key == layout else ''
        links.append(f'<a href="{esc(url)}"{current}>{label}</a>')
    return '<nav class="workspace-view-switch" aria-label="工作空间视图">'+''.join(links)+'</nav>'


def workspace_folder_page(folders, layout, folder_id):
    by_id = {row['id']: row for row in folders}
    folder = by_id.get(folder_id)
    if folder_id and not folder:
        raise LookupError('案件文件夹不存在')
    children = {}
    for row in folders:
        children.setdefault(row['parent_id'], []).append(row)
    breadcrumbs = []
    current = folder
    while current:
        breadcrumbs.append(f'<a href="{esc(workspace_folder_url(layout, current["id"]))}">{esc(current["name"])}</a>')
        current = by_id.get(current['parent_id'])
    breadcrumbs.append(f'<a href="{esc(workspace_folder_url(layout))}">全部文件夹</a>')
    path = ('<nav class="workspace-folder-path" aria-label="当前目录">'+' / '.join(reversed(breadcrumbs))+'</nav>'
            if folder else '')
    items = []
    for row in children.get(folder_id, []):
        cid = row['id']
        child_count = len(children.get(cid, []))
        target = ledger_url({'management': '1'}, folder=cid, branch=cid)
        name = (f'<a class="workspace-folder-name" href="{esc(target)}">'
                f'<span aria-hidden="true"></span>{esc(row["name"])}</a>')
        count = row['case_count']
        action = f'<a href="{esc(target)}" aria-label="查看{esc(row["name"])}的案件">查看案件</a>'
        if layout == 'cards':
            items.append(f'<li class="workspace-folder-card">{name}<p>{child_count} 个子文件夹 · {count} 件案件</p>{action}</li>')
        else:
            items.append(f'<tr><th scope="row">{name}</th><td>{child_count}</td><td>{count}</td><td>{action}</td></tr>')
    if not items:
        content = ('<p class="muted">此处暂无子文件夹。</p>' if folder else
                   '<p class="muted">此处暂无文件夹。可切换到案件列表创建文件夹。</p>')
    elif layout == 'cards':
        content = '<ul class="workspace-folder-cards">'+''.join(items)+'</ul>'
    else:
        content = ('<div class="scroll"><table class="workspace-folder-table"><thead><tr>'
                   '<th scope="col">名称</th><th scope="col">子文件夹</th><th scope="col">案件数</th>'
                   '<th scope="col">操作</th></tr></thead><tbody>'+''.join(items)+'</tbody></table></div>')
    return ('<section class="workspace-folder-overview"><div class="workspace-folder-toolbar">'
            +workspace_view_switch(layout, folder_id)+path+'</div>'+content+'</section>')


def folder_organize_page(db, folder, action):
    title = '移动文件夹' if action == 'move' else '复制文件夹'
    blocked = {folder['id'], *folder_descendants(db, folder['id'])}
    destinations = ['<option value="0">工作空间根目录</option>']
    paths = folder_paths(db.execute(f'SELECT id,name,parent_id FROM folders {FOLDER_ORDER}').fetchall())
    for folder_id, path in paths.items():
        if folder_id not in blocked:
            destinations.append(f'<option value="{folder_id}">{esc(path)}</option>')
    detail = '子文件夹和其中的案件会一起移动。' if action == 'move' else '会复制子文件夹结构，并保留对原案件的引用。'
    body = (f'<section><p>来源 · {esc(paths[folder["id"]])}</p><p>{detail}</p><form action="/folders/organize" method="post">'
            f'<input type="hidden" name="folder_id" value="{folder["id"]}">'
            f'<input type="hidden" name="action" value="{action}">'
            '<label>目标位置<select name="destination">'+''.join(destinations)+'</select></label>'
            f'<a href="/workspace?folder={folder["id"]}">取消</a><button>确认{title}</button></form></section>')
    return title, body


def organize_folder(db, folder_id, parent_id, action):
    source = db.execute('SELECT * FROM folders WHERE id=?', (folder_id,)).fetchone()
    if not source or (parent_id is not None and not db.execute('SELECT 1 FROM folders WHERE id=?', (parent_id,)).fetchone()):
        raise ValueError('源文件夹或目标位置不存在')
    if parent_id in {folder_id, *folder_descendants(db, folder_id)}:
        raise ValueError('请选择文件夹自身和下级文件夹以外的位置')
    if action == 'move':
        if parent_id != source['parent_id']:
            validate_folder_name(db, source['name'], parent_id, folder_id)
            siblings = [row['id'] for row in db.execute(
                f'SELECT id FROM folders WHERE parent_id IS ? {FOLDER_ORDER}', (parent_id,))]
            db.execute('UPDATE folders SET parent_id=? WHERE id=?', (parent_id, folder_id))
            db.executemany('UPDATE folders SET sort_index=? WHERE id=?', enumerate([*siblings, folder_id]))
        return folder_id
    by_parent = {}
    for row in db.execute(f'SELECT * FROM folders {FOLDER_ORDER}'):
        by_parent.setdefault(row['parent_id'], []).append(row)
    names = {parent: {row['name'] for row in siblings} for parent, siblings in by_parent.items()}
    pending = [(source, parent_id)]
    copied_root = None
    while pending:
        original, destination = pending.pop()
        sibling_names = names.setdefault(destination, set())
        name = original['name']
        number = 1
        while name in sibling_names:
            suffix = '（副本）' if number == 1 else f'（副本 {number}）'
            name = original['name'][:80-len(suffix)] + suffix
            number += 1
        copied = create_folder(db, name, destination)
        sibling_names.add(name)
        if copied_root is None:
            copied_root = copied
        else:
            db.execute('UPDATE folders SET sort_index=COALESCE(sort_index,0) WHERE id=?', (copied,))
        db.execute('INSERT INTO folder_cases(folder_id,case_id) SELECT ?,case_id FROM folder_cases WHERE folder_id=?',
                   (copied, original['id']))
        db.execute('''INSERT INTO folder_hidden_attachments(folder_id,case_id,attachment_id)
                      SELECT ?,case_id,attachment_id FROM folder_hidden_attachments WHERE folder_id=?''',
                   (copied, original['id']))
        pending.extend((child, copied) for child in reversed(by_parent.get(original['id'], [])))
    return copied_root


def folder_rename_form(folder_id, name, error='', *, inline=False, branch=0):
    message = f'<p class="overdue" role="alert">{esc(error)}</p>' if error else ''
    attributes = f' id="folder-rename-{folder_id}" class="folder-rename-inline" hidden' if inline else ''
    cancel = ('<button type="button" class="button-secondary">取消</button>' if inline
              else f'<a href="/workspace?folder={folder_id}">取消</a>')
    form = (f'<form method="post" action="/folders/rename"{attributes}>'
            +(hidden_fields({'view_branch': branch}) if branch else '')+
            f'<input type="hidden" name="folder_id" value="{folder_id}">'
            f'<label>文件夹名称<input name="folder_name" value="{esc(name)}" maxlength="80" required></label>'
            f'<div><button type="submit">保存名称</button> {cancel}</div></form>')
    return form if inline else f'<section>{message}{form}</section>'


def transfer_folder_picker(name, label, placeholder, options):
    return (f'<div class="transfer-folder-picker"><label for="transfer-{name}">{label}</label>'
            f'<input type="search" aria-label="查找{label}" placeholder="输入文件夹名称查找" '
            'autocomplete="off" hidden>'
            f'<select id="transfer-{name}" name="{name}">{placeholder}{options}</select>'
            '<p class="muted" role="status" hidden>没有匹配的文件夹。</p></div>')


def folder_transfer_page(folders, active, cases, view):
    paths = folder_paths(folders)
    options = ''.join(f'<option value="{folder_id}">{esc(path)}</option>'
                      for folder_id, path in paths.items() if folder_id != active)
    parents = ''.join(f'<option value="{folder_id}">{esc(path)}</option>' for folder_id, path in paths.items())
    move = '<button class="button-secondary" name="action" value="move">移到文件夹</button>' if active else ''
    existing = transfer_folder_picker('destination', '目标文件夹', '<option value="">新建文件夹</option>', options) if options else ''
    parent_picker = transfer_folder_picker('folder_parent_id', '新建于',
                                           '<option value="0">工作空间根目录</option>', parents)
    items = ''.join(f'<li>{esc(display_number(case["number"]))} · {esc(case["name"])}</li>' for case in cases)
    ids = ''.join(f'<input type="hidden" name="case_ids" value="{case["id"]}">' for case in cases)
    hint = '也可直接创建一个文件夹。' if options else '还没有可选的目标文件夹，请输入新文件夹名称。'
    back = esc(ledger_url(view))
    source = (f'<p>来源 · {esc(paths[active])}</p>'
              '<p class="muted">选择移动时，所选案件会从来源分支移出并加入目标文件夹。跨分支移动也会清理来源上级的重复归档。</p>'
              if active in paths else '')
    return (f'<section class="folder-destination"><p>已选 <strong>{len(cases)}</strong> 件案件。{hint}</p>{source}'
            f'<details><summary>查看所选案件</summary><ul>{items}</ul></details>'
            '<form action="/folders/transfer" method="post">'+ledger_context(view)+ids+
            '<div class="folder-transfer-fields">'+existing+parent_picker+
            '<label>新文件夹名称<input name="folder_name" maxlength="80"></label></div>'
            '<button name="action" value="copy">确认保存</button>'+move+f'<a href="{back}">取消</a></form></section>'
            '''<script>
            for (const picker of document.querySelectorAll('.transfer-folder-picker')) {
                const search = picker.querySelector('input');
                const select = picker.querySelector('select');
                const empty = picker.querySelector('[role="status"]');
                const [placeholder, ...options] = Array.from(select.options);
                if (!options.length) continue;
                const normalized = text => text.normalize('NFKC').toLowerCase();
                const names = options.map(option => normalized(option.textContent));
                search.hidden = false;
                search.addEventListener('input', () => {
                    const chosen = select.value;
                    const words = normalized(search.value).trim().split(/\\s+/).filter(Boolean);
                    const matches = new Set(options.filter((_, i) => words.every(word => names[i].includes(word))));
                    const visible = options.filter(option => option.value === chosen || matches.has(option));
                    select.replaceChildren(placeholder, ...visible);
                    select.value = chosen;
                    if (words.length && visible.length) select.size = Math.min(7, visible.length + 1);
                    else select.removeAttribute('size');
                    empty.hidden = matches.size > 0;
                });
                search.addEventListener('keydown', event => {
                    if (event.key === 'ArrowDown' || event.key === 'Enter') {
                        event.preventDefault();
                        select.focus();
                    }
                });
            }
            </script>''')


def ledger_url(view, **extra):
    params = {**view, **extra}
    path = '/workspace' if params.pop('management', None) == '1' else '/'
    query = urlencode({key: value for key, value in params.items() if value}, doseq=True)
    return path+'?'+query if query else path


def ledger_pager(view, size, page_number, pages):
    choices = []
    for option in LEDGER_PAGE_SIZES:
        label = '全部案件' if option == 'all' else option+' 件'
        current = ' aria-current="true"' if option == size else ''
        choices.append(f'<button name="page_size" value="{option}"{current}>{label}</button>')
    links = []
    for target, label in ((page_number - 1, '上一页'), (page_number + 1, '下一页')):
        if 1 <= target <= pages:
            url = esc(ledger_url(view, page=target if target > 1 else ''))
            links.append(f'<a href="{url}">{label}</a>')
        else:
            links.append(f'<span class="muted">{label}</span>')
    controls = f'<div class="ledger-page-links">{links[0]}<span>第 {page_number} / {pages} 页</span>{links[1]}</div>' if size != 'all' else ''
    return ('<nav class="ledger-pagination" aria-label="案件分页">'
            '<form class="ledger-page-sizes" method="post" action="/ledger/page-size"><span>每页显示</span>'
            +ledger_context({key: value for key, value in view.items() if key not in ('page', 'page_size')})
            +''.join(choices)+'</form>'+controls+'</nav>')


def ledger_columns(db):
    return [*LEDGER_COLUMNS, *((f'custom_{row["id"]}', row['name'])
                              for row in db.execute('SELECT * FROM ledger_custom_columns ORDER BY id'))]


PCT_OPTIONS = ('', '是', '否')


def is_pct_column(label):
    return ''.join(unicodedata.normalize('NFKC', label).upper().split()) == '是否PCT'


def case_custom_fields(db, case_id):
    rows = db.execute('''SELECT c.id, c.name, COALESCE(v.value, '') AS value
                        FROM ledger_custom_columns c LEFT JOIN ledger_custom_values v
                        ON v.column_id=c.id AND v.case_id=? ORDER BY c.id''', (case_id,))
    controls = []
    for row in rows:
        key = f'custom_{row["id"]}'
        label = esc(row['name'])
        if is_pct_column(row['name']):
            controls.append(f'<label>{label}'+select(key, PCT_OPTIONS, row['value'], empty_label='未填写')+'</label>')
        else:
            controls.append(field(key, label, row['value']))
    fields = ''.join(controls)
    return f'<fieldset class="case-custom-fields"><legend>自定义栏目</legend>{fields}</fieldset>' if fields else ''


def save_case_custom_values(db, case_id, fields):
    for row in db.execute('SELECT id, name FROM ledger_custom_columns'):
        column_id = row['id']
        key = f'custom_{column_id}'
        if key not in fields:
            continue
        if is_pct_column(row['name']) and fields[key] not in PCT_OPTIONS:
            raise ValueError('是否 PCT 只能选择「是」或「否」')
        save_case_custom_value(db, case_id, column_id, fields[key])


def save_case_custom_value(db, case_id, column_id, value):
    if value:
        db.execute('''INSERT INTO ledger_custom_values(case_id,column_id,value) VALUES(?,?,?)
                      ON CONFLICT(case_id,column_id) DO UPDATE SET value=excluded.value''',
                   (case_id, column_id, value))
    else:
        db.execute('DELETE FROM ledger_custom_values WHERE case_id=? AND column_id=?', (case_id, column_id))


def hidden_ledger_columns(db):
    return {row['column_key'] for row in db.execute('SELECT column_key FROM ledger_hidden_columns')}


def ledger_column_settings(db, view):
    hidden = hidden_ledger_columns(db)
    columns = ledger_columns(db)
    groups = []
    for legend, builtin in (('内置栏目', True), ('自定义栏目', False)):
        controls = ''.join(
            f'<input type="hidden" name="known_{key}" value="1"><label><input type="checkbox" name="show_{key}" value="1"'
            f'{" checked" if key not in hidden else ""}>{esc(label)}</label>'
            for key, label in columns if (not key.startswith('custom_')) == builtin)
        if controls:
            groups.append(f'<fieldset class="ledger-visibility-group"><legend>{legend}</legend>'
                          f'<div class="ledger-visibility-options">{controls}</div></fieldset>')
    context = ledger_context(view)
    back = esc(ledger_url(view))
    return (f'<div class="column-settings-layout"><section><h2>显示栏目</h2>'
            f'<form id="ledger-visibility-form" action="/ledger/columns" method="post">{context}'
            '<div class="column-settings-actions" id="ledger-visibility-actions" hidden>'
            '<button class="button-secondary" type="button" data-mode="all">全部显示</button>'
            '<button class="button-secondary" type="button" data-mode="basic">只显示案号和案件名称</button>'
            '<output aria-live="polite"></output></div>'
            +''.join(groups)+f'<div class="column-settings-actions"><button>保存显示设置</button>'
            f'<a href="{back}">取消</a></div></form></section>'
            f'<section><h2>新增文字栏目</h2><form action="/ledger/columns/create" method="post">{context}'
            '<label>栏目名称<input name="column_name" maxlength="40" required></label><button>新增栏目</button></form></section></div>'
            '''<script>
    const visibilityForm = document.getElementById('ledger-visibility-form');
    const visibilityActions = document.getElementById('ledger-visibility-actions');
    const choices = Array.from(visibilityForm.querySelectorAll('input[type=checkbox]'));
    const count = visibilityActions.querySelector('output');
    function showCount() {
        count.textContent = `已选 ${choices.filter(choice => choice.checked).length} / ${choices.length} 栏`;
    }
    visibilityActions.addEventListener('click', event => {
        const mode = event.target.dataset.mode;
        if (!mode) return;
        for (const choice of choices) {
            choice.checked = mode === 'all' || ['show_number', 'show_name'].includes(choice.name);
        }
        showCount();
    });
    visibilityForm.addEventListener('change', showCount);
    showCount();
    visibilityActions.hidden = false;
    </script>''')


IMPORT_FIELDS = {
    'number': '案号', 'name': '案件名称', 'inventors': '发明人', 'assignee': '处理人',
    'filed_date': '立案日', 'application_date': '申请日',
    **{key: label for key, label, _ in EXPORT_COLUMNS},
    'disclosure_text': '交底内容',
}


def custom_ledger_columns(db):
    return {key: label for key, label in ledger_columns(db) if key.startswith('custom_')}


def import_value_issue(values, default_type, custom_columns):
    raw_type = values.get('type', '')
    values['type'] = raw_type.removesuffix('专利') if raw_type else default_type
    if values['type'] not in TYPES:
        return '专利类型无效，跳过'
    if 'department' in values:
        values['department'] = canonical_department(values['department'])
    if 'rating' in values:
        score = unicodedata.normalize('NFKC', values['rating'])
        if score in (UNRATED, '空白'):
            score = ''
        if re.fullmatch(r'[0-5]\.0+', score):
            score = score[0]
        if score not in ('', *RATINGS):
            return '评级只能填写 0–5，跳过'
        values['rating'] = score
    if 'custom_progress' in values:
        state = values['custom_progress']
        values['custom_progress'] = LEGACY_PROGRESS_LABELS.get(state, state) if state else DEFAULT_PROGRESS
        if values['custom_progress'] not in PROGRESS_OPTIONS:
            return '当前进度不在预设选项中，跳过'
    for key, value in values.items():
        if key in IMPORT_FIELDS:
            continue
        if key not in custom_columns:
            return '自定义栏目已变更，请重新上传'
        if is_pct_column(custom_columns[key]) and value not in PCT_OPTIONS:
            return '是否 PCT 只能填写「是」或「否」，跳过'
    return ''


def classify_import(db, entries, default_type, custom_columns):
    existing = {row['number'].casefold(): row for row in
                db.execute('SELECT number,name,deleted_at FROM cases WHERE number IS NOT NULL')}
    seen = set()
    ready = []
    results = []
    for entry in entries:
        if len(entry) == 3 and isinstance(entry[1], dict):
            row_number, fields, date_error = entry
            values = dict(fields)
        else:
            # Earlier previews stored their columns positionally.
            row_number, *legacy = entry
            keys = ('number', 'name', 'inventors', 'assignee', 'filed_date', 'application_date')
            values, date_error = dict(zip(keys, legacy)), ''
        number, name = values.get('number', ''), values['name']
        key = number.casefold()
        if not name:
            message = '缺少案件名称，跳过'
        elif key in existing:
            match = existing[key]
            location = '回收站' if match['deleted_at'] else '案件总览'
            message = f'案号冲突：{location}已有「{match["number"]} · {match["name"]}」'
        elif key in seen:
            message = '案号冲突：上传表格中重复，保留首条'
        elif date_error:
            message = f'{date_error}格式或日期无效，跳过'
        else:
            message = import_value_issue(values, default_type, custom_columns)
            if not message:
                if key:
                    seen.add(key)
                ready.append((row_number, values, ''))
        results.append((row_number, values, message))
    return ready, results


def import_preview(token, results, ready_count, columns, ignored):
    headings = ''.join(f'<th>{esc(label)}</th>' for label in columns.values())
    rows = ''.join(f'<tr><td>{esc(row)}</td>'+''.join(f'<td>{esc(values.get(key, ""))}</td>' for key in columns)
                   + f'<td{(" class=overdue" if message else "")}>{esc(message or "可导入")}</td></tr>'
                   for row, values, message in results)
    ignored_notice = f'<p>已忽略无法匹配的列（其他列仍可导入）：{esc("、".join(ignored))}</p>' if ignored else ''
    confirm = ''
    if ready_count:
        confirm = ('<form method="post" action="/ledger/import/commit">'
                   f'<input type="hidden" name="import_token" value="{token}"><button>确认导入 {ready_count} 件</button></form>')
    return (f'<section><p>可导入 {ready_count} 件，需跳过 {len(results)-ready_count} 行。</p>{ignored_notice}{confirm}'
            '<a href="/ledger/import">重新上传</a>　<a href="/">返回案件总览</a>'
            f'<div class="scroll"><table><thead><tr><th>Excel 行号</th>{headings}<th>检查结果</th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div></section>')


ATTACHMENT_IMPORT_CATEGORIES = {category: category for category in CATEGORIES} | {
    '技术交底书': '交底书', '技术交底': '交底书', '权要': '权利要求书',
    '说明书': '说明书与附图', '附图': '说明书与附图', '摘要': '说明书与附图',
    '最终申请文件': '申请文件',
}
ATTACHMENT_IMPORT_SUFFIX = re.compile(
    r'(.+?)[ _-]+('+'|'.join(map(re.escape, sorted(ATTACHMENT_IMPORT_CATEGORIES, key=len, reverse=True)))+r')')


def attachment_import_fields(path, case_numbers):
    parts = path.replace('\\', '/').split('/')
    if any(part in ('', '.', '..') for part in parts):
        return None
    filename = parts[-1]
    if len(parts) >= 3 and parts[-2].strip() in ATTACHMENT_IMPORT_CATEGORIES:
        return parts[-3].strip(), ATTACHMENT_IMPORT_CATEGORIES[parts[-2].strip()], filename
    tokens = filename.split('__', 2)
    if len(tokens) == 3 and tokens[1].strip() in ATTACHMENT_IMPORT_CATEGORIES and tokens[2].strip():
        number, category, _ = (part.strip() for part in tokens)
        return number, ATTACHMENT_IMPORT_CATEGORIES[category], filename
    extension = Path(filename).suffix
    stem = filename[:-len(extension)] if extension else filename
    matched = ATTACHMENT_IMPORT_SUFFIX.fullmatch(stem)
    if matched:
        prefix, category = matched.groups()
        number = prefix.strip()
        if attachment_number_key(number) not in case_numbers:
            for separator in reversed(list(re.finditer(r'[ _-]+', prefix))):
                candidate = prefix[:separator.start()].strip()
                title = prefix[separator.end():].strip()
                if not title or ('_' not in separator[0] and title[0].isascii() and title[0].isalnum()):
                    continue
                if attachment_number_key(candidate) in case_numbers:
                    number = candidate
                    break
        return number, ATTACHMENT_IMPORT_CATEGORIES[category], filename
    return None


def attachment_number_key(value):
    return unicodedata.normalize('NFKC', value).strip().casefold()


def scan_attachment_import(db, archive):
    entries = [entry for entry in archive.infolist() if not entry.is_dir()]
    if len(entries) > 2000 or sum(entry.file_size for entry in entries) > 50 * 1024 * 1024:
        raise ValueError('每批最多 2000 个文件，解压后的文件总大小不得超过 50 MB')
    cases = {}
    for row in db.execute("SELECT id,number,name FROM cases WHERE deleted_at='' AND number IS NOT NULL AND number<>''"):
        cases.setdefault(attachment_number_key(row['number']), []).append(row)
    ready, results = [], []
    for info in entries:
        paths = [info.filename]
        if not info.flag_bits & 0x800:
            try:
                paths.append(info.filename.encode('cp437').decode('gb18030'))
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        if any(part in ('__MACOSX', '.DS_Store', 'Thumbs.db') for part in paths[0].replace('\\','/').split('/')):
            continue
        result = (paths[0], '', '', '文件路径或分类无法识别')
        for path in paths:
            fields = attachment_import_fields(path, cases)
            if not fields:
                continue
            number, category, name = fields
            matches = cases.get(attachment_number_key(number), ())
            if len(matches) != 1:
                result = (path, number, category, '案号对应多件案件' if matches else '未找到对应案号')
                continue
            case = matches[0]
            label = f'{case["number"]} · {case["name"]}'
            if info.flag_bits & 1 or (info.external_attr >> 16) & 0o170000 == 0o120000:
                result = (path, label, category, '加密文件或链接文件无法导入')
                break
            ready.append((info, case['id'], category, name))
            result = (path, label, category, '')
            break
        results.append(result)
    return ready, results


def attachment_import_preview(results, ready_count, token):
    rows = ''.join('<tr>'+''.join(f'<td>{esc(cell)}</td>' for cell in (path, case, category, status or '可导入'))+'</tr>'
                   for path, case, category, status in results)
    confirm = (f'<form action="/ledger/attachment-import/commit" method="post">'
               f'<input type="hidden" name="import_token" value="{token}"><button>确认导入 {ready_count} 个文件</button></form>'
               if ready_count else '')
    return (f'<section><p>可导入 {ready_count} 个文件，跳过 {len(results)-ready_count} 个。</p>{confirm}'
            '<a href="/ledger/attachment-import">重新上传</a><div class="scroll"><table>'
            '<thead><tr><th>ZIP 内文件</th><th>匹配案件</th><th>附件分类</th><th>检查结果</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></section>')


def attachment_import_manifest(ready):
    return [[info.filename, cid, category, name] for info, cid, category, name in ready]


def record_case_attachment(db, cid, comp, category, name, stored):
    attach_id = db.execute('''INSERT INTO attachments(case_id,comparison_id,category,name,stored,created)
                  VALUES(?,?,?,?,?,?)''', (cid, comp, category, name, stored, now())).lastrowid
    record(db, cid, '上传'+category+'：'+name)
    return attach_id


def filter_conditions(view, custom_columns):
    labels = {**FILTER_LABELS, **{'filter_'+key: label for key, label in custom_columns.items()}}
    active = [(key, label, view[key]) for key, label in labels.items() if view.get(key)]
    if not active:
        return ''
    links = []
    for key, label, value in active:
        values = filter_values(value)
        for item in values:
            remaining = tuple(choice for choice in values if choice != item)
            href = esc(ledger_url(view, **{key: remaining}))
            display = '空白' if item == BLANK_FILTER or key == 'assignee_blank' or key in HEADER_BLANK_FIELDS.values() else item
            if CUSTOM_FILTER_FIELD.fullmatch(key) and item.startswith('='):
                display = item[1:]
            links.append(f'<a href="{href}" aria-label="移除筛选 {esc(label)}：{esc(display)}">{esc(label)}：{esc(display)} <span aria-hidden="true">×</span></a>')
    reset = esc(ledger_url(view, **dict.fromkeys(labels, '')))
    return ('<nav class="filter-conditions" aria-label="已选筛选条件"><span>已选条件</span>'
            + ''.join(links)+f'<a class="clear-filters" href="{reset}">清除筛选</a></nav>')


def filter_checklist(name, label, values, selected, *, labels=BLANK_FILTER_LABELS):
    options = []
    for value in values:
        checked = ' checked' if value in selected else ''
        display = labels.get(value, value)
        options.append(f'<label><input type="checkbox" name="{name}" value="{esc(value)}"{checked}>'
                       f'<span>{esc(display)}</span></label>')
    return f'<fieldset class="department-options" aria-label="{esc(label)}">'+''.join(options)+'</fieldset>'


def searchable_filter(checklist, label, placeholder):
    return ('<div class="searchable-filter"><input type="search" data-filter-search '
            f'aria-label="快速查找{esc(label)}" placeholder="{esc(placeholder)}" autocomplete="off" hidden>'
            +checklist+f'<p class="muted" data-filter-search-empty hidden>没有匹配的{esc(label)}</p></div>')


def ledger_facets(db, view, rows, custom_columns, custom_values):
    fields = [
        ('year', '申请年份', lambda case: ((case['application_date'] or '')[:4] or BLANK_FILTER,)),
        ('type', '专利类型', lambda case: (case['type'],)),
        ('department', '部门', lambda case: (canonical_department(case['department']) or BLANK_FILTER,)),
        ('status', '当前进度', lambda case: (progress(case),)),
        ('rating', '评级', lambda case: (case['rating'] or BLANK_FILTER,)),
        ('inventor', '发明人', lambda case: person_names(case['inventors']) or (BLANK_FILTER,)),
        ('assignees', '处理人', lambda case: person_names(case['assignee']) or (BLANK_FILTER,)),
    ]
    for column, label in custom_columns.items():
        def custom_value(case, column=column):
            value = custom_values.get(case['id'], {}).get(column, '')
            return ('='+value if value.strip() else BLANK_FILTER,)
        fields.append(('filter_'+column, label, custom_value))

    parts = []
    path = '/workspace' if view.get('management') == '1' else '/'
    for field_name, label, values_for_case in fields:
        keys = (field_name, 'assignee_blank') if field_name == 'assignees' else (field_name,)
        selected = assignee_filters(view) if field_name == 'assignees' else filter_values(view.get(field_name))
        other_filters = {key: value for key, value in view.items() if key not in keys}
        candidates = ledger_cases(db, other_filters) if selected else rows
        counts = Counter(value for case in candidates for value in values_for_case(case))
        for value in selected:
            counts.setdefault(value, 0)
        if field_name == 'year':
            options = sorted(counts, key=lambda value: (value != BLANK_FILTER, value), reverse=True)
        elif field_name == 'rating':
            options = [value for value in (*reversed(RATINGS), BLANK_FILTER) if value in counts]
        else:
            options = sorted(counts, key=lambda value: (value == BLANK_FILTER, -counts[value], value.casefold()))
        maximum = max(counts.values(), default=1) or 1
        inputs = []
        kind = 'radio' if field_name == 'type' else 'checkbox'
        for value in options:
            display = '空白' if value == BLANK_FILTER else value.removeprefix('=') if field_name.startswith('filter_') else value
            checked = ' checked' if value in selected else ''
            count = counts[value]
            inputs.append(
                f'<label><input type="{kind}" name="{field_name}" value="{esc(value)}"{checked}>'
                f'<span class="facet-value">{esc(display)}</span>'
                f'<progress aria-hidden="true" value="{count}" max="{maximum}"></progress>'
                f'<span class="facet-count" aria-label="{count} 件">{count}</span></label>'
            )
        options_html = f'<fieldset class="facet-options" aria-label="{esc(label)}">'+''.join(inputs)+'</fieldset>'
        if len(options) > 18:
            options_html = searchable_filter(options_html, label, '输入关键词查找')
        clear = f'<a href="{esc(ledger_url(other_filters))}">清除此栏</a>' if selected else ''
        controls = (f'<form action="{path}" method="get">'+hidden_fields({key: value for key, value in other_filters.items()
                     if key != 'management' and value})+options_html+
                    f'<div class="facet-actions"><button>应用筛选</button>{clear}</div></form>')
        count_label = f'<span class="facet-selected">已选 {len(selected)}</span>' if selected else ''
        parts.append(f'<details class="ledger-facet" data-facet="{field_name}"><summary>{esc(label)}{count_label}</summary>'
                     +(controls if options else '<p class="muted">暂无可统计的案件。</p>')+'</details>')
    return ('<aside class="ledger-facets" aria-label="栏目统计"><div class="ledger-facet-heading"><h2>栏目统计</h2>'
            '<button type="button" class="button-secondary" id="ledger-facet-toggle" '
            'aria-controls="ledger-facet-content" aria-expanded="true" hidden>收起</button></div>'
            '<div id="ledger-facet-content">'+''.join(parts)+'</div></aside>'
            '<div class="ledger-facet-resizer" role="separator" tabindex="0" aria-orientation="vertical" '
            'aria-label="调整栏目统计栏宽度" aria-controls="ledger-facet-content" aria-valuemin="190" aria-valuemax="500" '
            'title="左右拖动调整统计栏宽度" hidden></div>')


def custom_filter_picker(key, label, values, view):
    name = 'filter_'+key
    selected = filter_values(view.get(name))
    options = {'='+value for value in values if value.strip()}
    if is_pct_column(label):
        options.update('='+value for value in PCT_OPTIONS if value)
    options.update(value for value in selected if value.startswith('='))
    labels = {BLANK_FILTER: '空白', **{value: value[1:] for value in options}}
    checklist = filter_checklist(name, label, (BLANK_FILTER, *sorted(options, key=str.casefold)), selected, labels=labels)
    if label == '技术类别':
        return searchable_filter(checklist, label, '输入类别名称查找')
    return checklist


def department_picker(departments, selected, *, collapsible=False):
    selected = filter_values(selected)
    options = (BLANK_FILTER, *sorted(set(department_filters(departments)).union(selected) - {BLANK_FILTER}))
    checklist = filter_checklist('department', '部门', options, selected)
    if not collapsible:
        return checklist
    summary = f'部门 · 已选 {len(selected)} 项' if selected else '部门 · 全部'
    return f'<details class="department-picker"><summary>{summary}</summary>{checklist}</details>'


def person_picker(field_name, label, names, selected):
    options = (BLANK_FILTER, *sorted(set(names).union(selected) - {BLANK_FILTER}))
    checklist = filter_checklist(field_name, label, options, selected)
    if field_name != 'inventor':
        return checklist
    return searchable_filter(checklist, label, '输入姓名查找')


def assignee_picker(names, view):
    text = view.get('assignee', '') if view.get('assignee_blank') != '1' else ''
    return field('assignee', '处理人包含', text)+person_picker('assignees', '处理人', names, assignee_filters(view))


def blankable_filter(key, view, years=()):
    start, end = HEADER_DATE_FILTERS[key]
    first, last = view.get(start, ''), view.get(end, '')
    if key == 'application_date':
        selected = filter_values(view.get('year'))
        options = sorted(set(years).union(year for year in selected if re.fullmatch(r'[0-9]{4}', year)), reverse=True)
        if BLANK_FILTER in selected:
            options.append(BLANK_FILTER)
        controls = ('<div>申请年份（可多选）</div>'+filter_checklist('year', '申请年份', options, selected)
                    if options else '')
    else:
        selected_year = first[:4] if first.endswith('-01-01') and last == first[:4] + '-12-31' else ''
        options = ['<option value="">自定义时间段</option>']
        for year in years:
            selected = ' selected' if year == selected_year else ''
            options.append(f'<option value="{year}"{selected}>{year} 年</option>')
        controls = '<label>快捷年份<select data-date-year>'+''.join(options)+'</select></label>'
    controls += field(start, '起始日期', first, kind='date')+field(end, '截止日期', last, kind='date')
    flag = HEADER_BLANK_FIELDS[key]
    checked = ' checked' if view.get(flag) == '1' else ''
    controls += f'<label class="column-blank-option"><input type="checkbox" name="{flag}" value="1"{checked}>空白</label>'
    return f'<div class="blankable-filter" data-filter-column="{key}">{controls}</div>'


def sidebar_extra_filters(view, date_years, assignee_names):
    sections = []
    for key, label in (('assignee', '处理人'), ('rating', '评级'), ('filed_date', '立案日'), ('application_date', '申请日')):
        if key == 'assignee':
            controls = assignee_picker(assignee_names, view)
            status = ' · 已筛选' if any(view.get(name) for name in HEADER_FILTER_FIELDS[key]) else ''
        elif key == 'rating':
            ratings = filter_values(view.get('rating'))
            controls = filter_checklist('rating', label, (*RATINGS, BLANK_FILTER), ratings)
            status = f' · 已选 {len(ratings)} 项' if ratings else ''
        else:
            controls = blankable_filter(key, view, date_years.get(key, ()))
            status = ' · 已筛选' if any(view.get(name) for name in HEADER_FILTER_FIELDS[key]) else ''
        sections.append(f'<details class="sidebar-filter-picker"><summary>{label}{status}</summary>{controls}</details>')
    return ''.join(sections)


def header_filter_fields(key):
    return ('filter_'+key,) if key.startswith('custom_') else HEADER_FILTER_FIELDS.get(key, ())


def header_filter_dialogs(view, choices, date_years, columns, custom_choices):
    dialogs = []
    path = '/workspace' if is_workspace(view) and view.get('management') == '1' else '/'
    for key, label in columns:
        fields = header_filter_fields(key)
        if not fields:
            continue
        dialog_id = f'column-filter-{key}'
        hidden = hidden_fields({name: value for name, value in view.items() if value and name not in (*fields, 'management')})
        if key == 'name':
            controls = filter_checklist('missing_attachment', '缺少附件', ATTACHMENT_FILTER_LABELS,
                                        filter_values(view.get('missing_attachment')), labels=ATTACHMENT_FILTER_LABELS)
        elif key in custom_choices:
            controls = custom_filter_picker(key, label, custom_choices[key], view)
        elif key in HEADER_BLANK_FIELDS:
            controls = blankable_filter(key, view, date_years.get(key, ()))
        elif key == 'department':
            controls = department_picker(choices['department'], view.get('department'))
        elif key == 'assignee':
            controls = assignee_picker(choices['assignees'], view)
        elif key == 'inventors':
            controls = person_picker('inventor', '发明人', choices['inventor'], filter_values(view.get('inventor')))
        elif key == 'rating':
            controls = filter_checklist('rating', '评级', (*choices['rating'], BLANK_FILTER),
                                        filter_values(view.get('rating')))
        elif key == 'progress':
            controls = filter_checklist('status', '当前进度', choices['status'], filter_values(view.get('status')))
        elif key in HEADER_SELECT_FILTERS:
            name = fields[0]
            options = choices[name]
            selected = view.get(name, '')
            controls = f'<label>{label}'+select(name, ['', *options], selected, empty_label='全部',
                                                labels=BLANK_FILTER_LABELS)+'</label>'
        else:
            name = fields[0]
            controls = field(name, f'{label}包含', view.get(name, ''))
        clear = ''
        if any(view.get(name) for name in fields):
            url = esc(ledger_url(view, **dict.fromkeys(fields, '')))
            clear = f'<a href="{url}">清除本列筛选</a>'
        pending = ''
        if key == 'number' and view.get('number') != PENDING_NUMBER:
            url = esc(ledger_url(view, number=PENDING_NUMBER))
            pending = f'<a href="{url}">只看待补录</a>'
        dialogs.append(f'<dialog id="{dialog_id}" class="column-filter-dialog" aria-labelledby="{dialog_id}-title">'
                       f'<h2 id="{dialog_id}-title">筛选{esc(label)}</h2><form method="get" action="{path}">{hidden}'
                       f'<div class="column-filter-fields">{controls}</div><div class="column-filter-actions">'
                       f'<button type="submit">应用筛选</button><button class="button-secondary" type="button" '
                       f'data-close-filter>取消</button>{pending}{clear}</div></form></dialog>')
    return ''.join(dialogs)


def progress_badge(value):
    style = STATUS_STYLE.get(value, 'wait')
    return f'<span class="status-badge status-{style}">{esc(value)}</span>'


def oa_status(row):
    if row['reply_date']:
        return '已答复'
    if row['due_date']:
        days = (dt.date.fromisoformat(row['due_date']) - dt.date.today()).days
        if days < 0:
            return '已逾期'
        if days <= 30:
            return '即将到期'
    return '待答复'


def oa_target(value):
    source, _, number = value.partition(':')
    if source not in ('oa', 'ledger') or not number.isdecimal():
        raise ValueError('请选择有效的 OA 案件')
    cid = int(number)
    if not 0 < cid < 2**63:
        raise ValueError('请选择有效的 OA 案件')
    return source, cid


def oa_url(target='', **extra):
    params = {}
    if target:
        source, cid = oa_target(target)
        params['oa_case' if source == 'oa' else 'case'] = cid
    params.update(extra)
    return '/oa?'+urlencode(params) if params else '/oa'


def oa_case_form(case=None):
    data = dict(case) if case else {}
    body = '<form action="/oa/case/save" method="post"><section><h2>OA 案件信息</h2>'
    if case:
        body += f'<input type="hidden" name="oa_case_id" value="{case["id"]}">'
    for key, label in [('number','OA 案号（选填）'), ('name','案件名称'), ('application_number','专利申请号'), ('assignee','处理人')]:
        body += field(key, label, data.get(key,''), required=key == 'name')
    body += '</section>'
    if not case:
        body += '<section class="oa-registration"><h2>首份通知</h2>'+oa_notice_fields({}, first=True)+'</section>'
    return body+'<div><button>保存 OA 案件</button> <a href="/oa">取消</a></div></form>'


def oa_notice_fields(data, first=False):
    selected = data.get('kind', '' if first else OA_TYPES[0])
    options = ('', *OA_TYPES) if first else OA_TYPES
    if selected in OA_LEGACY_TYPES:
        options = (*options, selected)
    body = '<label>通知类型'+select('kind', options, selected, empty_label='暂不登记通知')+'</label>'
    label = '通知标题（留空按类型生成）' if first else '通知标题'
    body += field('title', label, data.get('title',''), required=not first)
    for key, label in OA_DATES:
        body += field(key, label, data.get(key,''), kind='date')
    body += f'<label>备注<textarea name="notes">{esc(data.get("notes",""))}</textarea></label>'
    return body


def oa_notice_values(form, first=False):
    kind = form.get('kind', '')
    title = form.get('title', '')
    if kind not in OA_TYPES and (first or kind not in OA_LEGACY_TYPES):
        raise ValueError('请选择通知类型')
    if first:
        title = title or OA_DEFAULT_TITLES.get(kind, kind)
    if not title:
        raise ValueError('请填写通知标题')
    dates = [dt.date.fromisoformat(form[key]).isoformat() if form.get(key) else '' for key, _ in OA_DATES]
    return (kind, title, *dates, form.get('notes', ''))


def add_oa_notice(db, values, ledger_case_id=None, oa_case_id=None):
    db.execute('INSERT INTO office_actions(kind,title,received_date,due_date,reply_date,notes,case_id,oa_case_id) VALUES(?,?,?,?,?,?,?,?)',
               (*values, ledger_case_id, oa_case_id))


def oa_page(db, query):
    ledger_cases = db.execute("SELECT id,number,name FROM cases WHERE deleted_at='' ORDER BY id DESC").fetchall()
    standalone = db.execute('SELECT * FROM oa_cases ORDER BY id DESC').fetchall()
    cases = {f'{source}:{case["id"]}': case for source, rows in [('oa', standalone), ('ledger', ledger_cases)] for case in rows}
    selected = query.get('target') or ''
    if not selected and query.get('oa_case'):
        selected = 'oa:'+query['oa_case']
    elif not selected and query.get('case'):
        selected = 'ledger:'+query['case']
    if selected and selected not in cases:
        raise LookupError('案件不存在或已移到回收站')
    oa_id = int(query.get('edit') or 0)
    current = None

    def action_target(row):
        return f'oa:{row["oa_case_id"]}' if row['oa_case_id'] else f'ledger:{row["case_id"]}'

    def case_link(target):
        source, cid = oa_target(target)
        return oa_url(target) if source == 'oa' else f'/case?id={cid}'

    if oa_id:
        current = db.execute('SELECT * FROM office_actions WHERE id=?', (oa_id,)).fetchone()
        if not current or action_target(current) not in cases:
            raise LookupError('OA 记录不存在')
    state = query.get('status', '')
    kind_filter = query.get('kind', '')

    options = ''
    for source, label, collection in [('oa','OA 专用案件',standalone), ('ledger','台账关联案件',ledger_cases)]:
        if not collection:
            continue
        options += f'<optgroup label="{label}">'
        for case in collection:
            target = f'{source}:{case["id"]}'
            active = ' selected' if target == selected else ''
            options += f'<option value="{target}"{active}>{esc(display_number(case["number"])+" · "+case["name"])}</option>'
        options += '</optgroup>'

    body = '<section><div class="oa-toolbar"><h2>OA 专用案件</h2><a class="button" href="/oa/new">新建 OA 案件</a></div>'
    if standalone:
        body += '<div class="scroll"><table><thead><tr><th>OA 案号</th><th>案件名称</th><th>专利申请号</th><th>处理人</th><th>操作</th></tr></thead><tbody>'
        for case in standalone:
            target = f'oa:{case["id"]}'
            body += (f'<tr><td>{esc(display_number(case["number"]))}</td><td><a href="{oa_url(target)}">{esc(case["name"])}</a></td>'
                     f'<td>{esc(case["application_number"])}</td><td>{esc(case["assignee"])}</td>'
                     f'<td><a href="/oa/case/edit?id={case["id"]}">编辑案件</a></td></tr>')
        body += '</tbody></table></div>'
    else:
        body += '<p class="muted">暂无 OA 专用案件。</p>'
    body += '</section><section class="oa-registration"><h2>'+('编辑 OA' if current else '登记 OA')+'</h2>'
    if not cases:
        body += '<p>请先<a href="/oa/new">新建 OA 案件</a>，再登记通知。</p></section>'
    else:
        body += '<form action="/oa/save" method="post">'
        if current:
            target = action_target(current)
            case = cases[target]
            body += (f'<input type="hidden" name="oa_id" value="{oa_id}"><input type="hidden" name="target" value="{target}">'
                     f'<p>案件：<a href="{case_link(target)}">{esc(display_number(case["number"]))} · {esc(case["name"])}</a></p>')
        else:
            body += '<label>案件<select name="target" required><option value="">选择案件</option>'+options+'</select></label>'
        data = dict(current) if current else {}
        body += oa_notice_fields(data)
        body += '<div><button>保存 OA</button>'+(f'<a href="{oa_url(selected)}">取消</a>' if current else '')+'</div></form>'
        body += '<small>答复期限由你手动填写。填写实际答复日后，状态显示为已答复。</small></section>'

    rows = db.execute("SELECT * FROM office_actions ORDER BY reply_date!='', due_date='', due_date, id DESC").fetchall()
    body += '<section><h2>OA 清单</h2><form method="get" action="/oa"><label>案件<select name="target"><option value="">全部案件</option>'+options+'</select></label>'
    legacy = tuple(kind for kind in OA_LEGACY_TYPES if any(row['kind'] == kind for row in rows))
    body += '<label>通知类型'+select('kind', ('', *OA_TYPES, *legacy), kind_filter, empty_label='全部类型')+'</label>'
    body += '<label>答复状态'+select('status', ('', *OA_STATES), state, empty_label='全部状态')+'</label><button>筛选 OA</button></form>'
    body += '<div class="scroll"><table class="oa-table"><thead><tr><th>案件</th><th>通知类型</th><th>通知标题</th><th>收到日期</th><th>答复期限</th><th>实际答复日</th><th>状态</th><th>操作</th></tr></thead><tbody>'
    matched = 0
    for row in rows:
        target = action_target(row)
        if target not in cases or (selected and selected != target):
            continue
        status = oa_status(row)
        if (state and state != status) or (kind_filter and kind_filter != row['kind']):
            continue
        matched += 1
        case = cases[target]
        url = oa_url(selected, edit=row['id'])
        body += (f'<tr><td><a href="{case_link(target)}">{esc(display_number(case["number"]))} · {esc(case["name"])}</a></td>'
                 f'<td>{esc(row["kind"])}</td><td>{esc(row["title"])}</td>')
        body += ''.join(f'<td class="ledger-date">{esc(row[key]) or "—"}</td>' for key in ('received_date','due_date','reply_date'))
        body += (f'<td><span class="status-badge status-{OA_STATES[status]}">{status}</span></td><td><a href="{esc(url)}">编辑</a></td></tr>')
    if not matched:
        body += '<tr><td colspan="8" class="muted">暂无符合条件的 OA。</td></tr>'
    return body+'</tbody></table></div></section>'


def group_navigation(rows, view, groups, values):
    group = view.get('group')
    controls = []
    for key, definition in groups.items():
        active = ' aria-current="true"' if group == key else ''
        url = ledger_url(view, group='' if group == key else key, group_value='')
        controls.append(f'<a href="{esc(url)}"{active}>{esc(definition["label"])}</a>')
    settings = '/ledger/groups?'+urlencode({'view_'+key:value for key,value in view.items()}, doseq=True)
    body = ('<nav class="case-groups" aria-label="案件分组">按字段分组 '+''.join(controls)
            +f'<a href="{esc(settings)}">分组设置</a></nav>')
    if group not in groups:
        return body
    field_name = groups[group]['field']
    counts = {}
    for case in rows:
        for value in group_values(case, field_name, values):
            if value:
                counts[value] = counts.get(value, 0) + 1
    links = []
    for value in sorted(counts, reverse=field_name == 'year'):
        href = esc(ledger_url(view, group_value=value))
        current = ' aria-current="true"' if value == view.get('group_value') else ''
        links.append(f'<a href="{href}"{current}>{esc(value)}（{counts[value]}）</a>')
    if view.get('group_value'):
        links.append(f'<a href="{esc(ledger_url(view, group_value=""))}">清除本组筛选</a>')
    return body+'<div class="case-groups">'+(''.join(links) or '<span>当前结果没有可分组的值</span>')+'</div>'



def group_settings(db, view):
    context = ledger_context(view)
    sources = [('year', '申请年份'), *ledger_columns(db)]
    forms = []
    for group in (*ledger_groups(db).values(), None):
        label = group['label'] if group else ''
        selected = group['field'] if group else 'year'
        options = ''.join(f'<option value="{key}"{" selected" if key == selected else ""}>{esc(name)}</option>'
                          for key, name in sources)
        ident = f'<input type="hidden" name="group_id" value="{group["id"]}">' if group else ''
        remove = (' <button class="button-danger" formaction="/ledger/groups/delete" formnovalidate>删除分组</button>' if group else '')
        button = '保存分组' if group else '新增分组'
        forms.append(f'<section><form method="post" action="/ledger/groups/save">{context}{ident}'
                     f'<label>分组名称<input name="label" value="{esc(label)}" maxlength="40" required></label>'
                     f'<label>字段<select name="field">{options}</select></label>'
                     f'<button>{button}</button>{remove}</form></section>')
    return ''.join(forms)+f'<a href="{esc(ledger_url(view))}">返回案件列表</a>'


def ledger_editor(case, focus_key, index, columns, hidden, custom_values):
    cid = case['id']
    form = f'ledger-edit-{cid}'
    cells = []
    for key, label in columns:
        if key.startswith('custom_') and key in hidden:
            cells.append(f'<td class="ledger-edit-cell {key}" hidden></td>')
            continue
        name = 'custom_progress' if key == 'progress' else key
        focused = key == focus_key and key not in hidden
        if key == 'progress':
            control = select(name, PROGRESS_OPTIONS, progress(case), form=form, label=label, autofocus=focused)
        elif key == 'type':
            control = select(key, TYPES, case[key], form=form, label=label, autofocus=focused)
        elif key == 'rating':
            control = select(key, ('', *RATINGS), case[key], empty_label=UNRATED, form=form, label=label, autofocus=focused)
        elif key.startswith('custom_') and is_pct_column(label):
            control = select(key, PCT_OPTIONS, custom_values.get(key, ''), empty_label='未填写',
                             form=form, label=label, autofocus=focused)
        else:
            kind = 'date' if key.endswith('_date') else 'text'
            required = ' required' if key == 'name' else ''
            autofocus = ' autofocus' if focused else ''
            suggestions = suggestion_attribute(name)
            if name == 'department':
                suggestions += ' autocomplete="off"'
            value = custom_values.get(key, '') if key.startswith('custom_') else case[name]
            control = (f'<input form="{form}" aria-label="{esc(label)}" name="{name}" type="{kind}" '
                       f'value="{esc(value)}"{required}{autofocus}{suggestions}>')
        focus = ' data-edit-focus' if focused else ''
        visibility = ' hidden' if key in hidden else ''
        cells.append(f'<td class="ledger-edit-cell {key}"{focus}{visibility}>{control}</td>')
    return f'<tr id="{form}-row" class="ledger-edit-row">'+ledger_selection(case, index, False)+''.join(cells)+'</tr>'

def ledger_header(query, sort, direction, selectable, columns, hidden, paginated=False):
    label = '全选本页案件' if paginated else '全选当前结果'
    select_all = f'<input type="checkbox" id="select-all-cases" aria-label="{label}" title="{label}" hidden>' if selectable else ''
    cells = [f'<th scope="col" class="ledger-pick" aria-label="选择案件">{select_all}</th>',
             '<th scope="col" class="ledger-index">序号</th>']
    for key, label in columns:
        label = esc(label)
        visibility = ' hidden' if key in hidden else ''
        active = key == sort
        next_direction = ('desc' if direction == 'asc' else 'none') if active else 'asc'
        aria = f' aria-sort="{"ascending" if direction == "asc" else "descending"}"' if active else ''
        action = {'asc': f'按{label}升序排序', 'desc': f'按{label}降序排序', 'none': f'取消按{label}排序'}[next_direction]
        filter_button = ''
        filter_fields = header_filter_fields(key)
        if filter_fields:
            filtered = any(query.get(name) for name in filter_fields)
            filter_label = f'筛选{label}'+('（已启用）' if filtered else '')
            filter_class = ' is-filtered' if filtered else ''
            filter_button = (f'<button type="button" class="column-filter{filter_class}" aria-haspopup="dialog" '
                             f'aria-label="{filter_label}" aria-controls="column-filter-{key}" title="{filter_label}" '
                             'hidden><span aria-hidden="true"></span></button>')
        cells.append(
            f'<th scope="col" data-column="{key}"{aria}{visibility}><div class="ledger-column-heading">'
            f'<button class="ledger-sort" form="ledger-sort-form" name="sort_choice" value="{key}:{next_direction}" '
            f'aria-label="{action}" title="{action}">'
            f'<span class="column-label">{label}</span><span class="sort-indicator" aria-hidden="true"></span></button>{filter_button}'
            f'<button type="button" class="column-handle" aria-label="移动{label}列" '
            f'title="拖动或按左右方向键移动{label}列" hidden><span aria-hidden="true">⠿</span></button></div>'
            f'<span class="column-resizer" role="separator" aria-orientation="vertical" tabindex="0" '
            f'aria-label="调整{label}列宽" title="左右拖动调整列宽" hidden></span></th>'
        )
    return '<tr>'+''.join(cells)+'</tr>'

SAVE_NOTICE_ACTIONS = frozenset((
    '/save', '/ledger/save', '/stage', '/disclosure/save', '/memo/save', '/comparison',
    '/oa/save', '/oa/case/save', '/personal-projects/save', '/personal-work/save',
    '/patent-research/save', '/patent-research/move',
    '/folders/rename', '/folders/transfer', '/ledger/groups/save',
))


SIDEBAR_STATE_SCRIPT = '''
<script>
(() => {
    const sidebar = document.getElementById('sidebar-content');
    const root = document.documentElement;
    const sidebarKey = root.dataset.ledgerSidebarKey;
    const treeKey = root.dataset.ledgerFolderKey;
    const rows = Array.from(sidebar.querySelectorAll('.folder-entry'));
    const rowsById = new Map(rows.map(row => [row.dataset.folder, row]));
    const searchBox = sidebar.querySelector('.folder-search');
    const search = searchBox?.querySelector('input');
    const noMatches = sidebar.querySelector('.folder-search-empty');
    const panels = sidebar.querySelectorAll('[data-sidebar-panel]');
    let collapsedFolders = new Set();

    function renderTree() {
        const normalize = value => value.normalize('NFKC').toLocaleLowerCase();
        const query = normalize(search?.value.trim() || '');
        const matches = new Set();
        const openPaths = new Set();
        if (query) {
            for (const row of rows) {
                if (row.dataset.folder === '0' || !normalize(row.querySelector('.folder-label').textContent).includes(query)) continue;
                matches.add(row.dataset.folder);
                let parent = rowsById.get(row.dataset.parent);
                while (parent && parent.dataset.folder !== '0' && !openPaths.has(parent.dataset.folder)) {
                    matches.add(parent.dataset.folder);
                    openPaths.add(parent.dataset.folder);
                    parent = rowsById.get(parent.dataset.parent);
                }
            }
        }
        if (noMatches) noMatches.hidden = !query || matches.size > 0;
        const hiddenFolders = new Set();
        for (const row of rows) {
            const {folder, parent} = row.dataset;
            row.hidden = query ? !matches.has(folder) : hiddenFolders.has(parent) || collapsedFolders.has(parent);
            if (row.hidden) hiddenFolders.add(folder);
            const toggle = row.querySelector('.folder-branch-toggle');
            if (!toggle) continue;
            const expanded = query ? openPaths.has(folder) : !collapsedFolders.has(folder);
            toggle.hidden = false;
            toggle.disabled = Boolean(query);
            toggle.setAttribute('aria-expanded', String(expanded));
            const name = row.querySelector('.folder-label').textContent;
            toggle.setAttribute('aria-label', (expanded ? '收起' : '展开') + '子文件夹 ' + name);
            toggle.firstElementChild.textContent = expanded ? '▾' : '▸';
        }
    }
    function restoreSidebar() {
        try {
            const state = JSON.parse(localStorage.getItem(treeKey) || '[]');
            collapsedFolders = new Set(Array.isArray(state) ? state.map(String) : []);
        } catch {}
        renderTree();
        for (const panel of panels) {
            try {
                panel.open = localStorage.getItem(sidebarKey + '.' + panel.dataset.sidebarPanel) === '1';
            } catch {}
        }
    }
    restoreSidebar();
    if (searchBox) {
        searchBox.hidden = false;
        search.addEventListener('input', renderTree);
    }
    const create = sidebar.querySelector('.folder-create');
    create?.addEventListener('toggle', () => {
        if (create.open) create.querySelector('input[name="folder_name"]').focus();
    });
    for (const row of rows) {
        row.querySelector('.folder-branch-toggle')?.addEventListener('click', () => {
            const id = row.dataset.folder;
            if (!collapsedFolders.delete(id)) collapsedFolders.add(id);
            renderTree();
            try { localStorage.setItem(treeKey, JSON.stringify([...collapsedFolders])); } catch {}
        });
    }
    for (const panel of panels) {
        panel.addEventListener('toggle', () => {
            try { localStorage.setItem(sidebarKey + '.' + panel.dataset.sidebarPanel, panel.open ? '1' : '0'); } catch {}
        });
    }
    window.addEventListener('pageshow', event => {
        if (event.persisted) restoreSidebar();
    });
})();
</script>'''


def page(title, body, ledger=False, active_nav='', account=None, *, show_heading=True, case_detail=False, saved=False):
    body_type = 'ledger-page' if ledger else 'oa-page' if active_nav == 'oa' else ''
    body_class = f' class="{body_type}"' if body_type else ''
    startup = ''
    if account:
        body_class += f' data-account="{esc(account["storage_key"])}"'
    if ledger:
        key = account['storage_key'] if account else 'legacy'
        prefix = 'patent-desk' if key == 'legacy' else f'patent-desk.{key}'
        startup = f'''<script data-prefix="{esc(prefix)}" data-view="{esc(active_nav)}">
        (() => {{
            const root = document.documentElement;
            const prefix = document.currentScript.dataset.prefix;
            const sidebarKey = prefix + '.' + document.currentScript.dataset.view;
            root.dataset.ledgerSidebarKey = sidebarKey;
            root.dataset.ledgerFolderKey = prefix + '.folder-collapsed';
            try {{
                const savedSidebar = name => localStorage.getItem(sidebarKey + name) ?? localStorage.getItem(prefix + name);
                const width = Number(savedSidebar('.sidebar-width'));
                if (width > 0) root.style.setProperty('--saved-ledger-sidebar-width', Math.max(220, Math.min(520, width)) + 'px');
                if (savedSidebar('.sidebar-collapsed') === '1') root.classList.add('ledger-sidebar-collapsed');
                if (localStorage.getItem(sidebarKey + '.facets-collapsed') === '1') root.classList.add('ledger-facets-collapsed');
                const facetsWidth = Number(localStorage.getItem(sidebarKey + '.facets-width'));
                if (facetsWidth > 0) root.style.setProperty('--saved-ledger-facets-width', Math.max(190, Math.min(500, facetsWidth)) + 'px');
                if (localStorage.getItem(prefix + '.ledger-column-widths') ||
                    localStorage.getItem(prefix + '.ledger-column-order')) {{
                    root.classList.add('ledger-restoring-columns');
                    window.addEventListener('load', () => root.classList.remove('ledger-restoring-columns'), {{once: true}});
                }}
            }} catch {{
                // Blocked storage leaves the default layout in place.
            }}
        }})();
        </script>'''
    company_items = [('/', '案件总览', 'ledger'), (workspace_folder_url(), '工作空间', 'workspace')]
    items = [('/literature', '专利文献库', 'literature'), ('/patent-notes/', '专利留痕', 'patent-research'),
             ('/oa', 'OA 管理', 'oa'), ('/personal-projects', '项目管理', 'personal-projects'),
             ('/personal-work', '个人工作', 'personal-work')]
    def nav_links(links):
        return ''.join(f'<a data-return-view="{key}" href="{url}"'+(' aria-current="page"' if key == active_nav else '')+f'>{label}</a>'
                       for url, label, key in links)
    company_active = ' is-active' if active_nav in ('ledger', 'workspace') else ''
    company_label = {'ledger': '案件总览', 'workspace': '工作空间'}.get(active_nav, '公司专利')
    nav = (f'<details class="company-patent-nav{company_active}"><summary title="公司专利菜单">{company_label}</summary>'
           '<div class="company-patent-menu">'+nav_links(company_items)+'</div></details>'+nav_links(items))
    account_controls = ''
    if account:
        account_controls = f'''<form class="account-controls" method="post" action="/logout">
        <span>{esc(account['username'])}</span><button type="submit">退出登录</button></form>'''
    suggestions = ''
    for field_name, values in FIELD_SUGGESTIONS.items():
        if suggestion_attribute(field_name) in body:
            options = ''.join(f'<option value="{esc(value)}"></option>' for value in values)
            suggestions += f'<datalist id="{field_name}-suggestions">{options}</datalist>'
    heading_class = '' if show_heading else ' class="visually-hidden"'
    heading = f'<h1{heading_class}>{esc(title)}</h1>'
    header = f'''<header class="workspace-header"><a class="workspace-brand" href="/">专利工作台</a>
    <nav class="workspace-nav" aria-label="主导航">{nav}</nav><a class="backup-link" href="/backup">完整备份</a>{account_controls}</header>'''
    body += f'<script data-active-view="{esc(active_nav)}">'+'''
    (() => {
        const activeView = document.currentScript.dataset.activeView;
        const menu = document.querySelector('.company-patent-nav');
        document.addEventListener('click', event => {
            if (menu.open && !menu.contains(event.target)) menu.open = false;
        });
        menu.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || !menu.open) return;
            menu.open = false;
            menu.querySelector('summary').focus();
        });
        const account = document.body.dataset.account;
        if (!account) return;
        const paths = {
            ledger: ['/'],
            workspace: ['/workspace', '/workspace/folders'],
            oa: ['/oa'],
            'personal-projects': ['/personal-projects'],
            'personal-work': ['/personal-work'],
        };
        const key = view => 'patent-desk.' + account + '.last-view.' + view;
        function rememberView() {
            const url = new URL(location.href);
            if (!paths[activeView]?.includes(url.pathname)) return;
            if (activeView !== 'ledger' && activeView !== 'workspace' &&
                (url.searchParams.has('edit') || url.searchParams.has('new'))) return;
            for (const name of ['saved', 'restore', 'edit', 'row', 'focus', 'new', 'files', 'report', 'column_notice', 'batch_updated']) {
                url.searchParams.delete(name);
            }
            if (activeView === 'oa') {
                for (const name of ['target', 'case', 'oa_case']) url.searchParams.delete(name);
            }
            const table = document.getElementById('ledger-table');
            if (table) {
                const sort = table.querySelector('th[data-column][aria-sort]');
                url.searchParams.set('sort', sort?.dataset.column || 'none');
                if (sort) url.searchParams.set('order', sort.getAttribute('aria-sort') === 'descending' ? 'desc' : 'asc');
                else url.searchParams.delete('order');
                const size = document.querySelector('.ledger-page-sizes [aria-current="true"]');
                if (size) url.searchParams.set('page_size', size.value);
            }
            try { localStorage.setItem(key(activeView), url.pathname + url.search); } catch {}
        }
        const links = Array.from(document.querySelectorAll('[data-return-view]'), link => [link, link.getAttribute('href')]);
        function restoreNavLinks() {
            for (const [link, fallback] of links) {
                const view = link.dataset.returnView;
                try {
                    const saved = localStorage.getItem(key(view));
                    const url = saved && new URL(saved, location.origin);
                    if (url && url.origin === location.origin && paths[view].includes(url.pathname)) {
                        if (view === 'workspace') url.searchParams.set('restore', '1');
                        link.href = url.pathname + url.search;
                    } else {
                        link.href = fallback;
                    }
                } catch {}
            }
        }
        rememberView();
        restoreNavLinks();
        window.addEventListener('pagehide', rememberView);
        window.addEventListener('pageshow', restoreNavLinks);
        for (const [link] of links) {
            link.addEventListener('click', () => {
                rememberView();
                restoreNavLinks();
            });
        }
    })();
    </script>'''
    if case_detail:
        header = f'<div id="case-detail-top" class="case-detail-top">{header}{heading}</div>'
        heading = ''
        body += '''<script>
        const caseDetailTop = document.getElementById('case-detail-top');
        function updateCaseScrollPadding() {
            document.documentElement.style.scrollPaddingTop = (caseDetailTop.offsetHeight + 12) + 'px';
        }
        updateCaseScrollPadding();
        new ResizeObserver(updateCaseScrollPadding).observe(caseDetailTop);
        </script>'''
    notice = '''
    <div class="save-notice" id="save-notice">
        <span role="status"><span aria-hidden="true">✓</span> 已保存</span>
        <button type="button" aria-label="关闭保存提示">×</button>
    </div>
    <script>
    (() => {
        const notice = document.getElementById('save-notice');
        const close = notice.querySelector('button');
        const url = new URL(location.href);
        url.searchParams.delete('saved');
        history.replaceState(history.state, '', url);
        close.addEventListener('click', () => notice.remove());
        setTimeout(() => {
            if (!notice.contains(document.activeElement) && !notice.matches(':hover')) notice.remove();
        }, 6000);
    })();
    </script>''' if saved else ''
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)} · 专利工作台</title>
    {startup}<link rel="stylesheet" href="/workspace.css"></head><body{body_class}>
    {header}<main>{heading}{body}</main>{suggestions}{notice}</body></html>'''


AUTH_TITLES = {'/setup': '首次设置', '/login': '账户登录', '/register': '注册账户', '/forgot': '重设密码'}
SESSION_COOKIE = 'patent_desk_session'


def auth_page(title, content):
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)} · 专利工作台</title>
    <link rel="stylesheet" href="/workspace.css"></head><body class="auth-page">
    <header class="workspace-header"><span class="workspace-brand">专利工作台</span></header>
    <main><section class="auth-card"><h1>{esc(title)}</h1>{content}</section></main></body></html>'''


def auth_form(path, error='', name='', question=''):
    if path == '/forgot':
        message = f'<p class="auth-error" role="alert">{esc(error)}</p>' if error else ''
        if question:
            fields = (f'<input type="hidden" name="username" value="{esc(name)}">'
                      f'<label>{esc(question)}<input type="password" name="answer" autocomplete="off" maxlength="256" required></label>'
                      '<label>新密码<input type="password" name="password" autocomplete="new-password" minlength="10" maxlength="256" required></label>'
                      '<label>确认新密码<input type="password" name="confirm_password" autocomplete="new-password" minlength="10" maxlength="256" required></label>'
                      '<button name="step" value="reset">重设密码</button>')
        else:
            fields = (f'<label>账户名<input name="username" autocomplete="username" value="{esc(name)}" maxlength="40" required></label>'
                      '<button name="step" value="lookup">查看找回问题</button>')
        return auth_page('重设密码', f'{message}<form method="post" action="/forgot">{fields}</form>'
                         '<p class="auth-hint">如果没设置问题或忘了答案，可在运行工作台的电脑上双击'
                         '「重设工作台密码.bat」重设。</p><div class="auth-links"><a href="/login">返回登录</a></div>')
    fields = [f'<label>账户名<input name="username" autocomplete="username" value="{esc(name)}" required maxlength="40"></label>']
    links = '<a href="/login">返回登录</a>'
    explanation = ''
    if path == '/setup':
        explanation = '<p>此账户将接管现有案件。请从数据目录的 <code>.accounts/首次设置码.txt</code> 复制设置码。</p>'
        fields.insert(0, '<label>首次设置码<input name="setup_code" autocomplete="off" required maxlength="128"></label>')
        links = ''
    elif path == '/register':
        explanation = '<p>新账户从空台账开始。</p>'
    if path == '/login':
        explanation = '<p class="auth-hint">浏览器询问时，可以选择保存密码。</p>'
        fields.append('<label>密码<input type="password" name="password" autocomplete="current-password" required maxlength="256"></label>')
        fields.append('<label class="remember-login"><input type="checkbox" name="remember" value="1"> 保持登录 30 天</label>')
        links = '<a href="/forgot">忘记密码</a><a href="/register">注册账户</a>'
    else:
        fields.append('<label>密码（至少 10 个字符）<input type="password" name="password" autocomplete="new-password" required minlength="10" maxlength="256"></label>')
        fields.append('<label>确认密码<input type="password" name="confirm_password" autocomplete="new-password" required minlength="10" maxlength="256"></label>')
        fields.append('<label>找回密码的问题（选填）<input name="question" placeholder="例如：你的大学是哪里？" maxlength="100"></label>'
                      '<label>答案（与问题同时填写）<input type="password" name="answer" autocomplete="off" maxlength="256"></label>'
                      '<small>请使用只有你知道的答案。</small>')
    message = f'<p class="auth-error" role="alert">{esc(error)}</p>' if error else ''
    button = '登录' if path == '/login' else '创建账户'
    return auth_page(AUTH_TITLES[path], f'''{explanation}{message}<form method="post" action="{path}">
    {''.join(fields)}<button>{button}</button></form><div class="auth-links">{links}</div>''')


class PatentServer(ThreadingHTTPServer):
    def __init__(self, address, data_root):
        super().__init__(address, Handler)
        try:
            self.data_root = data_root
            self.accounts = AccountStore(data_root / '.accounts')
            self.ready_data = set()
            self.init_lock = threading.Lock()
            self.notes_runtimes = {}
        except BaseException:
            self.server_close()
            raise

    def account_data(self, key):
        directory = self.data_root if key == 'legacy' else self.data_root / 'users' / key
        with self.init_lock:
            if directory not in self.ready_data:
                init(directory)
                self.ready_data.add(directory)
        return directory

    def notes_runtime(self, directory):
        with self.init_lock:
            if directory not in self.notes_runtimes:
                self.notes_runtimes[directory] = NotesRuntime(directory / 'patent-notes')
            return self.notes_runtimes[directory]

    def server_close(self):
        super().server_close()
        for runtime in getattr(self, 'notes_runtimes', {}).values():
            runtime.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        super().send_response(code, message)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Patent-Desk', '1')
        self.send_header('X-Frame-Options', 'DENY')

    def send(self, data, mime='text/html; charset=utf-8', status=200, filename=None, *, length=None):
        if isinstance(data, str):
            data = data.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data) if length is None else length))
        self.send_header('X-Content-Type-Options', 'nosniff')
        if filename:
            from urllib.parse import quote
            self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(filename))
        self.end_headers()
        if length is None:
            self.wfile.write(data)
        else:
            shutil.copyfileobj(data, self.wfile)

    def send_application_bundle(self, db, cases, folder_id=0):
        case_names = {case['id']: case['name'] for case in cases}
        application_files = {}
        missing = []
        with tempfile.TemporaryFile() as bundle:
            with MUTATION_LOCK, zipfile.ZipFile(bundle, 'w', zipfile.ZIP_DEFLATED) as archive:
                rows = db.execute('''SELECT a.*, p.attachment_id=a.id AS preferred FROM attachments a
                    LEFT JOIN final_application_files p ON p.case_id=a.case_id
                    LEFT JOIN folder_hidden_attachments h ON h.folder_id=? AND h.attachment_id=a.id
                    WHERE a.category=? AND h.attachment_id IS NULL
                    ORDER BY a.case_id, preferred DESC, a.id DESC''', (folder_id, '申请文件'))
                for row in rows:
                    case_id = row['case_id']
                    if case_id not in case_names:
                        continue
                    source = self.data_dir / 'uploads' / row['stored']
                    if not source.is_file():
                        missing.append(row['name'])
                        continue
                    files = application_files.setdefault(case_id, [])
                    filename = export_application_name(case_names[case_id], row['name'], len(files) + 1)
                    target = f'application-files/{case_id}/{filename}'
                    archive.write(source, target)
                    files.append((filename, target))
                archive.writestr('案件总览.xlsx', ledger_workbook(cases, application_files))
                instruction = ('请完整解压 ZIP，再从解压后的目录打开「案件总览.xlsx」。\r\n'
                               '请把 Excel 与 application-files 文件夹放在同一目录。'
                               '附件以案件名称命名，同一案件的其他版本加版本号。\r\n')
                if missing:
                    instruction += '\r\n下列附件在本机找不到，未收入压缩包：\r\n' + '\r\n'.join(missing)
                archive.writestr('打开方式.txt', instruction.encode('utf-8-sig'))
            length = bundle.tell()
            bundle.seek(0)
            self.send(bundle, 'application/zip', filename='案件总览和申请文件.zip', length=length)

    def handle_attachment_import(self, db, path, fields, files):
        directory = self.data_dir / '.attachment-imports'
        timestamp = int(dt.datetime.now().timestamp())
        if path.endswith('/preview'):
            uploads = files.get('file', ())
            if len(uploads) != 1 or not uploads[0][0].lower().endswith('.zip') or not uploads[0][1]:
                raise ValueError('请选择一个 ZIP 文件')
            payload = uploads[0][1]
            try:
                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    ready, results = scan_attachment_import(db, archive)
            except zipfile.BadZipFile as error:
                raise ValueError('无法读取 ZIP 文件，请重新打包后上传') from error
            token = uuid.uuid4().hex
            expired = db.execute('SELECT token FROM attachment_imports WHERE expires<=?', (timestamp,)).fetchall()
            for row in expired:
                try:
                    (directory / (row['token']+'.zip')).unlink(missing_ok=True)
                except OSError:
                    pass
            db.execute('DELETE FROM attachment_imports WHERE expires<=?', (timestamp,))
            if ready:
                staged = directory / (token+'.zip')
                try:
                    directory.mkdir(exist_ok=True)
                    staged.write_bytes(payload)
                    db.execute('INSERT INTO attachment_imports VALUES(?,?,?)',
                               (token, json.dumps(attachment_import_manifest(ready)), timestamp+3600))
                    db.commit()
                except Exception as error:
                    try:
                        staged.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if isinstance(error, OSError):
                        raise ValueError('暂存 ZIP 失败，请检查数据目录是否可写及磁盘空间是否充足') from error
                    raise
            self.send(self.render_page('批量导入附件预览', attachment_import_preview(results, len(ready), token),
                                       active_nav='ledger'))
            return

        token = fields.get('import_token', '')
        if not re.fullmatch(r'[0-9a-f]{32}', token):
            raise ValueError('导入预览已过期，请重新上传 ZIP')
        db.execute('BEGIN IMMEDIATE')
        batch = db.execute('SELECT entries FROM attachment_imports WHERE token=? AND expires>?', (token, timestamp)).fetchone()
        staged = directory / (token+'.zip')
        if not batch or not staged.is_file():
            raise ValueError('导入预览已过期或已处理，请重新上传 ZIP')
        destinations = []
        try:
            with zipfile.ZipFile(staged) as archive:
                ready, _ = scan_attachment_import(db, archive)
                if attachment_import_manifest(ready) != json.loads(batch['entries']):
                    raise ValueError('预览后的案号匹配有变化，请重新上传并核对')
                for info, cid, category, name in ready:
                    stored = uuid.uuid4().hex
                    destination = self.data_dir / 'uploads' / stored
                    destinations.append(destination)
                    with archive.open(info) as source, destination.open('xb') as output:
                        shutil.copyfileobj(source, output)
                    aid = record_case_attachment(db, cid, None, category, name, stored)
                    if category=='申请文件':
                        self.prepare_reading_upload(db,cid,aid,False)
            db.execute('DELETE FROM attachment_imports WHERE token=?', (token,))
            db.commit()
        except Exception as error:
            for destination in destinations:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(error, (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError)):
                raise ValueError('无法读取或保存 ZIP 中的附件，请检查压缩包后重试') from error
            raise
        self.start_reading_jobs()
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        self.send(self.render_page('批量导入完成',
                   f'<section><p>已导入 {len(ready)} 个附件，关联 {len({row[1] for row in ready})} 件案件。</p>'
                   '<a href="/">返回案件总览</a></section>', active_nav='ledger'))

    def redirect(self, url, cookie=None):
        if self.command == 'POST' and urlsplit(self.path).path in SAVE_NOTICE_ACTIONS:
            target = urlsplit(url)
            query = f'{target.query}&saved=1' if target.query else 'saved=1'
            url = urlunsplit(target._replace(query=query))
        self.send_response(303)
        self.send_header('Location', url)
        self.send_header('Content-Length', '0')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()

    def render_page(self, *args, **kwargs):
        account = getattr(self, 'account', None)
        saved = (self.command == 'GET' and account is not None
                 and parse_qs(urlsplit(self.path).query).get('saved') == ['1'])
        document = page(*args, **kwargs, account=account, saved=saved)
        if not account:
            return document
        field = f'<input type="hidden" name="_session" value="{form_token(self.session_token())}">'
        return re.sub(r'<form\b[^>]*\bmethod="post"[^>]*>', lambda form: form[0] + field, document)

    def check_host(self):
        port = self.server.server_port
        if self.headers.get('Host', '').lower() not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            self.send_error(400)
            return False
        return True

    def session_token(self):
        try:
            item = SimpleCookie(self.headers.get('Cookie', '')).get(SESSION_COOKIE)
        except CookieError:
            return ''
        return item.value if item else ''

    def authorize(self):
        self.account = self.server.accounts.user_for(self.session_token())
        if not self.account:
            self.redirect('/setup' if self.server.accounts.needs_setup() else '/login')
            return False
        self.data_dir = self.server.account_data(self.account['storage_key'])
        return True

    def auth_post(self, path, fields):
        accounts = self.server.accounts
        cookie = f'{SESSION_COOKIE}={{}}; Path=/; HttpOnly; SameSite=Strict'
        if path == '/logout':
            accounts.sign_out(self.session_token())
            self.redirect('/login', cookie.format('') + '; Max-Age=0')
            return
        name = fields.get('username', '')
        password = fields.get('password', '')
        if path == '/forgot':
            question = accounts.recovery_question(name)
            try:
                if not question:
                    raise ValueError('未找到该账户的找回问题，可在本机重设密码。')
                if fields.get('step') != 'reset':
                    self.send(auth_form(path, name=name, question=question))
                    return
                if password != fields.get('confirm_password'):
                    raise ValueError('两次输入的密码不一致。')
                accounts.reset_with_answer(name, fields.get('answer', ''), password)
                self.send(auth_page('密码已重设', '<p><a href="/login">前往登录</a></p>'))
            except ValueError as e:
                self.send(auth_form(path, str(e), name, question), status=400)
            return
        try:
            if path == '/login':
                remember = fields.get('remember') == '1'
                token = accounts.authenticate(name, password, remember)
                accounts.sign_out(self.session_token())
                self.redirect('/', cookie.format(token) + (f'; Max-Age={REMEMBER_SECONDS}' if remember else ''))
                return
            if password != fields.get('confirm_password'):
                raise ValueError('两次输入的密码不一致。')
            setup_code = fields.get('setup_code', '') if path == '/setup' else None
            accounts.create(name, password, setup_code, fields.get('question', ''), fields.get('answer', ''))
            self.send(auth_page('账户已创建', '<p><a href="/login">前往登录</a></p>'))
        except ValueError as e:
            self.send(auth_form(path, str(e), name), status=400)

    def do_GET(self):
        if not self.check_host():
            return
        path = urlsplit(self.path).path
        if path == '/workspace.css':
            self.send((ROOT / 'workspace.css').read_bytes(), 'text/css; charset=utf-8')
            return
        if path in AUTH_TITLES:
            needs_setup = self.server.accounts.needs_setup()
            if needs_setup != (path == '/setup'):
                self.redirect('/setup' if needs_setup else '/login')
            else:
                self.send(auth_form(path))
            return
        if not self.authorize():
            return
        if path == '/patent-notes':
            self.redirect('/patent-notes/')
            return
        if path.startswith('/patent-notes/'):
            self.serve_notes()
            return
        try:
            self.get()
        except (ValueError, LookupError) as e:
            self.send(self.render_page('无法完成', f'<section>{esc(e)} <a href="/">返回台账</a></section>'), status=404)

    def serve_notes(self):
        NotesHandler.handle(self, self.server.notes_runtime(self.data_dir),
                            form_token(self.session_token()), self.account['storage_key'])

    def get(self):
        u = urlsplit(self.path)
        params = parse_qs(u.query)
        q = {k: v[0] for k, v in params.items()}
        for key in ('department', 'view_department'):
            if key in params:
                q[key] = department_filters(params[key])
        if 'rating' in params:
            q['rating'] = rating_filters(params['rating'])
        if u.path in ('/', '/workspace', '/manage'):
            for key in ('status', 'inventor'):
                if key in params:
                    q[key] = tuple(dict.fromkeys(params[key]))
        for key in ('assignees', 'year', 'missing_attachment', 'view_assignees', 'view_status', 'view_inventor',
                    'view_year', 'view_missing_attachment'):
            if key in params:
                q[key] = tuple(dict.fromkeys(params[key]))
        for key, values in params.items():
            if CUSTOM_FILTER_FIELD.fullmatch(key.removeprefix('view_')):
                q[key] = tuple(dict.fromkeys(values))
        with connect(self.data_dir) as db:
            if hasattr(self, 'configure_reading_context'):
                self.configure_reading_context(db)
            if u.path == '/workspace/folders':
                layout = 'cards' if q.get('layout') == 'cards' else 'list'
                folder_id = int(q.get('folder') or 0) or None
                folders = workspace_folders(db)
                if q.get('restore') == '1' and folder_id and not any(row['id'] == folder_id for row in folders):
                    self.redirect(workspace_folder_url(layout))
                    return
                self.send(self.render_page('工作空间', workspace_folder_page(folders, layout, folder_id),
                                           active_nav='workspace'))
            elif u.path == '/workspace/folder-counts':
                counts = {folder['id']: folder['case_count'] for folder in workspace_folders(db)}
                self.send(json.dumps(counts), 'application/json; charset=utf-8')
            elif u.path == '/manage':
                self.redirect(ledger_url({**q, 'management': '1'}))
            elif u.path in ('/', '/workspace'):
                management = u.path == '/workspace'
                if management:
                    q['management'] = '1'
                else:
                    q.pop('management', None)
                folders = workspace_folders(db) if management or q.get('folder') else ()
                folder_id = int(q.get('folder') or 0)
                folder = next((item for item in folders if item['id'] == folder_id), None)
                if folder_id and not folder:
                    if management and q.get('restore') == '1':
                        self.redirect(workspace_folder_url())
                        return
                    raise LookupError('案件文件夹不存在')
                if folder and q.get('branch'):
                    branch = int(q['branch'])
                    if folder_id != branch and folder_id not in folder_descendants(db, branch):
                        branch = folder_id
                    q['branch'] = str(branch)
                else:
                    q.pop('branch', None)
                title = ('个人工作空间' if management else '案件总览') if not folder else '工作空间 · '+folder['name']
                workspace_mode = management or bool(folder)
                groups = ledger_groups(db)
                if q.get('group') not in groups:
                    q.pop('group', None)
                    q.pop('group_value', None)
                rows = ledger_cases(db, q)
                columns = ledger_columns(db)
                custom_columns = {key: label for key, label in columns if key.startswith('custom_')}
                hidden_columns = hidden_ledger_columns(db)
                custom_values = {}
                if len(columns) > len(LEDGER_COLUMNS):
                    for value in db.execute('SELECT * FROM ledger_custom_values'):
                        custom_values.setdefault(value['case_id'], {})[f'custom_{value["column_id"]}'] = value['value']
                filter_cases = ledger_cases(db, {'folder': branch} if q.get('branch') else
                                            {'management': '1'} if workspace_mode else {})
                custom_choices = {key: set() for key in custom_columns}
                for case in filter_cases:
                    for key, value in custom_values.get(case['id'], {}).items():
                        custom_choices[key].add(value)
                custom_view = {key: q[key] for key in ('filter_'+column for column in custom_columns) if q.get(key)}
                preferences = dict(db.execute('SELECT name, value FROM ledger_preferences'))
                display = q.get('display',preferences.get('display','list'))
                if display=='reading':
                    q['display'] = 'reading'
                    if q.get('reading_starred')=='1':
                        starred = {row[0] for row in db.execute('SELECT case_id FROM case_reading_stars')}
                        rows = [row for row in rows if row['id'] in starred]
                elif 'display' in q:
                    q['display'] = 'list'
                    q.pop('reading_starred',None)
                sort = q.get('sort', preferences.get('sort'))
                order = q.get('order') if 'sort' in q else preferences.get('order')
                direction = 'desc' if order == 'desc' else 'asc'
                edit_mode = q.get('edit') == '1'
                edit_row = q.get('row') if edit_mode else None
                sort_inputs = '<input type="hidden" name="edit" value="1">' if edit_mode else ''
                if 'display' in q:
                    sort_inputs += hidden_fields({'display':q['display']})
                if q.get('reading_starred')=='1':
                    sort_inputs += hidden_fields({'reading_starred':'1'})
                if q.get('group'):
                    sort_inputs += hidden_fields({key: q[key] for key in ('group', 'group_value') if q.get(key)})
                if q.get('branch'):
                    sort_inputs += hidden_fields({'branch': q['branch']})
                folder_input = f'<input type="hidden" name="folder" value="{folder_id}">' if folder else ''
                if sort in dict(columns):
                    def sort_value(case):
                        if sort.startswith('custom_'):
                            return custom_values.get(case['id'], {}).get(sort, '')
                        return progress(case) if sort == 'progress' else case[sort]

                    filled = [c for c in rows if sort_value(c)]
                    empty = [c for c in rows if not sort_value(c)]
                    filled.sort(key=lambda c: sort_value(c).casefold(), reverse=direction == 'desc')
                    rows = filled + empty
                    sort_inputs += f'<input type="hidden" name="sort" value="{sort}"><input type="hidden" name="order" value="{direction}">'
                size = q.get('page_size')
                if size in LEDGER_PAGE_SIZES:
                    sort_inputs += hidden_fields({'page_size': size})
                else:
                    q.pop('page_size', None)
                    saved_size = preferences.get('page_size')
                    size = saved_size if saved_size in LEDGER_PAGE_SIZES else LEDGER_PAGE_SIZES[0]
                total = len(rows)
                limit = int(size) if size != 'all' else max(total, 1)
                pages = max(1, (total + limit - 1) // limit)
                requested_page = q.get('page', '1')
                page_number = max(1, min(pages, int(requested_page))) if re.fullmatch(r'[0-9]{1,9}', requested_page) else 1
                if edit_row:
                    row_index = next((index for index, row in enumerate(rows) if str(row['id']) == edit_row), None)
                    if row_index is None:
                        edit_row = None
                    else:
                        page_number = row_index // limit + 1
                offset = (page_number - 1) * limit
                if page_number == 1:
                    q.pop('page', None)
                else:
                    q['page'] = str(page_number)
                type_filter = select('type', [''] + TYPES, q.get('type', ''), empty_label='全部类型')
                selected_progress = filter_values(q.get('status'))
                progress_summary = f'已选 {len(selected_progress)} 项' if selected_progress else '全部'
                progress_filter = (f'<details class="sidebar-filter-picker"><summary>当前进度 · {progress_summary}</summary>'
                                   +filter_checklist('status', '当前进度', PROGRESS_OPTIONS, selected_progress)+'</details>')
                date_years = {key: sorted({case[key][:4] for case in filter_cases
                                           if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', case[key] or '')}, reverse=True)
                              for key in HEADER_DATE_FILTERS}
                departments = sorted({c['department'] for c in filter_cases if c['department']})
                department_filter = department_picker(departments, q.get('department'), collapsible=True)
                sidebar_label = '工作空间操作' if workspace_mode else '案件总览操作'
                body = (f'<div class="ledger-layout"><aside class="ledger-sidebar" aria-label="{sidebar_label}">'
                        '<div class="sidebar-heading"><button type="button" id="sidebar-toggle" '
                        'aria-controls="sidebar-content" aria-expanded="true" aria-label="切换侧栏">'
                        '<span class="sidebar-toggle-icon" aria-hidden="true"></span><span class="sidebar-toggle-label">收起侧栏</span></button></div>'
                        '<div id="sidebar-content" class="sidebar-content">')
                if workspace_mode:
                    folder_view = {**{key: q[key] for key in LEDGER_VIEW_FIELDS if key in q}, **custom_view}
                    if edit_mode:
                        folder_view['edit'] = '1'
                    body += folder_navigation(folders, folder_id, folder_view)
                else:
                    body += sidebar_menu('/new')
                body += '<details class="sidebar-group ledger-filters" data-sidebar-panel="filters"><summary>搜索与筛选</summary><div class="sidebar-group-content"><form method="get">' + folder_input + sort_inputs
                body += hidden_fields({'name': q['name']} if q.get('name') else {})
                body += field('q', '关键字（名称、申请号、发明人等）', q.get('q', '')) + field('number', '案号', q.get('number', ''))
                names = sorted({name for case in filter_cases for name in person_names(case['inventors'])})
                assignee_names = {name for case in filter_cases for name in person_names(case['assignee'])}
                selected_inventors = filter_values(q.get('inventor'))
                inventor_summary = f'已选 {len(selected_inventors)} 项' if selected_inventors else '全部'
                inventor_filter = (f'<details class="sidebar-filter-picker"><summary>发明人 · {inventor_summary}</summary>'
                                   +person_picker('inventor', '发明人', names, selected_inventors)+'</details>')
                body += ('<label>专利类型'+type_filter+'</label>'+inventor_filter+progress_filter
                         +department_filter+sidebar_extra_filters(q, date_years, assignee_names))
                for key, label in custom_columns.items():
                    count = len(custom_view.get('filter_'+key, ()))
                    status = f' · 已选 {count} 项' if count else ''
                    body += (f'<details class="sidebar-filter-picker"><summary>{esc(label)}{status}</summary>'
                             +custom_filter_picker(key, label, custom_choices[key], q)+'</details>')
                body += '<button>搜索 / 筛选</button></form></div></details>'
                if not workspace_mode:
                    body += ('<details class="sidebar-group sidebar-tools" data-sidebar-panel="tools"><summary>工具</summary><div class="sidebar-group-content">'
                             '<nav class="sidebar-menu" aria-label="工具"><a href="/deadlines">专利期限</a><a href="/export">导出全部案件 Excel</a>'
                             '<a href="/export?with_files=1">导出全部 Excel 和申请文件</a>'
                             '<a href="/ledger/import">导入案件 Excel</a>'
                             '<a href="/ledger/attachment-import">批量导入附件 ZIP</a>'
                             '<a href="/trash">案件回收站</a></nav>'
                             '<details class="sidebar-demo"><summary>演示数据</summary><form action="/demo" method="post">'
                             '<button>载入演示案件</button></form></details></div></details>')
                if not workspace_mode:
                    body += ('<div class="sidebar-workspace"><nav class="sidebar-menu" aria-label="独立入口">'
                             '<a class="sidebar-master" href="/oa">OA 管理</a>'
                             '<a class="sidebar-master" href="/workspace/folders">工作空间</a></nav></div>')
                body += ('</div></aside><div class="ledger-sidebar-resizer" role="separator" tabindex="0" '
                         'aria-orientation="vertical" aria-label="调整侧栏宽度" aria-valuemin="220" aria-valuemax="520" '
                         'title="左右拖动调整侧栏宽度" hidden></div>'+SIDEBAR_STATE_SCRIPT+'<div class="ledger-results">')
                filters = {**{key: q[key] for key in LEDGER_FILTER_FIELDS if key in q}, **custom_view}
                view = {**{key: q[key] for key in LEDGER_VIEW_FIELDS if key in q}, **custom_view}
                toggle = ledger_url(view) if edit_mode else ledger_url(view, edit='1')
                toggle_label = '退出编辑' if edit_mode else '开启编辑'
                edit_button = f'<a class="button ledger-edit-toggle" href="{esc(toggle)}">{toggle_label}</a>'
                if edit_mode and not edit_row:
                    edit_button = '<span class="muted">双击单元格编辑　</span>'+edit_button
                header_query = {**view, 'edit': '1'} if edit_mode else view
                filter_query = {key: value for key, value in header_query.items() if key != 'page'}
                body += ledger_facets(db, filter_query, rows, custom_columns, custom_values)
                if display=='reading':
                    body += self.reading_view(db,rows[offset:offset+limit],header_query,folder_id,sort,direction,
                                              page_number,pages,size,q.get('reading_edit')=='1',offset)
                    self.send(self.render_page(title,body+'</div></div><script src="/ledger-columns.js" defer></script><script src="/reading.js" defer></script>',
                                               ledger=True,active_nav='workspace' if workspace_mode else 'ledger',show_heading=False))
                    return
                settings_query = esc(urlencode({'view_'+key: value for key, value in header_query.items()}, doseq=True))
                selectable = bool(rows) and not edit_row
                heading = '空间内全部案件' if workspace_mode and not folder else '案件列表'
                if q.get('branch'):
                    heading = esc(folder['name'])
                notice = {'saved': '栏目显示设置已保存', 'created': '新栏目已添加'}.get(q.get('column_notice'))
                batch_count = q.get('batch_updated', '')
                if re.fullmatch(r'[0-9]{1,9}', batch_count):
                    notice = f'已更新 {batch_count} 件案件。' if batch_count != '0' else '所选案件已是指定值。'
                    if workspace_mode and batch_count != '0':
                        notice += ' 已同步到案件总览。'
                feedback = f'<p class="column-settings-notice" role="status">{notice}</p>' if notice else ''
                view_switch = workspace_view_switch('cases', folder_id) if workspace_mode else ''
                body += ('<section>'+feedback+'<div class="ledger-heading"><div class="ledger-heading-main"><h2>'+heading+
                         ' <span class="result-count">'+str(len(rows))+' 件</span></h2>'+view_switch+'</div>'
                         '<details class="ledger-toolbar-popup ledger-settings-popup"><summary class="button button-secondary">栏目设置</summary>'
                         '<div class="ledger-toolbar-menu">'
                         f'<a href="/ledger/columns?{settings_query}">显示与新增栏目</a><div class="column-tools" hidden>'
                         '<button type="button" id="set-ledger-width" aria-haspopup="dialog" aria-controls="ledger-width-dialog">设置列宽</button>'
                         '<button type="button" id="reset-ledger-columns">恢复默认列顺序</button>'
                         '<button type="button" id="reset-ledger-widths" hidden>恢复默认列宽</button>'
                         '<span class="column-announcement" role="status"></span></div></div></details></div>')
                if selectable:
                    save_label = '整理到文件夹' if workspace_mode else '保存到工作空间'
                    body += ('<div class="ledger-selection-toolbar" role="group" aria-label="所选案件操作">'
                             '<span class="muted" id="selected-case-count" role="status" hidden>已选 0 件</span>'
                             f'<button class="workspace-save" form="case-selection" id="copy-selected-cases">{save_label}</button>'
                             '<details class="ledger-toolbar-popup ledger-export-popup"><summary class="button button-secondary">导出</summary>'
                             '<div class="ledger-toolbar-menu">'
                             '<button class="button-secondary workspace-save" form="case-selection" '
                             'formaction="/export/selected">导出所选 Excel</button>'
                             '<button class="button-secondary workspace-save" form="case-selection" '
                             'formaction="/export/selected-with-files">导出 Excel 和申请文件</button></div></details>'
                             '<button class="button-secondary workspace-save" form="case-selection" '
                             'formaction="/cases/batch-edit">批量修改</button>')
                    if workspace_mode:
                        remove_label = '移出所选' if folder else '移出工作空间'
                        body += (f'<button class="button-secondary workspace-save" form="case-selection" '
                                 f'formaction="/folders/remove/confirm">{remove_label}</button>')
                    body += '</div>'
                body += '<div class="ledger-controls">'
                body += (f'<a class="button button-secondary reading-switch" data-reading-mode="reading" href="{esc(ledger_url(view,display="reading"))}">图文阅览</a>')
                body += filter_conditions(filter_query, custom_columns)
                if not edit_row:
                    group_rows = ledger_cases(db, {**q, 'group_value': ''}) if q.get('group_value') else rows
                    group = groups.get(q.get('group'))
                    values = custom_group_values(db, group['field']) if group else {}
                    body += group_navigation(group_rows, filter_query, groups, values)
                body += '</div><div class="scroll ledger-table-scroll" tabindex="0" role="region" aria-label="案件列表"><table id="ledger-table"><thead>'+ledger_header(filter_query, sort, direction, selectable, columns, hidden_columns, pages > 1)+'</thead><tbody>'
                if not rows:
                    if any(value for key, value in filters.items() if key != 'folder'):
                        empty_message = '暂无符合条件的案件。'
                    elif management or folder:
                        empty_message = '暂无案件。可从案件总览把案件加入文件夹。'
                    else:
                        empty_message = '暂无案件。可使用“新建立案”创建。'
                else:
                    empty_message = ''
                final_files = final_application_files(db, folder_id) if rows and not edit_mode else {}
                visible_attachments = visible_case_attachments(db, folder_id) if rows and not edit_mode else set()
                for index, case in enumerate(rows[offset:offset + limit], offset + 1):
                    cid = case['id']
                    if edit_row == str(cid):
                        body += ledger_editor(case, q.get('focus'), index, columns, hidden_columns, custom_values.get(cid, {}))
                        continue
                    selection = ledger_selection(case, index, selectable)
                    number = esc(display_number(case['number']))
                    number_hidden = ' hidden' if 'number' in hidden_columns else ''
                    if edit_mode and not edit_row:
                        href = esc(ledger_url(view, edit='1', row=cid)+f'#ledger-edit-{cid}-row')
                        edit_link = f'<a class="ledger-edit-link" href="{href}" aria-label="编辑 {esc(case["name"])}">编辑</a>'
                        delete_link = ''
                        if not workspace_mode:
                            delete_query = urlencode({'id': cid, **{'view_'+key:value for key,value in header_query.items()}}, doseq=True)
                            delete_link = f'<a class="ledger-edit-link overdue" href="/case/delete?{esc(delete_query)}" aria-label="删除案件 {esc(case["name"])}">删除案件</a>'
                        body += f'<tr class="ledger-editable">{selection}<td{number_hidden}>{number}{edit_link}{delete_link}</td>'
                    else:
                        href = esc(case_url(cid, view))
                        body += (f'<tr>{selection}<td{number_hidden}><a class="ledger-number" href="{href}" '
                                 f'target="_blank" rel="noopener">{number}</a></td>')
                    for key, _ in columns[1:]:
                        if key.startswith('custom_'):
                            content = esc(custom_values.get(cid, {}).get(key, ''))
                        else:
                            content = progress_badge(progress(case)) if key == 'progress' else esc(case[key])
                        if key == 'rating' and not content:
                            content = f'<span class="muted">{UNRATED}</span>'
                        if key == 'name' and not edit_mode:
                            final_id = final_files.get(cid)
                            name_url = attachment_url(final_id, view) if final_id else case_url(cid, view, '#attachments')
                            link_title = '下载最终申请文件' if final_id else '查看附件与版本'
                            target = '' if final_id else ' target="_blank" rel="noopener"'
                            content = f'<a href="{esc(name_url)}" title="{link_title}"{target}>{content}</a>'
                            attachment_statuses = [(label, (cid, label) in visible_attachments) for label in ATTACHMENT_FILTER_LABELS]
                            if not all(uploaded for _, uploaded in attachment_statuses):
                                statuses = []
                                for label, uploaded in attachment_statuses:
                                    style = 'submitted' if uploaded else 'claims'
                                    status = '已上传' if uploaded else '未上传'
                                    statuses.append(f'<span class="status-badge status-{style}">{label}：{status}</span>')
                                content += '<div class="ledger-attachment-status">' + ''.join(statuses) + '</div>'
                        css = ' class="ledger-date"' if key.endswith('_date') else (' class="ledger-case-name"' if key == 'name' else '')
                        visibility = ' hidden' if key in hidden_columns else ''
                        body += f'<td{css}{visibility}>{content}</td>'
                    body += '</tr>'
                body += '</tbody></table>' + (f'<p class="ledger-empty muted">{empty_message}</p>' if empty_message else '') + '</div>'
                body += ledger_pager(header_query, size, page_number, pages)
                shown_columns = {key: label for key, label in columns if key not in hidden_columns}
                body += ('<dialog id="ledger-width-dialog" class="column-filter-dialog" aria-labelledby="ledger-width-title">'
                         '<h2 id="ledger-width-title">设置列宽</h2><form method="dialog"><div class="column-filter-fields"><label>栏目'
                         +select('width_column', shown_columns, labels=shown_columns)+'</label>'
                         '<label>宽度（像素）<input name="column_width" type="number" required></label></div>'
                         '<div class="column-filter-actions"><button>应用宽度</button>'
                         '<button type="button" class="button-secondary" data-close-width>取消</button></div></form></dialog>')
                sort_context = {key: value for key, value in filter_query.items() if key not in ('sort', 'order')}
                body += '<form id="ledger-sort-form" action="/ledger/sort" method="post" hidden>'+ledger_context(sort_context)+'</form>'
                body += header_filter_dialogs(filter_query, {'department': departments, 'inventor': names,
                                                             'type': TYPES, 'status': PROGRESS_OPTIONS,
                                                             'rating': RATINGS, 'assignees': assignee_names}, date_years,
                                              columns, custom_choices)
                if selectable:
                    hidden = ' hidden' if workspace_mode else ''
                    selection_form = f'<form id="case-selection" action="/folders/choose" method="post"{hidden}>'+ledger_context(header_query)
                    if not workspace_mode:
                        selection_form += '<button class="button-danger" id="delete-selected-cases" formaction="/cases/delete/confirm">删除所选</button>'
                    selection_form += '</form>'
                else:
                    selection_form = ''
                row_form = ''
                if edit_row:
                    row_form = (f'<form id="ledger-edit-{edit_row}" action="/ledger/save" method="post">'
                                f'<input type="hidden" name="id" value="{edit_row}">{ledger_context(view)}'
                                f'<button>保存本行</button><a href="{esc(ledger_url(view, edit="1"))}">取消</a></form>')
                body += '<div class="ledger-footer">'+selection_form+row_form+edit_button+'</div>'
                body += '</section>'
                self.send(self.render_page(title, body+'</div></div><script src="/ledger-columns.js" defer></script><script src="/reading.js" defer></script>',
                                           ledger=True, active_nav='workspace' if workspace_mode else 'ledger',
                                           show_heading=False))
            elif u.path == '/ledger/columns':
                view = submitted_view(q)
                self.send(self.render_page('栏目设置', ledger_column_settings(db, view),
                                           active_nav='workspace' if is_workspace(view) else 'ledger'))
            elif u.path == '/ledger/groups':
                view = submitted_view(q)
                self.send(self.render_page('分组设置', group_settings(db, view),
                                           active_nav='workspace' if is_workspace(view) else 'ledger'))
            elif u.path == '/ledger/attachment-import':
                body = ('<section><p>把多个案件的附件压缩为一个 ZIP，系统会按现有案号匹配案件，再按分类分别归档。</p>'
                        '<p>可以用「案号/分类/文件」目录，也可以直接命名「GC-1818-案件名称-交底书.docx」'
                        '或「GC-1818_案件名称_说明书.docx」。案件名称可省略。分类支持交底书、对比文件、'
                        '权利要求书、说明书与附图、申请文件。</p>'
                        '<p>每批最多 2000 个文件，解压后的文件总大小不得超过 50 MB。</p>'
                        '<form action="/ledger/attachment-import/preview" method="post" enctype="multipart/form-data">'
                        '<label>ZIP 文件<input type="file" name="file" accept=".zip" required></label>'
                        '<button>上传并预览</button></form></section>')
                self.send(self.render_page('批量导入附件 ZIP', body, active_nav='ledger'))
            elif u.path == '/ledger/import':
                body = ('<section><p>上传 .xlsx，自动识别第一个工作表的案件栏目及已创建的同名自定义栏目。'
                        '只读取能识别的列，额外列会忽略。案件名称必填，案号可留空或省略，列顺序不限。'
                        '日期可留空，也可使用 Excel 日期或 2026-11-30 等文本日期。'
                        '每次最多 5000 条。导入前会预览并标出案号冲突。</p>'
                        '<form action="/ledger/import/preview" method="post" enctype="multipart/form-data">'
                        f'<label>表格未填写时的专利类型{select("type", TYPES, TYPES[0])}</label>'
                        '<label>Excel 文件<input name="file" type="file" accept=".xlsx" required></label>'
                        '<button>上传并预览</button></form></section>')
                self.send(self.render_page('导入案件 Excel', body, active_nav='ledger'))
            elif u.path == '/ledger-columns.js':
                self.send((ROOT/'ledger-columns.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif u.path in ('/case', '/new'):
                draft = u.path == '/new'
                scope = case_view(q)
                folder = None
                if draft:
                    if is_workspace(scope):
                        self.redirect(ledger_url({'management':'1'}, folder=scope.get('folder')))
                        return
                    cid = None
                    c = dict.fromkeys(['number','name','inventors','department','assignee','application_number','rating', *(key for key, _ in STEPS)], '')
                    c.update(type=TYPES[0], custom_progress=DEFAULT_PROGRESS)
                else:
                    cid = int(q['id'])
                    c = db.execute("SELECT * FROM cases WHERE id=? AND deleted_at=''", (cid,)).fetchone()
                    if not c:
                        raise LookupError('案件不存在或已移到回收站')
                    folder = workspace_membership(db, cid, scope)
                body = ('<nav class="case-jump" aria-label="案件详情导航"><a href="#case-information">案件信息</a>'
                        '<a href="#s0">办理节点</a><a href="#comparisons">检索对比文件</a><a href="#attachments">附件与版本</a>'
                        '<a href="#records">办理记录</a><a href="#deadline-list">期限清单</a>')
                if not draft:
                    body += f'<a href="/literature?case_id={cid}">关联文献</a><a href="#case-memo">备忘录</a><a href="/oa?case={cid}">OA 管理</a>'
                if is_workspace(scope):
                    back = esc(ledger_url(scope, management='1'))
                    label = '返回文件夹：'+folder['name'] if folder else '返回工作空间'
                    body += f'<a href="{back}">{esc(label)}</a><a href="/case?id={cid}">在案件总览打开</a>'
                body += '</nav>'
                body += '<div class="flow" aria-label="办理节点进度">'+''.join(
                    f'<a href="#s{i}" class="{"has-date" if c[key] else ""}"><strong>{i+1}. {label}</strong><span>{esc(c[key]) or "待补录"}</span></a>'
                    for i,(key,label) in enumerate(STEPS))+'</div>'
                context = ledger_context(scope)+f'<input type="hidden" name="id" value="{cid}">' if not draft else ''
                submit = '创建案件' if draft else '保存案件信息'
                information = '先保存案件信息，再填写办理日期或上传文件。' if draft else '修改案号不会改变附件、记录和期限的关联。'
                cancel = ''
                if draft:
                    cancel = '<a href="/">取消</a>'
                rating_field = '<label>评级'+select('rating', ('', *RATINGS), c['rating'], empty_label=UNRATED)+'</label>'
                filed_field = field('filed_date', '立案日', dt.date.today().isoformat(), kind='date') if draft else ''
                custom_fields = case_custom_fields(db, cid)
                body += f'<section class="case-information" id="case-information"><h2>案件信息</h2><p>当前进度：{esc(progress(c))}</p><form action="/save" method="post">{context}'+field('number','案号（可稍后补录）',c['number'])+field('name','案件名称',c['name'],required=True)+field('inventors','发明人（多人可用顿号分隔）',c['inventors'])+field('department','部门',c['department'])+field('assignee','处理人',c['assignee'])+'<label>类型'+select('type',TYPES,c['type'])+'</label>'+filed_field+'<label>当前进度'+select('custom_progress',PROGRESS_OPTIONS,progress(c))+f'</label>{rating_field}{custom_fields}<button>{submit}</button>{cancel}</form><small>{esc(information)}</small></section>'
                if not draft:
                    body += ('<section class="case-memo" id="case-memo"><h2>备忘录</h2>'
                             f'<form action="/memo/save" method="post">{context}'
                             f'<textarea aria-label="备忘录内容" name="memo_text" rows="4">\n{esc(c["memo_text"])}</textarea>'
                             '<button>保存备忘录</button></form></section>')
                date_labels = ['接收日期', '立案日', '完成日期', '完成日期', '完成日期', '实际申请日']
                comps = db.execute('SELECT * FROM comparisons WHERE case_id=?',(cid,)).fetchall()
                comparison_select = self.comparison_select(comps)
                attachment_counts = dict(db.execute('''SELECT a.category, COUNT(*) FROM attachments a
                    LEFT JOIN folder_hidden_attachments h ON h.attachment_id=a.id AND h.folder_id=?
                    WHERE a.case_id=? AND h.attachment_id IS NULL GROUP BY a.category''',
                    (folder['id'] if folder else 0, cid)))
                body += '<div class="stage-row" role="region" aria-label="办理节点" tabindex="0">'
                for i, ((key, label), date_label) in enumerate(zip(STEPS, date_labels)):
                    body += f'<section class="stage-card" id="s{i}"><h2>{i+1}. {label}</h2>'
                    category = STAGE_CATEGORIES.get(key, '申请文件' if key == 'application_date' else None)
                    if not draft and category:
                        count = attachment_counts.get(category, 0)
                        status = f'已上传 {count} 个附件' if count else '未上传附件'
                        style = 'submitted' if count else 'claims'
                        body += (f'<a class="stage-attachment-status status-badge status-{style}" '
                                 f'href="#attachment-category-{CATEGORIES.index(category)}" '
                                 f'aria-label="{category}：{status}">{status}</a>')
                    body += '<fieldset disabled>' if draft else f'<form action="/stage" method="post">{context}<input type="hidden" name="stage" value="{key}">'
                    body += field('date', date_label, c[key], kind='date')
                    if i==5:
                        body += field('application_number','申请号（选填）',c['application_number'])
                    body += '<button>保存此节点</button>'+('</fieldset>' if draft else '</form>')
                    if not draft and i==2:
                        body += '<a href="#comparisons">管理对比文件</a>'
                    if not draft and key in STAGE_CATEGORIES:
                        body += self.stage_upload(context, STAGE_CATEGORIES[key], comparison_select)
                    if not draft and key == 'received_date':
                        body += (f'<form class="disclosure-editor" action="/disclosure/save" method="post">{context}'
                                 f'<label>交底内容<textarea name="disclosure_text" rows="5">\n{esc(c["disclosure_text"])}</textarea></label>'
                                 '<button>保存交底内容</button></form>')
                    body += '</section>'
                body += '</div>'
                if draft:
                    body += ('<section id="comparisons"><h2>检索对比文件</h2><p class="muted">保存案件后可登记对比文件。</p></section>'
                             '<section id="attachments"><h2>附件与版本</h2><p class="muted">保存案件后可上传文件。</p></section>'
                             '<section><h2>添加手动期限</h2><p class="muted">保存案件后可登记期限。</p></section>'
                             '<section id="records"><h2>办理记录</h2><p class="muted">暂无记录。</p></section>'
                             '<section id="deadline-list"><h2>期限清单</h2><p class="muted">暂无期限。</p></section>')
                    self.send(self.render_page('新建立案', body))
                    return
                body += '<section id="comparisons"><h2>检索对比文件</h2>'
                for comp in comps:
                    body += f'<h3>对比文件 #{comp["id"]} · {esc(comp["publication"])}</h3><form action="/comparison" method="post">{context}<input type="hidden" name="comparison_id" value="{comp["id"]}">'+self.comp_fields(comp)+'<button>保存对比文件</button></form>'
                body += f'<details><summary>新增对比文件</summary><form action="/comparison" method="post">{context}'+self.comp_fields({})+'<button>添加对比文件</button></form></details></section>'
                body += self.case_attachments(db, cid, scope, folder, context, comparison_select)
                body += self.deadline_form(context)+self.case_records(db, cid)
                body += self.deadline_table(db, cid, scope)
                self.send(self.render_page(display_number(c['number'])+' · '+c['name'], body, case_detail=True,
                                           active_nav='workspace' if is_workspace(scope) else 'ledger'))
            elif u.path == '/folders/remove/confirm':
                view = submitted_view(q)
                folder, cases = workspace_removal(db, view, (q['id'],))
                self.send(confirm_case_selection(cases, view, folder, render=self.render_page))
            elif u.path in ('/folders/rename', '/folders/delete', '/folders/organize', '/folders/create-child'):
                folder = db.execute('SELECT * FROM folders WHERE id=?', (int(q.get('folder_id', '0')),)).fetchone()
                if not folder:
                    raise LookupError('案件文件夹不存在')
                if u.path == '/folders/rename':
                    self.send(self.render_page('重命名文件夹', folder_rename_form(folder['id'], folder['name']), active_nav='workspace'))
                    return
                if u.path == '/folders/organize':
                    action = q.get('action')
                    if action not in ('move', 'copy'):
                        raise ValueError('请选择移动或复制文件夹')
                    title, body = folder_organize_page(db, folder, action)
                    self.send(self.render_page(title, body, active_nav='workspace'))
                    return
                if u.path == '/folders/create-child':
                    body = (f'<section><p>父文件夹 · {esc(folder["name"])}</p><form action="/folders/create" method="post">'
                            f'<input type="hidden" name="parent_id" value="{folder["id"]}">'
                            '<label>子文件夹名称<input name="folder_name" maxlength="80" required autofocus></label>'
                            f'<a href="/workspace?folder={folder["id"]}">取消</a><button>创建子文件夹</button></form></section>')
                    self.send(self.render_page('新建子文件夹', body, active_nav='workspace'))
                    return
                count = db.execute('SELECT COUNT(*) FROM folder_cases WHERE folder_id=?', (folder['id'],)).fetchone()[0]
                children = folder_descendants(db, folder['id'])
                child_notice = f'<p>同时删除 {len(children)} 个下级文件夹及其中的案件归属。</p>' if children else ''
                name = esc(folder['name'])
                body = (f'<section><p>删除文件夹 <strong>{name}</strong>？</p>'
                        f'<p>将移除这个文件夹和其中 {count} 条案件归属。案件总览里的案件、附件和其他文件夹会保留。</p>'
                        f'{child_notice}<form method="post" action="/folders/delete">'
                        f'<input type="hidden" name="folder_id" value="{folder["id"]}">'
                        f'<input type="hidden" name="descendants" value="{",".join(map(str, children))}">'
                        f'<input type="hidden" name="folder_name" value="{name}">'
                        f'<a href="/workspace?folder={folder["id"]}">取消</a> '
                        '<button class="button-danger">确认删除文件夹</button></form></section>')
                self.send(self.render_page('删除文件夹', body, active_nav='workspace'))
            elif u.path == '/case/delete':
                view = submitted_view(q)
                require_main_ledger(view)
                case = db.execute("SELECT id, number, name FROM cases WHERE id=? AND deleted_at=''", (int(q['id']),)).fetchone()
                if not case:
                    raise LookupError('案件不存在或已移到回收站')
                cancel = esc(ledger_url(view, edit='1'))
                body = (f'<section><p>将 <strong>{esc(display_number(case["number"]))} · {esc(case["name"])}</strong> 移到回收站？</p>'
                        '<p>案件会从案件总览和所有文件夹中移除。可在回收站恢复整件案件。</p>'
                        f'<form action="/case/delete" method="post"><input type="hidden" name="id" value="{case["id"]}">'
                        +ledger_context(view)+f'<a href="{cancel}">取消</a><button>确认删除案件</button></form></section>')
                self.send(self.render_page('删除案件', body))
            elif u.path == '/trash':
                cases = db.execute("SELECT id, number, name, deleted_at FROM cases WHERE deleted_at!='' ORDER BY deleted_at DESC, id DESC").fetchall()
                body = '<section><p><a href="/workspace">返回工作空间</a></p>'
                if cases:
                    body += '<div class="scroll"><table><tr><th>案号</th><th>案件名称</th><th>删除时间</th><th>操作</th></tr>'
                    for case in cases:
                        body += (f'<tr><td>{esc(display_number(case["number"]))}</td><td>{esc(case["name"])}</td><td>{esc(case["deleted_at"])}</td>'
                                 f'<td><form action="/case/restore" method="post"><input type="hidden" name="id" value="{case["id"]}">'
                                 '<button>恢复案件</button></form></td></tr>')
                    body += '</table></div>'
                else:
                    body += '<p>回收站为空。</p>'
                self.send(self.render_page('案件回收站', body+'</section>'))
            elif u.path == '/oa':
                self.send(self.render_page('OA 管理', oa_page(db, q), active_nav='oa'))
            elif u.path in ('/oa/new', '/oa/case/edit'):
                oa_case = None
                if u.path == '/oa/case/edit':
                    oa_case = db.execute('SELECT * FROM oa_cases WHERE id=?', (int(q['id']),)).fetchone()
                    if not oa_case:
                        raise LookupError('OA 专用案件不存在')
                self.send(self.render_page('编辑 OA 案件' if oa_case else '新建 OA 案件', oa_case_form(oa_case), active_nav='oa'))
            elif u.path == '/deadlines':
                self.send(self.render_page('专利期限', '<p>手动登记期限，系统不推算法定期限。未完成事项按日期标记。</p>'+self.deadline_table(db), active_nav='ledger'))
            elif u.path == '/literature/pdf':
                pdf = db.execute('SELECT name,content FROM literature_pdf_files WHERE id=?', (q.get('id', ''),)).fetchone()
                if not pdf:
                    raise LookupError('PDF 不存在')
                self.send(pdf['content'], 'application/pdf', filename=None if q.get('view') == '1' else pdf['name'])
            elif u.path == '/literature/template':
                self.send('公开号,专利名称,链接,标签\r\n'.encode('utf-8-sig'), 'text/csv; charset=utf-8', filename='专利文献导入模板.csv')
            elif u.path == '/literature':
                self.send(self.render_page('专利文献库', literature.page(db, q, literature.user_key(self)), active_nav='literature'))
            elif u.path == '/patent-research':
                record = patent_research.find_record(db, q['edit']) if q.get('edit') else None
                if record or q.get('new') == '1':
                    title = '编辑调研记录' if record else '添加调研专利'
                    body = patent_research.record_editor(db, record)
                else:
                    title, body = '原调研记录', patent_research.research_page(db, q)
                new_note = '<div class="project-control-row"><a class="button" href="/patent-notes/?quick=1">＋ 新建留痕</a></div>'
                self.send(self.render_page(title, new_note+body, active_nav='patent-research', show_heading=False))
            elif u.path == '/patent-research/file':
                attachment = patent_research.find_file(db, q.get('id'))
                self.send(attachment['content'], 'application/octet-stream', filename=attachment['name'])
            elif u.path == '/patent-research/text':
                self.send(self.render_page('调研资料正文', patent_research.text_page(db, q.get('id')), active_nav='patent-research'))
            elif u.path == '/patent-research/delete':
                record = patent_research.find_record(db, q.get('id'))
                self.send(self.render_page('删除调研记录', patent_research.delete_page(record), active_nav='patent-research'))
            elif u.path == '/project-ui.js':
                self.send((ROOT/'project-ui.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif u.path == '/reading.js':
                self.send((ROOT/'reading.js').read_bytes(), 'text/javascript; charset=utf-8')
            elif u.path == '/reading/figure':
                row = db.execute("""SELECT r.figure,r.image_type FROM case_reading r JOIN cases c ON c.id=r.case_id
                                   WHERE c.id=? AND c.deleted_at=''""",(q.get('id'),)).fetchone()
                if not row or row['figure'] is None:
                    raise LookupError('没有摘要附图')
                self.send(row['figure'],row['image_type'])
            elif u.path == '/reading/full':
                attachment = db.execute("""SELECT a.* FROM attachments a JOIN cases c ON c.id=a.case_id
                    WHERE a.id=? AND a.category='申请文件' AND c.deleted_at=''""",(q.get('id'),)).fetchone()
                if not attachment:
                    raise LookupError('没有申请文件')
                source = self.data_dir/'uploads'/attachment['stored']
                if not source.is_file():
                    raise LookupError('申请文件不存在')
                content = source.read_bytes()
                if content.startswith(b'%PDF-'):
                    self.send(content,'application/pdf')
                else:
                    self.send(content,'application/octet-stream',filename=attachment['name'])
            elif u.path == '/personal-projects':
                self.send(self.render_page('项目管理', personal_projects.projects_page(db, q.get('edit'), q.get('new') == '1', q.get('files'), q),
                                           active_nav='personal-projects'))
            elif u.path in ('/personal-projects/timeline','/personal-projects/reports','/personal-projects/settings'):
                route = u.path.rsplit('/',1)[1]
                title = {'timeline':'全局工作时间轴','reports':'工作汇报中心','settings':'项目设置'}[route]
                body = project_features.settings_page(db) if route=='settings' else project_features.reports_page(db,q,route=='reports')
                self.send(self.render_page(title,body,active_nav='personal-projects'))
            elif u.path == '/personal-projects/reports/export':
                report = db.execute('SELECT * FROM project_report_versions WHERE id=?',(q.get('id'),)).fetchone()
                if not report:
                    raise LookupError('汇报不存在')
                text = report['title']+'\n\n'+report['body']
                if q.get('format')=='print':
                    self.send('<!doctype html><meta charset="utf-8"><title>'+esc(report['title'])+'</title><article><pre style="white-space:pre-wrap;font:16px system-ui">'+esc(text)+'</pre></article>')
                elif q.get('format') in ('txt','md'):
                    self.send(text,'text/plain; charset=utf-8',filename='工作汇报.'+q['format'])
                elif q.get('format')=='docx':
                    self.send(project_features.report_word(report['title'],report['body']),
                              'application/vnd.openxmlformats-officedocument.wordprocessingml.document',filename='工作汇报.docx')
                elif q.get('format')=='xlsx':
                    self.send(project_features.report_excel(report),XLSX_MIME,filename='工作汇报.xlsx')
                else:
                    raise ValueError('无效的导出格式')
            elif u.path == '/personal-projects/entry-file':
                file = db.execute("""SELECT f.name,f.content FROM project_entry_files f JOIN project_entries e ON f.entry_id=e.id
                     JOIN personal_projects p ON p.id=e.project_id WHERE f.id=? AND e.deleted='' AND p.deleted=''""",(q.get('id'),)).fetchone()
                if not file:
                    raise LookupError('附件不存在')
                self.send(file['content'],'application/octet-stream',filename=file['name'])
            elif u.path == '/personal-projects/file':
                attachment = personal_projects.find_attachment(db, q.get('id'))
                self.send(attachment['content'], 'application/octet-stream', filename=attachment['name'])
            elif u.path == '/personal-projects/delete':
                project = personal_projects.find_project(db, q.get('id'))
                self.send(self.render_page('删除项目', personal_projects.delete_page(project), active_nav='personal-projects'))
            elif u.path == '/attachment':
                r = db.execute("SELECT a.* FROM attachments a JOIN cases c ON c.id=a.case_id WHERE a.id=? AND c.deleted_at=''", (int(q['id']),)).fetchone()
                if not r:
                    raise LookupError('附件不存在')
                folder = workspace_membership(db, r['case_id'], case_view(q))
                if folder and db.execute('SELECT 1 FROM folder_hidden_attachments WHERE folder_id=? AND attachment_id=?', (folder['id'], r['id'])).fetchone():
                    raise LookupError('附件已从此工作空间文件夹移出')
                try:
                    content = (self.data_dir/'uploads'/r['stored']).read_bytes()
                except FileNotFoundError:
                    raise LookupError('附件不存在') from None
                self.send(content,'application/octet-stream',filename=r['name'])
            elif u.path == '/folders/attachment/remove':
                scope = case_view(q)
                r = db.execute("SELECT a.* FROM attachments a JOIN cases c ON c.id=a.case_id WHERE a.stored=? AND c.deleted_at=''", (q.get('file'),)).fetchone()
                if not r:
                    raise LookupError('附件不存在')
                folder = workspace_membership(db, r['case_id'], scope)
                if not folder or not folder['direct_member']:
                    raise ValueError('请在案件直接归档的文件夹中移出附件')
                back = esc(case_url(r['case_id'], scope, '#attachments'))
                body = (f'<section><p>将 <strong>{esc(r["name"])}</strong> 从“{esc(folder["name"])}”移出？</p>'
                        '<p>原文件仍可在案件总览和其他有此附件的文件夹中查看。</p>'
                        f'<form action="/folders/attachment/remove" method="post"><input type="hidden" name="id" value="{r["case_id"]}">'
                        f'<input type="hidden" name="file" value="{esc(r["stored"])}">'+ledger_context(scope)+
                        f'<a href="{back}">取消</a><button class="button-secondary">确认移出附件</button></form></section>')
                self.send(self.render_page('移出工作空间附件', body, active_nav='workspace'))
            elif u.path == '/attachment/delete':
                if q.get('folder') or q.get('management') == '1':
                    raise ValueError('删除原附件只能在案件总览操作')
                r = db.execute("SELECT a.* FROM attachments a JOIN cases c ON c.id=a.case_id WHERE a.stored=? AND c.deleted_at=''", (q.get('file'),)).fetchone()
                if not r:
                    raise LookupError('附件不存在或已删除')
                self.send(self.render_page('删除附件', f'''<section><p>确认删除 <strong>{esc(r['name'])}</strong>？</p>
                    <p>分类：{esc(r['category'])}　上传时间：{esc(r['created'])}</p>
                    <p>删除的是案件原附件，所有工作空间中的这份附件也会移除。此操作无法在工作台撤销。</p>
                    <form action="/attachment/delete" method="post">
                    <input type="hidden" name="id" value="{r['case_id']}">
                    <input type="hidden" name="file" value="{esc(r['stored'])}">
                    <a href="/case?id={r['case_id']}#attachments">取消</a><button>确认删除</button></form></section>'''))
            elif u.path == '/personal-work/history':
                body = personal_work.history_page(db, q.get('year', ''), q.get('q', ''))
                self.send(self.render_page('个人工作历史', body, active_nav='personal-work'))
            elif u.path in ('/personal-work', '/personal-work/report', '/personal-work/delete'):
                date = personal_work.work_date(q['week']) if q.get('week') else dt.date.today()
                start, end = personal_work.work_week(date)
                entries = personal_work.week_entries(db, start, end)
                if u.path == '/personal-work/report':
                    if q.get('format') == 'xlsx':
                        self.send(weekly_workbook(entries), XLSX_MIME,
                                  filename=f'Weekly_IP-{start:%Y%m%d}-{end:%Y%m%d}.xlsx')
                    else:
                        report = personal_work.weekly_report(start, end, entries).encode('utf-8-sig')
                        self.send(report, 'text/plain; charset=utf-8', filename=f'个人工作周报-{start}.txt')
                    return
                if u.path == '/personal-work/delete':
                    entry = next((item for item in entries if str(item['id']) == q.get('entry_id')), None)
                    if not entry:
                        raise LookupError('这一周没有该工作记录')
                    self.send(self.render_page('删除工作记录', personal_work.delete_page(entry, start), active_nav='personal-work'))
                    return
                entry = None
                if q.get('edit'):
                    entry = next((item for item in entries if str(item['id']) == q['edit']), None)
                    if not entry:
                        raise LookupError('这一周没有该工作记录')
                body = personal_work.work_page(start, end, entries, entry, generate=q.get('report') == '1')
                self.send(self.render_page('个人工作', body, active_nav='personal-work'))
            elif u.path == '/export' and q.get('with_files') == '1':
                self.send_application_bundle(db, ledger_cases(db, {}))
            elif u.path == '/export':
                cases = db.execute("SELECT * FROM cases WHERE deleted_at='' ORDER BY id")
                self.send(ledger_workbook(cases), XLSX_MIME, filename='专利案件总览.xlsx')
            elif u.path == '/backup':
                # Serialize backup and uploads against all mutations.
                with MUTATION_LOCK:
                    out = io.BytesIO()
                    snapshot = self.data_dir / ('snapshot-'+uuid.uuid4().hex+'.sqlite3')
                    try:
                        dest = sqlite3.connect(snapshot)
                        try:
                            db.backup(dest)
                        finally:
                            dest.close()
                        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
                            z.write(snapshot,'patents.sqlite3')
                            for row in db.execute('SELECT stored FROM attachments'):
                                p = self.data_dir / 'uploads' / row['stored']
                                if p.is_file():
                                    z.write(p,'uploads/'+p.name)
                            relative = self.data_dir.relative_to(self.server.data_root).as_posix()
                            target = 'data' if relative == '.' else 'data/' + relative
                            notes = self.data_dir/'patent-notes'/'notes.sqlite3'
                            if notes.is_file():
                                with tempfile.TemporaryFile() as notes_archive:
                                    self.server.notes_runtime(self.data_dir).store.backup(notes_archive)
                                    notes_archive.seek(0)
                                    with z.open('patent-notes.zip','w') as packed:
                                        shutil.copyfileobj(notes_archive,packed)
                            z.writestr('恢复说明.txt', f'本备份只包含当前账户的业务数据。停止程序并保留现有 data 文件夹副本后，将本备份中的 patents.sqlite3 和 uploads 一起恢复至 {target}。备份没有附件时请使用空的 uploads 文件夹。若使用自定义数据目录，以该目录替代 data。账户注册表位于 data/.accounts，请保留原文件。若有 patent-notes.zip，请按 README 的专利留痕说明独立校验与恢复。')
                    finally:
                        snapshot.unlink(missing_ok=True)
                self.send(out.getvalue(),'application/zip',filename='专利完整备份-'+dt.date.today().isoformat()+'.zip')
            else:
                raise LookupError('页面不存在')

    def comparison_select(self, comparisons):
        options = ''.join(f'<option value="{r["id"]}">#{r["id"]} {esc(r["publication"])} {esc(r["title"])}</option>' for r in comparisons)
        return '<select name="comparison_id"><option value="">无</option>'+options+'</select>'

    def reading_view(self,db,cases,view,folder_id,sort,direction,page_number,pages,size,editing,offset):
        final = final_application_files(db,folder_id)
        data = case_reading.read_rows(db,[c['id'] for c in cases])
        display_url = ledger_url(view,display='reading')
        list_url = ledger_url(view,display='list',reading_starred=None)
        switches = (f'<a class="button button-secondary" href="{esc(list_url)}" data-reading-mode="list">列表模式</a> '
                    '<strong>图文阅览</strong>')
        search = filter_conditions(view,{})
        sort_fields = {**{key:label for key,label in LEDGER_COLUMNS},'':'默认顺序'}
        sorting = ''.join(f'<a class="chip" href="{esc(ledger_url(view,sort=key,order="asc" if sort!=key or direction=="desc" else "desc",page=None))}">'
                          f'{esc(label)}{(" ↑" if direction=="asc" else " ↓") if sort==key and key else ""}</a>' for key,label in sort_fields.items())
        if editing:
            controls = f'<button form="reading-edit">保存修改</button> <a class="button button-secondary" href="{esc(display_url)}">取消修改</a>'
        else:
            starred_only = view.get('reading_starred')=='1'
            star_url = esc(ledger_url(view,reading_starred=None if starred_only else '1',page=None))
            controls = f'<a class="button button-secondary" href="{star_url}">{"显示全部结果" if starred_only else "只看收藏"}</a>'
        body = f'<section class="ledger reading-panel"><div class="reading-toolbar">{switches}{controls}</div>{search}'
        body += '<div class="reading-toolbar" aria-label="排序方式">'+sorting+'</div>'
        if not editing:
            body += ('<div class="reading-toolbar"><label>阅览密度<select id="reading-density"><option value="standard">标准</option>'
                     '<option value="compact">紧凑</option><option value="full">完整</option></select></label>'
                     '<label>标准模式行数<input type="number" id="reading-lines" min="2" max="20" value="5"></label>'
                     '<label>附图比例<input type="range" id="reading-width" min="15" max="45" value="27"></label>'
                     '<label><input type="checkbox" id="reading-images" checked>显示摘要附图</label>'
                     '<button type="button" class="button-secondary" data-reading-all="open">展开全部</button>'
                     '<button type="button" class="button-secondary" data-reading-all="close">收起全部</button>'
                     '<form method="post" action="/reading/initialize">'+ledger_context(view)
                     +'<button>初始化历史案件（每批 20 件）</button></form>'
                     '<details><summary>显示字段</summary><div class="reading-toolbar">'
                     +''.join(f'<label><input type="checkbox" data-reading-field-toggle="{key}" checked>{label}</label>'
                              for key,label in (('number','案号'),('name','案件名称'),('application_date','申请日'),
                                                ('department','部门'),('inventors','发明人'),('claim','第一权利要求'),('file','全文链接')))
                     +'</div></details></div>')
            if cases:
                body += ('<form id="reading-selection" class="reading-toolbar reading-bulk" method="post" action="/folders/choose">'
                         +ledger_context(view)
                         +'<label><input type="checkbox" id="reading-select-all">本页全选</label>'
                         '<span id="reading-selected-count" aria-live="polite">已选 0 件</span>'
                         '<button class="button-secondary" data-reading-selected disabled>保存到工作空间</button>'
                         '<button class="button-secondary" formaction="/export/selected" data-reading-selected disabled>导出所选 Excel</button>'
                         '</form>')
        if editing:
            body += '<form id="reading-edit" action="/reading/save" method="post" enctype="multipart/form-data">'+ledger_context(view)
        body += '<div id="reading-cards" class="scroll ledger-table-scroll reading-scroll" tabindex="0" role="region" aria-label="图文案件列表">'
        for index,case in enumerate(cases,offset+1):
            cid = case['id']
            files = db.execute("""SELECT a.id,a.name FROM attachments a LEFT JOIN folder_hidden_attachments h
                 ON h.attachment_id=a.id AND h.folder_id=? WHERE a.case_id=? AND a.category='申请文件'
                 AND h.attachment_id IS NULL ORDER BY a.id DESC""",(folder_id,cid)).fetchall()
            item = dict(data.get(cid,{}))
            preferred = item.get('source_id') if item else final.get(cid)
            available = {f['id'] for f in files}
            if preferred not in available:
                if preferred and item:
                    item.update(first_claim='',has_figure=0)
                preferred = None
            item['display_source'] = preferred
            comment = ''
            if not editing:
                saved_comment = db.execute('SELECT body FROM case_reading_comments WHERE case_id=?',(cid,)).fetchone()
                is_starred = db.execute('SELECT 1 FROM case_reading_stars WHERE case_id=?',(cid,)).fetchone() is not None
                star_label = '取消收藏' if is_starred else '收藏案件'
                star = (f'<form class="reading-star" method="post" action="/reading/star">{ledger_context(view)}'
                        f'<input type="hidden" name="case_id" value="{cid}">'
                        f'<input type="hidden" name="starred" value="{0 if is_starred else 1}">'
                        f'<button type="submit" aria-label="{star_label}" title="{star_label}" aria-pressed="{str(is_starred).lower()}">'
                        f'{"★" if is_starred else "☆"}</button></form>')
                comment = (f'<form class="reading-comment" method="post" action="/reading/comment">{ledger_context(view)}'
                           f'<input type="hidden" name="case_id" value="{cid}"><label>批注'
                           f'<textarea name="body" rows="2" maxlength="10000" placeholder="写下对这件专利的批注">{esc(saved_comment["body"] if saved_comment else "")}</textarea>'
                           '</label><button class="button-secondary">保存批注</button></form>')
            body += case_reading.card(index,case,item,case_url(cid,view),
                       '/reading/full?'+urlencode({'id':preferred}) if preferred else '',view.get('q',''),editing,files,comment,star if not editing else '')
        body += '</div>' if cases else '<p class="muted">暂无符合条件的案件。</p></div>'
        if editing:
            body += '</form>'
        else:
            body += ledger_pager(view,size,page_number,pages)
            edit_url = esc(display_url + ('&' if '?' in display_url else '?') + 'reading_edit=1')
            body += f'<div class="ledger-footer"><a class="button ledger-edit-toggle" href="{edit_url}">开启编辑</a></div>'
        return body+'</section>'

    def prepare_reading_upload(self, db, cid, aid, choose_primary):
        current = db.execute("""SELECT 1 FROM attachments WHERE case_id=? AND category='申请文件' AND id<>? LIMIT 1""",
                             (cid,aid)).fetchone()
        if current and not choose_primary:
            return
        db.execute("""INSERT INTO case_reading(case_id,source_id,status) VALUES(?,?,'等待提取')
            ON CONFLICT(case_id) DO UPDATE SET source_id=excluded.source_id, first_claim='',figure=NULL,image_type='',
                  extracted_at='',status='等待提取',manual_claim=0,manual_figure=0""",(cid,aid))
        if not hasattr(self,'reading_jobs'):
            self.reading_jobs = {}
        self.reading_jobs[cid] = aid
        if choose_primary:
            db.execute("""INSERT INTO final_application_files(case_id,attachment_id) VALUES(?,?)
                ON CONFLICT(case_id) DO UPDATE SET attachment_id=excluded.attachment_id""",(cid,aid))

    def start_reading_jobs(self):
        jobs = getattr(self,'reading_jobs',{})
        if not jobs:
            return
        directory = self.data_dir
        def process():
            for cid, aid in jobs.items():
                try:
                    with connect(directory) as db:
                        row = db.execute('SELECT * FROM attachments WHERE id=? AND case_id=?',(aid,cid)).fetchone()
                    if not row:
                        continue
                    extracted = case_reading.extract(directory/'uploads'/row['stored'],row['name'])
                    with MUTATION_LOCK, connect(directory) as db:
                        current = db.execute('SELECT source_id,status FROM case_reading WHERE case_id=?',(cid,)).fetchone()
                        if current and current['source_id']==aid and current['status']=='等待提取':
                            case_reading.refresh(db,directory,row,True,extracted)
                except (OSError,sqlite3.Error):
                    continue
        threading.Thread(target=process,daemon=True).start()

    def save_reading(self, db, fields, files, view):
        case_ids = [int(key[5:]) for key in fields if re.fullmatch(r'case_\d+', key)]
        if not case_ids:
            return
        allowed = {row['id'] for row in ledger_cases(db,view)}
        final = final_application_files(db, int(view.get('folder') or 0))
        for cid in case_ids:
            if cid not in allowed:
                raise ValueError('案件不在当前视图中，请重新打开图文阅览')
            existing = db.execute('SELECT * FROM cases WHERE id=?',(cid,)).fetchone()
            old = db.execute('SELECT * FROM case_reading WHERE case_id=?',(cid,)).fetchone()
            field_names = ('number','name','application_date','department','inventors')
            changed = {}
            for key in field_names:
                value = fields.get(f'{key}_{cid}','').strip()
                if key=='application_date' and value:
                    value = dt.date.fromisoformat(value).isoformat()
                if key=='department':
                    value = canonical_department(value)
                if value != (existing[key] or ''):
                    changed[key] = value or None if key=='number' else value
            if changed:
                if changed.get('number') and db.execute('SELECT 1 FROM cases WHERE id<>? AND number=?',(cid,changed['number'])).fetchone():
                    raise ValueError('案号已存在：'+changed['number'])
                db.execute('UPDATE cases SET '+','.join(key+'=?' for key in changed)+' WHERE id=?',(*changed.values(),cid))
            source = int(fields.get(f'source_{cid}') or 0) or None
            previous = old['source_id'] if old else final.get(cid)
            if source and not db.execute("""SELECT 1 FROM attachments a LEFT JOIN folder_hidden_attachments h
                    ON h.attachment_id=a.id AND h.folder_id=? WHERE a.id=? AND a.case_id=? AND a.category='申请文件'
                    AND h.attachment_id IS NULL""",(view.get('folder') or 0,source,cid)).fetchone():
                raise ValueError('主申请文件不属于当前案件')
            old_claim = old['first_claim'] if old else ''
            claim = fields.get(f'claim_{cid}','').replace('\r\n','\n')
            figure_upload = files.get(f'figure_{cid}',[])
            clear = fields.get(f'clear_{cid}')=='1'
            if clear and figure_upload and figure_upload[0][0]:
                raise ValueError('请在上传新图和清空图片之间选择一项')
            figure_change = bool(clear or (figure_upload and figure_upload[0][0]))
            if len(claim)>100000:
                raise ValueError('第一权利要求最多十万字符')
            if source!=previous and claim==old_claim and old and not old['manual_claim']:
                claim=''
            if claim!=old_claim or source!=previous or figure_change:
                db.execute('INSERT OR IGNORE INTO case_reading(case_id,source_id) VALUES(?,?)',(cid,source))
                if old and source!=previous:
                    db.execute("""UPDATE case_reading SET source_id=?,status='主申请文件已调整',
                        figure=CASE WHEN manual_figure THEN figure ELSE NULL END,
                        image_type=CASE WHEN manual_figure THEN image_type ELSE '' END WHERE case_id=?""",(source,cid))
                if claim!=old_claim:
                    db.execute('UPDATE case_reading SET first_claim=?,manual_claim=1 WHERE case_id=?',(claim,cid))
                if figure_change:
                    figure = None if clear else figure_upload[0][1]
                    mime = case_reading.image_type(figure) if figure else ''
                    if not clear and (not mime or len(figure)>12*1024*1024):
                        raise ValueError('摘要附图请选择 12 MB 内的 PNG、JPEG、GIF 或 WebP 文件')
                    db.execute('UPDATE case_reading SET figure=?,image_type=?,manual_figure=1 WHERE case_id=?',(figure,mime,cid))
                changed['阅读内容'] = True
            if changed:
                record(db,cid,'保存图文阅览：'+'、'.join(changed))

    def case_records(self, db, cid):
        records = db.execute('SELECT * FROM records WHERE case_id=? ORDER BY id DESC', (cid,))
        items = ''.join(f'<li>{esc(row["created"])} · {esc(row["detail"])}</li>' for row in records)
        return '<section id="records"><h2>办理记录</h2><ul>'+items+'</ul></section>'

    def case_attachments(self, db, cid, scope, folder, context, comparison_select):
        folder_id = folder['id'] if folder else 0
        rows = db.execute('''SELECT a.*, h.attachment_id IS NOT NULL AS hidden FROM attachments a
            LEFT JOIN folder_hidden_attachments h ON h.attachment_id=a.id AND h.folder_id=?
            WHERE a.case_id=? ORDER BY a.id DESC''', (folder_id, cid)).fetchall()
        body = '<section id="attachments"><h2>附件与版本</h2>'
        if folder and folder['direct_member']:
            body += f'<p class="muted">当前文件夹：{esc(folder["name"])}。移出附件仅影响此处的显示。</p>'
        if is_workspace(scope):
            body += '<p class="muted">在这里上传的附件会同步显示在案件总览。</p>'
        category_choices = ''.join(
            f'<label><input type="radio" name="category" value="{esc(category)}"'
            f'{" checked" if i == 0 else ""}>{esc(category)}</label>'
            for i, category in enumerate(CATEGORIES)
        )
        body += ('<p class="muted">每批可选多个文件，使用同一分类。每份文件单独保存，单批上传总上限 50 MB。</p>'
                 '<form action="/upload" method="post" enctype="multipart/form-data">'+context+
                 '<fieldset class="attachment-category-picker"><legend>分类</legend>'
                 f'<div>{category_choices}</div></fieldset><label>关联对比文件（仅对比文件分类）'+comparison_select+
                 '</label><label>选择文件（可多选）<input type="file" name="file" multiple required></label>'
                 '<label><input type="checkbox" name="reading_primary" value="1">将最后选中的申请文件设为主文件并刷新图文内容</label>'
                 '<button>上传文件</button></form>')
        preferred = db.execute('SELECT attachment_id FROM final_application_files WHERE case_id=?', (cid,)).fetchone()
        final_id = preferred['attachment_id'] if preferred else next(
            (row['id'] for row in rows if row['category'] == '申请文件'), None)
        for index, category in enumerate(CATEGORIES):
            body += f'<h3 id="attachment-category-{index}">{category}</h3><ul>'
            for row in rows:
                if row['category'] != category or row['hidden']:
                    continue
                filename = esc(row['name'])
                download = esc(attachment_url(row['id'], scope))
                comparison = f' · 对比文件 #{row["comparison_id"]}' if row['comparison_id'] else ''
                body += f'<li><a href="{download}">{filename}</a> · {esc(row["created"])}{comparison}'
                if category == '申请文件':
                    if row['id'] == final_id:
                        badge = '最终申请文件' if preferred else '最终申请文件（默认）'
                        body += f' · <span class="status-badge status-submitted">{badge}</span>'
                    if not preferred or row['id'] != final_id:
                        body += (f' <form class="set-final-file" action="/attachment/final" method="post">{context}'
                                 f'<input type="hidden" name="file" value="{esc(row["stored"])}">'
                                 '<button class="button-secondary">设为最终申请文件</button></form>')
                if folder and folder['direct_member']:
                    remove = esc('/folders/attachment/remove?'+urlencode({'file':row['stored'], **scope}))
                    body += f' · <a href="{remove}" aria-label="从此文件夹移出 {filename}">从此文件夹移出</a>'
                elif not is_workspace(scope):
                    body += f' · <a class="overdue" href="/attachment/delete?file={esc(row["stored"])}" aria-label="删除 {filename}">删除</a>'
                body += '</li>'
            body += '</ul>'
        hidden = [row for row in rows if row['hidden']]
        if hidden:
            body += f'<details><summary>已从此文件夹移出的附件（{len(hidden)}）</summary><ul>'
            for row in hidden:
                body += (f'<li><form action="/folders/attachment/restore" method="post">{context}'
                         f'<input type="hidden" name="file" value="{esc(row["stored"])}">{esc(row["name"])}'
                         ' <button class="button-secondary">恢复到此文件夹</button></form></li>')
            body += '</ul></details>'
        return body+'</section>'

    def stage_upload(self, context, category, comparison_select):
        comparison_field = '<label>关联对比文件（选填）'+comparison_select+'</label>' if category == '对比文件' else ''
        return f'''<details class="stage-upload"><summary class="button">上传文件</summary>
            <form action="/upload" method="post" enctype="multipart/form-data">
                {context}
                <input type="hidden" name="category" value="{esc(category)}">
                {comparison_field}<label>选择文件（可多选）<input type="file" name="file" multiple required></label>
                <button>确认上传</button>
            </form></details>'''

    def comp_fields(self,c):
        return field('publication','公开号',c.get('publication','') if isinstance(c,dict) else c['publication'])+field('title','名称',c.get('title','') if isinstance(c,dict) else c['title'])+''.join(f'<label>{label}<textarea name="{key}">{esc(c.get(key, "") if isinstance(c,dict) else c[key])}</textarea></label>' for key,label in [('relevant','相关权利要求或附图'),('differences','区别特征')])

    def deadline_form(self,context):
        return f'<section><h2>添加手动期限</h2><form action="/deadline" method="post">{context}'+field('title','事项（答复、缴费等）',required=True)+field('due','到期日',kind='date',required=True)+'<button>添加期限</button></form></section>'

    def deadline_table(self,db,cid=None,scope=None):
        scope = scope or {}
        context = ledger_context(scope)
        rows = db.execute("SELECT d.*, c.number FROM deadlines d JOIN cases c ON c.id=d.case_id WHERE c.deleted_at='' "+('AND case_id=? ' if cid else '')+'ORDER BY done,due', (cid,) if cid else ()).fetchall()
        body = '<section id="deadline-list"><h2>期限清单</h2><div class="scroll"><table><tr><th>案件</th><th>事项</th><th>到期日</th><th>状态</th>'
        body += '<th>操作</th></tr>'
        for r in rows:
            days = (dt.date.fromisoformat(r['due'])-dt.date.today()).days
            status = '已完成' if r['done'] else ('已逾期' if days<0 else ('未来30天内到期' if days<=30 else '待到期'))
            href = esc(case_url(r['case_id'], scope))
            body += f'<tr><td><a href="{href}">{esc(display_number(r["number"]))}</a></td><td>{esc(r["title"])}</td><td>{r["due"]}</td><td class="{"overdue" if status=="已逾期" else ""}">{status}</td>'
            body += f'<td><form action="/toggle" method="post">{context}<input type="hidden" name="deadline_id" value="{r["id"]}"><button>{"重新打开" if r["done"] else "标记完成"}</button></form></td>'
            body += '</tr>'
        return body+'</table></div></section>'

    def do_POST(self):
        if not self.check_host():
            return
        path = urlsplit(self.path).path
        public = path in AUTH_TITLES
        if not public and not self.authorize():
            return
        if path.startswith('/patent-notes/'):
            self.serve_notes()
            return
        try:
            # Block cross-origin browser form submissions to the local service.
            origin = self.headers.get('Origin')
            if origin and origin != 'http://'+self.headers.get('Host',''):
                raise ValueError('拒绝跨来源请求')
            size = int(self.headers.get('Content-Length','0'))
            if size < 0 or size > (16_384 if public else 50*1024*1024):
                raise ValueError('上传超过 50 MB 限制')
            raw = self.rfile.read(size)
            files = {}
            if self.headers.get('Content-Type','').startswith('multipart/form-data'):
                msg = BytesParser(policy=default).parsebytes(('Content-Type: '+self.headers['Content-Type']+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+raw)
                f = {}
                for part in msg.iter_parts():
                    key = part.get_param('name',header='content-disposition')
                    filename = part.get_filename()
                    if filename is not None:
                        name = filename.replace('\\','/').split('/')[-1]
                        files.setdefault(key, []).append((name, part.get_payload(decode=True)))
                    else:
                        f[key] = part.get_payload(decode=True).decode('utf-8')
            else:
                params = parse_qs(raw.decode(), keep_blank_values=True)
                untrimmed = {'/disclosure/save': 'disclosure_text', '/memo/save': 'memo_text',
                             '/patent-research/save': 'notes'}.get(path)
                f = {k:(v[0] if public or k == untrimmed or (path == '/patent-research/save' and k == 'comment') else v[0].strip())
                     for k,v in params.items()}
                if not public and 'view_department' in params:
                    f['view_department'] = department_filters(params['view_department'])
                if not public and 'view_rating' in params:
                    f['view_rating'] = rating_filters(params['view_rating'])
                if not public:
                    for key in ('view_assignees', 'view_status', 'view_inventor', 'view_year', 'view_missing_attachment'):
                        if key in params:
                            f[key] = tuple(dict.fromkeys(value for value in params[key] if value))
                    for key, values in params.items():
                        if key.startswith('view_') and CUSTOM_FILTER_FIELD.fullmatch(key[5:]):
                            f[key] = tuple(dict.fromkeys(value for value in values if value))
                if path in ('/cases/delete/confirm', '/cases/delete', '/folders/remove/confirm', '/folders/remove',
                            '/folders/choose', '/folders/transfer', '/export/selected', '/export/selected-with-files',
                            '/cases/batch-edit', '/cases/batch-edit/apply'):
                    f['case_ids'] = params.get('case_ids', [])
                if path == '/literature/batch':
                    f['document_ids'] = params.get('document_ids', [])
                if path in ('/patent-research/export', '/patent-research/move'):
                    f['research_ids'] = params.get('research_ids', [])
                if path == '/personal-projects/action':
                    f['project_ids'] = params.get('project_ids', [])
                if path == '/personal-projects/reports/generate':
                    f['entry_ids'] = params.get('entry_ids', [])
            submitted = f.get('_session', '')
            if not public and (not submitted.isascii() or not hmac.compare_digest(submitted, form_token(self.session_token()))):
                raise ValueError('登录状态已变化，请刷新页面后重试。')
            if public or path == '/logout':
                self.auth_post(path, f)
                return
            with MUTATION_LOCK:
                self.post(path,f,files)
        except (ValueError, KeyError, sqlite3.IntegrityError) as e:
            message = '案号已存在，请使用其他案号。' if isinstance(e,sqlite3.IntegrityError) and 'cases.number' in str(e) else str(e)
            self.send(self.render_page('保存失败',f'<section>{esc(message)}<p><a href="/">返回工作台</a></p></section>'),status=400)

    def post(self,path,f,files):
        if path.startswith('/literature/'):
            with connect(self.data_dir) as db:
                literature.post(self, path, f, files, db)
            return
        cid = int(f.get('id') or 0)
        scope = case_view(submitted_view(f))
        if path in SHARED_CASE_ACTIONS or path in ('/cases/batch-edit', '/cases/batch-edit/apply'):
            scope = {**case_view(f), **scope}
        if (is_workspace(scope) or is_workspace(case_view(f))) and path not in WORKSPACE_ACTIONS:
            raise ValueError('此操作请在案件总览办理')
        if is_workspace(scope) and path in SHARED_CASE_ACTIONS and path != '/toggle' and not cid:
            raise ValueError('请从工作空间选择已有案件')
        if path in ('/patent-research/export', '/patent-research/move'):
            with connect(self.data_dir) as db:
                records = patent_research.selected_records(db, f.get('research_ids', ()))
                if path == '/patent-research/export':
                    with tempfile.TemporaryFile() as bundle:
                        patent_research.archive_records(db, records, bundle)
                        size = bundle.tell()
                        bundle.seek(0)
                        self.send(bundle, 'application/zip', filename='所选专利调研资料.zip', length=size)
                    return
                folder = patent_research.move_records(db, records, f.get('destination', ''))
            self.redirect('/patent-research?'+urlencode({'folder': folder}))
            return
        if path == '/patent-research/import':
            with connect(self.data_dir) as db:
                results = patent_research.import_pdfs(db, files.get('file', ()))
            self.send(self.render_page('PDF 导入结果', patent_research.import_results(results), active_nav='patent-research'))
            return
        if path in ('/patent-research/save', '/patent-research/delete'):
            destination = '/patent-research'
            with connect(self.data_dir) as db:
                if path == '/patent-research/save':
                    record_id = patent_research.save_record(db, f, files.get('file', ()))
                    destination += f'?edit={record_id}'
                else:
                    patent_research.delete_record(db, f.get('research_id'))
            self.redirect(destination)
            return
        if path in ('/personal-projects/action','/personal-projects/entry','/personal-projects/reports/generate','/personal-projects/reports/save'):
            route = path.rsplit('/',1)[1]
            with MUTATION_LOCK, connect(self.data_dir) as db:
                if route=='generate':
                    body = project_features.generate_report(db,f)
                elif route=='save':
                    snapshot = project_features.save_report(db,f)
                elif route=='entry':
                    pid = project_features.entry_action(db,f,files.get('file',()))
                else:
                    pid = project_features.action(db,f)
            if route=='generate':
                self.send(self.render_page('工作汇报',body,active_nav='personal-projects'))
            elif route=='save':
                self.redirect(f'/personal-projects/reports?snapshot={snapshot}&saved=1')
            elif route=='entry':
                self.redirect(f'/personal-projects?detail={pid}&saved=1#project-{pid}')
            else:
                destination = '/personal-projects'
                if f.get('operation')=='settings':
                    destination += '/settings'
                elif f.get('operation')=='restore':
                    destination += '?view=trash'
                self.redirect(destination)
            return
        if path in ('/reading/preference','/reading/initialize','/reading/save','/reading/comment','/reading/star'):
            view = submitted_view(f)
            with MUTATION_LOCK, connect(self.data_dir) as db:
                if path=='/reading/preference':
                    if f.get('display') not in ('reading','list'):
                        raise ValueError('无效的阅览模式')
                    db.execute("""INSERT INTO ledger_preferences(name,value) VALUES('display',?)
                        ON CONFLICT(name) DO UPDATE SET value=excluded.value""",(f['display'],))
                elif path=='/reading/initialize':
                    count = case_reading.initialize(db,self.data_dir,20)
                elif path in ('/reading/comment','/reading/star'):
                    cid = int(f.get('case_id') or 0)
                    if not any(c['id']==cid for c in ledger_cases(db,view)):
                        raise ValueError('案件不在当前视图中')
                    if path=='/reading/star':
                        if f.get('starred')=='1':
                            db.execute('INSERT OR IGNORE INTO case_reading_stars(case_id) VALUES(?)',(cid,))
                        else:
                            db.execute('DELETE FROM case_reading_stars WHERE case_id=?',(cid,))
                    else:
                        body = f.get('body','')
                        if len(body)>10000:
                            raise ValueError('批注最多可保存 10000 字符')
                        db.execute("""INSERT INTO case_reading_comments(case_id,body) VALUES(?,?)
                            ON CONFLICT(case_id) DO UPDATE SET body=excluded.body""",(cid,body))
                else:
                    self.save_reading(db,f,files,view)
            if path=='/reading/preference':
                self.send('{"ok":true}','application/json')
            elif path=='/reading/initialize':
                self.send(self.render_page('图文阅览初始化',f'<section><p>本次已处理 {count} 件历史案件。</p>'
                    f'<a href="{esc(ledger_url(view,display="reading"))}">返回图文阅览</a></section>'))
            elif path in ('/reading/comment','/reading/star'):
                self.redirect(ledger_url(view,display='reading',saved='1')+f'#reading-case-{cid}')
            else:
                self.redirect(ledger_url(view,display='reading',saved='1'))
            return
        if path in ('/personal-projects/save', '/personal-projects/delete', '/personal-projects/upload'):
            destination = '/personal-projects'
            with MUTATION_LOCK, connect(self.data_dir) as db:
                if path == '/personal-projects/save':
                    personal_projects.save_project(db, f)
                elif path == '/personal-projects/upload':
                    project_id = int(f.get('project_id') or 0)
                    uploads = files.get('file', ())
                    if not uploads:
                        raise ValueError('请先选择要上传的文件')
                    for upload in uploads:
                        personal_projects.add_attachment(db, project_id, upload)
                    destination += f'?files={project_id}#project-{project_id}'
                else:
                    personal_projects.delete_project(db, f.get('project_id'))
            self.redirect(destination)
            return
        for key in POST_DATE_FIELDS:
            if f.get(key):
                dt.date.fromisoformat(f[key])
        if path == '/personal-work/save':
            with connect(self.data_dir) as db:
                week = personal_work.save_entry(db, f)
            self.redirect('/personal-work?'+urlencode({'week': week.isoformat()})+'#work-records')
            return
        if path == '/personal-work/delete':
            with connect(self.data_dir) as db:
                entry_id = int(f.get('entry_id') or 0)
                entry = db.execute('SELECT work_date FROM personal_work_entries WHERE id=?', (entry_id,)).fetchone()
                if not entry:
                    raise ValueError('工作记录不存在或已删除')
                week, _ = personal_work.work_week(personal_work.work_date(entry['work_date']))
                db.execute('DELETE FROM personal_work_entries WHERE id=?', (entry_id,))
            self.redirect('/personal-work?'+urlencode({'week': week.isoformat()})+'#work-records')
            return
        with connect(self.data_dir) as db:
            if path in ('/ledger/attachment-import/preview', '/ledger/attachment-import/commit'):
                self.handle_attachment_import(db, path, f, files)
                return
            if path == '/ledger/sort':
                column, _, order = f.get('sort_choice', '').partition(':')
                if column not in dict(ledger_columns(db)) or order not in ('asc', 'desc', 'none'):
                    raise ValueError('请选择有效的排序列和方向')
                if order == 'none':
                    db.execute("DELETE FROM ledger_preferences WHERE name IN ('sort', 'order')")
                else:
                    db.executemany('''INSERT INTO ledger_preferences(name,value) VALUES(?,?)
                                      ON CONFLICT(name) DO UPDATE SET value=excluded.value''',
                                   (('sort', column), ('order', order)))
                db.commit()
                self.redirect(ledger_url(submitted_view(f), sort='', order='', page=''))
                return
            if path == '/ledger/page-size':
                size = f.get('page_size')
                if size not in LEDGER_PAGE_SIZES:
                    raise ValueError('请选择有效的每页显示数量')
                db.execute("""INSERT INTO ledger_preferences(name,value) VALUES('page_size',?)
                              ON CONFLICT(name) DO UPDATE SET value=excluded.value""", (size,))
                db.commit()
                self.redirect(ledger_url(submitted_view(f), page_size='', page=''))
                return
            if path == '/ledger/import/preview':
                uploads = files.get('file', ())
                if len(uploads) != 1 or not uploads[0][0].lower().endswith('.xlsx') or not uploads[0][1]:
                    raise ValueError('请选择一个 .xlsx 文件')
                _, workbook = uploads[0]
                patent_type = f.get('type')
                if patent_type not in TYPES:
                    raise ValueError('请选择有效的专利类型')
                custom_columns = custom_ledger_columns(db)
                fields = {**IMPORT_FIELDS, **custom_columns}
                matched, ignored, entries = read_cases(workbook, fields)
                preview_columns = {key: label for key, label in fields.items() if key in matched or key == 'type'}
                ready, results = classify_import(db, entries, patent_type, custom_columns)
                token = uuid.uuid4().hex
                timestamp = int(dt.datetime.now().timestamp())
                db.execute('DELETE FROM ledger_imports WHERE expires<=?', (timestamp,))
                if ready:
                    db.execute('INSERT INTO ledger_imports VALUES(?,?,?,?)', (token, json.dumps(ready), patent_type, timestamp+3600))
                db.commit()
                self.send(self.render_page('导入预览', import_preview(token, results, len(ready), preview_columns, ignored),
                                           active_nav='ledger'))
                return
            if path == '/ledger/import/commit':
                db.execute('BEGIN IMMEDIATE')
                token = f.get('import_token', '')
                batch = db.execute('SELECT * FROM ledger_imports WHERE token=? AND expires>?',
                                   (token, int(dt.datetime.now().timestamp()))).fetchone()
                if not batch:
                    raise ValueError('导入预览已过期或已处理，请重新上传')
                ready, results = classify_import(db, json.loads(batch['entries']), batch['patent_type'], custom_ledger_columns(db))
                for _, fields, _ in ready:
                    columns = [key for key in IMPORT_FIELDS if key in fields]
                    placeholders = ','.join('?' for _ in columns)
                    case_id = db.execute(
                        f'INSERT INTO cases({",".join(columns)}) VALUES({placeholders})',
                        [None if key == 'number' and not fields[key] else fields[key] for key in columns]).lastrowid
                    save_case_custom_values(db, case_id, fields)
                    record(db, case_id, '通过 Excel 导入案件')
                db.execute('DELETE FROM ledger_imports WHERE token=?', (token,))
                db.commit()
                conflicts = ''.join(f'<li>第 {esc(row)} 行，{esc(message)}</li>'
                                    for row, *_, message in results if message)
                body = f'<section><p>已导入 {len(ready)} 件。</p>'
                if conflicts:
                    summary = '以下案号在确认时发生冲突，已跳过。' if all(
                        not message or message.startswith('案号冲突') for _, _, message in results) else '以下行在确认时已跳过。'
                    body += f'<p>{summary}</p><ul>{conflicts}</ul>'
                self.send(self.render_page('导入结果', body+'<a href="/">返回案件总览</a></section>', active_nav='ledger'))
                return
            if path in ('/ledger/groups/save', '/ledger/groups/delete'):
                groups = ledger_groups(db)
                group_id = f.get('group_id')
                if group_id and group_id not in groups:
                    raise ValueError('分组不存在')
                if path == '/ledger/groups/delete':
                    if not group_id:
                        raise ValueError('请选择分组')
                    db.execute('UPDATE ledger_groups SET deleted=1 WHERE id=?', (group_id,))
                else:
                    label, field_name = f.get('label', ''), f.get('field', '')
                    if not 1 <= len(label) <= 40 or field_name not in {'year', *dict(ledger_columns(db))}:
                        raise ValueError('请输入分组名称并选择有效字段')
                    if any(row['label'].casefold() == label.casefold() for key, row in groups.items() if key != group_id):
                        raise ValueError('分组名称已存在')
                    if group_id:
                        db.execute('UPDATE ledger_groups SET label=?,field=? WHERE id=?', (label, field_name, group_id))
                    else:
                        db.execute('INSERT INTO ledger_groups(id,label,field) VALUES(?,?,?)', (uuid.uuid4().hex, label, field_name))
                view = submitted_view(f)
                if view.get('group') == group_id:
                    view.pop('group_value', None)
                    view.pop('page', None)
                self.redirect(ledger_url(view))
                return
            if path in ('/ledger/columns', '/ledger/columns/create'):
                columns = ledger_columns(db)
                if path == '/ledger/columns/create':
                    name = f.get('column_name', '')
                    if not 1 <= len(name) <= 40:
                        raise ValueError('请输入 1 至 40 个字符的栏目名称')
                    if name.casefold() in {'序号', *(label.casefold() for _, label in columns)}:
                        raise ValueError('栏目名称已存在')
                    db.execute('INSERT INTO ledger_custom_columns(name) VALUES(?)', (name,))
                else:
                    for key, _ in columns:
                        if f.get('known_'+key) == '1':
                            if f.get('show_'+key) == '1':
                                db.execute('DELETE FROM ledger_hidden_columns WHERE column_key=?', (key,))
                            else:
                                db.execute('INSERT OR IGNORE INTO ledger_hidden_columns(column_key) VALUES(?)', (key,))
                db.commit()
                notice = 'created' if path == '/ledger/columns/create' else 'saved'
                self.redirect(ledger_url(submitted_view(f), column_notice=notice))
                return
            if cid and path != '/case/restore' and not db.execute("SELECT 1 FROM cases WHERE id=? AND deleted_at=''", (cid,)).fetchone():
                raise ValueError('案件不存在或已移到回收站')
            if cid:
                workspace_membership(db, cid, scope)
            if path in ('/export/selected', '/export/selected-with-files'):
                cases = selected_ledger_cases(db, submitted_view(f), f.get('case_ids', []))
                if path == '/export/selected-with-files':
                    self.send_application_bundle(db, cases, scope.get('folder') or 0)
                else:
                    self.send(ledger_workbook(cases), XLSX_MIME, filename='专利案件总览-所选案件.xlsx')
                return
            if path in ('/cases/batch-edit', '/cases/batch-edit/apply'):
                view = {**submitted_view(f), **scope}
                if path.endswith('/apply'):
                    db.execute('BEGIN IMMEDIATE')
                cases = selected_ledger_cases(db, view, f.get('case_ids', []))
                custom_columns = custom_ledger_columns(db)
                columns = {**BATCH_CASE_FIELDS, **custom_columns}
                options = {**BATCH_CASE_OPTIONS, **{key: ('是', '否', BLANK_FILTER)
                           for key, label in custom_columns.items() if is_pct_column(label)}}
                if path == '/cases/batch-edit':
                    self.send(self.render_page('批量修改案件', batch_case_form(cases, view, columns, options),
                                               active_nav='workspace' if is_workspace(view) else 'ledger'))
                    return
                key = f.get('batch_field')
                if key not in columns or key not in f:
                    raise ValueError('请选择要修改的栏目并填写新值')
                value = f[key]
                if key in options and value not in options[key]:
                    raise ValueError('请为所选栏目选择有效的新值')
                if key in options and value == BLANK_FILTER:
                    value = ''
                if key == 'department':
                    value = canonical_department(value)
                if key.endswith('_date') and value:
                    value = dt.date.fromisoformat(value).isoformat()
                column_id = int(key[7:]) if key in custom_columns else None
                custom_values = custom_group_values(db, key) if column_id is not None else {}
                updated = 0
                for case in cases:
                    case_id = case['id']
                    old = custom_values.get(case_id, '') if column_id is not None else (case[key] or '')
                    if old == value:
                        continue
                    if column_id is not None:
                        save_case_custom_value(db, case_id, column_id, value)
                    else:
                        db.execute(f'UPDATE cases SET {key}=? WHERE id=?', (value, case_id))
                    record(db, case_id, f'批量修改{columns[key]}：{old or "空白"} → {value or "空白"}')
                    updated += 1
                db.commit()
                self.redirect(ledger_url(view, batch_updated=str(updated)))
                return
            if path in ('/cases/delete/confirm', '/cases/delete'):
                view = submitted_view(f)
                require_main_ledger(view)
                cases = selected_cases(db, f.get('case_ids', []))
                if path == '/cases/delete/confirm':
                    self.send(confirm_case_selection(cases, view, render=self.render_page))
                    return
                trash_cases(db, (case['id'] for case in cases))
            elif path == '/case/delete':
                require_main_ledger(submitted_view(f))
                if not cid:
                    raise ValueError('请选择要删除的案件')
                trash_cases(db, (cid,))
            elif path in ('/folders/remove/confirm', '/folders/remove'):
                view = submitted_view(f)
                folder, cases = workspace_removal(db, view, f.get('case_ids', []))
                if path == '/folders/remove/confirm':
                    self.send(confirm_case_selection(cases, view, folder, render=self.render_page))
                    return
                if folder:
                    db.executemany(FOLDER_SUBTREE + 'DELETE FROM folder_cases WHERE folder_id IN (SELECT id FROM subtree) AND case_id=?',
                                   ((folder['id'], case['id']) for case in cases))
                else:
                    db.executemany('DELETE FROM folder_cases WHERE case_id=?', ((case['id'],) for case in cases))
                view['management'] = '1'
            elif path == '/case/restore':
                updated = db.execute("UPDATE cases SET deleted_at='' WHERE id=? AND deleted_at!=''", (cid,))
                if not updated.rowcount:
                    raise ValueError('回收站中没有此案件')
                record(db, cid, '从回收站恢复案件')
            elif path == '/oa/case/save':
                oa_case_id = int(f.get('oa_case_id') or 0)
                name = f.get('name', '')
                number = f.get('number') or None
                if not name:
                    raise ValueError('请填写 OA 案件名称')
                if number and db.execute('SELECT 1 FROM oa_cases WHERE number=? AND id!=?', (number, oa_case_id)).fetchone():
                    raise ValueError('OA 案号已存在，请使用其他案号')
                values = (number, name, f.get('application_number',''), f.get('assignee',''))
                if oa_case_id:
                    updated = db.execute('UPDATE oa_cases SET number=?,name=?,application_number=?,assignee=? WHERE id=?', (*values, oa_case_id))
                    if not updated.rowcount:
                        raise ValueError('OA 专用案件不存在')
                else:
                    notice_keys = ('title', 'notes', *(key for key, _ in OA_DATES))
                    if not f.get('kind') and any(f.get(key) for key in notice_keys):
                        raise ValueError('已填写通知信息，请选择首份通知类型')
                    notice = oa_notice_values(f, first=True) if f.get('kind') else None
                    oa_case_id = db.execute('INSERT INTO oa_cases(number,name,application_number,assignee,created_at) VALUES(?,?,?,?,?)', (*values, now())).lastrowid
                    if notice:
                        add_oa_notice(db, notice, oa_case_id=oa_case_id)
                oa_link = f'oa:{oa_case_id}'
            elif path == '/oa/save':
                target = f.get('target') or ('ledger:'+f['case_id'] if f.get('case_id') else '')
                source, target_id = oa_target(target)
                ledger_case_id, oa_case_id = (target_id, None) if source == 'ledger' else (None, target_id)
                oa_id = int(f.get('oa_id') or 0)
                target_sql = "SELECT 1 FROM cases WHERE id=? AND deleted_at=''" if source == 'ledger' else 'SELECT 1 FROM oa_cases WHERE id=?'
                if not db.execute(target_sql, (target_id,)).fetchone():
                    raise ValueError('请选择有效案件')
                values = oa_notice_values(f)
                if oa_id:
                    updated = db.execute('UPDATE office_actions SET kind=?, title=?, received_date=?, due_date=?, reply_date=?, notes=? WHERE id=? AND case_id IS ? AND oa_case_id IS ?',
                                         (*values, oa_id, ledger_case_id, oa_case_id))
                    if not updated.rowcount:
                        raise ValueError('OA 记录不存在或不属于该案件')
                else:
                    add_oa_notice(db, values, ledger_case_id=ledger_case_id, oa_case_id=oa_case_id)
                if ledger_case_id:
                    record(db, ledger_case_id, ('更新 OA：' if oa_id else '登记 OA：')+f['title'])
                oa_link = f'{source}:{target_id}'
            elif path == '/folders/create':
                destination_id = create_folder(db, f.get('folder_name', ''), int(f.get('parent_id') or 0) or None)
            elif path == '/folders/organize':
                action = f.get('action')
                if action not in ('move', 'copy'):
                    raise ValueError('请选择移动或复制文件夹')
                db.execute('BEGIN IMMEDIATE')
                destination_id = organize_folder(db, int(f['folder_id']), int(f.get('destination') or 0) or None, action)
            elif path == '/folders/reorder':
                db.execute('BEGIN IMMEDIATE')
                if f.get('drag_source'):
                    place_folder(db, int(f['drag_source']), int(f.get('drag_target') or 0), f.get('drop_position'))
                else:
                    folder_id, _, step = f.get('folder_step', '').partition(':')
                    if not folder_id.isdecimal() or step not in ('up', 'down'):
                        raise ValueError('请选择文件夹和移动方向')
                    move_folder_in_order(db, int(folder_id), -1 if step == 'up' else 1)
                db.commit()
                self.redirect(ledger_url({**submitted_view(f), 'management': '1'}))
                return
            elif path == '/folders/rename':
                destination_id = int(f.get('folder_id') or 0)
                name = f.get('folder_name', '')
                folder = db.execute('SELECT parent_id FROM folders WHERE id=?', (destination_id,)).fetchone()
                if not folder:
                    raise ValueError('案件文件夹不存在')
                try:
                    validate_folder_name(db, name, folder['parent_id'], destination_id)
                except ValueError as error:
                    self.send(self.render_page('重命名文件夹', folder_rename_form(destination_id, name, str(error)),
                                               active_nav='workspace'), status=400)
                    return
                db.execute('UPDATE folders SET name=? WHERE id=?', (name, destination_id))
            elif path == '/folders/delete':
                folder_id = int(f['folder_id'])
                if f.get('descendants', '') != ','.join(map(str, folder_descendants(db, folder_id))):
                    raise ValueError('下级文件夹已变化，请重新确认删除。')
                removed = db.execute('DELETE FROM folders WHERE id=? AND name=?', (folder_id, f['folder_name']))
                if not removed.rowcount:
                    raise ValueError('文件夹已不存在，请返回工作空间')
            elif path in ('/folders/choose', '/folders/transfer'):
                view = submitted_view(f)
                source = int(view.get('folder') or 0)
                rows = selected_ledger_cases(db, view, f.get('case_ids', []))
                if path == '/folders/choose':
                    folders = db.execute(f'SELECT * FROM folders {FOLDER_ORDER}').fetchall()
                    title = '整理到文件夹' if is_workspace(view) else '保存到工作空间'
                    self.send(self.render_page(title, folder_transfer_page(folders, source, rows, view), active_nav='workspace'))
                    return
                action = f.get('action')
                if action not in ('copy', 'move') or (action == 'move' and not source):
                    raise ValueError('只能从自定义文件夹移出案件')
                destination_id = int(f.get('destination') or 0)
                name = f.get('folder_name', '')
                if destination_id:
                    if name:
                        raise ValueError('请选择已有文件夹，或输入新文件夹名称')
                    if destination_id == source or not db.execute('SELECT 1 FROM folders WHERE id=?', (destination_id,)).fetchone():
                        raise ValueError('请选择不同的有效目标文件夹')
                else:
                    parent_id = int(f.get('folder_parent_id') or 0) or None
                    destination_id = create_folder(db, name, parent_id)
                if action == 'move':
                    db.executemany(FOLDER_SUBTREE + '''
                        , source_parents(id) AS (
                            SELECT parent_id FROM folders WHERE id=?1
                            UNION ALL SELECT f.parent_id FROM folders f JOIN source_parents p ON f.id=p.id
                        ), target_path(id) AS (
                            SELECT id FROM folders WHERE id=?3
                            UNION ALL SELECT f.parent_id FROM folders f JOIN target_path p ON f.id=p.id
                        )
                        DELETE FROM folder_cases WHERE case_id=?2 AND folder_id<>?3 AND (
                            folder_id IN (SELECT id FROM subtree)
                            OR folder_id IN (SELECT id FROM source_parents WHERE id IS NOT NULL
                                             EXCEPT SELECT id FROM target_path)
                        )''',
                        ((source, case['id'], destination_id) for case in rows))
                db.executemany('INSERT INTO folder_cases(folder_id, case_id) VALUES(?, ?) ON CONFLICT DO NOTHING',
                               [(destination_id, case['id']) for case in rows])
            elif path in ('/save', '/ledger/save'):
                if path == '/ledger/save' and not cid:
                    raise ValueError('请选择要编辑的案件')
                if not f['name'].strip() or f['type'] not in TYPES:
                    raise ValueError('请填写案件名称并选择有效类型')
                if 'custom_progress' in f and f['custom_progress'] not in PROGRESS_OPTIONS:
                    raise ValueError('请从下拉列表选择当前进度')
                if f.get('rating', '') not in ('', *RATINGS):
                    raise ValueError('请从下拉列表选择 0 到 5 的评级')
                if cid:
                    old = db.execute('SELECT * FROM cases WHERE id=?',(cid,)).fetchone()
                    number = f.get('number', old['number']) or None
                    inventors = f.get('inventors',old['inventors'])
                    department = canonical_department(f.get('department', old['department']))
                    assignee = f.get('assignee', old['assignee'])
                    custom_progress = f.get('custom_progress', old['custom_progress'])
                    rating = f.get('rating', old['rating'])
                    db.execute('UPDATE cases SET number=?,name=?,type=?,inventors=?,department=?,assignee=?,custom_progress=?,rating=? WHERE id=?',
                               (number,f['name'],f['type'],inventors,department,assignee,custom_progress,rating,cid))
                    record(db,cid,'更新案件信息；案号：'+display_number(old['number'])+' → '+display_number(number)+'；发明人：'+inventors+'；部门：'+department)
                    if assignee != old['assignee']:
                        record(db, cid, '处理人：'+(old['assignee'] or '未填写')+' → '+(assignee or '未填写'))
                    if custom_progress != old['custom_progress']:
                        record(db, cid, f'当前进度：{old["custom_progress"]} → {custom_progress}')
                    if rating != old['rating']:
                        record(db, cid, f'评级：{old["rating"] or UNRATED} → {rating or UNRATED}')
                    if path == '/ledger/save':
                        for key, label in [('filed_date', '立案日'), ('application_date', '申请日')]:
                            if key in f and f[key] != old[key]:
                                date = dt.date.fromisoformat(f[key]).isoformat() if f[key] else ''
                                db.execute(f'UPDATE cases SET {key}=? WHERE id=?', (date, cid))
                                record(db, cid, label+'：'+(date or '清空日期'))
                else:
                    number = f.get('number') or None
                    cid = db.execute('INSERT INTO cases(number,name,type,filed_date,inventors,department,assignee,custom_progress,rating) VALUES(?,?,?,?,?,?,?,?,?)',
                                     (number,f['name'],f['type'],f.get('filed_date',''),f.get('inventors',''),canonical_department(f.get('department','')),
                                      f.get('assignee',''),f.get('custom_progress',DEFAULT_PROGRESS),f.get('rating',''))).lastrowid
                    record(db,cid,'新建立案：'+display_number(number))
                save_case_custom_values(db, cid, f)
            elif path == '/stage':
                key = f['stage']
                if key not in dict(STEPS):
                    raise ValueError('无效节点')
                db.execute(f'UPDATE cases SET {key}=? WHERE id=?',(f.get('date',''),cid))
                if key == 'application_date':
                    db.execute('UPDATE cases SET application_number=? WHERE id=?',(f.get('application_number',''),cid))
                record(db,cid,dict(STEPS)[key]+'：'+(f.get('date') or '清空日期')+('；申请号：'+f.get('application_number','') if key=='application_date' else ''))
            elif path in ('/disclosure/save', '/memo/save'):
                column, label = ('memo_text', '备忘录') if path == '/memo/save' else ('disclosure_text', '交底内容')
                if not cid:
                    raise ValueError('请选择要保存'+label+'的案件')
                text = f[column].replace('\r\n', '\n').replace('\r', '\n')
                if not text.strip():
                    text = ''
                updated = db.execute(f'UPDATE cases SET {column}=? WHERE id=? AND {column}<>?', (text, cid, text))
                if updated.rowcount:
                    record(db, cid, ('保存' if text else '清空')+label)
            elif path == '/comparison':
                vals = [f.get(k,'') for k in ['publication','title','relevant','differences']]
                if not any(vals):
                    raise ValueError('至少填写一项对比文件信息')
                if f.get('comparison_id'):
                    cur = db.execute('UPDATE comparisons SET publication=?,title=?,relevant=?,differences=? WHERE id=? AND case_id=?',vals+[int(f['comparison_id']),cid])
                    if not cur.rowcount:
                        raise ValueError('对比文件不存在')
                else:
                    db.execute('INSERT INTO comparisons(publication,title,relevant,differences,case_id) VALUES(?,?,?,?,?)',vals+[cid])
                record(db,cid,'保存对比文件：'+vals[0]+' '+vals[1])
            elif path == '/upload':
                if not cid:
                    raise ValueError('请选择要上传附件的案件')
                cat = f['category']
                if cat not in CATEGORIES:
                    raise ValueError('无效附件分类')
                comp = int(f['comparison_id']) if f.get('comparison_id') and cat=='对比文件' else None
                if comp and not db.execute('SELECT 1 FROM comparisons WHERE id=? AND case_id=?',(comp,cid)).fetchone():
                    raise ValueError('对比文件不属于当前案件')
                uploads = files.get('file', ())
                if not uploads or any(not name or content is None for name, content in uploads):
                    raise ValueError('请选择要上传的文件')
                created_files = []
                try:
                    for index, (name, content) in enumerate(uploads):
                        stored = uuid.uuid4().hex
                        destination = self.data_dir / 'uploads' / stored
                        created_files.append(destination)
                        destination.write_bytes(content)
                        aid = record_case_attachment(db, cid, comp, cat, name, stored)
                        if cat=='申请文件':
                            self.prepare_reading_upload(db,cid,aid,f.get('reading_primary')=='1' and index==len(uploads)-1)
                    db.commit()
                except Exception as error:
                    for destination in created_files:
                        try:
                            destination.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if isinstance(error, OSError):
                        raise ValueError('写入附件失败，请检查数据目录是否可写及磁盘空间是否充足') from error
                    raise
                self.start_reading_jobs()
            elif path in ('/folders/attachment/remove', '/folders/attachment/restore'):
                folder = workspace_membership(db, cid, scope)
                if not folder or not folder['direct_member']:
                    raise ValueError('请在案件直接归档的文件夹中移出或恢复附件')
                attachment = db.execute('SELECT id FROM attachments WHERE stored=? AND case_id=?', (f.get('file'), cid)).fetchone()
                if not attachment:
                    raise ValueError('当前案件中没有此附件，或附件已删除')
                params = (folder['id'], cid, attachment['id'])
                if path == '/folders/attachment/remove':
                    db.execute('INSERT INTO folder_hidden_attachments(folder_id,case_id,attachment_id) VALUES(?,?,?) ON CONFLICT DO NOTHING', params)
                else:
                    db.execute('DELETE FROM folder_hidden_attachments WHERE folder_id=? AND case_id=? AND attachment_id=?', params)
            elif path == '/attachment/final':
                attachment = db.execute('''SELECT a.id, a.name FROM attachments a
                    LEFT JOIN folder_hidden_attachments h ON h.attachment_id=a.id AND h.folder_id=?
                    WHERE a.case_id=? AND a.stored=? AND a.category=? AND h.attachment_id IS NULL''',
                    (scope.get('folder') or 0, cid, f.get('file'), '申请文件')).fetchone()
                if not attachment:
                    raise ValueError('请选择当前案件的申请文件')
                db.execute('''INSERT INTO final_application_files(case_id,attachment_id) VALUES(?,?)
                              ON CONFLICT(case_id) DO UPDATE SET attachment_id=excluded.attachment_id''',
                           (cid, attachment['id']))
                record(db, cid, '设为最终申请文件：'+attachment['name'])
            elif path == '/attachment/delete':
                require_main_ledger(scope)
                r = db.execute('SELECT * FROM attachments WHERE stored=? AND case_id=?', (f.get('file'), cid)).fetchone()
                if not r:
                    raise ValueError('当前案件中没有此附件，或附件已删除')
                db.execute('DELETE FROM attachments WHERE id=?', (r['id'],))
                record(db, cid, '删除附件：'+r['category']+' / '+r['name']+'（上传于 '+r['created']+'）')
                db.commit()
                back = f'/case?id={cid}#attachments'
                try:
                    (self.data_dir / 'uploads' / r['stored']).unlink(missing_ok=True)
                except OSError:
                    self.send(self.render_page('附件已移除', f'<section>附件已从案件移除，但无法清理磁盘上的副本。<p><a href="{back}">返回附件</a></p></section>'))
                    return
                self.redirect(back)
                return
            elif path == '/deadline':
                if not f.get('title') or not f.get('due'):
                    raise ValueError('事项与到期日必填')
                db.execute('INSERT INTO deadlines(case_id,title,due) VALUES(?,?,?)',(cid,f['title'],f['due']))
                record(db,cid,'添加期限：'+f['title']+' '+f['due'])
            elif path == '/toggle':
                r = db.execute("SELECT d.* FROM deadlines d JOIN cases c ON c.id=d.case_id WHERE d.id=? AND c.deleted_at=''", (int(f['deadline_id']),)).fetchone()
                if not r:
                    raise ValueError('期限不存在')
                cid = r['case_id']
                workspace_membership(db, cid, scope)
                db.execute('UPDATE deadlines SET done=1-done WHERE id=?',(r['id'],))
                record(db,cid,('重新打开期限：' if r['done'] else '完成期限：')+r['title'])
            elif path == '/demo':
                number = '演示-'+uuid.uuid4().hex[:6]
                cid = db.execute('INSERT INTO cases(number,name,type,custom_progress) VALUES(?,?,?,?)',(number,'演示：一种节能装置','发明',DEFAULT_PROGRESS)).lastrowid
                record(db,cid,'用户主动载入演示案件')
            else:
                raise ValueError('未知操作')
        if path in ('/folders/transfer', '/folders/create', '/folders/rename', '/folders/organize'):
            branch = f.get('view_branch', '')
            if path == '/folders/transfer' and branch:
                branch = destination_id
            self.redirect(ledger_url({'management':'1'}, folder=destination_id, branch=branch))
            return
        if path == '/folders/delete':
            self.redirect('/workspace')
            return
        if path in ('/cases/delete', '/folders/remove'):
            self.redirect(ledger_url(view))
            return
        if path in ('/ledger/save', '/case/delete'):
            view = {**submitted_view(f), **scope}
            self.redirect(ledger_url(view, edit='1'))
            return
        if path == '/case/restore':
            self.redirect('/trash')
            return
        if path in ('/oa/save', '/oa/case/save'):
            self.redirect(oa_url(oa_link))
            return
        attachments = path in ('/upload', '/attachment/final', '/folders/attachment/remove', '/folders/attachment/restore')
        anchor = '#attachments' if attachments else {'/disclosure/save': '#s0', '/memo/save': '#case-memo'}.get(path, '')
        self.redirect(case_url(cid, scope, anchor))

MUTATION_LOCK = threading.RLock()

def form_token(session):
    return token_hash('form:' + session)

def open_running_workbench(port, url):
    connection = HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        connection.request('GET', '/')
        response = connection.getresponse()
        if response.getheader('X-Patent-Desk') != '1':
            if response.status != 200 or '案件台账 · 专利工作台'.encode() not in response.read(4096):
                return False
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()
    print(f'专利工作台已在运行：{url}', flush=True)
    open_browser(url)
    return True

def open_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f'未能自动打开浏览器，请手动访问 {url}', flush=True)

def main():
    parser = argparse.ArgumentParser(description='本地中文专利管理系统')
    parser.add_argument('--reset-password', action='store_true', help='从本机终端重设已有账户的密码')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--open-browser', action='store_true', help='启动后打开浏览器，或打开已运行的工作台')
    args = parser.parse_args()
    if args.reset_password:
        if not sys.stdin.isatty():
            parser.error('请在本机终端交互运行密码重设')
        try:
            username = input('账户名：')
            password = getpass.getpass('新密码（至少 10 个字符）：')
            if password != getpass.getpass('确认新密码：'):
                raise ValueError('两次输入的密码不一致。')
            AccountStore(DATA / '.accounts').reset_local_password(username, password)
        except (ValueError, EOFError, KeyboardInterrupt) as error:
            parser.exit(1, f'密码未重设：{error}\n')
        print('密码已重设，请用新密码登录工作台。')
        return
    url = f'http://127.0.0.1:{args.port}/'
    if args.open_browser and args.port and open_running_workbench(args.port, url):
        return
    try:
        server = PatentServer(('127.0.0.1', args.port), DATA)
    except OSError as exc:
        if args.open_browser and open_running_workbench(args.port, url):
            return
        parser.exit(1, f'无法启动专利工作台（端口 {args.port}）：{exc}\n')
    try:
        server.account_data('legacy')
        url = f'http://127.0.0.1:{server.server_port}/'
        print(f'专利工作台：{url}\n数据目录：{DATA}\n按 Ctrl+C 停止', flush=True)
        if args.open_browser:
            open_browser(url)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

if __name__ == '__main__':
    main()
