"""SQLite metadata and immutable, content-addressed original files."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import uuid
import zipfile


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
 tags TEXT NOT NULL DEFAULT '', starred INTEGER NOT NULL DEFAULT 0,
 created TEXT NOT NULL, updated TEXT NOT NULL, viewed TEXT, deleted TEXT
);
CREATE TABLE IF NOT EXISTS objects (
 hash TEXT PRIMARY KEY, size INTEGER NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
 id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL REFERENCES records(id),
 kind TEXT NOT NULL, name TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
 original_name TEXT NOT NULL DEFAULT '', hash TEXT REFERENCES objects(hash),
 position INTEGER NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, deleted TEXT
);
CREATE TABLE IF NOT EXISTS remarks (
 id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL REFERENCES records(id),
 block_id INTEGER REFERENCES blocks(id), kind TEXT NOT NULL,
 body TEXT NOT NULL, quote TEXT NOT NULL DEFAULT '',
 start INTEGER, end INTEGER, page INTEGER, color TEXT NOT NULL DEFAULT 'yellow',
 created TEXT NOT NULL, updated TEXT NOT NULL, deleted TEXT
);
CREATE TABLE IF NOT EXISTS versions (
 id INTEGER PRIMARY KEY, entity TEXT NOT NULL, target INTEGER NOT NULL,
 snapshot TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activity (
 id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL REFERENCES records(id),
 event TEXT NOT NULL, target INTEGER, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reading (
 block_id INTEGER PRIMARY KEY REFERENCES blocks(id), page INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS patent_documents (
 block_id INTEGER PRIMARY KEY REFERENCES blocks(id), source_hash TEXT NOT NULL,
 status TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}',
 manual INTEGER NOT NULL DEFAULT 0
);
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.files = self.root / "originals"
        self.files.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "notes.sqlite3"
        self.lock = threading.RLock()
        with self.connect(write=True) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise ValueError("数据库版本较新，请使用相应版本的软件。")
            db.executescript(SCHEMA)
            for table, fields in (
                ("records", ("source", "content_type", "custom_fields")),
                ("blocks", ("source", "tags")),
            ):
                existing = {row["name"] for row in db.execute("PRAGMA table_info("+table+")")}
                for field in fields:
                    if field not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.database, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                with self.lock, db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
            else:
                yield db
        finally:
            db.close()

    @staticmethod
    def row(db, table, row_id, include_deleted=False):
        row = db.execute(f"SELECT * FROM {table} WHERE id=?", (int(row_id),)).fetchone()
        if row is None or (row["deleted"] and not include_deleted):
            raise ValueError("找不到该记录。")
        return row

    @staticmethod
    def remember(db, table, row):
        db.execute("INSERT INTO versions(entity,target,snapshot,created) VALUES(?,?,?,?)",
                   (table, row["id"], json.dumps(dict(row), ensure_ascii=False), now()))

    @staticmethod
    def event(db, rid, event, target=None):
        db.execute("UPDATE records SET updated=? WHERE id=?", (now(), rid))
        db.execute("INSERT INTO activity(record_id,event,target,created) VALUES(?,?,?,?)",
                   (rid, event, target, now()))

    def put(self, db, content):
        key = hashlib.sha256(content).hexdigest()
        target = self.files / key
        if not target.exists():
            temp = target.with_suffix("." + uuid.uuid4().hex + ".part")
            try:
                with temp.open("xb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
        db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,?)", (key, len(content), now()))
        return key

    def ingest(self, values, uploads):
        blocks = values.get("blocks") or []
        prepared = []
        for block in blocks:
            kind = block.get("kind")
            if kind == "file":
                name, content = uploads[int(block["index"])]
                suffix = Path(name).suffix.lower()
                kind = "pdf" if suffix == ".pdf" and content.startswith(b"%PDF-") else "file"
                if (content.startswith(b"\x89PNG\r\n\x1a\n") or content.startswith(b"\xff\xd8\xff")
                        or content.startswith((b"GIF87a", b"GIF89a"))
                        or (content.startswith(b"RIFF") and content[8:12] == b"WEBP")):
                    kind = "image"
                prepared.append((kind, name, "", content))
            elif kind in {"text", "rich", "comment", "rich_comment", "link", "code", "table"}:
                body = str(block.get("body", ""))
                if body.strip():
                    prepared.append((kind, "", body, None))
        if not prepared:
            raise ValueError("请先输入内容或添加附件。")
        title = str(values.get("title", "")).strip()[:300]
        if not title:
            for kind, name, body, unused in prepared:
                title = name or " ".join(str(next((b.get("label") for b in blocks if b.get("body") == body), "") or body).split())[:24]
                if title:
                    break
            title = title or "留痕 " + datetime.now().strftime("%m-%d %H:%M")
        stamp = now()
        category = str(values.get("category", "")).strip()[:300]
        tags = str(values.get("tags", "")).strip()[:1000]
        with self.connect(write=True) as db:
            existing = values.get("record")
            if existing:
                rid = self.row(db, "records", existing)["id"]
                insertion = values.get("after")
                if insertion:
                    row = self.row(db, "blocks", insertion)
                    if row["record_id"] != rid:
                        raise ValueError("插入位置不在当前留痕。")
                    position = row["position"]
                    db.execute("UPDATE blocks SET position=position+? WHERE record_id=? AND position>?",
                               (len(prepared), rid, position))
                else:
                    position = db.execute("SELECT coalesce(max(position),0) FROM blocks WHERE record_id=?",
                                          (rid,)).fetchone()[0]
            else:
                rid = db.execute("INSERT INTO records(title,category,tags,starred,created,updated) VALUES(?,?,?,?,?,?)",
                                 (title, category, tags, int(bool(values.get("starred"))), stamp, stamp)).lastrowid
                content_type = values.get("content_type", "")
                if content_type not in {"专利", "技术资料", "灵感"}:
                    content_type = "专利" if any(item[0]=="pdf" for item in prepared) else "技术资料"
                db.execute("UPDATE records SET content_type=?,source=? WHERE id=?",
                           (content_type,str(values.get("source",""))[:1000],rid))
                position = 0
            for offset, (kind, name, body, content) in enumerate(prepared, 1):
                key = self.put(db, content) if content is not None else None
                bid = db.execute("""INSERT INTO blocks(record_id,kind,name,body,original_name,hash,position,created,updated)
                                  VALUES(?,?,?,?,?,?,?,?,?)""",
                                 (rid, kind, name or "", body, name, key, position + offset, stamp, stamp)).lastrowid
                if kind == "pdf":
                    db.execute("INSERT INTO patent_documents(block_id,source_hash,status) VALUES(?,?,'等待提取')", (bid, key))
            self.event(db, rid, "追加内容" if existing else "创建")
        return rid

    def list(self, filters):
        view = filters.get("view", "")
        clauses = ["r.deleted IS NOT NULL" if view == "trash" else "r.deleted IS NULL"]
        args = []
        sorts = {"recent": "r.viewed DESC", "updated": "r.updated DESC"}
        special = {
            "star": "r.starred=1", "inbox": "r.category=''", "recent": "r.viewed IS NOT NULL",
            "pdf": "b.kind='pdf'", "images": "b.kind='image'", "files": "b.hash IS NOT NULL",
            "text": "b.kind IN ('text','rich','code','table','link')",
            "comments": "m.kind='comment'", "annotations": "m.kind IN ('annotation','comment')",
        }
        if view in {"pdf", "images", "files", "text"}:
            clauses.append(f"EXISTS(SELECT 1 FROM blocks b WHERE b.record_id=r.id AND b.deleted IS NULL AND {special[view]})")
        elif view in {"comments", "annotations"}:
            remark = f"EXISTS(SELECT 1 FROM remarks m LEFT JOIN blocks b ON b.id=m.block_id WHERE m.record_id=r.id AND m.deleted IS NULL AND b.deleted IS NULL AND {special[view]})"
            remark += " OR EXISTS(SELECT 1 FROM blocks b WHERE b.record_id=r.id AND b.kind IN ('comment','rich_comment') AND b.deleted IS NULL)"
            clauses.append(remark)
        elif view in special:
            clauses.append(special[view])
        for name, condition in (("category", "r.category=?"), ("from", "r.created>=?"), ("to", "r.created<?")):
            if filters.get(name):
                clauses.append(condition)
                args.append(filters[name])
        if filters.get("tag"):
            clauses.append("instr(','||replace(replace(r.tags,'，',','),'、',',')||',', ', '||?||',')>0 OR instr(','||replace(replace(r.tags,'，',','),'、',',')||',', ','||?||',')>0")
            args += [filters["tag"]] * 2
        for term in str(filters.get("q", ""))[:300].split()[:10]:
            clauses.append("""instr(lower(r.title),?) OR instr(lower(r.tags),?) OR instr(lower(r.category),?)
              OR instr(lower(r.source),?) OR instr(lower(r.content_type),?) OR instr(lower(r.custom_fields),?)
              OR EXISTS(SELECT 1 FROM blocks b LEFT JOIN patent_documents p ON p.block_id=b.id WHERE b.record_id=r.id AND b.deleted IS NULL
              AND (instr(lower(b.body),?) OR instr(lower(b.name),?) OR instr(lower(b.original_name),?) OR instr(lower(b.source),?) OR instr(lower(b.tags),?)
              OR instr(lower(p.text),?) OR instr(lower(p.metadata),?)))
              OR EXISTS(SELECT 1 FROM remarks m LEFT JOIN blocks b ON b.id=m.block_id WHERE m.record_id=r.id AND m.deleted IS NULL AND b.deleted IS NULL
              AND (instr(lower(m.body),?) OR instr(lower(m.quote),?)))""")
            args.extend([term.lower()] * 15)
        offset = min(max(0, int(filters.get("offset", 0))), 1_000_000)
        where = " AND ".join(f"({clause})" for clause in clauses)
        order = sorts.get(view, "r.created DESC")
        with self.connect() as db:
            rows = db.execute(f"""SELECT r.*,
                 (SELECT count(*) FROM blocks b WHERE b.record_id=r.id AND b.deleted IS NULL) AS block_count,
                 (SELECT count(*) FROM blocks b WHERE b.record_id=r.id AND b.deleted IS NULL AND b.hash IS NOT NULL) AS file_count,
                 (SELECT b.id FROM blocks b WHERE b.record_id=r.id AND b.deleted IS NULL AND b.kind='image' ORDER BY b.position LIMIT 1) AS image_id
                 FROM records r WHERE {where} ORDER BY {order}, r.id DESC LIMIT 40 OFFSET ?""", (*args, offset)).fetchall()
            categories = [r[0] for r in db.execute("SELECT DISTINCT category FROM records WHERE category<>'' AND deleted IS NULL ORDER BY category")]
            count = db.execute(f"SELECT count(*) FROM records r WHERE {where}", args).fetchone()[0]
        return {"rows": [dict(r) for r in rows], "categories": categories, "count": count}

    def detail(self, rid):
        with self.connect(write=True) as db:
            record = dict(self.row(db, "records", rid, True))
            if not record["deleted"]:
                db.execute("UPDATE records SET viewed=? WHERE id=?", (now(), rid))
            blocks = db.execute("""SELECT b.*, p.status AS patent_status, p.metadata AS patent_metadata, coalesce(rr.page,1) AS page
                FROM blocks b LEFT JOIN patent_documents p ON p.block_id=b.id LEFT JOIN reading rr ON rr.block_id=b.id
                WHERE b.record_id=? ORDER BY b.position,b.id""", (rid,)).fetchall()
            remarks = db.execute("SELECT * FROM remarks WHERE record_id=? ORDER BY id DESC", (rid,)).fetchall()
            activity = db.execute("SELECT * FROM activity WHERE record_id=? ORDER BY id DESC LIMIT 50", (rid,)).fetchall()
        return {"record": record, "blocks": [dict(r) for r in blocks], "remarks": [dict(r) for r in remarks],
                "activity": [dict(r) for r in activity]}

    def action(self, values):
        action = values["action"]
        with self.connect(write=True) as db:
            record = self.row(db, "records", values["record"], action == "restore-record")
            rid = record["id"]
            if action == "edit-record":
                title = str(values.get("title", "")).strip()[:300]
                if not title:
                    raise ValueError("请输入名称。")
                self.remember(db, "records", record)
                db.execute("UPDATE records SET title=?,category=?,tags=?,starred=? WHERE id=?",
                           (title, str(values.get("category", ""))[:300], str(values.get("tags", ""))[:1000], int(bool(values.get("starred"))), rid))
                db.execute("UPDATE records SET source=?,custom_fields=? WHERE id=?",
                           (str(values.get("source",record["source"]))[:1000],str(values.get("custom_fields",record["custom_fields"]))[:5000],rid))
            elif action in {"trash-record", "restore-record"}:
                self.remember(db, "records", record)
                db.execute("UPDATE records SET deleted=? WHERE id=?", (now() if action.startswith("trash") else None, rid))
            elif action == "add-remark":
                block = None
                if values.get("target"):
                    block = self.row(db, "blocks", values["target"])
                    if block["record_id"] != rid:
                        raise ValueError("内容块不属于此留痕。")
                body = str(values.get("body", "")).strip()
                if not body:
                    raise ValueError("请输入评注内容。")
                kind = values.get("kind")
                if kind not in {"comment", "annotation"}:
                    raise ValueError("无效的评注类型。")
                start, end, page, quote = None, None, None, ""
                if kind == "annotation":
                    if block is None:
                        raise ValueError("请选择批注对象。")
                    if block["kind"] == "pdf":
                        page = max(1, min(100000, int(values.get("page", 1))))
                        quote = str(values.get("quote", ""))[:4000]
                    elif block["kind"] in {"text", "code", "table", "link", "comment"}:
                        start, end = int(values["start"]), int(values["end"])
                        if not 0 <= start < end <= len(block["body"]):
                            raise ValueError("请先选中正文中的文字。")
                        quote = block["body"][start:end]
                        if values.get("quote") is not None and values["quote"] != quote:
                            raise ValueError("正文已变化，请重新选择批注位置。")
                    else:
                        raise ValueError("此类内容支持记录 Comment。")
                color = values.get("color", "yellow")
                if color not in {"yellow", "green", "blue", "pink"}:
                    color = "yellow"
                db.execute("""INSERT INTO remarks(record_id,block_id,kind,body,quote,start,end,page,color,created,updated)
                              VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                           (rid, block["id"] if block else None, kind, body, quote, start, end, page, color, now(), now()))
            else:
                table = "remarks" if action.endswith("remark") else "blocks"
                row = self.row(db, table, values["target"], action.startswith("restore"))
                if row["record_id"] != rid:
                    raise ValueError("内容不属于此留痕。")
                target = row["id"]
                if action == "set-page":
                    if row["kind"] != "pdf":
                        raise ValueError("请选择 PDF。")
                    db.execute("INSERT INTO reading VALUES(?,?) ON CONFLICT(block_id) DO UPDATE SET page=excluded.page",
                               (target, max(1, min(100000, int(values["page"])))))
                    return
                if action == "reorder-block":
                    target_id = int(values["before"]) if values.get("before") else None
                    order = [r[0] for r in db.execute("SELECT id FROM blocks WHERE record_id=? AND deleted IS NULL ORDER BY position,id", (rid,))]
                    if target_id == target:
                        return
                    order.remove(target)
                    order.insert(order.index(target_id) if target_id else len(order), target)
                    positions = [r[0] for r in db.execute("SELECT position FROM blocks WHERE record_id=? AND deleted IS NULL ORDER BY position,id", (rid,))]
                    db.executemany("UPDATE blocks SET position=? WHERE id=?", zip(positions, order))
                elif action == "move-block":
                    destination = self.row(db, "records", values["destination"])["id"]
                    if destination == rid:
                        return
                    self.remember(db, table, row)
                    position = db.execute("SELECT coalesce(max(position),0)+1 FROM blocks WHERE record_id=?", (destination,)).fetchone()[0]
                    db.execute("UPDATE blocks SET record_id=?,position=?,updated=? WHERE id=?", (destination, position, now(), target))
                    db.execute("UPDATE remarks SET record_id=? WHERE block_id=?", (destination, target))
                    self.event(db, destination, "移入内容块", target)
                elif action in {"edit-block", "edit-remark", "trash-block", "trash-remark", "restore-block", "restore-remark", "restore-version"}:
                    self.remember(db, table, row)
                    if action.startswith("trash"):
                        db.execute(f"UPDATE {table} SET deleted=?,updated=? WHERE id=?", (now(), now(), target))
                    elif action == "restore-version":
                        version = db.execute("SELECT snapshot FROM versions WHERE entity=? AND target=? AND id=?",
                                             (table, target, int(values["version"]))).fetchone()
                        if not version:
                            raise ValueError("找不到此版本。")
                        old = json.loads(version["snapshot"])
                        db.execute("UPDATE blocks SET name=?,body=?,updated=? WHERE id=?", (old["name"], old["body"], now(), target))
                    elif action.startswith("restore"):
                        db.execute(f"UPDATE {table} SET deleted=NULL,updated=? WHERE id=?", (now(), target))
                    elif table == "blocks":
                        body = str(values.get("body", row["body"])) if row["hash"] is None else row["body"]
                        db.execute("UPDATE blocks SET name=?,body=?,updated=?,source=?,tags=? WHERE id=?",
                                   (str(values.get("name", row["name"]))[:300], body, now(), str(values.get("source",row["source"]))[:1000],str(values.get("tags",row["tags"]))[:1000],target))
                    else:
                        db.execute("UPDATE remarks SET body=?,updated=? WHERE id=?", (str(values["body"]), now(), target))
                else:
                    raise ValueError("未知操作。")
            self.event(db, rid, action, values.get("target"))

    def attachment(self, bid):
        with self.connect() as db:
            block = self.row(db, "blocks", bid)
            self.row(db, "records", block["record_id"])
            if not block["hash"]:
                raise ValueError("没有附件。")
            return self.files / block["hash"], block

    def versions(self, bid):
        with self.connect() as db:
            self.row(db, "blocks", bid, True)
            return [dict(row) for row in db.execute("SELECT id,snapshot,created FROM versions WHERE entity='blocks' AND target=? ORDER BY id DESC", (bid,))]

    def backup(self, output):
        with self.lock, self.connect() as db, tempfile.TemporaryDirectory(dir=self.root) as temporary:
            path = Path(temporary) / "notes.sqlite3"
            snapshot = sqlite3.connect(path)
            try:
                db.backup(snapshot)
                with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                    archive.write(path, "notes.sqlite3")
                    for key, in snapshot.execute("SELECT hash FROM objects ORDER BY hash"):
                        archive.write(self.files / key, "originals/" + key)
            finally:
                snapshot.close()


def restore(archive_path, target):
    """Restore into a new directory only. Validate every file before publication."""
    import shutil
    target = Path(target).resolve()
    if target.exists():
        raise ValueError("请选择尚不存在的数据目录。")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".restore-" + uuid.uuid4().hex)
    temp.mkdir()
    (temp / "originals").mkdir()
    try:
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names) or "notes.sqlite3" not in names:
                raise ValueError("备份清单不完整。")
            for name in names:
                if name != "notes.sqlite3" and not re.fullmatch(r"originals/[0-9a-f]{64}", name):
                    raise ValueError("备份含有无法识别的路径。")
                with archive.open(name) as source, (temp / name).open("xb") as output:
                    shutil.copyfileobj(source, output)
        with sqlite3.connect(temp / "notes.sqlite3") as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("备份数据库完整性检查失败。")
            for key, size in db.execute("SELECT hash,size FROM objects"):
                if not re.fullmatch(r"[0-9a-f]{64}", key) or "originals/" + key not in names:
                    raise ValueError("备份缺少原始文件。")
                original = temp / "originals" / key
                digest = hashlib.sha256()
                with original.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                if original.stat().st_size != size or digest.hexdigest() != key:
                    raise ValueError("备份附件校验失败。")
        db.close()
        temp.rename(target)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
