import io
import http.cookiejar
import json
import re
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
import app


class Browser:
    def __init__(self, base):
        self.base = base
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))

    def get(self, path):
        return self.opener.open(self.base + path)

    def session(self):
        return next((cookie for cookie in self.cookies if cookie.name == app.SESSION_COOKIE), None)

    def post(self, path, **fields):
        session = self.session()
        if session and '_session' not in fields:
            fields['_session'] = app.form_token(session.value)
        return self.opener.open(self.base + path, urllib.parse.urlencode(fields, doseq=True).encode())

    def upload(self, case_id, category, comparison=''):
        return self.upload_file('/upload', id=case_id, category=category, comparison_id=comparison)

    def upload_file(self, path, *, filename='中文稿件.txt', payload=b'file-content', uploads=None, **fields):
        boundary = 'test-patent-boundary'
        fields['_session'] = app.form_token(self.session().value)
        parts = []
        for name, value in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        for name, content in uploads if uploads is not None else [(filename, payload)]:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()+content+b'\r\n')
        parts.append(f'--{boundary}--\r\n'.encode())
        req = urllib.request.Request(self.base+path,data=b''.join(parts),headers={'Content-Type':'multipart/form-data; boundary='+boundary})
        return self.opener.open(req).read()

def workbook_rows(payload):
    with zipfile.ZipFile(io.BytesIO(payload)) as workbook:
        sheet = ElementTree.fromstring(workbook.read('xl/worksheets/sheet1.xml'))
    namespace = {'x': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    rows = []
    for row in sheet.findall('x:sheetData/x:row', namespace):
        rows.append({cell.attrib['r'][0]: cell.findtext('x:is/x:t', namespaces=namespace) or
                     cell.findtext('x:v', default='', namespaces=namespace)
                     for cell in row.findall('x:c', namespace)})
    columns, *data = rows
    return [{name: row.get(letter, '') for letter, name in columns.items()} for row in data]


class FlowTest(unittest.TestCase):
    def test_accounts_and_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app.init(root)
            with app.connect(root) as db:
                db.execute("INSERT INTO cases(number,name,type) VALUES('GC-OLD','原有私密案件','发明')")
            with app.PatentServer(('127.0.0.1', 0), root) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f'http://127.0.0.1:{server.server_port}'
                    owner, other, guest = (Browser(base) for _ in range(3))
                    password = 'test password with spaces '
                    fields = dict(username='原台账账户', password=password, confirm_password=password)
                    self.assertTrue(guest.get('/').geturl().endswith('/setup'))
                    self.assertTrue(guest.get('/backup').geturl().endswith('/setup'))
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        guest.post('/register', **fields)
                    self.assertEqual(rejected.exception.code, 400)
                    code = server.accounts.setup_code_path.read_text(encoding='utf-8')
                    created = owner.post('/setup', setup_code=code, **fields).read().decode()
                    self.assertIn('账户已创建', created)
                    self.assertNotIn('恢复码', created)
                    self.assertFalse(server.accounts.setup_code_path.exists())
                    signed_in = owner.post('/login', username=fields['username'], password=password, remember='1')
                    home = signed_in.read().decode()
                    self.assertIn('原有私密案件', home)
                    self.assertEqual(signed_in.headers['Cache-Control'], 'no-store')
                    self.assertFalse(owner.session().discard)
                    old_session_value = owner.session().value
                    old_form_token = re.search(r'name="_session" value="([^"]+)', home)[1]
                    self.assertEqual(old_form_token, app.form_token(old_session_value))
                    owner.upload(1, '交底书')
                    self.assertEqual(owner.get('/attachment?id=1').read(), b'file-content')
                    self.assertTrue(guest.get('/export').geturl().endswith('/login'))

                    fields_other = dict(username='另一账户', password=password, confirm_password=password,
                                        question='你的大学是哪里？', answer='独立测试答案')
                    other.post('/register', **fields_other).read()
                    self.assertIn('暂无案件', other.post('/login', username=fields_other['username'],
                                                          password=password).read().decode())
                    self.assertTrue(other.session().discard)
                    for path in ('/case?id=1', '/attachment?id=1'):
                        with self.assertRaises(urllib.error.HTTPError) as missing:
                            other.get(path)
                        self.assertEqual(missing.exception.code, 404)
                    self.assertEqual(workbook_rows(other.get('/export').read()), [])
                    with self.assertRaises(urllib.error.HTTPError) as blocked_export:
                        other.post('/export/selected', case_ids=[1])
                    self.assertEqual(blocked_export.exception.code, 400)
                    with zipfile.ZipFile(io.BytesIO(other.get('/backup').read())) as backup:
                        self.assertFalse(any(item.startswith('uploads/') for item in backup.namelist()))
                        self.assertNotIn(b'GC-OLD', backup.read('patents.sqlite3'))
                        self.assertNotIn('accounts.sqlite3', backup.namelist())
                    other.post('/save', number='GC-OLD', name='另一账户的案件', type='发明').read()
                    with self.assertRaises(urllib.error.HTTPError) as stale:
                        other.post('/save', id='1', number='GC-OLD', name='旧页面误提交', type='发明',
                                   _session=old_form_token)
                    self.assertEqual(stale.exception.code, 400)
                    self.assertIn('另一账户的案件', other.get('/case?id=1').read().decode())
                    self.assertNotIn('另一账户的案件', owner.get('/').read().decode())

                    projects = owner.get('/personal-projects').read().decode()
                    self.assertIn('href="/personal-projects" aria-current="page">项目管理', projects)
                    self.assertNotIn('原有私密案件', projects)
                    self.assertIn('＋ 添加项目', projects)
                    self.assertIn('action="/personal-projects/save"', owner.get('/personal-projects?new=1').read().decode())
                    created_project = owner.post('/personal-projects/save', title='个人示例项目', status='待开始').read().decode()
                    self.assertIn('个人示例项目', created_project)
                    edit_project = owner.get('/personal-projects?edit=1').read().decode()
                    self.assertIn('value="个人示例项目"', edit_project)
                    updated_project = owner.post('/personal-projects/save', project_id=1, title='个人示例项目',
                                                 status='进行中', due='2026-11-30', notes='计划与进展').read().decode()
                    self.assertIn('目标日期 2026-11-30', updated_project)
                    self.assertIn('个人示例项目', owner.get('/personal-projects?'+urllib.parse.urlencode({'status':'进行中'})).read().decode())
                    numbered = owner.post('/personal-projects/save', title='待开始示例项目', status='待开始').read().decode()
                    self.assertIn('待开始示例项目', numbered)
                    self.assertIn('个人示例项目', numbered)
                    self.assertEqual(set(re.findall(r'name="project_ids" value="(\d+)"', numbered)), {'1','2'})
                    self.assertIn('计划与进展', updated_project)
                    self.assertNotIn('个人示例项目', other.get('/personal-projects').read().decode())
                    self.assertNotIn('个人示例项目', owner.get('/deadlines').read().decode())
                    self.assertNotIn('个人示例项目', owner.get('/personal-work').read().decode())
                    self.assertNotIn('个人示例项目', owner.get('/').read().decode())
                    self.assertIn('action="/personal-projects/upload"', updated_project)
                    uploaded = owner.upload_file('/personal-projects/upload', project_id=1, uploads=[
                        ('中文稿件.txt', b'file-content'), ('项目计划.txt', b'project-plan')]).decode()
                    self.assertIn('附件（2）', uploaded)
                    self.assertIn('name="file" multiple', uploaded)
                    self.assertIn('<details class="project-files" open>', uploaded)
                    self.assertIn('中文稿件.txt', uploaded)
                    file_url = re.search(r'href="(/personal-projects/file\?id=[a-f0-9]+)">中文稿件.txt', uploaded)[1]
                    second_url = re.search(r'href="(/personal-projects/file\?id=[a-f0-9]+)">项目计划.txt', uploaded)[1]
                    with owner.get(second_url) as downloaded_file:
                        self.assertEqual(downloaded_file.read(), b'project-plan')
                    with owner.get(file_url) as downloaded_file:
                        self.assertTrue(downloaded_file.headers['Content-Disposition'].endswith('.txt'))
                        self.assertEqual(downloaded_file.read(), b'file-content')
                    with self.assertRaises(urllib.error.HTTPError) as other_file:
                        other.get(file_url)
                    self.assertEqual(other_file.exception.code, 404)
                    confirmation = owner.get('/personal-projects/delete?id=1').read().decode()
                    self.assertIn('删除「个人示例项目」', confirmation)
                    self.assertIn('个人示例项目', owner.get('/personal-projects').read().decode())
                    with self.assertRaises(urllib.error.HTTPError) as missing_project:
                        other.post('/personal-projects/delete', project_id=1)
                    self.assertEqual(missing_project.exception.code, 400)
                    removed = owner.post('/personal-projects/delete', project_id=1).read().decode()
                    self.assertNotIn('个人示例项目', removed)
                    with self.assertRaises(urllib.error.HTTPError) as removed_file:
                        owner.get(file_url)
                    self.assertEqual(removed_file.exception.code, 404)

                    work = owner.get('/personal-work?week=2026-11-26').read().decode()
                    self.assertIn('href="/personal-work" aria-current="page">个人工作', work)
                    self.assertIn('2026-11-23 至 2026-11-29', work)
                    self.assertNotIn('原有私密案件', work)
                    owner.post('/personal-work/save', period='week', work_date='2026-11-26',
                               title='周度回顾', content='完成培训 & 整理资料', work_category='培训',
                               reference_number='0007', collaborators='示例同事').read()
                    owner.post('/personal-work/save', period='day', work_date='2026-11-29',
                               title='周日记录', content='待修改').read()
                    owner.post('/personal-work/save', period='day', work_date='2026-11-30',
                               title='下一周记录', content='其他周内容').read()
                    edit = owner.get('/personal-work?week=2026-11-29&edit=2').read().decode()
                    self.assertIn('编辑工作记录', edit)
                    self.assertIn('待修改', edit)
                    owner.post('/personal-work/save', entry_id=2, period='day', work_date='2026-11-29',
                               title='周日记录', content='汇总材料\n核对原稿').read()
                    report_url = '/personal-work/report?week=2026-11-29'
                    preview = owner.get('/personal-work?week=2026-11-29&report=1').read().decode()
                    self.assertIn('复制周报', preview)
                    self.assertIn('下载模板版（Excel）', preview)
                    self.assertIn('下载纯文本（TXT）', preview)
                    self.assertIn('完成培训 &amp; 整理资料', preview)
                    with owner.get(report_url) as downloaded:
                        self.assertEqual(downloaded.headers.get_content_type(), 'text/plain')
                        self.assertTrue(downloaded.headers['Content-Disposition'].endswith('2026-11-23.txt'))
                        report = downloaded.read().decode('utf-8-sig')
                    for section in ('个人工作周报', '本周小结', '每日工作', '2026-11-29 周日记录', '汇总材料\n   核对原稿'):
                        self.assertIn(section, report)
                    self.assertNotIn('下一周记录', report)
                    self.assertNotIn('待修改', report)
                    self.assertIn('本周暂无工作记录', other.get(report_url).read().decode('utf-8-sig'))
                    with owner.get(report_url+'&format=xlsx') as downloaded:
                        self.assertEqual(downloaded.headers.get_content_type(), app.XLSX_MIME)
                        with zipfile.ZipFile(io.BytesIO(downloaded.read())) as exported:
                            sheet = exported.read('xl/worksheets/sheet1.xml').decode()
                            for text in ('A4', '培训', '0007', '示例同事', '周日记录', 'hidden="1"'):
                                self.assertIn(text, sheet)
                            self.assertNotIn('下一周记录', sheet)
                    confirm = owner.get('/personal-work/delete?week=2026-11-29&entry_id=2').read().decode()
                    self.assertIn('确认删除「周日记录」', confirm)
                    self.assertIn('周日记录', owner.get(report_url).read().decode('utf-8-sig'))
                    with self.assertRaises(urllib.error.HTTPError):
                        other.post('/personal-work/delete', entry_id=2)
                    owner.post('/personal-work/delete', entry_id=2).read()
                    self.assertNotIn('周日记录', owner.get(report_url).read().decode('utf-8-sig'))
                    self.assertNotIn('周度回顾', owner.get('/').read().decode())
                    self.assertEqual([row['案号'] for row in workbook_rows(owner.get('/export').read())], ['GC-OLD'])
                    with zipfile.ZipFile(io.BytesIO(owner.get('/backup').read())) as backup:
                        self.assertIn('周度回顾'.encode(), backup.read('patents.sqlite3'))

                    new_password = 'test reset new password'
                    forgot = guest.get('/forgot').read().decode()
                    self.assertIn('重设工作台密码.bat', forgot)
                    self.assertNotIn('恢复码', forgot)
                    with self.assertRaises(urllib.error.HTTPError) as blocked_reset:
                        guest.post('/forgot', username=fields['username'], password=new_password)
                    self.assertEqual(blocked_reset.exception.code, 400)
                    server.accounts.reset_local_password(fields['username'], new_password)
                    self.assertTrue(owner.get('/').geturl().endswith('/login'))
                    with self.assertRaises(urllib.error.HTTPError) as invalid:
                        guest.post('/login', username=fields['username'], password=password)
                    self.assertEqual(invalid.exception.code, 400)
                    self.assertIn('原有私密案件', owner.post('/login', username=fields['username'],
                                                             password=new_password).read().decode())
                    logout_token = owner.session().value
                    owner.post('/logout').read()
                    self.assertIsNone(server.accounts.user_for(logout_token))
                    self.assertTrue(owner.get('/backup').geturl().endswith('/login'))
                    self.assertIn('另一账户的案件', other.get('/').read().decode())
                    question = guest.post('/forgot', username=fields_other['username'], step='lookup').read().decode()
                    self.assertIn('你的大学是哪里？', question)
                    self.assertNotIn('独立测试答案', question)
                    reset_fields = dict(step='reset', username=fields_other['username'],
                                        password=new_password, confirm_password=new_password)
                    with self.assertRaises(urllib.error.HTTPError):
                        guest.post('/forgot', answer='错误答案', **reset_fields)
                    self.assertIn('密码已重设', guest.post('/forgot', answer='独立测试答案', **reset_fields).read().decode())
                    self.assertTrue(other.get('/').geturl().endswith('/login'))
                    other.post('/login', username=fields_other['username'], password=new_password).read()
                    with app.connect(root) as db:
                        db.executemany("INSERT INTO cases(number,name,type) VALUES(?,?,'发明')",
                                       [(f'PG-{index:03}', '分页测试') for index in range(108)])
                    owner.post('/login', username=fields['username'], password=new_password).read()
                    query = urllib.parse.urlencode({'q': '分页测试'})
                    for size, expected in (('25', 25), ('50', 50), ('100', 100), ('all', 108)):
                        page = owner.get(f'/?{query}&page_size={size}&sort=number').read().decode()
                        self.assertEqual(page.count('name="case_ids"'), expected)
                        self.assertIn('全选当前结果' if size == 'all' else '全选本页案件', page)
                    second = owner.get(f'/?{query}&page_size=50&page=2&sort=number').read().decode()
                    self.assertIn('第 2 / 3 页', second)
                    self.assertIn('上一页</a>', second)
                    self.assertIn('下一页</a>', second)
                    self.assertIn('PG-050', second)
                    self.assertNotIn('PG-049', second)
                    remembered = owner.post('/ledger/page-size', page_size='100', view_q='分页测试').read().decode()
                    self.assertEqual(remembered.count('name="case_ids"'), 100)
                    self.assertEqual(owner.get(f'/?{query}').read().decode().count('name="case_ids"'), 100)
                    self.assertIn('value="100" aria-current="true"', owner.get('/workspace').read().decode())
                    self.assertIn('value="25" aria-current="true"', other.get('/').read().decode())
                    workspace_size = owner.post('/ledger/page-size', page_size='50',
                                                view_management='1').read().decode()
                    self.assertIn('value="50" aria-current="true"', workspace_size)
                    owner.post('/ledger/sort', sort_choice='number:desc', view_management='1').read()
                    saved_sort = 'data-column="number" aria-sort="descending"'
                    owner.get('/personal-work').read()
                    self.assertIn(saved_sort, owner.get('/').read().decode())
                    self.assertIn(saved_sort, owner.get('/workspace').read().decode())
                    self.assertNotIn(saved_sort, other.get('/').read().decode())
                    reset_sort = owner.post('/ledger/sort', sort_choice='number:none',
                                            view_q='分页测试').read().decode()
                    self.assertNotIn('aria-sort=', reset_sort)
                    self.assertLess(reset_sort.index('PG-107'), reset_sort.index('PG-106'))
                    self.assertNotIn('aria-sort=', owner.get('/workspace').read().decode())
                    self.assertIn('name="sort_choice" value="number:asc"', reset_sort)

                    parent = owner.post('/folders/create', folder_name='项目分类').geturl()
                    parent_id = urllib.parse.parse_qs(urllib.parse.urlsplit(parent).query)['folder'][0]
                    self.assertIn('新建子文件夹', owner.get('/workspace?folder='+parent_id).read().decode())
                    child = owner.post('/folders/create', parent_id=parent_id, folder_name='子级').geturl()
                    child_id = urllib.parse.parse_qs(urllib.parse.urlsplit(child).query)['folder'][0]
                    owner.post('/folders/rename', folder_id=child_id, folder_name='子级已编辑').read()
                    owner.post('/folders/transfer', action='copy', destination=child_id, case_ids=[1]).read()
                    sibling = owner.post('/folders/create', parent_id=parent_id, folder_name='A子级').geturl()
                    sibling_id = urllib.parse.parse_qs(urllib.parse.urlsplit(sibling).query)['folder'][0]
                    moved = owner.post('/folders/reorder', folder_step=f'{child_id}:up',
                                       view_folder=child_id, view_management='1').read().decode()
                    self.assertIn('原有私密案件', moved)
                    self.assertLess(moved.index('>子级已编辑</span>'), moved.index('>A子级</span>'))
                    refreshed = owner.get('/workspace').read().decode()
                    self.assertLess(refreshed.index('>子级已编辑</span>'), refreshed.index('>A子级</span>'))
                    moved_back = owner.post('/folders/reorder', folder_step=f'{child_id}:down').read().decode()
                    self.assertLess(moved_back.index('>A子级</span>'), moved_back.index('>子级已编辑</span>'))
                    with app.connect(root) as db:
                        self.assertEqual(db.execute('SELECT parent_id FROM folders WHERE id=?', (child_id,)).fetchone()[0],
                                         int(parent_id))
                    self.assertNotIn('>A子级</span>', other.get('/workspace').read().decode())
                    self.assertIn('aria-label="调整侧栏宽度"', moved)
                    self.assertIn('data-count="1" aria-label="子级已编辑，1 件案件"', moved)
                    self.assertIn('class="folder-branch-toggle"', moved)
                    self.assertIn(f'/folders/organize?folder_id={parent_id}&amp;action=move', moved)
                    self.assertIn(f'/folders/organize?folder_id={parent_id}&amp;action=copy', moved)
                    self.assertIn('确认复制文件夹', owner.get(
                        f'/folders/organize?folder_id={parent_id}&action=copy').read().decode())
                    with self.assertRaises(urllib.error.HTTPError):
                        owner.post('/folders/organize', folder_id=parent_id, destination=child_id, action='move')
                    copied_folder = owner.post('/folders/organize', folder_id=parent_id, destination=0, action='copy').read().decode()
                    self.assertIn('项目分类（副本）', copied_folder)
                    self.assertIn('data-count="1" aria-label="子级已编辑，1 件案件"', copied_folder)
                    with app.connect(root) as db:
                        target_id = db.execute("SELECT id FROM folders WHERE name='项目分类（副本）'").fetchone()[0]
                        copy_child = db.execute("SELECT id,parent_id FROM folders WHERE name='子级已编辑' AND parent_id=?",
                                                (target_id,)).fetchone()
                        self.assertEqual(copy_child['parent_id'], target_id)
                        self.assertEqual(db.execute('SELECT case_id FROM folder_cases WHERE folder_id=?',
                                                    (copy_child['id'],)).fetchone()[0], 1)
                    with self.assertRaises(urllib.error.HTTPError) as duplicate_child:
                        owner.post('/folders/create', parent_id=parent_id, folder_name='子级已编辑')
                    self.assertIn('目标位置已有同名文件夹', duplicate_child.exception.read().decode())
                    transfer_options = owner.post('/folders/choose', case_ids=[1]).read().decode()
                    self.assertIn(f'<option value="{child_id}">项目分类 / 子级已编辑</option>', transfer_options)
                    self.assertIn(f'<option value="{copy_child["id"]}">项目分类（副本） / 子级已编辑</option>', transfer_options)
                    self.assertIn('aria-label="查找目标文件夹"', transfer_options)
                    self.assertIn('aria-label="查找新建于"', transfer_options)
                    self.assertIn('<select id="transfer-folder_parent_id" name="folder_parent_id">', transfer_options)
                    owner.post('/folders/transfer', action='copy', case_ids=[1], folder_name='项目分类',
                               folder_parent_id=copy_child['id']).read()
                    with app.connect(root) as db:
                        transferred = db.execute('''SELECT m.case_id FROM folders f JOIN folder_cases m ON m.folder_id=f.id
                            WHERE f.parent_id=? AND f.name=?''', (copy_child['id'], '项目分类')).fetchone()
                        self.assertEqual(transferred[0], 1)
                    folder_options = owner.get(f'/folders/organize?folder_id={sibling_id}&action=move').read().decode()
                    self.assertIn('项目分类 / 子级已编辑', folder_options)
                    self.assertIn('项目分类（副本） / 子级已编辑', folder_options)
                    with self.assertRaises(urllib.error.HTTPError) as move_conflict:
                        owner.post('/folders/organize', folder_id=child_id, destination=target_id, action='move')
                    self.assertIn('目标位置已有同名文件夹', move_conflict.exception.read().decode())
                    dragged = owner.post('/folders/reorder', drag_source=child_id, drag_target=sibling_id,
                                         drop_position='before', view_management='1').read().decode()
                    self.assertLess(dragged.index(f'data-folder="{child_id}"'), dragged.index(f'data-folder="{sibling_id}"'))
                    with self.assertRaises(urllib.error.HTTPError):
                        owner.post('/folders/reorder', drag_source=parent_id, drag_target=child_id, drop_position='inside')
                    owner.post('/folders/reorder', drag_source=sibling_id, drag_target=copy_child['id'], drop_position='inside').read()
                    with app.connect(root) as db:
                        self.assertEqual(db.execute('SELECT parent_id FROM folders WHERE id=?', (sibling_id,)).fetchone()[0],
                                         copy_child['id'])
                    owner.post('/folders/reorder', drag_source=sibling_id, drag_target=child_id, drop_position='after').read()
                    owner.post('/folders/organize', folder_id=parent_id, destination=target_id, action='move').read()
                    with app.connect(root) as db:
                        self.assertEqual(db.execute('SELECT parent_id FROM folders WHERE id=?', (parent_id,)).fetchone()[0],
                                         target_id)
                        self.assertEqual(db.execute('SELECT parent_id FROM folders WHERE id=?', (child_id,)).fetchone()[0],
                                         int(parent_id))
                    owner.post('/folders/organize', folder_id=parent_id, destination=0, action='move').read()
                    confirm_folder = owner.get(f'/folders/delete?folder_id={parent_id}').read().decode()
                    self.assertIn('同时删除 2 个下级文件夹', confirm_folder)
                    self.assertIn('子级已编辑', owner.get('/workspace').read().decode())
                    owner.post('/folders/delete', folder_id=parent_id, folder_name='项目分类',
                               descendants=','.join(sorted((child_id, sibling_id), key=int))).read()
                    after_delete = owner.get('/workspace').read().decode()
                    self.assertNotIn(f'data-folder="{child_id}"', after_delete)
                    self.assertIn(f'data-folder="{copy_child["id"]}"', after_delete)
                    self.assertIn('原有私密案件', owner.get('/case?id=1').read().decode())

                    settings = owner.get('/ledger/columns').read().decode()
                    self.assertIn('只显示案号和案件名称', settings)
                    self.assertIn('<legend>内置栏目</legend>', settings)
                    settings_fields = re.findall(
                        r'name="(known_[^"]+)" value="1"|name="(show_[^"]+)" value="1" checked', settings)
                    visibility = {known or checked: '1' for known, checked in settings_fields}
                    self.assertIn('known_filed_date', visibility)
                    self.assertIn('show_application_date', visibility)
                    visibility.pop('show_inventors')
                    visibility.pop('show_filed_date')
                    saved_visibility = owner.post('/ledger/columns', **visibility).read().decode()
                    self.assertIn('栏目显示设置已保存', saved_visibility)
                    self.assertIn('data-column="filed_date" hidden', saved_visibility)
                    visibility['show_filed_date'] = '1'
                    workspace_visibility = owner.post('/ledger/columns', view_management='1', **visibility)
                    self.assertEqual(urllib.parse.urlsplit(workspace_visibility.geturl()).path, '/workspace')
                    self.assertNotIn('data-column="filed_date" hidden', workspace_visibility.read().decode())
                    custom = owner.post('/ledger/columns/create', column_name='自定义备注').read().decode()
                    self.assertIn('新栏目已添加', custom)
                    self.assertIn('<legend>自定义栏目</legend>', owner.get('/ledger/columns').read().decode())
                    self.assertIn('data-column="inventors" hidden', custom)
                    self.assertIn('data-column="custom_1"', custom)
                    editable = owner.get('/?edit=1&row=1&focus=custom_1').read().decode()
                    self.assertIn('name="custom_1" type="text"', editable)
                    owner.post('/ledger/save', id=1, name='原有私密案件', type='发明', custom_1='自定义测试内容').read()
                    saved_custom = owner.get('/?'+urllib.parse.urlencode({'sort': 'custom_1', 'q': '原有私密案件'})).read().decode()
                    self.assertIn('自定义测试内容', saved_custom)
                    self.assertNotIn('data-column="custom_1"', other.get('/').read().decode())
                    detail = owner.get('/case?id=1').read().decode()
                    self.assertIn('<legend>自定义栏目</legend>', detail)
                    self.assertIn('name="custom_1" value="自定义测试内容"', detail)
                    self.assertIn('name="custom_1" value=""', owner.get('/new').read().decode())
                    owner.post('/save', id=1, name='原有私密案件', type='发明', custom_1='从详情修改').read()
                    self.assertIn('value="从详情修改"', owner.get('/?edit=1&row=1&focus=custom_1').read().decode())
                    owner.post('/save', id=1, name='原有私密案件', type='发明', custom_1='').read()
                    self.assertIn('name="custom_1" value=""', owner.get('/case?id=1').read().decode())
                    with app.connect(root) as db:
                        self.assertIsNone(db.execute('SELECT value FROM ledger_custom_values WHERE case_id=1 AND column_id=1').fetchone())
                    owner.post('/save', id=1, name='原有私密案件', type='发明', custom_1='自定义测试内容').read()
                    owner.post('/ledger/columns/create', column_name='是否 PCT').read()
                    self.assertIn('<select name="custom_2"><option value="" selected>未填写</option><option value="是">是</option><option value="否">否</option></select>',
                                  owner.get('/case?id=1').read().decode())
                    fixed_case = dict(id=1, name='原有私密案件', type='发明')
                    with self.assertRaises(urllib.error.HTTPError) as invalid_pct:
                        owner.post('/save', **fixed_case, custom_2='其他')
                    self.assertEqual(invalid_pct.exception.code, 400)
                    owner.post('/ledger/save', **fixed_case, custom_2='是').read()
                    self.assertIn('<option value="是" selected>是</option>', owner.get('/case?id=1').read().decode())
                    owner.post('/save', **fixed_case, custom_2='否').read()
                    self.assertRegex(owner.get('/?edit=1&row=1&focus=custom_2').read().decode(),
                                     r'<select name="custom_2"[^>]*>.*?<option value="否" selected>否</option>')
                    restored_column = owner.post('/ledger/columns', known_inventors='1', show_inventors='1').read().decode()
                    self.assertNotIn('data-column="inventors" hidden', restored_column)

                    added = owner.post('/ledger/groups/save', label='备注分组', field='custom_1').read().decode()
                    self.assertIn('备注分组', added)
                    with app.connect(root) as group_db:
                        group_id = group_db.execute("SELECT id FROM ledger_groups WHERE label='备注分组'").fetchone()[0]
                    filter_url = '/?'+urllib.parse.urlencode({'group': group_id, 'group_value': '自定义测试内容'})
                    grouped = owner.get(filter_url).read().decode()
                    self.assertEqual(grouped.count('name="case_ids"'), 1)
                    self.assertIn('原有私密案件', grouped)
                    changed_group = owner.post('/ledger/groups/save', group_id=group_id, label='案件分类', field='type').read().decode()
                    self.assertIn('案件分类', changed_group)
                    self.assertNotIn('备注分组', changed_group)
                    removed_group = owner.post('/ledger/groups/delete', group_id=group_id).read().decode()
                    self.assertNotIn('案件分类', removed_group)
                    owner.post('/ledger/groups/delete', group_id='year').read()
                    app.init(root)
                    self.assertNotIn('href="/?group=year"', owner.get('/').read().decode())
                    self.assertIn('href="/?group=year"', other.get('/').read().decode())

                    from xlsx_export import COLUMNS
                    template_row = dict.fromkeys((key for key, _, _ in COLUMNS), '')
                    upload_rows = [{**template_row, 'number': number, 'name': name} for number, name in (
                        ('gc-old', '已有案号测试'), ('NEW-01', '从表格导入'),
                        ('new-01', '表格重复测试'), ('NEW-02', '确认时冲突测试'), ('NO-NAME', ''),
                        ('BAD-DATE', '无效日期测试'))]
                    upload_rows[1].update(inventors='测试发明人甲、乙', assignee='测试处理人',
                                          filed_date='2026-11-23', application_date='2026/11/30',
                                          department='临港-litho', type='外观设计', custom_progress='已递交',
                                          rating='5', application_number='202611999999.0',
                                          received_date='2026-11-20', search_date='2026-11-24',
                                          claims_date='2026-11-25', description_date='2026-11-28',
                                          custom_1='来自 Excel 的备注', custom_2='是')
                    upload_rows[-1]['application_date'] = '2026/2/30'
                    columns_by_key = {column[0]: column for column in COLUMNS}
                    import_columns = tuple(columns_by_key[key] for key in
                                           ('application_date', 'assignee', 'name', 'inventors', 'number', 'filed_date'))
                    import_columns += tuple(column for column in COLUMNS if column not in import_columns)
                    import_columns += (('custom_1', '自定义备注', 20), ('custom_2', '是否PCT', 12))
                    for row in upload_rows:
                        row.setdefault('custom_1', '')
                        row.setdefault('custom_2', '')
                    with patch('xlsx_export.COLUMNS', import_columns):
                        workbook = app.ledger_workbook(upload_rows)
                    preview = owner.upload_file('/ledger/import/preview', filename='import.xlsx',
                                                payload=workbook, type='发明').decode()
                    self.assertIn('可导入 2 件，需跳过 4 行', preview)
                    self.assertIn('<td>测试发明人甲、乙</td><td>测试处理人</td><td>2026-11-23</td><td>2026-11-30</td>', preview)
                    self.assertIn('申请日格式或日期无效，跳过', preview)
                    self.assertIn('案号冲突：案件总览已有', preview)
                    self.assertIn('案号冲突：上传表格中重复', preview)
                    self.assertIn('<th>自定义备注</th><th>是否 PCT</th>', preview)
                    self.assertIn('<td>来自 Excel 的备注</td><td>是</td>', preview)
                    token = re.search(r'name="import_token" value="([^"]+)', preview)[1]
                    with self.assertRaises(urllib.error.HTTPError):
                        other.post('/ledger/import/commit', import_token=token)
                    owner.post('/save', number='NEW-02', name='确认前新建', type='发明').read()
                    imported = owner.post('/ledger/import/commit', import_token=token).read().decode()
                    self.assertIn('已导入 1 件', imported)
                    self.assertIn('以下案号在确认时发生冲突', imported)
                    with patch('xlsx_export.COLUMNS', COLUMNS[:2]):
                        workbook = app.ledger_workbook([
                            {'number': 'NEW-03', 'name': '只有案号和名称'},
                            {'number': '', 'name': '案号留空的案件'},
                        ])
                    preview = owner.upload_file('/ledger/import/preview', filename='basic.xlsx',
                                                payload=workbook, type='发明').decode()
                    token = re.search(r'name="import_token" value="([^"]+)', preview)[1]
                    self.assertIn('已导入 2 件', owner.post('/ledger/import/commit', import_token=token).read().decode())
                    with patch('xlsx_export.COLUMNS', (('extra', '原表备注', 20), ('name', '专利名称', 20))):
                        workbook = app.ledger_workbook([
                            {'extra': '不导入的内容', 'name': '省略案号甲'},
                            {'extra': '不导入的内容', 'name': '省略案号乙'},
                        ])
                    preview = owner.upload_file('/ledger/import/preview', filename='names.xlsx',
                                                payload=workbook, type='发明').decode()
                    self.assertIn('已忽略无法匹配的列（其他列仍可导入）：原表备注', preview)
                    self.assertNotIn('不导入的内容', preview)
                    token = re.search(r'name="import_token" value="([^"]+)', preview)[1]
                    self.assertIn('已导入 2 件', owner.post('/ledger/import/commit', import_token=token).read().decode())
                    with app.connect(root) as db:
                        self.assertEqual(tuple(db.execute(
                            "SELECT name,inventors,assignee,filed_date,application_date FROM cases WHERE number='NEW-01'").fetchone()),
                            ('从表格导入', '测试发明人甲、乙', '测试处理人', '2026-11-23', '2026-11-30'))
                        self.assertEqual(tuple(db.execute("""
                            SELECT department,type,custom_progress,rating,application_number,
                                   received_date,search_date,claims_date,description_date
                            FROM cases WHERE number='NEW-01'""").fetchone()),
                            ('临港-LITHO', '外观设计', '已递交', '5', '202611999999.0',
                             '2026-11-20', '2026-11-24', '2026-11-25', '2026-11-28'))
                        self.assertEqual(dict(db.execute("""
                            SELECT column_id,value FROM ledger_custom_values
                            WHERE case_id=(SELECT id FROM cases WHERE number='NEW-01')""")),
                            {1: '来自 Excel 的备注', 2: '是'})
                        self.assertEqual(db.execute("SELECT name FROM cases WHERE number='NEW-02'").fetchone()[0], '确认前新建')
                        self.assertEqual(tuple(db.execute(
                            "SELECT inventors,assignee,filed_date,application_date FROM cases WHERE number='NEW-03'").fetchone()),
                            ('', '', '', ''))
                        self.assertIsNone(db.execute("SELECT id FROM cases WHERE number='BAD-DATE'").fetchone())
                        self.assertEqual(db.execute('SELECT COUNT(*) FROM cases WHERE number IS NULL AND name IN (?,?,?)',
                            ('案号留空的案件', '省略案号甲', '省略案号乙')).fetchone()[0], 3)
                finally:
                    server.shutdown()
                    thread.join()

    def test_legacy_migration(self):
        original = app.DATA
        try:
            with tempfile.TemporaryDirectory() as temp:
                app.DATA = Path(temp)
                with app.connect() as db:
                    db.execute('CREATE TABLE cases(id INTEGER PRIMARY KEY, number TEXT NOT NULL UNIQUE, name TEXT NOT NULL, type TEXT NOT NULL)')
                    db.execute("INSERT INTO cases VALUES(42,'GC-OLD','原有案件','发明')")
                    db.execute('''CREATE TABLE folders(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                                 parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE, sort_index INTEGER)''')
                    db.execute("INSERT INTO folders VALUES(11,'旧项目',NULL,2),(12,'待分配',11,1),(13,'另一项目',NULL,1)")
                    db.execute('''CREATE TABLE folder_cases(folder_id INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
                                 case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                                 PRIMARY KEY(folder_id,case_id))''')
                    db.execute('INSERT INTO folder_cases VALUES(12,42)')
                    db.execute('CREATE TABLE records(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id), created TEXT NOT NULL, detail TEXT NOT NULL)')
                    db.execute("INSERT INTO records(case_id,created,detail) VALUES(42,'2026-01-01','原记录')")
                    db.execute('''CREATE TABLE office_actions(id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL REFERENCES cases(id),
                        kind TEXT NOT NULL, title TEXT NOT NULL, received_date TEXT NOT NULL DEFAULT '',
                        due_date TEXT NOT NULL DEFAULT '', reply_date TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '')''')
                    db.execute("INSERT INTO office_actions(id,case_id,kind,title,notes) VALUES(8,42,'审查意见通知书','旧 OA','旧记录备注')")
                app.init()
                with app.connect() as db:
                    db.execute("UPDATE cases SET inventors='张三、李四',department='研发部' WHERE id=42")
                    db.execute("UPDATE cases SET custom_progress='撰写中' WHERE id=42")
                    db.execute("INSERT INTO cases(id,number,name,type,department) VALUES(43,'GC-LITHO','旧部门案件','发明',' 临港– ｌｉｔｈｏ ')")
                app.init()  # Repeated starts must retain both new fields and related records.
                with app.connect() as db:
                    c = db.execute('SELECT * FROM cases WHERE id=42').fetchone()
                    self.assertEqual(c['number'],'GC-OLD')
                    self.assertEqual(c['inventors'],'张三、李四')
                    self.assertEqual(c['department'],'研发部')
                    self.assertEqual(c['assignee'], '')
                    self.assertEqual(c['custom_progress'], '权要')
                    self.assertEqual(c['rating'], '')
                    self.assertEqual(c['disclosure_text'], '')
                    self.assertEqual(c['memo_text'], '')
                    self.assertEqual(db.execute('SELECT case_id FROM records').fetchone()[0],42)
                    self.assertIn('撰写中 → 权要', db.execute('SELECT detail FROM records ORDER BY id DESC').fetchone()[0])
                    self.assertEqual(tuple(db.execute('SELECT case_id,oa_case_id,title,notes FROM office_actions WHERE id=8').fetchone()), (42,None,'旧 OA','旧记录备注'))
                    self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
                    self.assertEqual(db.execute('SELECT department FROM cases WHERE id=43').fetchone()[0], '临港-LITHO')
                    self.assertEqual(tuple(db.execute('SELECT parent_id,sort_index FROM folders WHERE id=12').fetchone()),
                                     (11, 1))
                    self.assertEqual(db.execute('SELECT case_id FROM folder_cases WHERE folder_id=12').fetchone()[0], 42)
                    self.assertIsNotNone(app.create_folder(db, '待分配', 13))
                    with self.assertRaises(ValueError):
                        app.create_folder(db, '待分配', 11)
        finally:
            app.DATA = original

    def test_complete_flow(self):
        original = app.DATA
        with tempfile.TemporaryDirectory() as temp:
            app.DATA = Path(temp)
            app.init()
            server = app.PatentServer(('127.0.0.1',0),app.DATA)
            thread = threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            base = 'http://127.0.0.1:'+str(server.server_port)
            browser = Browser(base)
            def get(path):
                return browser.get(path).read()
            def post(path,**fields):
                return browser.post(path, **fields).read()
            def upload(category,comp=''):
                browser.upload(1, category, comp)
            try:
                password = 'flow-test-password'
                post('/setup', username='台账测试', password=password, confirm_password=password,
                     setup_code=server.accounts.setup_code_path.read_text(encoding='utf-8').strip())
                post('/login', username='台账测试', password=password)
                home = get('/').decode()
                self.assertIn('暂无案件', home)
                self.assertLess(home.index("'.sidebar-width'"), home.index('href="/workspace.css"'))
                self.assertLess(home.index("root.classList.add('ledger-sidebar-collapsed')"), home.index('<body'))
                self.assertIn('data-view="ledger"', home)
                self.assertIn('data-view="workspace"', get('/workspace').decode())
                self.assertLess(home.index('restoreSidebar();'), home.index('class="ledger-results"'))
                toggle = home.split('id="sidebar-toggle"', 1)[1].split('>', 1)[0]
                self.assertNotIn('hidden', toggle)
                self.assertIn('class="oa-page"', get('/oa').decode())
                self.assertIn('<h1 class="visually-hidden">案件总览</h1>', home)
                self.assertIn('<h1 class="visually-hidden">个人工作空间</h1>', get('/workspace').decode())
                sidebar = home.split('<aside class="ledger-sidebar"', 1)[1].split('</aside>', 1)[0]
                self.assertIn('href="/new">新建立案', sidebar)
                self.assertIn('href="/workspace/folders">工作空间', sidebar)
                self.assertNotIn('案件文件夹', sidebar)
                self.assertLess(sidebar.index('搜索与筛选'), sidebar.index('工作空间'))
                self.assertNotIn('action="/save"', sidebar)
                draft = get('/new').decode()
                self.assertIn('action="/save"', draft)
                default_filed = re.search(r'type="date" name="filed_date" value="([^"]+)"', draft)[1]
                self.assertEqual(default_filed, app.dt.date.today().isoformat())
                self.assertIn('name="assignee" value=""', draft)
                suggestions = draft.split('<datalist id="assignee-suggestions">', 1)[1].split('</datalist>', 1)[0]
                self.assertEqual(re.findall(r'<option value="([^"]+)">', suggestions),
                                 [])
                self.assertIn('name="department" value="" list="department-suggestions" autocomplete="off"', draft)
                department_suggestions = draft.split('<datalist id="department-suggestions">', 1)[1].split('</datalist>', 1)[0]
                self.assertEqual(re.findall(r'<option value="([^"]+)">', department_suggestions),
                                 ['临港-PIE', '临港-ETCH', '临港-WET', '临港-DIFF', '临港-CMP', '临港-LITHO', '临港-TF', '工艺'])
                self.assertEqual(draft.count('<fieldset disabled>'), 6)
                for section in ('comparisons', 'attachments', 'records', 'deadline-list'):
                    self.assertIn(f'id="{section}"', draft)
                with app.connect() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM cases').fetchone()[0], 0)
                self.assertIn('<summary>当前进度 · 全部</summary>', sidebar)
                self.assertIn('aria-controls="ledger-width-dialog"', home)
                width_dialog = home.split('id="ledger-width-dialog"', 1)[1].split('</dialog>', 1)[0]
                self.assertIn('<option value="name">案件名称</option>', width_dialog)
                self.assertIn('name="column_width" type="number"', width_dialog)
                created = post('/save',number='GC-1818',name='中文测试案件',type='发明',filed_date=default_filed,inventors='张三、李四',department='研发部',assignee='赵六').decode()
                self.assertIn('GC-1818 · 中文测试案件', created)
                fixed_title = created.split('class="case-detail-top">', 1)[1].split('</h1>', 1)[0]+'</h1>'
                self.assertIn('<h1>GC-1818 · 中文测试案件</h1>', fixed_title)
                self.assertIn(f'name="date" value="{default_filed}"', created)
                self.assertIn('action="/upload"', created)
                self.assertIn('href="/oa?case=1">OA 管理', created)
                self.assertIn('aria-label="交底书：未上传附件"', created)
                self.assertIn('aria-label="申请文件：未上传附件"', created)
                missing_attachments = get('/').decode()
                self.assertIn('交底书：未上传</span>', missing_attachments)
                self.assertIn('申请文件：未上传</span>', missing_attachments)
                self.assertIn('name="application_blank" value="1">空白', missing_attachments)
                blank_application = get('/?application_blank=1&rating=__blank__').decode()
                self.assertIn('申请日：空白', blank_application)
                self.assertIn('评级：空白', blank_application)
                self.assertIn('中文测试案件', blank_application)
                for blank_filter in ('filed_blank=1', 'assignee_blank=1', 'department=__blank__', 'inventor=__blank__'):
                    self.assertNotIn('中文测试案件', get('/?'+blank_filter).decode())
                self.assertIn('中文测试案件', get('/?'+urllib.parse.urlencode(
                    {'department': ['__blank__', '研发部']}, doseq=True)).decode())
                self.assertNotIn('GC-1818', get('/workspace').decode())
                self.assertIn('张三、李四',get('/case?id=1').decode())
                self.assertIn('name="assignee" value="赵六"',get('/case?id=1').decode())
                post('/save',id=1,number='GC-1818',name='中文测试案件',type='发明',inventors='张三、王五',department='传感器部',assignee='周七')
                for term in ['王五','传感器部','周七']:
                    self.assertIn('中文测试案件',get('/?q='+urllib.parse.quote(term)).decode())
                details = get('/case?id=1').decode()
                for i, category in enumerate(['交底书', None, '对比文件', '权利要求书', '说明书与附图', None]):
                    card = details.split(f'<section class="stage-card" id="s{i}">', 1)[1].split('</section>', 1)[0]
                    self.assertEqual('<details class="stage-upload">' in card, category is not None)
                    if category:
                        self.assertIn(f'name="category" value="{category}"', card)
                        self.assertEqual('name="comparison_id"' in card, category == '对比文件')
                upload('交底书')
                self.assertIn('aria-label="交底书：已上传 1 个附件"', get('/case?id=1').decode())
                self.assertIn('交底书：已上传</span>', get('/').decode())
                post('/stage',id=1,stage='received_date',date='2026-10-31')
                disclosure = '\n 技术问题：样件 & 附图\n具体方案：<文字>  '
                saved_disclosure = post('/disclosure/save', id=1, disclosure_text=disclosure.replace('\n', '\r\n')).decode()
                self.assertIn('保存交底内容', saved_disclosure)
                self.assertIn('\n'+app.esc(disclosure)+'</textarea>', saved_disclosure)
                memo = '\n 待确认：<尺寸> & 图纸\n下周跟进  '
                saved_memo = post('/memo/save', id=1, memo_text=memo.replace('\n', '\r\n')).decode()
                self.assertIn('id="save-notice"', saved_memo)
                self.assertIn('\n'+app.esc(memo)+'</textarea>', saved_memo)
                self.assertEqual(get('/attachment?id=1'), b'file-content')
                self.assertIn('name="date" value="2026-10-31"', saved_disclosure)
                for n in range(2):
                    post('/comparison',id=1,publication='CN'+str(n),title='对比'+str(n),relevant='权利要求1、图2',differences='区别特征')
                    upload('对比文件',str(n+1))
                for key,date in [('search_date','2026-11-02'),('claims_date','2026-11-03'),('description_date','2026-11-05'),('application_date','2026-11-06')]:
                    post('/stage',id=1,stage=key,date=date)
                for cat in ['权利要求书','权利要求书','说明书与附图','申请文件']:
                    upload(cat)
                with_attachments = get('/case?id=1').decode()
                self.assertIn('href="#attachment-category-4" aria-label="申请文件：已上传 1 个附件"', with_attachments)
                self.assertIn('id="attachment-category-4">申请文件', with_attachments)
                self.assertIn('aria-label="权利要求书：已上传 2 个附件"', with_attachments)
                completed_list = get('/').decode()
                self.assertNotIn('class="ledger-attachment-status"', completed_list)
                post('/deadline',id=1,title='答复',due='2020-01-01')
                import datetime
                post('/deadline',id=1,title='缴费',due=(datetime.date.today()+datetime.timedelta(days=10)).isoformat())
                self.assertIn('已逾期',get('/deadlines').decode())
                self.assertIn('未来30天内到期',get('/deadlines').decode())
                oa = post('/oa/save', case_id=1, kind='审查意见通知书', title='第一次审查意见',
                          received_date='2020-01-01', due_date='2020-02-01', notes='测试备注').decode()
                self.assertIn('第一次审查意见', oa)
                self.assertIn('已逾期', oa)
                self.assertIn('测试备注', get('/oa?case=1&edit=1').decode())
                answered = post('/oa/save', oa_id=1, case_id=1, kind='审查意见通知书', title='第一次审查意见',
                                received_date='2020-01-01', due_date='2020-02-01', reply_date='2020-01-28').decode()
                self.assertIn('已答复', answered)
                self.assertIn('href="/oa/new">新建 OA 案件', get('/oa').decode())
                oa_form = get('/oa/new').decode()
                self.assertIn('action="/oa/case/save"', oa_form)
                self.assertIn('name="assignee" value="" list="assignee-suggestions"', oa_form)
                for kind in ('一通', '二通', '三通', '驳回', '补正'):
                    self.assertIn(f'<option value="{kind}">', oa_form)
                with self.assertRaises(urllib.error.HTTPError):
                    post('/oa/case/save', name='未选择通知类型', received_date='2026-11-23')
                created_oa = post('/oa/case/save', number='OA-001', name='独立审查案件', application_number='CN100188',
                                  assignee='专用处理人', kind='一通', received_date='2026-11-23', due_date='2026-12-18', notes='首份通知备注').decode()
                self.assertIn('独立审查案件', created_oa)
                self.assertIn('value="oa:1" selected', created_oa)
                self.assertIn('第一次审查意见通知书', created_oa)
                self.assertIn('2026-12-18', created_oa)
                self.assertNotIn('独立审查案件', get('/').decode())
                self.assertNotIn('独立审查案件', get('/workspace').decode())
                standalone = post('/oa/save', target='oa:1', kind='二通', title='独立 OA 通知').decode()
                self.assertIn('独立 OA 通知', standalone)
                one = get('/oa?oa_case=1&'+urllib.parse.urlencode({'kind':'一通'})).decode()
                self.assertIn('第一次审查意见通知书', one)
                self.assertNotIn('独立 OA 通知', one)
                self.assertNotIn('<td>第一次审查意见</td>', standalone)
                self.assertNotIn('独立 OA 通知', get('/oa?case=1').decode())
                with self.assertRaises(urllib.error.HTTPError):
                    post('/oa/save', oa_id=1, target='oa:1', kind='审查意见通知书', title='不应覆盖台账 OA')
                with app.connect() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM cases').fetchone()[0], 1)
                    self.assertEqual(tuple(db.execute('SELECT case_id,oa_case_id FROM office_actions WHERE title=?', ('独立 OA 通知',)).fetchone()), (None,1))
                    self.assertEqual(tuple(db.execute('SELECT notes,due_date FROM office_actions WHERE kind=?', ('一通',)).fetchone()), ('首份通知备注','2026-12-18'))
                    self.assertFalse(db.execute("SELECT 1 FROM records WHERE detail LIKE '%独立 OA 通知%'").fetchone())
                post('/save',id=1,number='GC-2026-001',name='中文测试案件',type='发明')
                with app.connect() as db:
                    c = db.execute('SELECT * FROM cases').fetchone()
                    self.assertEqual(c['application_number'],'')
                    self.assertEqual(c['claims_date'],'2026-11-03')
                    self.assertEqual(c['description_date'],'2026-11-05')
                    self.assertEqual(c['inventors'],'张三、王五')
                    self.assertEqual(c['department'],'传感器部')
                    for table,count in [('comparisons',2),('attachments',7),('deadlines',2)]:
                        self.assertEqual(db.execute('SELECT COUNT(*) FROM '+table+' WHERE case_id=1').fetchone()[0],count)
                    self.assertGreater(db.execute('SELECT COUNT(*) FROM records WHERE case_id=1').fetchone()[0],10)
                self.assertEqual(get('/attachment?id=1'),b'file-content')
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    post('/save',number='GC-2026-001',name='重复',type='发明')
                self.assertEqual(ctx.exception.code,400)
                self.assertIn('案号已存在',ctx.exception.read().decode())
                post('/stage',id=1,stage='application_date',date='2026-11-06',application_number='202610000001')
                self.assertIn('中文测试案件',get('/?q=202610000001&type='+urllib.parse.quote('发明')).decode())
                self.assertNotIn('中文测试案件',get('/?q='+urllib.parse.quote('不存在')).decode())
                self.assertIn('当前进度：待分配', get('/case?id=1').decode())
                custom = '权要'
                edited = post('/save', id=1, number='GC-2026-001', name='中文测试案件', type='发明', custom_progress=custom).decode()
                self.assertIn('当前进度：权要', edited)
                custom_ledger = get('/?'+urllib.parse.urlencode({'status':custom})).decode()
                self.assertIn('中文测试案件', custom_ledger)
                self.assertIn(f'name="status" value="{app.esc(custom)}" checked', custom_ledger)
                self.assertNotIn('中文测试案件', get('/?'+urllib.parse.urlencode({'status':'已递交'})).decode())
                with browser.get('/export') as exported:
                    self.assertEqual(exported.headers.get_content_type(), app.XLSX_MIME)
                    self.assertTrue(exported.headers['Content-Disposition'].endswith('.xlsx'))
                    rows = workbook_rows(exported.read())
                self.assertEqual(rows[0]['案号'], 'GC-2026-001')
                self.assertEqual(rows[0]['发明人'], '张三、王五')
                self.assertEqual(rows[0]['部门'], '传感器部')
                self.assertEqual(rows[0]['处理人'], '周七')
                self.assertEqual(rows[0]['当前进度'], custom)
                with zipfile.ZipFile(io.BytesIO(get('/backup'))) as z:
                    self.assertEqual(len([n for n in z.namelist() if n.startswith('uploads/')]),7)
                    restore = Path(temp)/'restore'
                    z.extractall(restore)
                import sqlite3
                with sqlite3.connect(restore/'patents.sqlite3',factory=app.Connection) as db:
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
                    self.assertEqual(db.execute('SELECT number FROM cases').fetchone()[0],'GC-2026-001')
                    self.assertEqual(db.execute('SELECT inventors,department,assignee FROM cases').fetchone(),('张三、王五','传感器部','周七'))
                    self.assertEqual(db.execute('SELECT disclosure_text FROM cases WHERE id=1').fetchone()[0], disclosure)
                    self.assertEqual(db.execute('SELECT memo_text FROM cases WHERE id=1').fetchone()[0], memo)
                app.DATA = restore
                server.data_root = restore
                self.assertIn('当前进度：权要',get('/case?id=1').decode())
                for invalid in ('', '自定义文字'):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        post('/save', id=1, number='GC-2026-001', name='中文测试案件', type='发明', custom_progress=invalid)
                    self.assertEqual(error.exception.code, 400)
                self.assertIn('当前进度：权要', get('/case?id=1').decode())
                self.assertEqual(get('/attachment?id=1'),b'file-content')
                post('/toggle',deadline_id=1)
                self.assertIn('已完成',get('/deadlines').decode())
                with app.connect() as db:
                    first, second = db.execute("SELECT * FROM attachments WHERE category='权利要求书' ORDER BY id").fetchall()
                    self.assertEqual(first['name'], second['name'])
                confirm_url = '/attachment/delete?file='+first['stored']
                self.assertIn(confirm_url, get('/case?id=1').decode())
                self.assertIn('确认删除', get(confirm_url).decode())
                self.assertTrue((restore/'uploads'/first['stored']).is_file())
                post('/attachment/delete', id=1, file=first['stored'])
                self.assertFalse((restore/'uploads'/first['stored']).exists())
                with self.assertRaises(urllib.error.HTTPError) as missing:
                    get('/attachment?id='+str(first['id']))
                self.assertEqual(missing.exception.code, 404)
                self.assertEqual(get('/attachment?id='+str(second['id'])), b'file-content')
                after_delete = get('/case?id=1').decode()
                self.assertIn('删除附件：权利要求书', after_delete)
                self.assertIn('aria-label="权利要求书：已上传 1 个附件"', after_delete)
                with zipfile.ZipFile(io.BytesIO(get('/backup'))) as z:
                    self.assertNotIn('uploads/'+first['stored'], z.namelist())
                    self.assertIn('uploads/'+second['stored'], z.namelist())

                with app.connect() as db:
                    final_original = db.execute("SELECT id, stored FROM attachments WHERE category='申请文件'").fetchone()
                self.assertIn(f'href="/attachment?id={final_original["id"]}" title="下载最终申请文件">中文测试案件</a>', get('/').decode())
                browser.upload_file('/upload', id=1, category='申请文件', payload=b'new application revision')
                with app.connect() as db:
                    newer_file = db.execute("SELECT MAX(id) FROM attachments WHERE category='申请文件'").fetchone()[0]
                self.assertIn(f'href="/attachment?id={newer_file}" title="下载最终申请文件">中文测试案件</a>', get('/').decode())
                with self.assertRaises(urllib.error.HTTPError):
                    post('/attachment/final', id=1, file=second['stored'])
                chosen_final = post('/attachment/final', id=1, file=final_original['stored']).decode()
                self.assertIn('设为最终申请文件：中文稿件.txt', chosen_final)
                self.assertIn(f'href="/attachment?id={final_original["id"]}" title="下载最终申请文件">中文测试案件</a>', get('/').decode())
                self.assertEqual(get(f'/attachment?id={final_original["id"]}'), b'file-content')
                for payload in (get('/export?with_files=1'), post('/export/selected-with-files', case_ids=[1])):
                    with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
                        with zipfile.ZipFile(io.BytesIO(bundle.read('案件总览.xlsx'))) as workbook:
                            overview = ElementTree.fromstring(workbook.read('xl/worksheets/_rels/sheet1.xml.rels'))
                            version_links = ElementTree.fromstring(workbook.read('xl/worksheets/_rels/sheet2.xml.rels'))
                            links_sheet = ElementTree.fromstring(workbook.read('xl/worksheets/sheet2.xml'))
                            self.assertEqual(len(links_sheet.findall('{*}hyperlinks/{*}hyperlink')), 2)
                            final_link = overview[0].get('Target')
                            self.assertEqual(final_link, 'application-files\\1\\中文测试案件.txt')
                            final_path = final_link.replace('\\', '/')
                            targets = [link.get('Target').replace('\\', '/') for link in version_links]
                            self.assertEqual(targets, [final_path, 'application-files/1/中文测试案件（版本 2）.txt'])
                            self.assertIn('中文测试案件.txt'.encode(), workbook.read('xl/worksheets/sheet1.xml'))
                            self.assertEqual([bundle.read(path) for path in targets], [b'file-content', b'new application revision'])
                self.assertEqual(app.export_application_name('带/符号的?名称', '稿件.docx', 1), '带_符号的_名称.docx')
                self.assertEqual(app.export_application_name('CON', '稿件.pdf', 1), '_CON.pdf')

                post('/save', number='GC-EARLY', name='中文测试早申请', type='发明', rating='0')
                post('/stage', id=2, stage='application_date', date='2026-02-01')
                undated = post('/save', number='GC-UNDATED', name='中文测试未申请', type='发明', filed_date='').decode()
                self.assertIn('name="date" value=""', undated)
                post('/save', number='GC-OTHER', name='中文测试其他类型', type='实用新型', rating='5', department='临港-litho')
                litho_query = urllib.parse.urlencode({'department': ['临港-litho', '临港-LITHO', '临港－ ｌｉｔｈｏ']}, doseq=True)
                litho = get('/?'+litho_query).decode()
                self.assertIn('GC-OTHER', litho)
                self.assertIn('部门 · 已选 1 项', litho)
                self.assertNotIn('value="临港-litho"', litho)
                rating_sorted = get('/?sort=rating&order=asc').decode()
                self.assertLess(rating_sorted.index('GC-EARLY'), rating_sorted.index('GC-OTHER'))
                self.assertLess(rating_sorted.index('GC-OTHER'), rating_sorted.index('GC-UNDATED'))
                zero_scores = get('/?rating=0').decode()
                self.assertIn('GC-EARLY', zero_scores)
                self.assertNotIn('GC-UNDATED', zero_scores)
                self.assertNotIn('GC-OTHER', zero_scores)
                unrated = get('/?'+urllib.parse.urlencode({'rating': '未评级'})).decode()
                self.assertIn('GC-UNDATED', unrated)
                self.assertNotIn('GC-EARLY', unrated)
                rating_query = urllib.parse.urlencode({'rating': ['0', '__blank__']}, doseq=True)
                multi_rating = get('/?'+rating_query).decode()
                self.assertIn('GC-EARLY', multi_rating)
                self.assertIn('GC-UNDATED', multi_rating)
                self.assertNotIn('GC-OTHER', multi_rating)
                self.assertIn('name="rating" value="0" checked', multi_rating)
                self.assertIn('name="rating" value="__blank__" checked', multi_rating)
                rated_export = workbook_rows(post('/export/selected', case_ids=[2, 3], view_rating=['0', '__blank__']))
                self.assertEqual({row['案号'] for row in rated_export}, {'GC-EARLY', 'GC-UNDATED'})
                with self.assertRaises(urllib.error.HTTPError):
                    post('/save', id=2, number='GC-EARLY', name='中文测试早申请', type='发明', rating='6')
                filters = {'q':'中文测试', 'type':'发明', 'sort':'application_date'}
                for direction, expected in [('asc',['GC-EARLY','GC-2026-001']), ('desc',['GC-2026-001','GC-EARLY'])]:
                    ledger = get('/?'+urllib.parse.urlencode({**filters,'order':direction})).decode()
                    positions = [ledger.index(number) for number in expected+['GC-UNDATED']]
                    self.assertEqual(positions, sorted(positions))
                    self.assertNotIn('GC-OTHER', ledger)
                    opposite = 'desc' if direction == 'asc' else 'none'
                    self.assertIn(f'name="sort_choice" value="application_date:{opposite}"', ledger)
                for key, _ in app.LEDGER_COLUMNS:
                    self.assertIn(f'name="sort_choice" value="{key}:', ledger)
                    has_filter = True  # New name filter selects cases missing disclosure/application attachments.
                    self.assertEqual(f'aria-controls="column-filter-{key}"' in ledger, has_filter)
                    self.assertEqual(f'<dialog id="column-filter-{key}"' in ledger, has_filter)

                post('/save', name='待编号甲', type='发明')
                post('/save', number='  ', name='待编号乙', type='发明')
                pending_query = urllib.parse.urlencode({'number': '待补录'})
                pending_list = get('/?'+pending_query).decode()
                self.assertIn('待编号甲', pending_list)
                self.assertIn('待编号乙', pending_list)
                self.assertNotIn('GC-EARLY', pending_list)
                self.assertIn(f'<a href="/?{pending_query}">只看待补录</a>', get('/').decode())
                ledger = get('/?'+urllib.parse.urlencode({'q':'待编号','sort':'number'})).decode()
                for cid in (5, 6):
                    self.assertIn(f'/case?id={cid}" target="_blank" rel="noopener">待补录</a>', ledger)
                rows = workbook_rows(get('/export'))
                self.assertEqual([row['案号'] for row in rows if row['案件名称'].startswith('待编号')], ['', ''])
                self.assertEqual(next(row['评级'] for row in rows if row['案号'] == 'GC-EARLY'), '0')
                post('/deadline', id=5, title='补齐资料', due='2026-12-01')
                with self.assertRaises(urllib.error.HTTPError) as duplicate:
                    post('/save', id=5, number='GC-EARLY', name='待编号甲', type='发明')
                self.assertEqual(duplicate.exception.code, 400)
                post('/save', id=5, number='GC-LATER', name='待编号甲', type='发明')
                self.assertIn('/case?id=5">GC-LATER</a>', get('/deadlines').decode())

                self.assertNotIn('action="/ledger/save"', get('/?row=1').decode())
                edit_mode = get('/?edit=1').decode()
                self.assertIn('退出编辑', edit_mode)
                self.assertIn('edit=1&amp;row=1', edit_mode)
                editor = get('/?edit=1&row=1&focus=progress').decode()
                editable_row = editor.split('class="ledger-edit-row">',1)[1].split('</tr>',1)[0]
                self.assertRegex(editable_row, r'name="assignee"[^>]*list="assignee-suggestions"')
                self.assertRegex(editable_row, r'name="department"[^>]*list="department-suggestions" autocomplete="off"')
                progress_select = editable_row.split('class="ledger-edit-cell progress" data-edit-focus>',1)[1].split('</select>',1)[0]
                self.assertIn('<select name="custom_progress"', progress_select)
                self.assertEqual(progress_select.count('<option '), len(app.PROGRESS_OPTIONS))
                self.assertIn('value="暂停"', progress_select)
                for key, _ in app.LEDGER_COLUMNS:
                    field = 'custom_progress' if key == 'progress' else key
                    self.assertIn(f'name="{field}"', editable_row)
                edits = dict(id=1, number='GC-EDITED', name='台账直接修改', type='实用新型',
                             filed_date='2026-10-03', application_date='2026-11-09', department='部门更新',
                             inventors='发明人更新', assignee='处理人更新', custom_progress='说明书', rating='4', view_sort='filed_date')
                with self.assertRaises(urllib.error.HTTPError) as duplicate:
                    post('/ledger/save', **{**edits, 'number':'GC-EARLY'})
                self.assertEqual(duplicate.exception.code, 400)
                saved = post('/ledger/save', **edits).decode()
                self.assertIn('退出编辑', saved)
                self.assertNotIn('action="/ledger/save"', saved)
                self.assertIn('aria-sort="ascending"', saved)
                with app.connect() as db:
                    updated = db.execute('SELECT * FROM cases WHERE id=1').fetchone()
                    for key in ('number','name','type','filed_date','application_date','department','inventors','assignee','custom_progress','rating'):
                        self.assertEqual(updated[key], edits[key])
                    self.assertEqual(updated['application_number'], '202610000001')

                post('/stage', id=1, stage='application_date', date='2025-11-09', application_number='202610000001')
                post('/stage', id=2, stage='application_date', date='2025-02-01')
                second_department = '器件,工艺部'
                post('/save', id=2, number='GC-EARLY', name='中文测试早申请', type='发明',
                     department=second_department, assignee='第二处理人', inventors='第二发明人、共同发明人')
                inventors = ('发明人更新', '共同发明人')
                inventor_query = urllib.parse.urlencode({'inventor': inventors}, doseq=True)
                selected_inventors = get('/?'+inventor_query).decode()
                self.assertIn('发明人 · 已选 2 项', selected_inventors)
                self.assertIn('GC-EDITED', selected_inventors)
                self.assertIn('GC-EARLY', selected_inventors)
                self.assertNotIn('GC-UNDATED', selected_inventors)
                for name in inventors:
                    self.assertEqual(selected_inventors.count(f'name="inventor" value="{name}" checked'), 3)
                inventor_export = workbook_rows(post('/export/selected', case_ids=[1, 2], view_inventor=inventors))
                self.assertEqual({row['案号'] for row in inventor_export}, {'GC-EDITED', 'GC-EARLY'})
                inventors_with_empty = get('/?'+urllib.parse.urlencode(
                    {'inventor': [inventors[0], '__blank__']}, doseq=True)).decode()
                self.assertIn('GC-EDITED', inventors_with_empty)
                self.assertIn('GC-UNDATED', inventors_with_empty)
                self.assertNotIn('GC-EARLY', inventors_with_empty)
                assignees = ('处理人更新', '第二处理人')
                assignee_query = urllib.parse.urlencode({'assignees': assignees}, doseq=True)
                selected_assignees = get('/?'+assignee_query).decode()
                self.assertIn('GC-EDITED', selected_assignees)
                self.assertIn('GC-EARLY', selected_assignees)
                self.assertNotIn('GC-UNDATED', selected_assignees)
                for name in assignees:
                    self.assertEqual(selected_assignees.count(f'name="assignees" value="{name}" checked'), 3)
                    self.assertIn(f'移除筛选 处理人：{name}', selected_assignees)
                assignee_export = workbook_rows(post('/export/selected', case_ids=[1, 2], view_assignees=assignees))
                self.assertEqual({row['案号'] for row in assignee_export}, {'GC-EDITED', 'GC-EARLY'})
                assignees_with_empty = get('/?'+urllib.parse.urlencode(
                    {'assignees': [assignees[0], '__blank__']}, doseq=True)).decode()
                self.assertIn('GC-EDITED', assignees_with_empty)
                self.assertIn('GC-UNDATED', assignees_with_empty)
                self.assertNotIn('GC-EARLY', assignees_with_empty)
                departments = ('部门更新', second_department)
                multi_query = urllib.parse.urlencode({'department': departments, 'year': '2025'}, doseq=True)
                multi = get('/?'+multi_query).decode()
                self.assertIn('部门 · 已选 2 项', multi)
                self.assertEqual(multi.count('name="case_ids"'), 2)
                self.assertIn('GC-EDITED', multi)
                self.assertIn('GC-EARLY', multi)
                self.assertNotIn('GC-UNDATED', multi)
                sort_form = multi.split('id="ledger-sort-form"', 1)[1].split('</form>', 1)[0]
                self.assertIn('name="view_year" value="2025"', sort_form)
                for department in departments:
                    self.assertIn(f'name="view_department" value="{app.esc(department)}"', sort_form)
                for department in departments:
                    self.assertEqual(multi.count(f'name="department" value="{department}" checked'), 3)
                    self.assertIn(f'aria-label="移除筛选 部门：{department}"', multi)
                narrowed = get('/?'+urllib.parse.urlencode({'department': second_department, 'year': '2025'})).decode()
                self.assertIn('GC-EARLY', narrowed)
                self.assertNotIn('GC-EDITED', narrowed)
                multi_selection = post('/folders/choose', case_ids=[1, 2], view_department=departments, view_year='2025').decode()
                for department in departments:
                    self.assertIn(f'name="view_department" value="{department}"', multi_selection)
                self.assertIn('formaction="/export/selected">导出所选 Excel', multi)
                selected_rows = workbook_rows(post('/export/selected', case_ids=[2, 2], view_department=departments))
                self.assertEqual([row['案号'] for row in selected_rows], ['GC-EARLY'])
                with self.assertRaises(urllib.error.HTTPError):
                    post('/export/selected', case_ids=[])
                folder_filters = {'year':'2025', 'number':'GC-EDIT', 'department':'部门更新',
                                  'name':'直接修改', 'assignee':'理人更新', 'inventor':'发明人更新',
                                  'status':'说明书', 'type':'实用新型', 'rating':'4', 'filed_from':'2026-10-03', 'filed_to':'2026-10-03',
                                  'application_from':'2025-11-09', 'application_to':'2025-11-09'}
                filtered = get('/?'+urllib.parse.urlencode(folder_filters)).decode()
                self.assertIn('保存到工作空间', filtered.split('<thead>', 1)[0])
                self.assertEqual(filtered.count('name="case_ids"'), 1)
                self.assertIn('GC-EDITED', filtered)
                self.assertNotIn('GC-EARLY', filtered)
                self.assertIn('筛选申请日（已启用）', filtered)
                self.assertIn('清除本列筛选', filtered)
                self.assertIn('清除筛选', filtered)
                sidebar_filters = filtered.split('<aside class="ledger-sidebar"', 1)[1].split('</aside>', 1)[0]
                self.assertIn('<summary>处理人 · 已筛选</summary>', sidebar_filters)
                self.assertIn('name="rating" value="4" checked', sidebar_filters)
                self.assertIn('name="filed_from" value="2026-10-03"', sidebar_filters)
                self.assertIn('name="application_from" value="2025-11-09"', sidebar_filters)
                self.assertIn('name="year" value="2025"', sidebar_filters)
                annual = get('/?application_from=2025-01-01&application_to=2025-12-31'
                             '&filed_from=2026-01-01&filed_to=2026-12-31').decode()
                application_dialog = annual.split('id="column-filter-application_date"', 1)[1].split('</dialog>', 1)[0]
                filed_dialog = annual.split('id="column-filter-filed_date"', 1)[1].split('</dialog>', 1)[0]
                self.assertIn('name="year" value="2025"', application_dialog)
                self.assertIn('<option value="2026" selected>2026 年</option>', filed_dialog)
                self.assertIn('GC-EDITED', annual)
                self.assertNotIn('GC-EARLY', annual)
                statuses = ('说明书', '待分配')
                multi_status = get('/?'+urllib.parse.urlencode({'status': statuses, 'year': '2025'}, doseq=True)).decode()
                self.assertIn('当前进度 · 已选 2 项', multi_status)
                self.assertEqual(multi_status.count('name="case_ids"'), 2)
                self.assertIn('GC-EDITED', multi_status)
                self.assertIn('GC-EARLY', multi_status)
                progress_dialog = multi_status.split('id="column-filter-progress"', 1)[1].split('</dialog>', 1)[0]
                for status in statuses:
                    self.assertIn(f'name="status" value="{status}" checked', progress_dialog)
                progress_export = workbook_rows(post('/export/selected', case_ids=[1, 2], view_status=statuses, view_year='2025'))
                self.assertEqual({row['案号'] for row in progress_export}, {'GC-EDITED', 'GC-EARLY'})
                for query in ('filed_to=2026-10-02', 'application_from=2025-11-10', 'name=missing', 'assignee=missing'):
                    self.assertNotIn('GC-EDITED', get('/?'+query).decode())
                self.assertIn('/case?id=2#attachments" title="查看附件与版本" target="_blank" rel="noopener">中文测试早申请</a>',
                              get('/').decode())
                transfer = {'view_'+key:value for key,value in folder_filters.items()}
                empty_folder = post('/folders/create', folder_name='2025申请').decode()
                self.assertIn('工作空间 · 2025申请', empty_folder)
                self.assertNotIn('GC-EDITED', empty_folder)
                with app.connect() as db:
                    folder = db.execute("SELECT id FROM folders WHERE name='2025申请'").fetchone()[0]
                chooser = post('/folders/choose', case_ids=[1], **transfer).decode()
                self.assertIn('确认保存', chooser)
                self.assertIn('GC-EDITED', chooser)
                self.assertNotIn('GC-EARLY', chooser)
                with self.assertRaises(urllib.error.HTTPError):
                    post('/folders/transfer', action='copy', destination=folder, case_ids=[2], **transfer)
                copied = post('/folders/transfer', action='copy', destination=folder, case_ids=[1], **transfer).decode()
                self.assertIn('工作空间 · 2025申请', copied)
                self.assertIn('GC-EDITED', copied)
                self.assertNotIn('GC-EARLY', copied)
                self.assertNotIn('class="ledger-attachment-status"', copied)
                selected_folder = workbook_rows(post('/export/selected', case_ids=[1], view_folder=folder, view_management='1'))
                self.assertEqual([row['案号'] for row in selected_folder], ['GC-EDITED'])
                with self.assertRaises(urllib.error.HTTPError):
                    post('/export/selected', case_ids=[2], view_folder=folder, view_management='1')
                workspace_file = f'/attachment?id={final_original["id"]}&folder={folder}&management=1'
                self.assertIn(f'href="{app.esc(workspace_file)}" title="下载最终申请文件">台账直接修改</a>', copied)
                self.assertEqual(get(workspace_file), b'file-content')
                file_scope = dict(id=1, file=final_original['stored'], view_folder=folder, view_management='1')
                post('/folders/attachment/remove', **file_scope)
                folder_list = get(f'/workspace?folder={folder}').decode()
                self.assertNotIn(app.esc(workspace_file), folder_list)
                self.assertNotIn('class="ledger-attachment-status"', folder_list)
                scoped_export = post('/export/selected-with-files', case_ids=[1], view_folder=folder, view_management='1')
                with zipfile.ZipFile(io.BytesIO(scoped_export)) as bundle:
                    self.assertEqual([name for name in bundle.namelist() if name.startswith('application-files/')],
                                     ['application-files/1/台账直接修改.txt'])
                    self.assertEqual(bundle.read('application-files/1/台账直接修改.txt'), b'new application revision')
                self.assertIn(f'href="/attachment?id={final_original["id"]}" title="下载最终申请文件">台账直接修改</a>', get('/').decode())
                post('/folders/attachment/restore', **file_scope)
                workspace_filtered = get(f'/workspace?folder={folder}&application_from=2025-11-09&sort=name').decode()
                self.assertIn('GC-EDITED', workspace_filtered)
                self.assertIn('action="/workspace"', workspace_filtered)
                workspace_blank = get(f'/workspace?folder={folder}&application_blank=1').decode()
                self.assertNotIn('GC-EDITED', workspace_blank)
                self.assertIn('申请日：空白', workspace_blank)
                post('/folders/transfer', action='copy', destination=folder, case_ids=[1], **transfer)
                self.assertNotIn('新建立案', get(f'/?folder={folder}').decode())
                self.assertNotIn('action="/save"', get(f'/new?folder={folder}').decode())
                with app.connect() as db:
                    self.assertEqual([tuple(row) for row in db.execute('SELECT folder_id, case_id FROM folder_cases')], [(folder, 1)])
                moved = post('/folders/transfer', action='move', folder_name='交接', view_folder=folder, case_ids=[1]).decode()
                self.assertIn('工作空间 · 交接', moved)
                self.assertIn('GC-EDITED', moved)
                self.assertNotIn('GC-EDITED', get(f'/?folder={folder}').decode())
                self.assertIn('GC-EDITED', get('/').decode())
                self.assertEqual(get('/attachment?id=1'), b'file-content')
                with self.assertRaises(urllib.error.HTTPError):
                    post('/save', folder=folder, name='从文件夹新建', type='发明')
                self.assertNotIn('从文件夹新建', get('/').decode())
                post('/save', name='台账创建后加入', type='发明')
                with app.connect() as db:
                    new_id = db.execute("SELECT id FROM cases WHERE name='台账创建后加入'").fetchone()[0]
                post('/folders/transfer', action='copy', destination=folder, case_ids=[new_id])
                self.assertIn('台账创建后加入', get(f'/?folder={folder}').decode())

                manage = get('/manage?'+urllib.parse.urlencode({'group':'inventor','year':'2025'})).decode()
                self.assertIn('发明人更新（1）', manage)
                self.assertIn('/workspace?', manage)
                home = get('/').decode()
                for group in ('year', 'inventor', 'department'):
                    self.assertIn(f'href="/?group={group}"', home)
                home_group = get('/?'+urllib.parse.urlencode({'group':'inventor','year':'2025'})).decode()
                self.assertIn('发明人更新（1）', home_group)
                filtered_by_group = get('/?'+urllib.parse.urlencode({'group':'inventor','year':'2025','inventor':'发明人更新'})).decode()
                self.assertIn('GC-EDITED', filtered_by_group)
                self.assertNotIn('GC-EARLY', filtered_by_group)
                specific = get('/manage?'+urllib.parse.urlencode({'year':'2025','inventor':'发明人更新','department':'部门更新'})).decode()
                self.assertIn('GC-EDITED', specific)
                self.assertNotIn('GC-EARLY', specific)
                self.assertIn('class="ledger-page"', specific)
                self.assertNotIn('/case/delete?', get('/').decode())
                self.assertIn('/case/delete?', get('/?edit=1').decode())
                self.assertNotIn('/case/delete?', get('/workspace?edit=1').decode())
                self.assertNotIn('删除所选', get('/workspace').decode())
                with self.assertRaises(urllib.error.HTTPError):
                    post('/case/delete', id=1, view_management='1')
                self.assertIn('确认删除案件', get('/case/delete?id=1').decode())
                post('/case/delete', id=1)
                self.assertIn('GC-EDITED', get('/trash').decode())
                self.assertNotIn('GC-EDITED', get('/').decode())
                self.assertNotIn('GC-EDITED', [row['案号'] for row in workbook_rows(get('/export'))])
                self.assertNotIn('GC-EDITED', get('/deadlines').decode())
                self.assertNotIn('<td>第一次审查意见</td>', get('/oa').decode())
                self.assertIn('独立 OA 通知', get('/oa').decode())
                for endpoint in ('/case?id=1', '/attachment?id=1'):
                    with self.assertRaises(urllib.error.HTTPError) as deleted:
                        get(endpoint)
                    self.assertEqual(deleted.exception.code, 404)
                with app.connect() as db:
                    saved_folder = db.execute("SELECT folder_id FROM folder_cases WHERE case_id=1").fetchone()[0]
                self.assertNotIn('GC-EDITED', get(f'/manage?folder={saved_folder}').decode())
                post('/case/restore', id=1)
                self.assertIn('GC-EDITED', get(f'/manage?folder={saved_folder}').decode())
                self.assertEqual(get('/attachment?id=1'), b'file-content')
                self.assertIn('<td>第一次审查意见</td>', get('/oa?case=1').decode())

                ledger = get('/?year=2025').decode()
                self.assertIn('移除筛选 申请年份：2025', ledger)
                self.assertIn('id="select-all-cases"', ledger)
                self.assertEqual(ledger.count('name="case_ids"'), 2)
                self.assertIn('class="ledger-index">1</td>', ledger)
                self.assertIn('class="ledger-index">2</td>', ledger)
                confirm = post('/cases/delete/confirm', case_ids=[1, 2, 1], view_year='2025').decode()
                self.assertIn('确认删除 2 件案件', confirm)
                self.assertIn('GC-EDITED', confirm)
                self.assertIn('GC-EARLY', confirm)
                self.assertIn('GC-EDITED', get('/manage?year=2025').decode())
                with self.assertRaises(urllib.error.HTTPError):
                    post('/cases/delete', case_ids=[1, 9999])
                self.assertIn('GC-EDITED', get('/manage?year=2025').decode())
                post('/cases/delete', case_ids=[1, 2], view_year='2025')
                self.assertNotIn('GC-EDITED', get('/manage?year=2025').decode())
                self.assertIn('GC-EARLY', get('/trash').decode())
                self.assertIn('GC-EDITED', get('/trash').decode())
                post('/case/restore', id=1)
                post('/case/restore', id=2)
                self.assertEqual(get('/attachment?id=1'), b'file-content')

                post('/folders/transfer', action='copy', destination=folder, case_ids=[1, 2])
                source_url = f'/workspace?folder={folder}'
                self.assertIn('移出所选', get(source_url).decode())
                self.assertNotIn('删除所选', get(source_url).decode())
                workspace_edit = get(source_url+'&edit=1').decode()
                self.assertIn('退出编辑', workspace_edit)
                self.assertIn('ledger-editable', workspace_edit)
                self.assertIn('批量修改', workspace_edit)
                workspace_row = get(source_url+'&edit=1&row=1&focus=assignee').decode()
                self.assertIn('action="/ledger/save"', workspace_row)
                workspace_saved = post('/ledger/save', id=1, name='台账直接修改', type='实用新型',
                                       assignee='工作空间处理人', view_folder=folder, view_management='1').decode()
                self.assertIn('工作空间处理人', workspace_saved)
                self.assertIn('工作空间处理人', get('/').decode())
                workspace_batch = post('/cases/batch-edit/apply', case_ids=[1], view_folder=folder,
                                       view_management='1', batch_field='rating', rating='3').decode()
                self.assertIn('已更新 1 件案件。', workspace_batch)
                self.assertIn('<option value="3" selected>3</option>', get('/case?id=1').decode())
                workspace_scope = {'case_ids': [1, 2], 'view_folder': folder, 'view_management': '1'}
                preview = post('/cases/batch-edit', **workspace_scope).decode()
                self.assertIn('保存后会同步到案件总览', preview)
                self.assertIn('确认修改 2 件', preview)
                applied = post('/cases/batch-edit/apply', **workspace_scope, batch_field='description_date',
                               description_date='2026-12-02').decode()
                self.assertIn('已更新 2 件案件。 已同步到案件总览。', applied)
                for case_id in (1, 2):
                    self.assertIn('批量修改说明书完成日', get(f'/case?id={case_id}').decode())
                exported_cases = workbook_rows(get('/export'))
                dates = {row['案号']: row['说明书完成日'] for row in exported_cases}
                self.assertTrue(dates['GC-EDITED'])
                self.assertEqual(dates['GC-EDITED'], dates['GC-EARLY'])
                self.assertFalse(dates['GC-OTHER'])
                self.assertIn('移出所选', workspace_edit)
                self.assertIn('整理到文件夹', workspace_edit)
                self.assertNotIn('保存到工作空间', workspace_edit)
                side = workspace_edit.split('<aside class="ledger-sidebar"', 1)[1].split('</aside>', 1)[0]
                self.assertNotIn('href="/workspace">工作空间', side)
                self.assertLess(side.index('新建文件夹'), side.index('搜索与筛选'))
                single_confirm = get(f'/folders/remove/confirm?id=1&view_folder={folder}&view_management=1').decode()
                self.assertIn('确认移出 1 件案件', single_confirm)
                bulk_confirm = post('/folders/remove/confirm', case_ids=[1,2], view_folder=folder, view_management='1').decode()
                self.assertIn('确认移出 2 件案件', bulk_confirm)
                with self.assertRaises(urllib.error.HTTPError):
                    post('/cases/delete', case_ids=[1], view_folder=folder, view_management='1')
                removed = post('/folders/remove', case_ids=[1,2], view_folder=folder, view_management='1').decode()
                self.assertNotIn('GC-EDITED', removed)
                self.assertNotIn('GC-EARLY', removed)
                self.assertIn('台账创建后加入', removed)
                self.assertIn('GC-EDITED', get('/').decode())
                self.assertIn('GC-EARLY', get('/').decode())
                self.assertIn('GC-EDITED', get(f'/workspace?folder={saved_folder}').decode())
                self.assertNotIn('GC-EDITED', get('/trash').decode())
                self.assertEqual(get('/attachment?id=1'), b'file-content')

                post('/folders/transfer', action='copy', destination=folder, case_ids=[1])
                scoped = f'/case?id=1&folder={folder}&management=1'
                other = f'/case?id=1&folder={saved_folder}&management=1'
                with app.connect() as db:
                    token = db.execute('SELECT stored FROM attachments WHERE id=1').fetchone()[0]
                self.assertIn(f'/case?id=1&amp;folder={folder}&amp;management=1" target="_blank" rel="noopener"',
                              get(source_url).decode())
                workspace_detail = get(scoped).decode()
                self.assertIn('id="case-detail-top"', workspace_detail)
                self.assertIn('从此文件夹移出', workspace_detail)
                self.assertIn('在案件总览打开', workspace_detail)
                self.assertIn(app.esc(disclosure), workspace_detail)
                self.assertIn('action="/upload"', workspace_detail)
                for action in ('/save', '/stage', '/disclosure/save', '/comparison', '/deadline', '/toggle'):
                    self.assertIn(f'action="{action}"', workspace_detail)
                self.assertNotIn('/attachment/delete?file=', workspace_detail)
                self.assertIn('action="/save"', get('/case?id=1').decode())
                scope = {'id':1,'file':token,'view_folder':folder,'view_management':'1'}
                confirm = get(f'/folders/attachment/remove?file={token}&folder={folder}&management=1').decode()
                self.assertIn('确认移出附件', confirm)
                with self.assertRaises(urllib.error.HTTPError):
                    post('/attachment/delete', **scope)
                removed_file = post('/folders/attachment/remove', **scope).decode()
                self.assertIn('恢复到此文件夹', removed_file)
                folder_list = get(f'/workspace?folder={folder}').decode()
                self.assertIn('交底书：未上传</span>', folder_list)
                self.assertIn('申请文件：已上传</span>', folder_list)
                self.assertNotIn(f'/attachment?id=1&amp;folder={folder}&amp;management=1', removed_file)
                with self.assertRaises(urllib.error.HTTPError) as hidden_file:
                    get(f'/attachment?id=1&folder={folder}&management=1')
                self.assertEqual(hidden_file.exception.code, 404)
                self.assertIn(f'/attachment?id=1&amp;folder={saved_folder}', get(other).decode())
                self.assertEqual(get(f'/attachment?id=1&folder={saved_folder}'), b'file-content')
                self.assertEqual(get('/attachment?id=1'), b'file-content')
                case_scope = {'id': 1, 'view_folder': folder, 'view_management': '1'}
                post('/memo/save', **case_scope, memo_text='工作空间更新备忘录')
                self.assertIn('工作空间更新备忘录</textarea>', get('/case?id=1').decode())
                post('/stage', **case_scope, stage='claims_date', date='2026-12-01')
                post('/disclosure/save', **case_scope, disclosure_text='工作空间更新交底内容')
                post('/save', **case_scope, name='台账直接修改', type='实用新型', assignee='同步处理人')
                post('/deadline', **case_scope, title='同步期限', due='2026-12-01')
                post('/comparison', **case_scope, publication='CN-WORKSPACE', title='同步对比文件')
                with self.assertRaises(urllib.error.HTTPError):
                    post('/stage', id=1, view_folder=99999, view_management='1', stage='claims_date', date='2026-12-02')
                main_detail = get('/case?id=1').decode()
                for value in ('2026-12-01', '工作空间更新交底内容', '同步处理人', '同步期限', '同步对比文件'):
                    self.assertIn(value, main_detail)
                with app.connect() as db:
                    deadline_id = db.execute("SELECT id FROM deadlines WHERE title='同步期限'").fetchone()[0]
                post('/toggle', deadline_id=deadline_id, view_folder=folder, view_management='1')
                with app.connect() as db:
                    self.assertEqual(db.execute('SELECT done FROM deadlines WHERE id=?', (deadline_id,)).fetchone()[0], 1)
                self.assertIn(f'/attachment?id=1&amp;folder={folder}', post('/folders/attachment/restore', **scope).decode())
                with self.assertRaises(urllib.error.HTTPError) as forbidden_upload:
                    browser.upload_file('/upload', id=1, category='交底书', view_folder=99999, view_management='1')
                self.assertEqual(forbidden_upload.exception.code, 400)
                workspace_upload = browser.upload_file(
                    '/upload', id=1, category='交底书', view_folder=folder, view_management='1',
                    uploads=[('工作空间上传.txt', b'one shared attachment'), ('第二份交底.txt', b'another attachment')]).decode()
                self.assertIn('工作空间上传.txt</a>', workspace_upload)
                self.assertIn('第二份交底.txt</a>', workspace_upload)
                self.assertIn('name="file" multiple', workspace_upload)
                self.assertIn('工作空间上传.txt</a>', get('/case?id=1').decode())
                self.assertIn('第二份交底.txt</a>', get('/case?id=1').decode())
                self.assertIn('工作空间上传.txt</a>', get(other).decode())
                with app.connect() as db:
                    saved_uploads = dict(db.execute(
                        "SELECT name,id FROM attachments WHERE case_id=1 AND name IN ('工作空间上传.txt','第二份交底.txt')"))
                self.assertEqual(get('/attachment?id='+str(saved_uploads['工作空间上传.txt'])), b'one shared attachment')
                self.assertEqual(get('/attachment?id='+str(saved_uploads['第二份交底.txt'])), b'another attachment')

                post('/folders/transfer', action='copy', folder_name='待删除目录', case_ids=[1, 2])
                with app.connect() as db:
                    delete_folder = db.execute("SELECT id FROM folders WHERE name='待删除目录'").fetchone()[0]
                post('/folders/attachment/remove', id=1, file=token, view_folder=delete_folder, view_management='1')
                folders_page = get('/workspace').decode()
                self.assertNotIn('>重命名</a>', folders_page)
                self.assertIn(f'aria-controls="folder-rename-{delete_folder}"', folders_page)
                self.assertIn('value="待删除目录"', folders_page)
                for invalid_name in ('2025申请', '   ', '长' * 81):
                    with self.assertRaises(urllib.error.HTTPError) as invalid_rename:
                        post('/folders/rename', folder_id=delete_folder, folder_name=invalid_name)
                    self.assertEqual(invalid_rename.exception.code, 400)
                renamed = post('/folders/rename', folder_id=delete_folder, folder_name='重命名后的目录').decode()
                self.assertIn('工作空间 · 重命名后的目录', renamed)
                self.assertIn('GC-EDITED', renamed)
                self.assertNotIn('待删除目录', renamed)
                with app.connect() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM folder_cases WHERE folder_id=?', (delete_folder,)).fetchone()[0], 2)
                    self.assertTrue(db.execute('SELECT 1 FROM folder_hidden_attachments WHERE folder_id=?', (delete_folder,)).fetchone())
                self.assertEqual(get('/attachment?id=1'), b'file-content')
                self.assertIn('确认删除文件夹', get(f'/folders/delete?folder_id={delete_folder}').decode())
                with self.assertRaises(urllib.error.HTTPError):
                    post('/folders/delete', folder_id=delete_folder, folder_name='错误名称')
                deleted_folder = post('/folders/delete', folder_id=delete_folder, folder_name='重命名后的目录').decode()
                self.assertNotIn('重命名后的目录', deleted_folder)
                with app.connect() as db:
                    self.assertFalse(db.execute('SELECT 1 FROM folder_cases WHERE folder_id=?', (delete_folder,)).fetchone())
                    self.assertFalse(db.execute('SELECT 1 FROM folder_hidden_attachments WHERE folder_id=?', (delete_folder,)).fetchone())
                self.assertIn('GC-EDITED', get(f'/workspace?folder={saved_folder}').decode())
                self.assertIn('GC-EARLY', get('/').decode())
                self.assertEqual(get('/attachment?id=1'), b'file-content')

                personal = get('/workspace').decode()
                self.assertIn('移出工作空间', personal.split('<thead>', 1)[0])
                confirm_spaces = post('/folders/remove/confirm', case_ids=[1], view_management='1').decode()
                self.assertIn('工作空间的所有文件夹', confirm_spaces)
                removed_spaces = post('/folders/remove', case_ids=[1], view_management='1').decode()
                self.assertNotIn('GC-EDITED', removed_spaces)
                self.assertIn('台账创建后加入', removed_spaces)
                with app.connect() as db:
                    self.assertFalse(db.execute('SELECT 1 FROM folder_cases WHERE case_id=1').fetchone())
                self.assertIn('GC-EDITED', get('/').decode())
                self.assertEqual(get('/attachment?id=1'), b'file-content')

                batch_scope = {'case_ids': [2, 3], 'view_rating': ['0', '__blank__']}
                self.assertIn('formaction="/cases/batch-edit">批量修改', get('/').decode())
                batch_form = post('/cases/batch-edit', **batch_scope).decode()
                self.assertIn('确认修改 2 件', batch_form)
                self.assertIn('GC-EARLY', batch_form)
                self.assertIn('GC-UNDATED', batch_form)
                self.assertNotIn('GC-OTHER', batch_form)
                with self.assertRaises(urllib.error.HTTPError):
                    post('/cases/batch-edit/apply', **batch_scope, batch_field='rating', rating='6')
                with self.assertRaises(urllib.error.HTTPError):
                    post('/cases/batch-edit/apply', case_ids=[2, 4], view_rating=['0', '__blank__'],
                         batch_field='rating', rating='3')
                confirmed = post('/cases/batch-edit/apply', **batch_scope, batch_field='rating', rating='3').decode()
                self.assertIn('已更新 2 件案件。', confirmed)
                self.assertIn('批量修改评级：0 → 3', get('/case?id=2').decode())
                with app.connect() as db:
                    ratings = dict(db.execute('SELECT id,rating FROM cases WHERE id IN (2,3,4)'))
                self.assertEqual(ratings, {2: '3', 3: '3', 4: '5'})
                with self.assertRaises(urllib.error.HTTPError):
                    post('/cases/batch-edit/apply', case_ids=[3], view_management='1',
                         batch_field='rating', rating='2')
                post('/cases/batch-edit/apply', case_ids=[3], batch_field='rating', rating='__blank__')
                self.assertIn('GC-UNDATED', get('/?rating=__blank__').decode())
                post('/ledger/columns/create', column_name='批次备注')
                post('/ledger/columns/create', column_name='是否 PCT')
                with app.connect() as db:
                    columns = {row['name']: f'custom_{row["id"]}' for row in db.execute(
                        "SELECT id,name FROM ledger_custom_columns WHERE name IN ('批次备注','是否 PCT')")}
                memo, pct = columns['批次备注'], columns['是否 PCT']
                batch_form = post('/cases/batch-edit', case_ids=[2, 3]).decode()
                self.assertIn(f'<option value="{memo}">批次备注</option>', batch_form)
                self.assertIn(f'<select name="{pct}">', batch_form)
                self.assertIn('<input type="date" name="filed_date"', batch_form)
                self.assertIn('<input type="date" name="application_date"', batch_form)
                for date_field in ('filed_date', 'application_date'):
                    post('/cases/batch-edit/apply', case_ids=[2, 3], batch_field=date_field,
                         **{date_field: '2026-12-01'})
                post('/cases/batch-edit/apply', case_ids=[2, 3], batch_field=memo, **{memo: '统一备注'})
                with self.assertRaises(urllib.error.HTTPError):
                    post('/cases/batch-edit/apply', case_ids=[2, 3], batch_field=pct, **{pct: '其他'})
                post('/cases/batch-edit/apply', case_ids=[2, 3], batch_field=pct, **{pct: '否'})
                post('/cases/batch-edit/apply', case_ids=[2], batch_field=pct, **{pct: '__blank__'})
                post('/cases/batch-edit/apply', case_ids=[2], batch_field='application_date', application_date='')
                with app.connect() as db:
                    dates = [tuple(row) for row in db.execute(
                        'SELECT filed_date,application_date FROM cases WHERE id IN (2,3,4) ORDER BY id')]
                    self.assertEqual(dates, [('2026-12-01', ''), ('2026-12-01', '2026-12-01'), ('', '')])
                    self.assertEqual(app.custom_group_values(db, memo), {2: '统一备注', 3: '统一备注'})
                    self.assertEqual(app.custom_group_values(db, pct), {3: '否'})
                post('/save', number='GC-TEST（临港）', name='表头案号筛选测试', type='发明')
                number_query = urllib.parse.urlencode({'number': '临港'})
                number_filtered = get('/?'+number_query).decode()
                self.assertIn('筛选案号（已启用）', number_filtered)
                number_dialog = number_filtered.split('id="column-filter-number"', 1)[1].split('</dialog>', 1)[0]
                self.assertIn('案号包含<input type="text" name="number" value="临港"', number_dialog)
                self.assertIn('GC-TEST（临港）', number_filtered)
                self.assertNotIn('GC-OTHER', number_filtered)

                saved_case = post('/save', number='GC-1818', name='附件导入甲', type='发明')
                self.assertIn(b'id="save-notice"', saved_case)
                self.assertNotIn(b'id="save-notice"', get('/'))
                with self.assertRaises(urllib.error.HTTPError) as duplicate:
                    post('/save', number='GC-1818', name='重复案号', type='发明')
                failure = duplicate.exception.read()
                self.assertIn('保存失败'.encode(), failure)
                self.assertNotIn(b'id="save-notice"', failure)
                post('/save', number='GC-1818-001', name='附件导入乙', type='发明')
                entries = {
                    'GC-1818-案件名称-交底书.docx': b'disclosure',
                    'GC-1818_简写_说明书.docx': b'description',
                    'GC-1818-申请文件.pdf': b'application package',
                    '批次/GC-1818-001/申请文件/第二案.pdf': b'other case application',
                    'GC-1818-002-简称-交底书.docx': b'unknown identifier',
                    '其他资料.txt': b'unknown category',
                }
                payload = io.BytesIO()
                with zipfile.ZipFile(payload, 'w') as archive:
                    for filename, content in entries.items():
                        archive.writestr(filename, content)
                self.assertIn('批量导入附件 ZIP', get('/').decode())
                preview = browser.upload_file('/ledger/attachment-import/preview',
                                              filename='attachments.zip', payload=payload.getvalue()).decode()
                self.assertIn('可导入 4 个文件，跳过 2 个', preview)
                self.assertIn('<td>GC-1818 · 附件导入甲</td><td>交底书</td>', preview)
                self.assertIn('<td>GC-1818 · 附件导入甲</td><td>说明书与附图</td>', preview)
                self.assertIn('<td>GC-1818-001 · 附件导入乙</td><td>申请文件</td>', preview)
                self.assertIn('未找到对应案号', preview)
                token = re.search(r'name="import_token" value="([^"]+)', preview)[1]
                with app.connect() as db:
                    self.assertIsNone(db.execute("SELECT id FROM attachments WHERE name LIKE 'GC-1818%'").fetchone())
                result = post('/ledger/attachment-import/commit', import_token=token).decode()
                self.assertIn('已导入 4 个附件，关联 2 件案件', result)
                with app.connect() as db:
                    imported = db.execute("""SELECT a.id,a.name,a.category,c.number FROM attachments a
                        JOIN cases c ON c.id=a.case_id WHERE c.number IN ('GC-1818','GC-1818-001') ORDER BY a.id""").fetchall()
                self.assertEqual([(row['number'], row['category'], row['name']) for row in imported], [
                    ('GC-1818', '交底书', 'GC-1818-案件名称-交底书.docx'),
                    ('GC-1818', '说明书与附图', 'GC-1818_简写_说明书.docx'),
                    ('GC-1818', '申请文件', 'GC-1818-申请文件.pdf'),
                    ('GC-1818-001', '申请文件', '第二案.pdf'),
                ])
                self.assertEqual([get('/attachment?id='+str(row['id'])) for row in imported],
                                 list(entries.values())[:4])
                with self.assertRaises(urllib.error.HTTPError):
                    post('/ledger/attachment-import/commit', import_token=token)

                post('/folders/create', folder_name='汇总测试父文件夹')
                with app.connect() as db:
                    parent = db.execute("SELECT id FROM folders WHERE name='汇总测试父文件夹'").fetchone()[0]
                    case_id = db.execute("SELECT id FROM cases WHERE number='GC-1818'").fetchone()[0]
                    other_case = db.execute("SELECT id FROM cases WHERE number='GC-1818-001'").fetchone()[0]
                post('/stage', id=case_id, stage='application_date', date='2024-04-01')
                post('/stage', id=other_case, stage='application_date', date='2025-04-01')
                multi_year = get('/?year=2024&year=2025').decode()
                year_dialog = multi_year.split('id="column-filter-application_date"', 1)[1].split('</dialog>', 1)[0]
                for year in ('2024', '2025'):
                    self.assertIn(f'name="year" value="{year}" checked', year_dialog)
                self.assertIn('附件导入甲', multi_year)
                self.assertIn('附件导入乙', multi_year)
                self.assertNotIn('附件导入乙', get('/?year=2024').decode())
                selection = workbook_rows(post('/export/selected', case_ids=[case_id, other_case], view_year=['2024', '2025']))
                self.assertEqual({row['案号'] for row in selection}, {'GC-1818', 'GC-1818-001'})
                post('/folders/create', parent_id=parent, folder_name='汇总测试子文件夹')
                with app.connect() as db:
                    child = db.execute("SELECT id FROM folders WHERE name='汇总测试子文件夹'").fetchone()[0]
                post('/folders/transfer', action='copy', destination=child, case_ids=[case_id])
                folder_page = f'/workspace?folder={parent}'
                parent_page = get(folder_page).decode()
                self.assertIn('aria-label="汇总测试父文件夹，1 件案件"', parent_page)
                self.assertIn('aria-label="汇总测试子文件夹，1 件案件"', parent_page)
                self.assertIn('附件导入甲', parent_page)
                self.assertIn(b'data-filter-search', get('/'))
                self.assertIn('附件导入甲', get(f'/case?id={case_id}&folder={parent}').decode())
                post('/folders/transfer', action='copy', destination=parent, case_ids=[case_id])
                self.assertIn('aria-label="汇总测试父文件夹，1 件案件"', get(folder_page).decode())
                counts = json.loads(get('/workspace/folder-counts'))
                self.assertEqual((counts[str(parent)], counts[str(child)]), (1, 1))
                post('/folders/remove', view_folder=parent, view_management='1', case_ids=[case_id])
                self.assertIn('aria-label="汇总测试父文件夹，0 件案件"', get(folder_page).decode())
                counts = json.loads(get('/workspace/folder-counts'))
                self.assertEqual((counts[str(parent)], counts[str(child)]), (0, 0))
                self.assertIn('附件导入甲', get('/').decode())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                app.DATA = original

if __name__ == '__main__':
    unittest.main()
