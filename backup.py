"""Consistent server backups and fail-closed, offline restore into an empty directory."""
import argparse
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


def build_backup(root):
    """Caller must hold TeamService.lock for the entire snapshot and attachment copy."""
    root = Path(root).resolve()
    output = io.BytesIO()
    manifest = {'format': 'patent-team', 'version': 1,
                'created': datetime.now(timezone.utc).isoformat(), 'files': {}}
    with tempfile.TemporaryDirectory() as temporary, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for source in sorted(root.rglob('*')):
            if source.is_symlink():
                raise ValueError('数据目录包含符号链接，请先移除后再备份。')
            if not source.is_file():
                continue
            relative = source.relative_to(root).as_posix()
            parts = PurePosixPath(relative).parts
            allowed = (relative in ('.accounts/accounts.sqlite3', '.accounts/首次设置码.txt', '.session-secret')
                or relative == 'shared/patents.sqlite3'
                or (parts[0] == 'personal' and len(parts) == 3 and parts[2] == 'patents.sqlite3')
                or (parts[0] == 'shared' and len(parts) == 3 and parts[1] == 'uploads')
                or (parts[0] == 'personal' and len(parts) == 4 and parts[2] == 'uploads')
                or (parts[0] == 'personal' and len(parts) == 4 and parts[2:] == ('patent-notes', 'notes.sqlite3'))
                or (parts[0] == 'personal' and len(parts) == 5 and parts[2:4] == ('patent-notes', 'originals')))
            if not allowed:
                continue
            if source.suffix == '.sqlite3':
                snapshot = Path(temporary) / 'snapshot.sqlite3'
                snapshot.unlink(missing_ok=True)
                original = sqlite3.connect(source)
                target = sqlite3.connect(snapshot)
                try:
                    original.backup(target)
                    if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise ValueError('数据库完整性检查失败')
                finally:
                    original.close()
                    target.close()
                payload = snapshot.read_bytes()
            else:
                payload = source.read_bytes()
            archive.writestr(relative, payload)
            manifest['files'][relative] = {'size': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}
        archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr('恢复说明.txt', '这是服务器全量备份，包含所有账号、共享案件、个人工作和附件。\n'
            '停止服务器后，使用 backup.py restore 备份.zip --data 新空目录 恢复。\n'
            'PATENT_DESK_SECRET 等部署环境变量需另行保存。恢复会使原会话退出。\n')
    return output.getvalue()


def restore_backup(archive_source, destination):
    destination = Path(destination).resolve()
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ValueError('恢复目标必须是不存在或为空的目录；禁止覆盖现有数据。')
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.patent-restore-', dir=destination.parent))
    try:
        with zipfile.ZipFile(archive_source) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > 100_000 or len(names) != len(set(names)):
                raise ValueError('备份条目数量无效或含重复条目')
            if sum(entry.file_size for entry in entries) > 10 * 1024**3:
                raise ValueError('备份解压后超过 10 GB 限制，请使用受控离线迁移。')
            manifest_info = archive.getinfo('manifest.json')
            if manifest_info.file_size > 20 * 1024**2:
                raise ValueError('备份清单过大')
            manifest = json.loads(archive.read(manifest_info))
            if manifest.get('format') != 'patent-team' or manifest.get('version') != 1:
                raise ValueError('不是受支持的协作版备份')
            required = {'.accounts/accounts.sqlite3', 'shared/patents.sqlite3'}
            if not required.issubset(manifest['files']):
                raise ValueError('备份缺少账号或共享数据库')
            if set(names) != set(manifest['files']) | {'manifest.json', '恢复说明.txt'}:
                raise ValueError('备份清单与文件不一致')
            for entry in entries:
                name = entry.filename
                if name in ('manifest.json', '恢复说明.txt'):
                    continue
                relative = PurePosixPath(name)
                mode = entry.external_attr >> 16
                if relative.is_absolute() or '..' in relative.parts or '\\' in name or ':' in name or stat.S_ISLNK(mode):
                    raise ValueError('备份含不安全路径')
                target = staging.joinpath(*relative.parts)
                if not target.resolve().is_relative_to(staging):
                    raise ValueError('备份路径越界')
                details = manifest['files'][name]
                if details['size'] != entry.file_size:
                    raise ValueError('备份文件大小不一致')
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with archive.open(entry) as source, target.open('wb') as output:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        output.write(chunk)
                if digest.hexdigest() != details['sha256']:
                    raise ValueError('备份校验失败')
                if target.suffix == '.sqlite3':
                    with closing(sqlite3.connect(target)) as db:
                        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                            raise ValueError('数据库完整性检查失败')
            with closing(sqlite3.connect(staging / '.accounts' / 'accounts.sqlite3')) as db:
                db.execute('DELETE FROM sessions')
                db.commit()
        if destination.exists():
            destination.rmdir()
        staging.replace(destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def main():
    parser = argparse.ArgumentParser(description='专利服务器全量备份与离线恢复')
    parser.add_argument('operation', choices=('backup', 'restore'))
    parser.add_argument('archive', type=Path)
    parser.add_argument('--data', type=Path, default=Path(os.environ.get('PATENT_DESK_DATA', 'server-data')))
    args = parser.parse_args()
    if args.operation == 'restore':
        restore_backup(args.archive, args.data)
    else:
        if not (args.data / '.accounts' / 'accounts.sqlite3').is_file():
            parser.error('未找到服务器账号库，请核对 --data 路径')
        from team_store import TeamService
        service = TeamService(args.data)
        with service.lock():
            payload = build_backup(service.data_root)
        args.archive.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(args.archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as output:
            output.write(payload)
    print('已完成：'+str(args.archive if args.operation == 'backup' else args.data))


if __name__ == '__main__':
    main()
