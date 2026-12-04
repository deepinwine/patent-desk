"""Patent Notes local application entry point."""
import argparse
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
from urllib.parse import parse_qs, quote, urlsplit
import webbrowser

from .store import Store, restore

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local/share")) / "Patent Notes"
MAX_REQUEST = 160 * 1024 * 1024
ALLOWED_IMAGES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


class Runtime:
    def __init__(self, root):
        self.store = Store(root)
        self.stop_worker = threading.Event()
        self.wake_worker = threading.Event()
        self.worker = threading.Thread(target=self.extract_in_background, daemon=True)
        self.worker.start()

    def close(self):
        self.stop_worker.set()
        self.wake_worker.set()
        self.worker.join(timeout=3)

    def extract_in_background(self):
        vendor = ROOT.parent / "vendor"
        if vendor.is_dir():
            sys.path.insert(0, str(vendor))
        try:
            from pypdf import PdfReader
        except ImportError:
            PdfReader = None
        while not self.stop_worker.is_set():
            self.wake_worker.clear()
            try:
                with self.store.connect() as db:
                    row = db.execute("SELECT * FROM patent_documents WHERE status='等待提取' LIMIT 1").fetchone()
                if row is None:
                    self.wake_worker.wait(5)
                    continue
                status, text, fields = "未找到文本层", "", {}
                try:
                    if PdfReader is None:
                        status = "PDF 文本提取组件未安装"
                    else:
                        reader = PdfReader(self.store.files / row["source_hash"])
                        pages = []
                        for page in reader.pages[:100]:
                            pages.append((page.extract_text() or "")[:12000])
                        text = "\n".join(pages)[:400000]
                        fields = patent_fields(pages[0] if pages else "")
                        status = "已索引正文" if text.strip() else status
                except Exception:
                    status = "解析失败，原文件已保存"
                with self.store.connect(write=True) as db:
                    db.execute("""UPDATE patent_documents SET text=?,status=?,metadata=CASE WHEN manual=0 THEN ? ELSE metadata END
                                  WHERE block_id=? AND source_hash=?""",
                               (text, status, json.dumps(fields, ensure_ascii=False), row["block_id"], row["source_hash"]))
            except (OSError, sqlite3.Error):
                self.stop_worker.wait(2)


class Server(ThreadingHTTPServer):
    def __init__(self, port, root, token=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.runtime = Runtime(root)
        self.store = self.runtime.store
        self.wake_worker = self.runtime.wake_worker
        self.token = token or secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.scope = "standalone"

    def server_close(self):
        self.runtime.close()
        super().server_close()


def patent_fields(text):
    fields = {}
    for name, pattern in {
        "公开号": r"\b(?:CN|US|EP|WO|JP|KR)\s*[0-9][0-9 /,.-]{4,22}[A-Z][0-9]?\b",
        "专利标题": r"(?:发明名称|实用新型名称|\(54\))\s*[:：]?\s*([^\n]+)",
        "申请人": r"(?:申请人|专利权人)\s*[:：]?\s*([^\n]+)",
        "发明人": r"发明人\s*[:：]?\s*([^\n]+)",
        "申请日": r"申请日\s*[:：]?\s*(\d{4}[./年-]\d{1,2}[./月-]\d{1,2})",
    }.items():
        match = re.search(pattern, text, re.I)
        if match:
            fields[name] = match[match.lastindex or 0].strip()[:300]
    return fields


class Handler(BaseHTTPRequestHandler):
    prefix = ""

    def route(self):
        return urlsplit(self.path).path.removeprefix(self.prefix) or "/"

    def log_message(self, format, *args):
        pass

    def respond(self, status, data, content_type="application/json; charset=utf-8", extra=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.headers_for(status, content_type, len(data), extra)
        self.wfile.write(data)

    def headers_for(self, status, content_type, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; frame-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'self'; base-uri 'none'")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def authorized_host(self):
        return self.headers.get("Host") == self.server.origin.removeprefix("http://") and self.headers.get("Sec-Fetch-Site") != "cross-site"

    def get_file(self, bid, query):
        path, block = self.server.store.attachment(bid)
        mime = mimetypes.guess_type(block["original_name"])[0]
        if block["kind"] == "image":
            with path.open("rb") as handle:
                prefix = handle.read(12)
            mime = ("image/png" if prefix.startswith(b"\x89PNG") else "image/jpeg" if prefix.startswith(b"\xff\xd8\xff")
                    else "image/gif" if prefix.startswith(b"GIF") else "image/webp")
        elif block["kind"] == "pdf":
            mime = "application/pdf"
        if mime not in ALLOWED_IMAGES | {"application/pdf"} or block["kind"] not in {"image", "pdf"}:
            mime = "application/octet-stream"
        download = query.get("download") == "1" or mime == "application/octet-stream"
        disposition = ("attachment" if download else "inline") + "; filename*=UTF-8''" + quote(block["original_name"], safe="")
        length = path.stat().st_size
        start, end, status = 0, length - 1, 200
        extra = {"Content-Disposition": disposition, "Accept-Ranges": "bytes"}
        requested = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if requested:
            start = int(requested[1])
            end = min(end, int(requested[2])) if requested[2] else end
            if not 0 <= start <= end:
                self.headers_for(416, mime, 0, {"Content-Range": f"bytes */{length}"})
                return
            status = 206
            extra["Content-Range"] = f"bytes {start}-{end}/{length}"
        self.headers_for(status, mime, end - start + 1, extra)
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = handle.read(min(remaining, 256 * 1024))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_GET(self):
        if not self.authorized_host():
            self.respond(403, {"error": "请从本地软件访问。"})
            return
        parsed = urlsplit(self.path)
        path = self.route()
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        store = self.server.store
        try:
            if path in {"/", "/ui.js", "/style.css"}:
                filename = {"/": "index.html", "/ui.js": "ui.js", "/style.css": "style.css"}[path]
                content = (ROOT / filename).read_bytes()
                if path == "/" and self.prefix:
                    links = '<nav class="workbench-links" aria-label="工作台"><a href="/">案件总览</a><a href="/workspace/folders">工作空间</a><a href="/patent-research">原调研记录</a><a href="/oa">OA 管理</a><a href="/personal-projects">项目管理</a><a href="/personal-work">个人工作</a></nav>'
                    content = content.replace(b'<!-- workbench -->', links.encode())
                mime = "text/javascript" if filename == "ui.js" else mimetypes.guess_type(filename)[0]
                self.respond(200, content, mime + "; charset=utf-8")
            elif path == "/api/session":
                self.respond(200, {"token": self.server.token, "scope": self.server.scope})
            elif path == "/api/list":
                self.respond(200, store.list(query))
            elif path == "/api/detail":
                self.respond(200, store.detail(int(query["id"])))
            elif path == "/api/versions":
                self.respond(200, store.versions(int(query["id"])))
            elif path == "/file":
                self.get_file(int(query["id"]), query)
            else:
                self.respond(404, {"error": "页面不存在。"})
        except (ConnectionError, TimeoutError):
            pass
        except (ValueError, KeyError, FileNotFoundError):
            self.respond(404, {"error": "找不到该内容或文件。"})
        except (OSError, sqlite3.Error):
            self.respond(500, {"error": "读取失败，请检查数据目录。"})

    def read_input(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= MAX_REQUEST:
            raise ValueError("单次请求上限为 160 MiB，请分批保存。")
        content_type = self.headers.get("Content-Type", "")
        raw = self.rfile.read(length)
        if content_type.startswith("application/json"):
            return json.loads(raw), {}
        if not content_type.startswith("multipart/form-data"):
            raise ValueError("无法识别提交格式。")
        envelope = BytesParser(policy=policy.default).parsebytes(b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + raw)
        values, uploads = {}, {}
        for part in envelope.iter_parts():
            name = part.get_param("name", header="content-disposition")
            content = part.get_payload(decode=True)
            if name == "payload":
                values = json.loads(content)
            elif name and name.startswith("file"):
                filename = (part.get_filename() or "附件").replace("\\", "/").rsplit("/", 1)[-1][:300]
                uploads[int(name[4:])] = (filename, content)
        return values, uploads

    def do_POST(self):
        if (not self.authorized_host() or not secrets.compare_digest(self.headers.get("X-Notes-Key", ""), self.server.token)
                or self.headers.get("Origin", self.server.origin) != self.server.origin):
            self.respond(403, {"error": "本地请求验证失败，请重新打开页面。"})
            return
        try:
            values, uploads = self.read_input()
            path = self.route()
            store = self.server.store
            if path == "/api/save":
                if values.get("separate") and not values.get("record"):
                    ids, failures = [], []
                    for block in values.get("blocks", []):
                        try:
                            ids.append(store.ingest({**values, "blocks": [block]}, uploads))
                        except (ValueError, OSError, sqlite3.Error):
                            failures.append(block.get("index", -1))
                    self.respond(200, {"ids": ids, "failures": failures})
                else:
                    self.respond(200, {"id": store.ingest(values, uploads)})
                self.server.wake_worker.set()
            elif path == "/api/action":
                store.action(values)
                self.respond(200, {"ok": True})
            elif path == "/api/backup":
                with tempfile.TemporaryFile() as handle:
                    store.backup(handle)
                    self.headers_for(200, "application/zip", handle.tell(),
                                     {"Content-Disposition": 'attachment; filename="patent-notes-backup.zip"'})
                    handle.seek(0)
                    shutil.copyfileobj(handle, self.wfile)
            else:
                self.respond(404, {"error": "操作不存在。"})
        except (ConnectionError, TimeoutError):
            pass
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            self.respond(400, {"error": str(exc) or "输入有误。"})
        except (OSError, sqlite3.Error):
            self.respond(500, {"error": "保存失败。请检查剩余磁盘空间和数据目录权限。输入已保留。"})


class MountedHandler(Handler):
    prefix = "/patent-notes"

    @classmethod
    def handle(cls, incoming, runtime, token, scope):
        from types import SimpleNamespace
        adapter = object.__new__(cls)
        adapter.__dict__.update(incoming.__dict__)
        adapter.server = SimpleNamespace(store=runtime.store, wake_worker=runtime.wake_worker,
                                         token=token, scope=scope,
                                         origin="http://" + incoming.headers["Host"])
        if incoming.command == "POST":
            adapter.do_POST()
        else:
            adapter.do_GET()
        incoming.close_connection = adapter.close_connection


def main():
    parser = argparse.ArgumentParser(description="Patent Notes 专利留痕库")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--open", action="store_true", dest="open_browser")
    parser.add_argument("--restore", type=Path)
    args = parser.parse_args()
    if args.restore:
        if args.data == DEFAULT_DATA:
            parser.error("恢复时请通过 --data 指定一个新目录。")
        restore(args.restore, args.data)
        print("恢复并校验成功", args.data)
        return
    with Server(args.port, args.data, os.environ.get("PATENT_NOTES_KEY")) as server:
        print(server.origin, flush=True)
        if args.open_browser:
            webbrowser.open(server.origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
