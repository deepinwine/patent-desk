import datetime as dt
from html import escape
from urllib.parse import urlencode


PERIODS = {'day': '每日记录', 'week': '每周记录'}
EXCEL_FIELDS = (('work_category', '类型'), ('reference_number', '案号'), ('collaborators', '负责人/配合人员'))


def work_date(value):
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError('请选择有效的工作日期') from None


def work_week(selected_date):
    start = selected_date - dt.timedelta(days=selected_date.weekday())
    if start > dt.date.max - dt.timedelta(days=6):
        raise ValueError('请选择能够完整显示一周的日期')
    return start, start + dt.timedelta(days=6)


def week_entries(db, start, end):
    return db.execute('''SELECT * FROM personal_work_entries WHERE work_date BETWEEN ? AND ?
                         ORDER BY CASE period WHEN 'week' THEN 0 ELSE 1 END, work_date, id''',
                      (start.isoformat(), end.isoformat())).fetchall()


def save_entry(db, fields):
    period = fields.get('period')
    if period not in PERIODS:
        raise ValueError('请选择每日记录或每周记录')
    date = work_date(fields.get('work_date', ''))
    start, _ = work_week(date)
    date = start if period == 'week' else date
    title = fields.get('title', '').strip()
    content = fields.get('content', '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not content:
        raise ValueError('请填写工作内容')
    values = (period, date.isoformat(), title, content, *(fields.get(key, '').strip() for key, _ in EXCEL_FIELDS))
    entry_id = fields.get('entry_id')
    if entry_id:
        changed = db.execute('''UPDATE personal_work_entries SET period=?, work_date=?, title=?, content=?,
                                work_category=?, reference_number=?, collaborators=?
                                WHERE id=?''', (*values, int(entry_id)))
        if not changed.rowcount:
            raise ValueError('工作记录不存在')
    else:
        db.execute('''INSERT INTO personal_work_entries(period, work_date, title, content,
                      work_category, reference_number, collaborators) VALUES(?,?,?,?,?,?,?)''', values)
    return start


def weekly_report(start, end, entries):
    lines = ['个人工作周报', f'{start.isoformat()} 至 {end.isoformat()}', '']
    for period, heading in [('week', '本周小结'), ('day', '每日工作')]:
        items = [item for item in entries if item['period'] == period]
        if not items:
            continue
        lines.append(heading)
        for index, item in enumerate(items, 1):
            date = item['work_date'] + ' ' if period == 'day' else ''
            title = item['title'] or PERIODS[period]
            lines.append(f'{index}. {date}{title}')
            lines.extend(f'   {line}' if line else '' for line in item['content'].splitlines())
        lines.append('')
    if not entries:
        lines.append('本周暂无工作记录。')
    return '\n'.join(lines).rstrip() + '\n'


def delete_page(entry, week):
    title = escape(entry['title'] or PERIODS[entry['period']])
    return (f'<section><p>确认删除「{title}」？此操作无法撤销。</p>'
            f'<form action="/personal-work/delete" method="post">'
            f'<input type="hidden" name="entry_id" value="{entry["id"]}">'
            f'<a href="/personal-work?week={week}#work-records">取消</a> '
            '<button class="button-danger">确认删除</button></form></section>')


def history_page(db, year, keyword):
    records = db.execute('SELECT * FROM personal_work_entries ORDER BY work_date DESC, id DESC').fetchall()
    weeks = {}
    years = set()
    search = keyword.strip().casefold()
    for record in records:
        start, end = work_week(work_date(record['work_date']))
        week_year = str(start.year)
        years.add(week_year)
        if year and year != week_year:
            continue
        if search and not any(search in record[field].casefold() for field in ('title', 'content')):
            continue
        weeks.setdefault((start, end), []).append(record)
    options = ['<option value="">全部年份</option>']
    for value in sorted(years, reverse=True):
        options.append(f'<option value="{value}"{" selected" if value == year else ""}>{value}</option>')
    groups = []
    for (start, end), entries in weeks.items():
        links = []
        for record in entries:
            title = escape(record['title'] or PERIODS[record['period']])
            links.append(f'<article class="personal-entry"><h3>{title}</h3><p class="muted">{record["work_date"]}</p>'
                         f'<p class="personal-entry-content">{escape(record["content"])}</p></article>')
        href = '/personal-work?'+urlencode({'week': start.isoformat()})
        groups.append(f'<details class="work-history-week"><summary>{start} 至 {end}（{len(entries)} 条）</summary>'
                      f'<a href="{href}#work-records">打开这一周</a>'+''.join(links)+'</details>')
    return ('<section><a href="/personal-work">返回个人工作</a>'
            '<form class="research-filters" action="/personal-work/history" method="get">'
            '<label>年份<select name="year">'+''.join(options)+'</select></label>'
            f'<label>关键词<input name="q" type="search" value="{escape(keyword)}"></label><button>查找</button></form>'
            +(''.join(groups) or '<p class="muted">没有符合条件的历史记录。</p>')+'</section>')


def work_page(start, end, entries, entry=None, generate=False):
    week = start.isoformat()
    today = dt.date.today()
    entry_date = entry['work_date'] if entry else (today if start <= today <= end else start).isoformat()
    period = entry['period'] if entry else 'day'
    title = escape(entry['title']) if entry else ''
    content = escape(entry['content']) if entry else ''
    options = ''.join(f'<option value="{key}"{" selected" if key == period else ""}>{label}</option>'
                      for key, label in PERIODS.items())
    route = '/personal-work?'+urlencode({'week': week})
    edit_controls = ''
    if entry:
        edit_controls = f'<input type="hidden" name="entry_id" value="{entry["id"]}"><a href="{route}">取消编辑</a>'
    heading = '编辑工作记录' if entry else '记录工作'
    excel_fields = ''.join(f'<label>{label}<input name="{key}" value="{escape(entry[key]) if entry else ""}"></label>'
                           for key, label in EXCEL_FIELDS)
    rows = []
    for item in entries:
        display_date = f'{week} 至 {end.isoformat()}' if item['period'] == 'week' else item['work_date']
        edit_url = escape(route+'&'+urlencode({'edit': item['id']}))
        delete_url = escape('/personal-work/delete?'+urlencode({'week': week, 'entry_id': item['id']}))
        rows.append(f'<article class="personal-entry"><div class="personal-entry-heading">'
                    f'<h3>{escape(item["title"] or PERIODS[item["period"]])}</h3><div class="personal-entry-actions">'
                    f'<a href="{edit_url}#work-entry">编辑</a><a class="overdue" href="{delete_url}">删除</a></div></div>'
                    f'<p class="muted">{display_date} · {PERIODS[item["period"]]}</p>'
                    f'<p class="personal-entry-content">{escape(item["content"])}</p></article>')
    records = ''.join(rows) or '<p class="muted">这一周还没有工作记录。</p>'
    report = ''
    if generate:
        text = escape(weekly_report(start, end, entries))
        report = (f'<label>周报正文<textarea class="personal-report-text" readonly rows="12">\n{text}</textarea></label>'
                  '<div class="personal-form-actions"><button type="button" id="copy-work-report" hidden>复制周报</button>'
                  f'<a class="button button-secondary" href="/personal-work/report?week={week}&amp;format=xlsx">下载模板版（Excel）</a>'
                  f'<a class="button button-secondary" href="/personal-work/report?week={week}">下载纯文本（TXT）</a>'
                  '<span id="report-copy-status" class="muted" role="status"></span></div>'
                  '''<script>
 const copyReport = document.getElementById('copy-work-report');
 copyReport.hidden = false;
 copyReport.addEventListener('click', async () => {
     const report = document.querySelector('.personal-report-text');
     const status = document.getElementById('report-copy-status');
     try {
         await navigator.clipboard.writeText(report.value);
         status.textContent = '已复制周报';
     } catch {
         report.focus();
         report.select();
         status.textContent = '正文已选中，可按 Ctrl+C 复制。';
     }
 });
 </script>''')
    return f'''<div class="project-toolbar"><a class="button button-secondary" href="/personal-work/history">历史记录</a></div>
    <div class="personal-work-grid">
    <section id="work-entry"><h2>{heading}</h2><form class="personal-entry-form" action="/personal-work/save" method="post">
       <div class="personal-form-fields">
          <label>记录周期<select name="period">{options}</select></label>
          <label>工作日期<input type="date" name="work_date" value="{entry_date}" required></label>
       </div>
       <label>标题（选填）<input type="text" name="title" value="{title}"></label>
       <label>工作内容<textarea name="content" rows="7" required>\n{content}</textarea></label>
       <details class="personal-excel-fields"><summary>Excel 周报栏目（选填）</summary>{excel_fields}</details>
       <div class="personal-form-actions"><button>保存工作记录</button>{edit_controls}</div>
    </form></section>
    <section><h2>生成周报</h2>
       <p class="muted">选所需周内的任意一天。每周按周一至周日汇总。</p>
       <form class="personal-week-form" action="/personal-work" method="get">
          <label>选定日期<input type="date" name="week" value="{week}" required></label>
          <button>查看该周</button>
          <button name="report" value="1">生成周报</button>
       </form>
       <p>本周范围：<strong>{week} 至 {end.isoformat()}</strong></p>{report}
    </section></div>
    <section id="work-records"><h2>本周工作记录</h2>{records}</section>'''
