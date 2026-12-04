"""Server collaboration contract; never touches the real data directory."""
import io
import json
import re
import tempfile
import time
import unittest
from pathlib import Path

import app as legacy


class TeamFlowTest(unittest.TestCase):
    def setUp(self):
        from server import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.web = create_app({'TESTING': True, 'DATA_ROOT': self.root,
                               'SECRET_KEY': 'test-secret', 'SESSION_COOKIE_SECURE': False})
        self.service = self.web.extensions['patent_team']
        code = self.service.accounts.setup_code_path.read_text().strip()
        self.admin_key = self.service.accounts.create('管理员', 'correct-password', setup_code=code)
        self.alice_key = self.service.accounts.create_member('经办甲', 'correct-password', 'agent')
        self.bob_key = self.service.accounts.create_member('经办乙', 'correct-password', 'agent')
        self.reader_key = self.service.accounts.create_member('只读人员', 'correct-password', 'reader')
        self.manager_key = self.service.accounts.create_member('业务主管', 'correct-password', 'manager')
        self.admin = self.login('管理员')
        self.alice = self.login('经办甲')
        self.bob = self.login('经办乙')
        self.reader = self.login('只读人员')
        self.manager = self.login('业务主管')
        with legacy.connect(self.service.shared) as db:
            self.a = db.execute("INSERT INTO cases(number,name,type) VALUES('A','甲的案件','发明')").lastrowid
            self.b = db.execute("INSERT INTO cases(number,name,type) VALUES('B','乙的案件','发明')").lastrowid
            db.execute("INSERT INTO deadlines(case_id,title,due) VALUES(?, '乙的期限', '2030-01-01')", (self.b,))
            self.deadline = db.execute('SELECT max(id) FROM deadlines').fetchone()[0]
            db.execute("INSERT INTO attachments(case_id,category,name,stored,created) VALUES(?, '交底书','秘密.txt','test-file','2026-12-03')", (self.b,))
            self.file_id = db.execute('SELECT max(id) FROM attachments').fetchone()[0]
        (self.service.shared / 'uploads' / 'test-file').write_text('original-secret', encoding='utf-8')
        self.service.assign('ledger', self.a, self.alice_key, self.admin_key)
        self.service.assign('ledger', self.b, self.bob_key, self.admin_key)

    def login(self, name):
        client = self.web.test_client()
        client.get('/login')
        with client.session_transaction() as session:
            csrf = session['csrf']
        response = client.post('/login', data={'username': name, 'password': 'correct-password', '_csrf': csrf})
        self.assertEqual(response.status_code, 303)
        return client

    def post(self, client, path, **fields):
        with client.session_transaction() as session:
            fields.setdefault('_csrf', session['csrf'])
        return client.post(path, data=fields)

    def version(self, cid):
        return str(self.service.version('ledger', cid))

    def test_shared_read_but_owner_only_write(self):
        listing = self.alice.get('/').get_data(as_text=True)
        self.assertIn('甲的案件', listing)
        self.assertIn('乙的案件', listing)
        detail = self.alice.get(f'/case?id={self.b}').get_data(as_text=True)
        self.assertIn('只读', detail)
        self.assertNotIn('action="/save"', detail)
        self.assertIn('/preview', detail)
        self.assertNotIn('<summary>上传文件</summary>', detail)
        self.assertNotIn('交底书：申请文件', detail)
        self.assertNotIn('添加手动期限', detail)
        self.assertEqual(self.post(self.alice, '/memo/save', id=self.b, memo_text='越权', _version=self.version(self.b)).status_code, 403)
        self.assertEqual(self.post(self.alice, '/memo/save', id=self.a, memo_text='本人更新', _version=self.version(self.a)).status_code, 303)
        with legacy.connect(self.service.shared) as db:
            self.assertEqual(db.execute('SELECT memo_text FROM cases WHERE id=?', (self.a,)).fetchone()[0], '本人更新')
            self.assertEqual(db.execute('SELECT memo_text FROM cases WHERE id=?', (self.b,)).fetchone()[0], '')

    def test_download_export_and_backup_do_not_leak(self):
        self.assertEqual(self.alice.get(f'/attachment?id={self.file_id}').status_code, 403)
        self.assertEqual(self.bob.get(f'/attachment?id={self.file_id}').data, b'original-secret')
        self.assertEqual(self.alice.get('/backup').status_code, 403)
        self.assertEqual(self.manager.get('/backup').status_code, 403)
        self.assertEqual(self.reader.get('/export').status_code, 403)
        self.assertEqual(self.post(self.alice, '/export/selected', case_ids=[self.a, self.b]).status_code, 403)
        from test_app import workbook_rows
        rows = workbook_rows(self.alice.get('/export').data)
        self.assertEqual([row['案件名称'] for row in rows], ['甲的案件'])

    def test_associated_ids_and_bulk_cannot_bypass_owner(self):
        self.assertEqual(self.post(self.alice, '/toggle', id=self.a, deadline_id=self.deadline, _version=self.version(self.a)).status_code, 403)
        self.assertEqual(self.post(self.alice, '/attachment/delete', id=self.a, file='test-file', _version=self.version(self.a)).status_code, 403)
        self.assertEqual(self.post(self.alice, '/cases/delete', case_ids=[self.a, self.b]).status_code, 403)
        with legacy.connect(self.service.shared) as db:
            self.assertEqual(db.execute('SELECT sum(done) FROM deadlines').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM cases WHERE deleted_at!=''").fetchone()[0], 0)

    def test_reassignment_and_stale_forms(self):
        old = self.version(self.a)
        self.assertEqual(self.post(self.alice, '/memo/save', id=self.a, memo_text='first', _version=old).status_code, 303)
        self.assertEqual(self.post(self.alice, '/memo/save', id=self.a, memo_text='stale', _version=old).status_code, 409)
        self.assertEqual(self.post(self.alice, '/team/assign', source='ledger', case_id=self.b, owner_key=self.alice_key).status_code, 403)
        response = self.post(self.manager, '/team/assign', source='ledger', case_id=self.a,
                             owner_key=self.bob_key, _version=self.version(self.a))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.post(self.alice, '/memo/save', id=self.a, memo_text='after transfer', _version=self.version(self.a)).status_code, 403)
        self.assertEqual(self.post(self.bob, '/memo/save', id=self.a, memo_text='new owner', _version=self.version(self.a)).status_code, 303)

    def test_private_work_and_reader_permissions(self):
        response = self.post(self.alice, '/personal-work/save', period='day', work_date='2026-12-03', title='我的私密工作', content='甲私密记录')
        self.assertEqual(response.status_code, 303)
        self.assertIn('甲私密记录', self.alice.get('/personal-work?week=2026-12-03').get_data(as_text=True))
        self.assertNotIn('甲私密记录', self.bob.get('/personal-work?week=2026-12-03').get_data(as_text=True))
        self.assertEqual(self.post(self.reader, '/save', name='new', type='发明').status_code, 403)
        self.assertEqual(self.reader.get('/attachment?id='+str(self.file_id)).status_code, 403)

    def test_csrf_disabled_accounts_and_registration(self):
        self.assertEqual(self.alice.post('/memo/save', data={'id': self.a}).status_code, 400)
        self.assertEqual(self.alice.get('/team/users').status_code, 403)
        self.assertEqual(self.web.test_client().post('/register').status_code, 403)
        self.service.accounts.update_member(self.bob_key, 'agent', False)
        self.assertEqual(self.bob.get('/').status_code, 303)
        self.assertEqual(self.service.accounts.user_for('forged-session'), None)

    def test_preview_has_no_original_download(self):
        response = self.alice.get(f'/preview?id={self.file_id}')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertNotIn('/attachment?', html)
        self.assertNotIn('original-secret', html)
        image = self.alice.get(f'/preview/page?id={self.file_id}&page=0')
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.mimetype, 'image/png')
        self.assertTrue(image.data.startswith(b'\x89PNG'))
        self.assertEqual(image.headers['Cache-Control'], 'no-store')

    def test_browser_forms_create_assign_and_edit(self):
        from bs4 import BeautifulSoup
        html = self.alice.get('/new').get_data(as_text=True)
        form = BeautifulSoup(html, 'html.parser').find('form', action='/save')
        self.assertIsNotNone(form)
        fields = {tag['name']: tag.get('value', '') for tag in form.select('input[name]')}
        fields.update(name='网页新案件', type='发明', custom_progress='待分配')
        response = self.alice.post('/save', data=fields)
        self.assertEqual(response.status_code, 303)
        cid = int(re.search(r'id=(\d+)', response.headers['Location'])[1])
        self.assertEqual(self.service.case('ledger', cid)['owner_key'], self.alice_key)
        detail = BeautifulSoup(self.alice.get(f'/case?id={cid}').data, 'html.parser')
        memo = detail.find('form', action='/memo/save')
        self.assertIsNotNone(memo)
        fields = {tag['name']: tag.get('value', '') for tag in memo.select('input[name]')}
        fields['memo_text'] = '真实表单保存'
        self.assertEqual(self.alice.post('/memo/save', data=fields).status_code, 303)
        self.assertEqual(self.alice.post('/memo/save', data=fields).status_code, 409)
        listing = BeautifulSoup(self.alice.get('/').data, 'html.parser')
        self.assertTrue(listing.find('input', attrs={'name': 'case_ids', 'value': str(self.b)}).has_attr('disabled'))
        sorted_page = self.post(self.alice, '/ledger/sort', sort_choice='name:asc')
        self.assertEqual(sorted_page.status_code, 303)
        self.assertIn('sort=name', sorted_page.headers['Location'])
        manager = self.manager.get(f'/case?id={cid}').get_data(as_text=True)
        self.assertIn('action="/team/assign"', manager)

    def test_oa_owner_checks_and_notice_forgery(self):
        self.assertEqual(self.post(self.bob, '/oa/case/save', name='乙的OA', number='OA-B', kind='').status_code, 303)
        with legacy.connect(self.service.shared) as db:
            cid = db.execute('SELECT max(id) FROM oa_cases').fetchone()[0]
        self.assertEqual(self.service.case('oa', cid)['owner_key'], self.bob_key)
        self.assertEqual(self.post(self.alice, '/oa/case/save', oa_case_id=cid, name='偷改OA', _version=str(self.service.version('oa', cid))).status_code, 403)
        response = self.post(self.bob, '/oa/save', target=f'oa:{cid}', title='第一次意见', kind='一通', _version=str(self.service.version('oa', cid)))
        self.assertEqual(response.status_code, 303)
        with legacy.connect(self.service.shared) as db:
            notice = db.execute('SELECT max(id) FROM office_actions').fetchone()[0]
        self.assertEqual(self.post(self.alice, '/oa/save', target=f'ledger:{self.a}', oa_id=notice, title='越权', kind='一通', _version=self.version(self.a)).status_code, 403)
        self.assertIn('乙的OA', self.alice.get('/oa').get_data(as_text=True))
        from bs4 import BeautifulSoup
        oa = BeautifulSoup(self.alice.get('/oa').data, 'html.parser')
        form = oa.find('form', action='/oa/save')
        self.assertIsNotNone(form, '经办人应能从 OA 总览选择自己的案件登记通知')
        targets = [item.get('value') for item in form.select('select[name="target"] option')]
        self.assertIn(f'ledger:{self.a}', targets)
        self.assertNotIn(f'ledger:{self.b}', targets)
        self.assertEqual(self.alice.get(f'/oa/case/edit?id={cid}').status_code, 403)

    def test_full_backup_restores_accounts_cases_and_files(self):
        import zipfile
        from backup import restore_backup
        response = self.admin.get('/backup')
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertIn('.accounts/accounts.sqlite3', archive.namelist())
            self.assertIn('shared/patents.sqlite3', archive.namelist())
            self.assertIn('shared/uploads/test-file', archive.namelist())
        restored = self.root.parent / (self.root.name+'-restored')
        self.addCleanup(lambda: __import__('shutil').rmtree(restored, ignore_errors=True))
        restore_backup(io.BytesIO(response.data), restored)
        from server import create_app
        web = create_app({'TESTING': True, 'DATA_ROOT': restored, 'SECRET_KEY': 'test-secret', 'SESSION_COOKIE_SECURE': False})
        service = web.extensions['patent_team']
        self.assertEqual(service.case('ledger', self.a)['owner_key'], self.alice_key)
        token = service.accounts.authenticate('经办乙', 'correct-password', False)
        self.assertEqual(service.accounts.user_for(token)['role'], 'agent')
        self.assertEqual((service.shared/'uploads'/'test-file').read_bytes(), b'original-secret')

    def test_untrusted_host_origin_limits_and_last_admin(self):
        self.assertEqual(self.alice.get('/', headers={'Host': 'evil.example'}).status_code, 400)
        with self.alice.session_transaction() as sess:
            csrf = sess['csrf']
        self.assertEqual(self.alice.post('/memo/save', data={'_csrf': csrf}, headers={'Origin': 'https://evil.example'}).status_code, 400)
        with self.assertRaises(ValueError):
            self.service.accounts.update_member(self.admin_key, 'reader', True)
        guest = self.web.test_client()
        guest.get('/login')
        with guest.session_transaction() as sess:
            csrf = sess['csrf']
        for _ in range(10):
            self.assertEqual(guest.post('/login', data={'_csrf': csrf, 'username': '经办乙', 'password': 'bad'}).status_code, 400)
        self.assertEqual(guest.post('/login', data={'_csrf': csrf, 'username': '经办乙', 'password': 'bad'}).status_code, 429)

    def test_upload_preview_and_linked_operations(self):
        from PIL import Image
        image = io.BytesIO()
        Image.new('RGB', (80, 60), 'white').save(image, format='PNG')
        with self.bob.session_transaction() as sess:
            csrf = sess['csrf']
        response = self.bob.post('/upload', data={'_csrf': csrf, 'id': self.b,
            '_version': self.version(self.b), 'category': '交底书',
            'file': (io.BytesIO(image.getvalue()), '图纸.png')})
        self.assertEqual(response.status_code, 303)
        with legacy.connect(self.service.shared) as db:
            attachment = db.execute('SELECT * FROM attachments ORDER BY id DESC LIMIT 1').fetchone()
        self.assertEqual(self.alice.get(f'/attachment?id={attachment["id"]}').status_code, 403)
        preview = self.alice.get(f'/preview/page?id={attachment["id"]}&page=0')
        self.assertEqual(preview.status_code, 200)
        self.assertNotEqual(preview.data, image.getvalue(), '必须重新渲染和添加水印')
        pdf = io.BytesIO()
        Image.new('RGB', (80, 60), 'white').save(pdf, format='PDF')
        with legacy.connect(self.service.shared) as db:
            db.execute("INSERT INTO attachments(case_id,category,name,stored,created) VALUES(?,'交底书','图纸.pdf','pdf-test','2026-12-03')", (self.b,))
            pdf_id = db.execute('SELECT max(id) FROM attachments').fetchone()[0]
        (self.service.shared/'uploads'/'pdf-test').write_bytes(pdf.getvalue())
        self.assertEqual(self.alice.get(f'/preview/page?id={pdf_id}&page=0').mimetype, 'image/png')
        response = self.post(self.bob, '/toggle', deadline_id=self.deadline, _version=self.version(self.b))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.post(self.bob, '/attachment/delete', id=self.b, file=attachment['stored'], _version=self.version(self.b)).status_code, 303)
        self.assertEqual(self.alice.get(f'/preview?id={attachment["id"]}').status_code, 404)

    def test_admin_management_and_readonly_pages(self):
        for path in ('/team/users', '/team/audit', '/ledger/import', '/ledger/attachment-import',
                     '/ledger/columns', '/ledger/groups', '/workspace', '/oa/new', '/new', '/trash', '/deadlines'):
            with self.subTest(path=path):
                self.assertEqual(self.admin.get(path).status_code, 200)
        self.assertEqual(self.post(self.admin, '/team/users/create', username='新用户', password='new-password', role='reader').status_code, 303)
        self.assertEqual(self.post(self.manager, '/team/users/create', username='禁止创建', password='new-password', role='admin').status_code, 403)
        from bs4 import BeautifulSoup
        for path in ('/', '/workspace', '/oa', f'/case?id={self.b}', '/deadlines'):
            with self.subTest(path=path):
                response = self.reader.get(path)
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.data, 'html.parser')
                forms = [f.get('action') for f in soup.find_all('form') if f.get('method', '').lower() == 'post']
                self.assertTrue(all(action in ('/logout', '/ledger/sort', '/ledger/page-size') for action in forms), forms)

    def test_signed_in_user_changes_own_password(self):
        # No role restriction: the form only ever targets the signed-in account.
        from accounts import token_hash, SESSION_SECONDS
        self.assertEqual(self.web.test_client().get('/password').status_code, 303)
        other_device = self.login('经办甲')
        for client in (self.alice, self.manager, self.reader):
            with self.subTest(client=client):
                # Business pages drop links to paths the role may not open; /password must survive that for everyone.
                self.assertIn('class="password-link"', client.get('/').get_data(as_text=True))
                self.assertIn('<h1>修改密码</h1>', client.get('/password').get_data(as_text=True))
        self.assertIn('class="password-link"', self.admin.get('/team/users').get_data(as_text=True))
        refused = [
            ({'current_password': 'wrong-password', 'password': 'fresh-password', 'confirm_password': 'fresh-password'},
             '当前密码不正确'),
            ({'current_password': 'correct-password', 'password': 'fresh-password', 'confirm_password': 'fresh-password-2'},
             '两次输入的新密码不一致'),
            ({'current_password': 'correct-password', 'password': 'correct-password', 'confirm_password': 'correct-password'},
             '新密码不能与当前密码相同'),
            ({'current_password': 'correct-password', 'password': 'short', 'confirm_password': 'short'}, '10 至 256'),
        ]
        for fields, message in refused:
            with self.subTest(message=message):
                response = self.post(self.alice, '/password', **fields)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.get_data(as_text=True))
        self.assertEqual(self.login('经办甲').get('/').status_code, 200)
        response = self.post(self.alice, '/password', current_password='correct-password',
                             password='fresh-password', confirm_password='fresh-password')
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['Location'], '/password?changed=1')
        self.assertIn('密码已修改', self.alice.get('/password?changed=1').get_data(as_text=True))
        # The browser that changed it stays signed in; every other session of the account is dropped.
        self.assertEqual(self.alice.get('/').status_code, 200)
        self.assertEqual(other_device.get('/').status_code, 303)
        with legacy.connect(self.service.shared) as db:
            rows = db.execute("SELECT actor_name,targets FROM team_audit WHERE action='修改密码'").fetchall()
        self.assertEqual([(row['actor_name'], json.loads(row['targets'])) for row in rows], [('经办甲', [self.alice_key])])
        guest = self.web.test_client()
        guest.get('/login')
        with guest.session_transaction() as sess:
            csrf = sess['csrf']
        self.assertEqual(guest.post('/login', data={'username': '经办甲', 'password': 'correct-password', '_csrf': csrf}).status_code, 400)
        self.assertEqual(guest.post('/login', data={'username': '经办甲', 'password': 'fresh-password', '_csrf': csrf}).status_code, 303)
        # A "stay signed in" login keeps that choice across the change.
        kept = self.web.test_client()
        kept.get('/login')
        with kept.session_transaction() as sess:
            csrf = sess['csrf']
        self.assertEqual(kept.post('/login', data={'username': '业务主管', 'password': 'correct-password',
                                                   'remember': '1', '_csrf': csrf}).status_code, 303)
        self.assertEqual(self.post(kept, '/password', current_password='correct-password',
                                   password='another-password', confirm_password='another-password').status_code, 303)
        with kept.session_transaction() as sess:
            token = sess['token']
        with self.service.accounts.connect() as db:
            expires = db.execute('SELECT expires_at FROM sessions WHERE token_hash=?', (token_hash(token),)).fetchone()[0]
        self.assertGreater(expires - time.time(), SESSION_SECONDS)

    def test_password_change_is_throttled_like_login(self):
        # Guessing the current password through this form hits the same limit as guessing it at /login.
        fields = {'current_password': 'wrong-password', 'password': 'fresh-password', 'confirm_password': 'fresh-password'}
        for _ in range(10):
            self.assertEqual(self.post(self.alice, '/password', **fields).status_code, 400)
        refused = self.post(self.alice, '/password', current_password='correct-password',
                            password='fresh-password', confirm_password='fresh-password')
        self.assertEqual(refused.status_code, 429)
        self.assertIsNotNone(self.service.accounts.authenticate('经办甲', 'correct-password', False))

    def test_backup_rejects_traversal_and_overwrite(self):
        from backup import restore_backup
        import zipfile
        response = self.admin.get('/backup')
        with self.assertRaises(ValueError):
            restore_backup(io.BytesIO(response.data), self.root)
        corrupted = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(response.data)) as original, zipfile.ZipFile(corrupted, 'w') as archive:
            for name in original.namelist():
                archive.writestr(name, original.read(name))
            archive.writestr('../outside.txt', b'bad')
        destination = self.root / 'restore-invalid'
        with self.assertRaises(ValueError):
            restore_backup(io.BytesIO(corrupted.getvalue()), destination)
        self.assertFalse(destination.exists())

    @unittest.skipUnless(__import__('shutil').which('libreoffice') or __import__('shutil').which('soffice'), '本机未安装 LibreOffice；Linux CI 会运行 Office 转换测试')
    def test_office_online_preview(self):
        import zipfile
        docx = io.BytesIO()
        with zipfile.ZipFile(docx, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
            archive.writestr('_rels/.rels', '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
            archive.writestr('word/document.xml', '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>中文案件附件预览测试</w:t></w:r></w:p></w:body></w:document>')
        with legacy.connect(self.service.shared) as db:
            workbook = legacy.ledger_workbook(db.execute('SELECT * FROM cases').fetchall())
        for name, payload in [('preview.docx', docx.getvalue()), ('preview.xlsx', workbook)]:
            with self.subTest(name=name):
                stored = 'office-'+name
                (self.service.shared/'uploads'/stored).write_bytes(payload)
                with legacy.connect(self.service.shared) as db:
                    ident = db.execute("INSERT INTO attachments(case_id,category,name,stored,created) VALUES(?,'交底书',?,?, '2026-12-03')", (self.b,name,stored)).lastrowid
                result = self.alice.get(f'/preview/page?id={ident}&page=0')
                self.assertEqual(result.status_code, 200, result.get_data(as_text=True) if result.status_code != 200 else '')
                self.assertEqual(result.mimetype, 'image/png')

    def test_ui_scale_control_on_pages(self):
        pages = [(self.alice, '/'), (self.alice, f'/case?id={self.b}'), (self.admin, '/team/users'),
                 (self.admin, '/team/audit'), (self.alice, '/literature'), (self.alice, '/team/users')]
        for client, path in pages:
            with self.subTest(path=path):
                page = client.get(path).get_data(as_text=True)
                self.assertIn('class="ui-scale"', page)
                self.assertIn('class="header-tools"', page)
                # A saved scale must be applied in <head>, before the page paints.
                self.assertLess(page.index("'patent-desk.scale'"), page.index('</head>'))
        login = self.web.test_client().get('/login').get_data(as_text=True)
        self.assertIn('class="ui-scale"', login)
        self.assertIn('data-scale="+"', login)

    def test_preview_memory_limit_setting(self):
        import os
        from unittest.mock import patch
        from attachment_preview import memory_limit_mb
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(memory_limit_mb(), 1536)
        with patch.dict(os.environ, {'PATENT_DESK_PREVIEW_MEMORY_MB': '16384'}):
            self.assertEqual(memory_limit_mb(), 16384)
        for value in ('16', '16g', '-1'):
            # A malformed limit stops startup instead of failing every later preview.
            with self.subTest(value=value), patch.dict(os.environ, {'PATENT_DESK_PREVIEW_MEMORY_MB': value}):
                from server import create_app
                with self.assertRaises(ValueError):
                    memory_limit_mb()
                with self.assertRaises(ValueError):
                    create_app({'TESTING': True, 'DATA_ROOT': self.root / 'bad-limit', 'SECRET_KEY': 'test-secret'})

    def test_unsupported_preview_never_falls_back_to_download(self):
        with legacy.connect(self.service.shared) as db:
            ident = db.execute("INSERT INTO attachments(case_id,category,name,stored,created) VALUES(?,'交底书','页面.html','unsupported', '2026-12-03')", (self.b,)).lastrowid
        (self.service.shared/'uploads'/'unsupported').write_bytes(b'<script>original-secret</script>')
        response = self.alice.get(f'/preview/page?id={ident}&page=0')
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(b'original-secret', response.data)
        self.assertEqual(self.alice.get(f'/attachment?id={ident}').status_code, 403)


if __name__ == '__main__':
    unittest.main()
