"""Daily local snapshots. Copy backup files off the server separately."""
import datetime as dt
import logging
import os
import signal
import threading
from pathlib import Path

from backup import build_backup
from team_store import TeamService


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    root = Path(os.environ.get('PATENT_DESK_DATA', 'server-data'))
    destination = Path(os.environ.get('PATENT_DESK_BACKUPS', 'backups'))
    destination.mkdir(parents=True, exist_ok=True)
    keep = max(1, int(os.environ.get('PATENT_DESK_BACKUP_KEEP', '14')))
    while not stop.is_set():
        try:
            service = TeamService(root)
            with service.lock():
                payload = build_backup(root)
            name = 'patent-team-'+dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')+'.zip'
            temporary = destination / (name+'.tmp')
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'wb') as output:
                output.write(payload)
            temporary.replace(destination / name)
            for old in sorted(destination.glob('patent-team-*.zip'), reverse=True)[keep:]:
                old.unlink()
            logging.info('全量备份已保存：%s', name)
        except Exception:
            logging.exception('自动备份失败；请检查磁盘空间及数据卷权限')
        stop.wait(24*60*60)


if __name__ == '__main__':
    main()
