"""Bounded child-process text/figure extraction for imported local features."""
import base64
import json
from pathlib import Path
import subprocess
import sys


def extract(path, name, kind='case'):
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker'],
            input=json.dumps({'path':str(path), 'name':name, 'kind':kind}).encode(),
            capture_output=True, timeout=12)
        if result.returncode:
            raise ValueError('extract failed')
        data = json.loads(result.stdout)
        if kind == 'case':
            return data['claim'], base64.b64decode(data['figure']) if data['figure'] else None, data['status']
        return data
    except subprocess.TimeoutExpired:
        return ('', None, '提取超时，可人工填写') if kind == 'case' else {'text':'', 'front':'', 'status':'提取超时，原文件已保存'}
    except (OSError, ValueError):
        return ('', None, '提取失败，可人工填写') if kind == 'case' else {'text':'', 'front':'', 'status':'解析失败，原文件已保存'}


def main():
    if sys.platform.startswith('linux'):
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
        resource.setrlimit(resource.RLIMIT_AS, (1536*1024**2, 1536*1024**2))
    job = json.load(sys.stdin)
    path = Path(job['path'])
    if path.stat().st_size > 50*1024**2:
        raise ValueError('file size limit')
    if job['kind'] == 'case':
        import case_reading
        claim, figure, status = case_reading.extract(path, job['name'])
        result = {'claim':claim, 'figure':base64.b64encode(figure).decode() if figure else '', 'status':status}
    else:
        from patent_pdf import _extract_pdf_in_process
        text, front, status = _extract_pdf_in_process(path.read_bytes())
        result = {'text':text, 'front':front, 'status':status}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
