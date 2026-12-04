"""Contracts for integrating the Downloads features with the shared server."""
import io
import json
import unittest
import zipfile
from pathlib import Path
from bs4 import BeautifulSoup
import app as legacy
import test_team


class MergeFlowTest(unittest.TestCase):
    setUp = test_team.TeamFlowTest.setUp
    login = test_team.TeamFlowTest.login
    post = test_team.TeamFlowTest.post
    version = test_team.TeamFlowTest.version

    def test_project_logs_reports_and_research_remain_private(self):
        created = self.post(self.alice, '/personal-projects/save', title='甲的项目', status='进行中')
        self.assertEqual(created.status_code, 303)
        with legacy.connect(self.service.private_data(self.alice_key)) as db:
            pid = db.execute('SELECT id FROM personal_projects').fetchone()[0]
        result = self.post(self.alice, '/personal-projects/entry', project_id=pid,
                           kind='log', body='甲的私有项目日志', occurred='2026-12-04T10:00')
        self.assertEqual(result.status_code, 303)
        for path in ('/personal-projects', '/personal-projects/timeline', '/personal-projects/reports', '/personal-projects/settings', '/personal-work/history'):
            self.assertEqual(self.alice.get(path).status_code, 200, path)
            self.assertNotIn('甲的私有项目日志', self.bob.get(path).get_data(as_text=True))
        self.assertEqual(self.post(self.bob, '/personal-projects/entry', project_id=pid,
                                  kind='log', body='串改', occurred='2026-12-04T10:00').status_code, 400)
        result = self.post(self.alice, '/patent-research/save', title='甲的私人调研', notes='个人研究', importance='3')
        self.assertEqual(result.status_code, 303)
        self.assertIn('甲的私人调研', self.alice.get('/patent-research').get_data(as_text=True))
        self.assertNotIn('甲的私人调研', self.bob.get('/patent-research').get_data(as_text=True))

    def notes_post(self, client, route, payload):
        token = client.get('/patent-notes/api/session').json['token']
        return client.post('/patent-notes/api/'+route, json=payload, headers={'X-Notes-Key': token})

    def test_notes_account_scope_csrf_and_full_backup(self):
        self.assertEqual(self.alice.get('/patent-notes/').status_code, 200)
        result = self.notes_post(self.alice, 'save', {'title':'甲的私密留痕', 'blocks':[{'kind':'text','body':'私有文字'}]})
        self.assertEqual(result.status_code, 200, result.data)
        rid = result.json['id']
        self.assertIn('甲的私密留痕', [row['title'] for row in self.alice.get('/patent-notes/api/list').json['rows']])
        self.assertNotIn('甲的私密留痕', [row['title'] for row in self.bob.get('/patent-notes/api/list').json['rows']])
        self.assertEqual(self.bob.get(f'/patent-notes/api/detail?id={rid}').status_code, 404)
        self.assertEqual(self.alice.post('/patent-notes/api/save', json={'blocks':[]}).status_code, 400)
        backup = self.admin.get('/backup')
        self.assertEqual(backup.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(backup.data)) as archive:
            self.assertIn(f'personal/{self.alice_key}/patent-notes/notes.sqlite3', archive.namelist())

    def test_notes_originals_restore_and_inactive_session(self):
        token = self.alice.get('/patent-notes/api/session').json
        self.assertIsNotNone(token)
        if token is None:
            return
        payload = {'title':'附件留痕','blocks':[{'kind':'file','index':0}]}
        result = self.alice.post('/patent-notes/api/save', data={'payload': json.dumps(payload),
            'file0':(io.BytesIO(b'notes-original'), 'note.txt')}, headers={'X-Notes-Key':token['token']})
        self.assertEqual(result.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(self.admin.get('/backup').data)) as archive:
            self.assertTrue(any('/patent-notes/originals/' in name for name in archive.namelist()))
        detail = self.alice.get('/patent-notes/api/detail?id='+str(result.json['id'])).json
        bid = detail['blocks'][0]['id']
        with self.alice.get(f'/patent-notes/file?id={bid}') as download:
            self.assertEqual(download.data, b'notes-original')
        self.assertEqual(self.bob.get(f'/patent-notes/file?id={bid}').status_code, 404)
        self.service.accounts.update_member(self.alice_key, 'agent', False)
        self.assertEqual(self.alice.get('/patent-notes/api/list').status_code, 303)

    def test_reading_writes_and_original_files_are_owner_restricted(self):
        # The old attachment and the new full-text route must have identical access rules.
        with legacy.connect(self.service.shared) as db:
            db.execute("UPDATE attachments SET category='申请文件' WHERE id=?", (self.file_id,))
        self.assertEqual(self.alice.get(f'/reading/full?id={self.file_id}').status_code, 403)
        self.assertEqual(self.reader.get(f'/reading/full?id={self.file_id}').status_code, 403)
        self.assertEqual(self.bob.get(f'/reading/full?id={self.file_id}').data, b'original-secret')
        listing = self.alice.get('/?display=reading')
        self.assertEqual(listing.status_code, 200)
        self.assertIn('reading-panel', listing.get_data(as_text=True))
        self.assertIn('/preview?', listing.get_data(as_text=True))
        fields = {f'case_{self.b}': str(self.b),f'name_{self.b}':'越权修改', f'number_{self.b}':'B', '_version':self.version(self.b)}
        self.assertEqual(self.post(self.alice, '/reading/save', **fields).status_code, 403)
        fields = {f'case_{self.a}':str(self.a), f'name_{self.a}':'图文修改', f'number_{self.a}':'A', '_version':self.version(self.a)}
        self.assertEqual(self.post(self.alice, '/reading/save', **fields).status_code, 303)
        self.assertEqual(self.service.case('ledger',self.a)['name'], '图文修改')

    def test_reading_comments_and_favorites_are_personal(self):
        self.assertEqual(self.post(self.alice, '/reading/comment', case_id=self.b, body='甲的阅读批注').status_code, 303)
        self.assertEqual(self.post(self.alice, '/reading/star', case_id=self.b, starred='1').status_code, 303)
        self.assertIn('甲的阅读批注', self.alice.get('/?display=reading').get_data(as_text=True))
        self.assertNotIn('甲的阅读批注', self.bob.get('/?display=reading').get_data(as_text=True))
        self.assertNotIn('乙的案件', self.bob.get('/?display=reading&reading_starred=1').get_data(as_text=True))
        self.assertEqual(self.post(self.alice, '/reading/initialize').status_code, 403)

    def test_remote_literature_is_preserved(self):
        import literature
        with legacy.connect(self.service.shared) as db:
            literature.init(db)
        self.assertEqual(self.alice.get('/literature').status_code, 200)
        nav = self.alice.get('/').get_data(as_text=True)
        self.assertIn('/literature', nav)
        self.assertIn('/patent-notes/', nav)
        self.assertIn('/reading.js', nav)

    def test_batch_project_ids_are_not_split_into_digits(self):
        for index in range(12):
            self.assertEqual(self.post(self.alice, '/personal-projects/save', title=f'项目{index+1}', status='进行中').status_code, 303)
        result = self.post(self.alice, '/personal-projects/action', operation='batch',
                           project_ids=['12'], field='status', value='已完成')
        self.assertEqual(result.status_code, 303)
        with legacy.connect(self.service.private_data(self.alice_key)) as db:
            completed = [row[0] for row in db.execute("SELECT id FROM personal_projects WHERE status='已完成'")]
        self.assertEqual(completed, [12])

    def test_reading_bulk_edit_form_contains_only_owned_cases(self):
        response = self.alice.get('/?display=reading&reading_edit=1')
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.data, 'html.parser')
        form = soup.find('form', action='/reading/save')
        self.assertIsNotNone(form)
        self.assertIsNotNone(form.find('input', attrs={'name':f'case_{self.a}'}))
        self.assertIsNone(form.find('input', attrs={'name':f'case_{self.b}'}))
        fields = {tag['name']:tag.get('value','') for tag in form.select('input[name]')}
        fields[f'name_{self.a}'] = '实际批量表单更新'
        result = self.alice.post('/reading/save', data=fields)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(self.alice.post('/reading/save',data=fields).status_code, 409)
        # A forged mixed batch must not partially update the owned case.
        fields.update({f'case_{self.b}':str(self.b), f'name_{self.a}':'禁止部分写入'})
        self.assertEqual(self.alice.post('/reading/save',data=fields).status_code, 403)
        self.assertEqual(self.service.case('ledger',self.a)['name'], '实际批量表单更新')

    def test_notes_backup_can_restore_immutable_originals(self):
        token = self.alice.get('/patent-notes/api/session').json['token']
        result = self.alice.post('/patent-notes/api/save', data={'payload':json.dumps({'blocks':[{'kind':'file','index':0}]}),
            'file0':(io.BytesIO(b'backup-original'), '原件.txt')}, headers={'X-Notes-Key':token})
        self.assertEqual(result.status_code, 200)
        from backup import restore_backup
        import tempfile
        from patent_notes.store import Store
        with tempfile.TemporaryDirectory() as target:
            restored = Path(target)/'restored'
            restore_backup(io.BytesIO(self.admin.get('/backup').data), restored)
            store = Store(restored/'personal'/self.alice_key/'patent-notes')
            block = store.detail(result.json['id'])['blocks'][0]
            path, _ = store.attachment(block['id'])
            self.assertEqual(path.read_bytes(), b'backup-original')

    def test_ajax_scripts_include_server_csrf(self):
        for path in ('/project-ui.js', '/reading.js'):
            response = self.alice.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn('_csrf', response.get_data(as_text=True))

    def test_project_report_selection_exports_and_private_attachments(self):
        self.post(self.alice, '/personal-projects/save', title='汇报项目', status='进行中')
        for index in range(1,13):
            result = self.post(self.alice, '/personal-projects/entry', project_id='1', kind='log',
                body=f'ENTRY-{index:02d}-END', occurred='2026-12-04T10:00', include_report='1')
            self.assertEqual(result.status_code, 303)
        result = self.post(self.alice, '/personal-projects/reports/generate', entry_ids=['12'],
                           start='2026-12-04', end='2026-12-04', group='project')
        self.assertEqual(result.status_code, 200)
        self.assertIn('ENTRY-12-END', result.get_data(as_text=True))
        self.assertNotIn('ENTRY-01-END', result.get_data(as_text=True))
        form = BeautifulSoup(result.data, 'html.parser').find('form',action='/personal-projects/reports/save')
        fields = {tag['name']:tag.get('value',tag.text) for tag in form.select('[name]')}
        self.assertEqual(self.alice.post('/personal-projects/reports/save',data=fields).status_code, 303)
        for kind in ('docx','xlsx','txt','md','print'):
            response = self.alice.get(f'/personal-projects/reports/export?id=1&format={kind}')
            self.assertEqual(response.status_code, 200, kind)
            if kind in ('docx','xlsx'):
                self.assertTrue(zipfile.is_zipfile(io.BytesIO(response.data)))
            self.assertEqual(self.bob.get(f'/personal-projects/reports/export?id=1&format={kind}').status_code, 400)

    def test_new_document_extraction_and_personal_pdf_import(self):
        docx = io.BytesIO()
        with zipfile.ZipFile(docx,'w') as archive:
            archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>权利要求书</w:t></w:r></w:p><w:p><w:r><w:t>1. 一种合并测试装置。</w:t></w:r></w:p><w:p><w:r><w:t>2. 根据权利要求1所述装置。</w:t></w:r></w:p></w:body></w:document>')
        result = self.post(self.alice, '/upload', id=self.a, category='申请文件',
                           _version=self.version(self.a), file=(io.BytesIO(docx.getvalue()), '申请文件.docx'))
        self.assertEqual(result.status_code, 303)
        self.assertIn('一种合并测试装置', self.alice.get('/?display=reading').get_data(as_text=True))
        from PIL import Image
        pdf = io.BytesIO()
        Image.new('RGB',(50,50),'white').save(pdf,format='PDF')
        result = self.post(self.alice, '/patent-research/import', file=(io.BytesIO(pdf.getvalue()),'CN123456789A.pdf'))
        self.assertEqual(result.status_code, 200)
        self.assertIn('CN123456789A', self.alice.get('/patent-research').get_data(as_text=True))
        self.assertNotIn('CN123456789A', self.bob.get('/patent-research').get_data(as_text=True))

    def test_batch_attachment_import_bumps_case_version(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive,'w') as output:
            output.writestr('A/申请文件/new.txt', '新申请文件')
        preview = self.post(self.manager, '/ledger/attachment-import/preview', file=(io.BytesIO(archive.getvalue()),'导入.zip'))
        self.assertEqual(preview.status_code, 200)
        form = BeautifulSoup(preview.data, 'html.parser').find('form',action='/ledger/attachment-import/commit')
        self.assertIsNotNone(form)
        fields = {tag['name']:tag.get('value','') for tag in form.select('input[name]')}
        old = self.version(self.a)
        response = self.manager.post('/ledger/attachment-import/commit',data=fields)
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(self.version(self.a), old)

    def test_assignee_filter_remains_editable(self):
        soup = BeautifulSoup(self.alice.get('/').data, 'html.parser')
        for form in soup.find_all('form', method='get'):
            control = form.find('input',attrs={'name':'assignee'})
            if control:
                self.assertFalse(control.has_attr('readonly'))

    def test_personal_research_pdf_timeout_preserves_original(self):
        import subprocess
        from unittest.mock import patch
        from patent_pdf import extract_pdf
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('parser',12)):
            body, front, status = extract_pdf(b'%PDF-invalid-but-retained')
        self.assertEqual((body,front), ('',''))
        self.assertIn('超时', status)


if __name__ == '__main__':
    unittest.main()
