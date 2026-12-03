"""Library workflows, deduplication and account privacy on temporary databases."""
import io
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

import app
import literature
from xlsx_export import PARTS, MAIN


class LibraryTest(unittest.TestCase):
    def setUp(self):
        from server import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.web = create_app({'TESTING': True, 'DATA_ROOT': self.root, 'SECRET_KEY': 'test',
                               'SESSION_COOKIE_SECURE': False})
        self.service = self.web.extensions['patent_team']
        self.service.accounts.create('admin', 'correct-password', setup_code=self.service.accounts.setup_code_path.read_text().strip())
        self.service.accounts.create_member('alice', 'correct-password', 'agent')
        self.service.accounts.create_member('reader', 'correct-password', 'reader')
        self.admin, self.alice, self.reader = [self.login(n) for n in ('admin', 'alice', 'reader')]
        with app.connect(self.service.shared) as db:
            self.cid = db.execute("INSERT INTO cases(number,name,type) VALUES('GC-1812','测试案件','发明')").lastrowid
            self.other = db.execute("INSERT INTO cases(number,name,type) VALUES('GC-1813','另一案件','发明')").lastrowid

    def login(self, name):
        c = self.web.test_client()
        c.get('/login')
        self.assertEqual(self.post(c, '/login', username=name, password='correct-password').status_code, 303)
        return c

    def post(self, client, path, **fields):
        with client.session_transaction() as session:
            fields['_csrf'] = session['csrf']
        return client.post(path, data=fields)

    def save(self, client=None, **fields):
        data = dict(publication='CN123456789A', name='固态电池', url='https://example.com/patent', case_id=self.cid)
        data.update(fields)
        response = self.post(client or self.admin, '/literature/save', **data)
        self.assertEqual(response.status_code, 303, response.get_data(as_text=True))
        with app.connect(self.service.shared) as db:
            return db.execute('SELECT id FROM literature WHERE publication=?', (literature.publication(data['publication']),)).fetchone()[0]

    def preview(self, client=None, **fields):
        data = dict(file=(io.BytesIO('公开号,专利名称,标签\ncn123456789a,电池,储能\nCN999999999A,新专利,材料'.encode()), '检索.csv'), case_id=self.cid)
        data.update(fields)
        return self.post(client or self.admin, '/literature/import/preview', **data)

    def test_dual_entry_dedup_and_many_to_many(self):
        doc = self.save(tags='电池,材料', topic='固态电池')
        self.save(case_id=self.other, publication='cn 123456789 a', name='重复导入')
        self.assertIn(f'/literature?case_id={self.cid}', self.admin.get(f'/case?id={self.cid}').get_data(as_text=True))
        for cid in (self.cid, self.other):
            text = self.admin.get(f'/literature?case_id={cid}').get_data(as_text=True)
            self.assertIn('固态电池', text)
            self.assertIn('CN123456789A', text)
        with app.connect(self.service.shared) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM literature').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM literature_cases').fetchone()[0], 2)
        self.assertEqual(self.post(self.admin, '/literature/unlink', document_id=doc, kind='case', value=self.cid).status_code, 303)
        self.assertNotIn('CN123456789A', self.admin.get(f'/literature?case_id={self.cid}').get_data(as_text=True))
        self.assertIn('CN123456789A', self.admin.get(f'/literature?case_id={self.other}').get_data(as_text=True))

    def test_preview_commit_token_owner_replay_and_atomic_validation(self):
        self.save()
        response = self.preview(topic='专题检索')
        self.assertEqual(response.status_code, 200)
        token = re.search(r'name="token"[^>]*value="([^"]+)"', response.get_data(as_text=True))[1]
        with app.connect(self.service.shared) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM literature').fetchone()[0], 1)
        self.assertEqual(self.post(self.alice, '/literature/import/commit', token=token).status_code, 400)
        self.assertEqual(self.post(self.admin, '/literature/import/commit', token=token).status_code, 303)
        self.assertEqual(self.post(self.admin, '/literature/import/commit', token=token).status_code, 400)
        with app.connect(self.service.shared) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM literature').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT count(*) FROM literature_topics').fetchone()[0], 2)
        bad = '公开号,专利名称\nCN111111111A,有效\n错误,无效'.encode()
        self.assertEqual(self.preview(file=(io.BytesIO(bad), 'bad.csv')).status_code, 400)
        with app.connect(self.service.shared) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM literature').fetchone()[0], 2)

    def test_personal_reading_isolation_and_reader_permissions(self):
        doc = self.save()
        self.assertEqual(self.post(self.admin, '/literature/reading', document_id=doc, status='已读', notes='私人笔记').status_code, 303)
        self.assertIn('私人笔记', self.admin.get('/literature').get_data(as_text=True))
        self.assertNotIn('私人笔记', self.alice.get('/literature').get_data(as_text=True))
        self.assertNotIn('私人笔记', self.reader.get('/literature').get_data(as_text=True))
        self.assertEqual(self.post(self.reader, '/literature/reading', document_id=doc, status='阅读中', notes='自己的').status_code, 303)
        for path in ('/literature/save', '/literature/batch', '/literature/unlink', '/literature/import/preview', '/literature/import/commit'):
            self.assertEqual(self.post(self.reader, path).status_code, 403)
        self.assertEqual(self.post(self.admin, '/literature/reading', document_id=doc, status='无效').status_code, 400)
        self.assertEqual(self.post(self.admin, '/literature/reading', document_id=doc, status='已读', read_date='bad').status_code, 400)

    def test_bulk_filters_unlinked_and_escaped_content(self):
        a = self.save(case_id='', name='<script>alert(1)</script>')
        b = self.save(publication='US123456789B2', case_id='')
        r = self.post(self.admin, '/literature/batch', document_ids=[a,b], case_id=self.cid, topic='额外专题', tags='储能')
        self.assertEqual(r.status_code, 303)
        text = self.admin.get(f'/literature?case_id={self.cid}&tag=储能&topic=额外专题').get_data(as_text=True)
        self.assertIn('CN123456789A', text)
        self.assertIn('US123456789B2', text)
        self.assertIn('&lt;script&gt;', text)
        self.assertNotIn('<script>alert(1)</script>', text)
        self.assertEqual(self.post(self.admin, '/literature/save', publication='CN111111111A', name='bad url', url='javascript:alert(1)').status_code, 400)
        self.assertEqual(self.post(self.admin, '/literature/save', publication='CN111111111A', name='bad case', case_id=99999).status_code, 400)
        self.assertNotIn('CN123456789A', self.admin.get('/literature?status=已读').get_data(as_text=True))


class ParserTest(unittest.TestCase):
    def test_xlsx_and_csv_aliases(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            for name, content in PARTS.items():
                archive.writestr(name, content)
            archive.writestr('xl/worksheets/sheet1.xml', f'''<worksheet xmlns="{MAIN}"><sheetData>
                <row r="1"><c r="A1" t="inlineStr"><is><t>公开（公告）号</t></is></c><c r="B1" t="inlineStr"><is><t>专利标题</t></is></c></row>
                <row r="2"><c r="A2" t="inlineStr"><is><t>CN123456789A</t></is></c><c r="B2" t="inlineStr"><is><t>电池</t></is></c></row>
                </sheetData></worksheet>''')
        self.assertEqual(literature.parse_file('test.xlsx', buf.getvalue())[0]['publication'], 'CN123456789A')
        self.assertEqual(literature.parse_file('test.csv', '公开号,专利名称\nCN123456789A,电池'.encode('gb18030'))[0]['name'], '电池')
        with self.assertRaises(ValueError):
            literature.parse_file('test.csv', b'publication,publication,title\nCN123456789A,CN123456789A,Battery')
        with self.assertRaises(ValueError):
            literature.parse_file('test.csv', b'title\nBattery')


class LocalFlowTest(unittest.TestCase):
    def test_legacy_entry_point_and_batch_selection(self):
        import threading
        from test_app import Browser
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app.init(root)
            with app.PatentServer(('127.0.0.1', 0), root) as server:
                code = server.accounts.setup_code_path.read_text().strip()
                server.accounts.create('local', 'correct-password', setup_code=code)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    browser = Browser(f'http://127.0.0.1:{server.server_port}')
                    browser.post('/login', username='local', password='correct-password').read()
                    for pub in ('CN123456789A', 'CN111111111A'):
                        browser.post('/literature/save', publication=pub, name='本地专利').read()
                    with app.connect(root) as db:
                        ids = [r[0] for r in db.execute('SELECT id FROM literature')]
                    browser.post('/literature/batch', document_ids=ids, topic='本地专题', tags='本地标签').read()
                    text = browser.get('/literature?topic=%E6%9C%AC%E5%9C%B0%E4%B8%93%E9%A2%98').read().decode()
                    self.assertIn('CN123456789A', text)
                    self.assertIn('CN111111111A', text)
                    template = browser.get('/literature/template').read().decode('utf-8-sig')
                    self.assertTrue(template.startswith('公开号,专利名称'))
                finally:
                    server.shutdown()
                    thread.join()


if __name__ == '__main__':
    unittest.main()
