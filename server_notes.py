"""Authenticated Flask adapter for per-account Patent Notes; no local HTTP server."""
import io
import json
import mimetypes
import time
from pathlib import Path

from flask import abort, jsonify, redirect, request, send_file, session
from patent_notes.store import Store
from patent_notes.app import patent_fields

ROOT = Path(__file__).resolve().parent / 'patent_notes'


def index_pending(store, limit=20):
    from extraction_worker import extract
    deadline = time.monotonic()+20
    for _ in range(limit):
        if time.monotonic() > deadline:
            break
        with store.connect() as db:
            row = db.execute("SELECT * FROM patent_documents WHERE status='等待提取' LIMIT 1").fetchone()
        if not row:
            break
        data = extract(store.files/row['source_hash'], '', 'pdf')
        with store.connect(write=True) as db:
            db.execute('''UPDATE patent_documents SET text=?,status=?,metadata=CASE WHEN manual=0 THEN ? ELSE metadata END
                WHERE block_id=? AND source_hash=?''', (data['text'], data['status'],
                json.dumps(patent_fields(data['front']), ensure_ascii=False), row['block_id'], row['source_hash']))


def response(service, user, route):
    with service.lock():
        store = Store(service.private_data(user['storage_key']) / 'patent-notes')
        if route == '':
            return redirect('/patent-notes/', code=303)
        if request.method == 'GET':
            if route in ('/', '/ui.js', '/style.css'):
                name = {'/':'index.html', '/ui.js':'ui.js', '/style.css':'style.css'}[route]
                if name == 'index.html':
                    from flask import Response
                    html = (ROOT/name).read_text()
                    nav = '<nav class="workbench-links" aria-label="工作台"><a href="/">案件总览</a><a href="/workspace/folders">工作空间</a><a href="/literature">共用文献库</a><a href="/patent-research">个人调研</a><a href="/personal-projects">项目管理</a><a href="/personal-work">个人工作</a></nav>'
                    html = html.replace('<!-- workbench -->', nav).replace('● 本地离线', '● 当前账号私有')
                    return Response(html, mimetype='text/html')
                return send_file(ROOT/name, mimetype='text/javascript' if name.endswith('.js') else 'text/css')
            if route == '/api/session':
                return jsonify(token=session['csrf'], scope=user['storage_key'])
            if route == '/api/list':
                index_pending(store, 2)
                return jsonify(store.list(request.args.to_dict()))
            try:
                if route == '/api/detail':
                    index_pending(store, 2)
                    return jsonify(store.detail(int(request.args['id'])))
                if route == '/api/versions':
                    return jsonify(store.versions(int(request.args['id'])))
                if route == '/file':
                    path, block = store.attachment(int(request.args['id']))
                    mime = mimetypes.guess_type(block['original_name'])[0]
                    allowed = {'image/png','image/jpeg','image/gif','image/webp','application/pdf'}
                    if mime not in allowed or block['kind'] not in ('image','pdf'):
                        mime = 'application/octet-stream'
                    return send_file(path, mimetype=mime, as_attachment=request.args.get('download')=='1' or mime=='application/octet-stream',
                                     download_name=block['original_name'], conditional=True)
            except (ValueError, KeyError, FileNotFoundError):
                abort(404, '找不到当前账号的留痕或附件。')
            abort(404)
        if route == '/api/backup':
            output = io.BytesIO()
            store.backup(output)
            output.seek(0)
            return send_file(output, mimetype='application/zip', as_attachment=True, download_name='patent-notes-backup.zip')
        if request.is_json:
            values, uploads = request.get_json(), {}
        else:
            values = json.loads(request.form.get('payload', '{}'))
            uploads = {}
            for key in request.files:
                if not key.startswith('file') or not key[4:].isdigit():
                    raise ValueError('附件索引无效')
                file = request.files[key]
                uploads[int(key[4:])] = ((file.filename or '附件').replace('\\','/').split('/')[-1][:300], file.read())
        if not isinstance(values, dict):
            raise ValueError('留痕请求格式无效')
        if route == '/api/save':
            if values.get('separate') and not values.get('record'):
                ids, failures = [], []
                for block in values.get('blocks', []):
                    try:
                        ids.append(store.ingest({**values,'blocks':[block]}, uploads))
                    except (ValueError, KeyError):
                        failures.append(block.get('index', -1))
                result = {'ids':ids, 'failures':failures}
            else:
                result = {'id':store.ingest(values, uploads)}
            index_pending(store)
            service.audit(user['storage_key'], '保存个人留痕', [])
            return jsonify(result)
        if route == '/api/action':
            store.action(values)
            service.audit(user['storage_key'], '修改个人留痕', [])
            return jsonify(ok=True)
        abort(404)
