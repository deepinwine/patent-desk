# 专利工作台服务器版部署说明

## 一、已实现的权限

| 角色 | 在线阅读 | 编辑 | 附件下载、案件导出 | 账号与系统备份 |
|---|---|---|---|---|
| 系统管理员 | 全部案件 | 全部案件 | 全部案件 | 允许 |
| 业务主管 | 全部案件 | 全部案件 | 全部案件 | 禁止 |
| 经办人 | 全部案件 | 本人负责的案件 | 本人负责的案件 | 禁止 |
| 只读人员 | 全部案件 | 禁止 | 禁止 | 禁止 |

负责人关联账号的固定标识，不依赖「处理人」文本。管理员或主管在案件详情顶部选择并分配负责人，原负责人立即失去编辑和下载权限。经办人新建立案、创建 OA 专用案件后自动成为负责人。只读账号不能担任负责人。主管目前管理全库，尚未增加部门组织范围。

批量操作检查全部目标，混入无权案件时整体拒绝。经办人的「导出本人案件」自动排除其他人的案件。完整备份包含全库和账号，因此只对系统管理员开放。

个人项目和个人工作记录保存在独立的账号目录，仅本人可见。管理员的系统全量备份包含这些数据，备份文件应由管理员妥善保存。

案件保存检查版本。页面打开后若案件被他人修改或重新分配，旧页面提交返回冲突提示，用户应刷新核对后再保存。操作审计记录操作人、UTC 时间、操作入口和涉及的对象，不保存密码或附件原文。

## 二、运行方式

### 本地验证（macOS / Linux，Python 3.13）

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r requirements-lock.txt
.venv/bin/gunicorn --config gunicorn.conf.py wsgi:application
```

访问 `http://127.0.0.1:8000`。默认使用 `server-data/`，首次设置码位于 `server-data/.accounts/首次设置码.txt`。首次设置账户为系统管理员，登录后进入「账号管理」创建其他账号。没有默认密码，不开放公开注册。

本地浏览器使用 HTTP，生产环境必须启用 HTTPS。此入口替代原来的 `python app.py` 和 Windows 启动脚本；原脚本仍运行旧版独立台账，不具备协作权限，不能用于服务器。

不安装 LibreOffice 时，PDF、图片、文本可以预览，Office 文件预览会返回提示，不会回退提供原文件下载。

### Linux 服务器部署（推荐 Docker Compose）

准备一台有持久磁盘的 Linux 服务器、Docker Engine、Compose v2 和解析到服务器的域名。预览 Office 时可从 2 核 CPU、4 GB 内存起步，按实际文件大小和人数调整。服务器开放 80、443 端口；不对公网开放应用的 8000 端口。

```bash
git clone git@github.com:deepinwine/patent-desk.git
cd patent-desk
cp .env.example .env
python3 -c "import secrets; print(secrets.token_hex(32))"
```

编辑 `.env`：将 `DOMAIN` 改为实际域名（不含协议、端口或路径），将 `PATENT_DESK_SECRET` 改为刚生成的随机值。该文件已从 Git 和 Docker 构建上下文排除。

```bash
docker compose config --quiet
docker compose up -d --build
docker compose exec app cat /data/.accounts/首次设置码.txt
docker compose logs --tail=100 app proxy backup
```

若本机 Compose 以独立命令安装，将 `docker compose` 换为 `docker-compose`。Caddy 在域名可达、80/443 正常开放时自动申请 HTTPS 证书。访问 `https://你的域名` 完成首次管理员设置，然后创建经办人账号。

构建时若 Debian 或 PyPI 官方源过慢，可先换镜像源手动构建镜像再启动。不带参数时仍使用官方源。

```bash
docker build --build-arg APT_MIRROR=mirrors.aliyun.com \
    --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
    -t patent-desk-server:local .
docker compose up -d --no-build
```

应用容器使用非 root 用户。代码、数据库、附件、证书和备份分别管理；重建镜像不会清空数据卷。**不要使用 `docker compose down -v`，该命令会删除数据卷。**

### 复用已有的反向代理（不启动随附的 Caddy）

机器上已有 Caddy、Nginx 等负责 HTTPS，或 80/443 端口不可用（例如家宽线路）时，不启动随附的 `proxy` 服务，由已有代理把请求转发给应用。仓库里的 `compose.behind-proxy.yaml` 用于这种场景：应用只发布到本机回环地址，数据放在指定目录而不是命名卷。

```bash
sudo mkdir -p /srv/patent-desk/data /srv/patent-desk/backups
sudo chown -R 10001:10001 /srv/patent-desk
```

在 `.env` 中追加（`DOMAIN` 和 `PATENT_DESK_SECRET` 仍然必须设置）：

```dotenv
COMPOSE_FILE=compose.yaml:compose.behind-proxy.yaml
PATENT_DESK_PORT=8766
PATENT_DESK_DATA_DIR=/srv/patent-desk/data
PATENT_DESK_BACKUP_DIR=/srv/patent-desk/backups
```

之后照常执行 `docker compose config --quiet` 和 `docker compose up -d`。两个目录必须事先建好并归容器用户（uid 10001）所有，否则应用无法写入；宿主机上的普通账号因此不能直接读取其中的文件，需要时用 `sudo` 或 `docker compose cp`。已有代理把请求转发到 `127.0.0.1:8766`，保留原始 `Host` 头并传入 `X-Forwarded-For`、`X-Forwarded-Proto`，请求体上限设为 50MB。**不要把这个端口直接暴露到公网**：此模式下应用信任一跳 `X-Forwarded-*` 请求头。

## 三、存储与部署约束

```text
/data/
  .accounts/accounts.sqlite3       账号、角色、状态、会话和登录限速
  shared/patents.sqlite3           共享案件、OA、负责人、版本和审计
  shared/uploads/                 案件附件原文件
  personal/<账号标识>/             私有工作、项目及附件
```

本轮保留 SQLite，运行一个 Gunicorn worker。数据库须放在服务器本地持久磁盘，不要挂载为 NFS、SMB 或同步网盘，也不要把此版本横向扩展为多个应用容器。线程和文件锁用于协调修改、负责人分配和备份。需要高并发、多实例或组织分级时，再安排 PostgreSQL 和相应权限范围迁移。

旧版本 `data/patents.sqlite3` 和旧独立账号不会自动合并。程序检测到旧台账会拒绝启动，防止把旧隐私数据意外变成全员可读。当前提供的原 `data/` 和 `backups/` 已按用户要求清空。

## 四、配置

| 环境变量 | 含义 |
|---|---|
| `PATENT_DESK_DATA` | 服务器数据目录，默认 `server-data/` |
| `PATENT_DESK_SECRET` | 会话签名密钥，生产环境至少 32 字符；必须随机生成 |
| `PATENT_DESK_PRODUCTION=1` | 强制密钥检查、启用 Secure Cookie |
| `PATENT_DESK_HOSTS` | 逗号分隔的可信主机名；必须含部署域名 |
| `PATENT_DESK_TRUST_PROXY=1` | 信任一层代理提供的客户端 IP 和 HTTPS 协议，仅可用于私有代理网络 |
| `PATENT_DESK_BIND` | Gunicorn 监听地址，默认 `127.0.0.1:8000` |
| `PATENT_DESK_PREVIEW_FONT` | 可选的中文字体路径 |
| `PATENT_DESK_PREVIEW_MEMORY_MB` | 单次预览转换子进程的地址空间上限（MiB），默认 1536；LibreOffice 需要更多地址空间时调大 |
| `PATENT_DESK_BACKUPS` | 自动备份目录，容器内为 `/backups` |
| `PATENT_DESK_BACKUP_KEEP` | 自动保留最近备份数，默认 14 |

生产环境仅通过随附 Caddy 入口访问。不要将开启代理信任的应用端口直接暴露到公网，否则客户端可能伪造代理头。无访问权限、无负责人、未知修改入口均默认拒绝。

登录失败按账号和来源 IP 限制，15 分钟窗口内达到 10 次后暂时拒绝。管理员修改账号角色、停用账号或重设密码后，已有会话失效；系统始终保留至少一名启用的管理员。

用户也可在顶栏「修改密码」自行修改，需验证当前密码；当前密码输错计入同一限流。修改后该账号在其他设备上的会话失效，当前浏览器保持登录，并记入操作审计。

## 五、在线预览

支持 PDF、PNG/JPEG 等常见图片、UTF-8/GB18030 文本。部署镜像含 LibreOffice，可将 Word、Excel、PowerPoint 及部分 OpenDocument 文件转换后预览。文件在独立子进程和临时目录中处理，限制转换时间、页数和图像尺寸；不支持、加密或损坏文件拒绝预览。

浏览器收到带当前账号水印的分页 PNG，不会收到原始 PDF 或 Office 文件。源文件不会放到静态目录。在线阅读仍无法阻止截图、保存渲染图片或人工抄录，不属于 DRM。转换后的版式可能与原始 Office 软件存在差异。

转换子进程默认把地址空间上限设为 1536 MiB。若 Office 文件一律提示无法预览，而手动执行 `soffice --headless --convert-to pdf` 能成功，通常是本机 LibreOffice 需要的地址空间超过该值（实测官方 26.8 构建转换很小的文档也超过 6 GiB），可调大 `PATENT_DESK_PREVIEW_MEMORY_MB`（例如 16384）。该值只限制虚拟地址空间，不等于实际内存占用；转换时间、页数和图像尺寸的限制不变。

## 六、备份与恢复

Compose 的 `backup` 服务启动后立即备份一次，之后每 24 小时保存一次，默认保留最近 14 份。失败写入容器日志。备份与业务数据在同一服务器上，仍需定期将备份复制到其他设备或对象存储；GitHub 仓库仅备份代码，不备份业务数据。

手动备份：

```bash
docker compose exec backup python backup.py backup /backups/manual-20261203.zip --data /data
docker compose cp backup:/backups/manual-20261203.zip ./manual-20261203.zip
```

也可由管理员从网页「完整备份」下载。备份包含一致性数据库快照、账号、角色、所有个人工作和案件附件，并附 SHA-256 清单。CLI 不覆盖已有同名备份。

恢复必须停止应用及自动备份服务。先把备份放到服务器，在新的空目录恢复验证：

```bash
docker compose stop app backup
python3.13 -m venv .venv
.venv/bin/pip install -r requirements-lock.txt
.venv/bin/python backup.py restore manual-20261203.zip --data ./restored-data
```

恢复工具拒绝覆盖已有数据，拒绝路径越界、重复文件、符号链接及清单不一致的备份，并检查数据库完整性。确认恢复目录后，可将其作为新的数据挂载目录，或在离线状态将其内容复制到新的命名数据卷（容器 UID 为 10001）。保留旧卷，确认账户登录、案件、附件都可用后再处理旧卷。生产环境原 `.env` 中的随机密钥、域名配置需要另行保留；恢复会清除旧会话，所有用户重新登录。

## 七、验证

```bash
.venv/bin/python -m unittest -v test_app.py test_team.py test_runtime.py
.venv/bin/python -m pip check
```

测试仅使用临时数据库，不写入正式业务目录。覆盖共享阅读、仅本人编辑、直接接口越权、关联 ID 伪造、混合批量拒绝、附件预览、角色管理、禁用账号、私有工作隔离、版本冲突、备份恢复，以及真实 Gunicorn 进程下的登录和 HTTPS 代理配置。

代码仓库的 CI 还会在 Linux 安装 LibreOffice 后验证 Office 预览，并验证 Compose 配置。部署前应在目标服务器检查：域名证书、备份日志、磁盘持久化、中文 Office 预览、实际用户操作。
