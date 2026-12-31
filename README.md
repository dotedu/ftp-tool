# FileFlow Puller

轻量级 SFTP / FTP / FTPS 多目录规则自动拉取工具，支持 Docker / 群晖 DSM 部署，内置单端口 Web 管理控制台。

## 核心能力

1. **可扩展架构**
   - 三大扩展轴通过窄接口隔离：出站拨号器 `ProxyDialer`、远端传输 `TransportFactory` / `RemoteSession`、通知渠道 `NotifierPlugin`。
   - 所有实现通过结构化能力声明（`CapabilityDeclaration`）与注册表工厂装配，唯一组合根为 `backend/bootstrap.py`。
   - 业务编排层（`engine.py`、`scheduler.py`、`db.py`、`api/*.py`）只依赖契约，不引用具体实现子模块，也不按协议/渠道名称做业务分支。
2. **连接复用与限流**
   - 1 个 Job = 1 个连接配置 + N 条独立 `DirectoryRule`。
   - 同 Job 内多条规则共享连接上下文；支持通道复用的传输（SFTP）共享同一底层会话，配合全局连接会话限流器 `max_concurrent_sessions` 与 Job 级防重入锁。
3. **六阶段过滤管道**
   - `目录枚举 -> exclude_dirs 剪枝 -> include/exclude -> 时间过滤 (UTC) -> 大小过滤 -> 规则级去重`。
   - 支持 `since`、`before`、`range`、`last`（如 `30d` / `12h`）与 RFC3339 / `YYYY-MM-DD` / `YYYY-MM-DD HH:mm:ss`。
   - 跳过原因码：`Outdated`、`Excluded`、`NotIncluded`、`SizeFiltered`、`AlreadyDownloaded`、`DigestExists`。
4. **两阶段去重**
   - 下载前：每条规则单次 SQL 预加载 `(remote_path, filename, size, mtime)` 与 `(size, digest)` 集合，内存 `O(1)` 预检，遍历期间零逐文件 SQLite 查询。
   - 下载后：SHA-256 `DigestExists` 校验，远端 `mtime` 变化但内容一致时跳过重复落盘。
   - 去重状态按 `(job_id, rule_id, remote_host)` 隔离，可按单条规则独立重置。
5. **生产可靠性**
   - 64 KB 流式分块下载，实时进度 / 速率 / ETA 快照。
   - 底层 socket 读超时看门狗（`socket_read_timeout_seconds`，默认 15s）触发断流后自动销毁死连接、重连并校验 `.part` / `.part.meta` 与远端 `(size, mtime)` 后续传。
   - 运行中任务安全停止：`cancel_event` + 活跃会话 `force_abort()`，工作线程关闭 `.part` 句柄并保留断点文件，最外层 `finally` 才释放防重入锁。
   - 落盘前磁盘水位预检（`min_free_disk_mb`，默认 512 MB）与超期孤儿 `.part` / `.part.meta` 自动清理（`part_retention_days`，默认 7 天）。
   - SFTP TOFU 主机密钥锁定：首次连接提取并持久化公钥；后续在发送密码或私钥前严格比对，不匹配立即阻断并触发 `security.host_key_mismatch` 通知；支持连接配置重置主机密钥。
   - 显式 FTPS（`AUTH TLS` + `PROT P`）被动数据连接经拨号器建立并显式复用控制连接 TLS Session。
   - HTTP CONNECT 响应头逐字节读取至 `\r\n\r\n`，不预读吞掉上游 SSH/FTP 首包 Banner；SOCKS5h 远端域名解析 `ATYP=0x03`；PASV 返回私网/不可路由 IP 时回退至控制连接目标主机。
6. **通知引擎（6 渠道零重依赖插件）**
   - `wecom_webhook`（企业微信群机器人 Markdown）
   - `feishu_webhook`（飞书群机器人，可选 HMAC-SHA256 时间戳签名）
   - `dingtalk_webhook`（钉钉群机器人 Markdown，可选 URL `timestamp` + `sign` 加签）
   - `bark`（iOS Bark `POST {server_url}/push`，支持 `device_key` / `group` / `level`）
   - `pushplus`（个人微信直推，`template="markdown"`）
   - `generic_webhook`（通用 JSON POST，自定义 `headers`、可选 `bearer_token` 与 `X-FileFlow-Signature` HMAC 签名头）
   - 防刷屏：新文件入库仅每次 Job 运行汇总 1 条；`job.failed` 同任务同错误指纹在冷却窗口（`notification_cooldown_minutes`，默认 360 分钟）内静默抑制；恢复成功发送 1 条 `job.recovered` 并清空冷却状态；高危事件 `security.host_key_mismatch` / `storage.low_disk` 立即直推。通知在独立后台线程投递，任何异常只记告警日志，不影响任务状态与锁释放。
7. **凭据加密边界（外部环境变量）**
   - 主密钥仅从环境变量 `FILEFLOW_MASTER_KEY` 读取（支持标准 44 字符 Fernet key 或任意长度口令经 PBKDF2-HMAC-SHA256 派生），不在 `/data` 或代码目录生成/持久化任何密钥文件。
   - 配置后，连接密码、私钥、私钥口令、旁路由代理密码、通知渠道敏感字段（由插件 `capability.secret_fields` 声明）均以 `enc:v1:<ciphertext>` 落库；启动时自动迁移历史明文行。
   - 库内存在 `enc:v1:` 记录但未提供或提供了错误的 `FILEFLOW_MASTER_KEY` 时启动显式报错（Fail-Fast）。
   - 未配置时保持明文存储，`/api/system/settings` 与 `/api/overview` 返回 `credential_encryption_enabled: false`。
   - 全部明文敏感值注册至全局 `secret_registry`，stdout、滚动日志文件、SQLite 日志表与 SSE 流零明文泄露。

## Docker 部署（纯拉取 GHCR 镜像，标准 bridge 网络）

统一由 GitHub Actions 构建并发布多架构镜像 `ghcr.io/dotedu/ftp-tool`（`linux/amd64` + `linux/arm64`），部署设备只需拉取预构建镜像，无需在本地构建。默认使用普通 Docker `bridge` 网络并通过 `-p 8080:8080` 暴露 Web 控制台，仅需三处挂载：

1. `/data`：SQLite 数据库（运行历史、规则去重、TOFU 主机密钥、通知冷却状态等）
2. `/download`：下载目标根目录（完整支持中文与空格路径，例如 `/volume2/智能公共资源/快思聪/固件:/download`）
3. `/var/log/fileflow`：滚动日志目录

### 国内免登录高速拉取（CNB 镜像库）

同时提供国内镜像库地址 `docker.cnb.cool/glowos/glowos-ftp:latest`，与 `ghcr.io/dotedu/ftp-tool:latest` 由同一个 GitHub Actions 工作流在同一次多架构构建中推送，均支持 `linux/amd64` 与 `linux/arm64`。公开仓库无需登录即可直接拉取，国内可免代理高速下载；若部署设备误带失效 Token 执行过 `docker login docker.cnb.cool`，会被 CNB 拦截，先执行 `docker logout docker.cnb.cool` 再拉取。将 `docker-compose.yml` 中 `image:` 一行替换为国内地址（文件内已附注释备选行），再执行 `docker compose pull && docker compose up -d`。

主流程仅需一份 `docker-compose.yml`：

```bash
# 编辑 docker-compose.yml 中的 PUID/PGID、登录密码、下载目录映射与可选 FILEFLOW_MASTER_KEY
docker compose pull && docker compose up -d
```

- **群晖 Container Manager**：在 Container Manager 的「项目」中选择「新增」，路径选择存放 `docker-compose.yml` 的目录并导入该文件，随后点击「构建/启动」（项目会直接拉取 GHCR 镜像，无需本地源码构建）。
- **群晖 SSH / 其他 Linux 设备**：将 `docker-compose.yml` 放到任意目录，在该目录执行 `docker compose pull && docker compose up -d`。
- 启动后访问 `http://<主机IP>:8080`。

### 私有 GHCR 镜像拉取

若 GitHub 仓库或 GHCR 包为私有，需要在部署设备上使用仅授予 `read:packages` 权限的 Personal Access Token（PAT，classic token 勾选 `read:packages`）登录 GHCR：

```bash
docker login ghcr.io -u <GitHub用户名>
# 提示输入 Password 时粘贴只读 PAT（不要使用登录密码）
docker compose pull && docker compose up -d
```

若后续由仓库自动发布且包为公开，可直接执行 `docker compose pull && docker compose up -d`，无需登录。

### 接入群晖日志中心（可选）

应用默认输出 3 路日志：`stdout`（群晖 Container Manager 容器日志页）、`/var/log/fileflow/agent.log`（滚动文件）与 SQLite/SSE（Web「运行日志」页）。如需将容器日志同时转发至群晖 DSM「日志中心」：

1. 在 DSM **日志中心 → 日志接收 → 新增**，启用 Syslog 接收（UDP `514`，BSD / `rfc3164` 格式）。
2. 取消 `docker-compose.yml` 中 `logging:` 配置段注释，将 `<SYNOLOGY_IP>` 替换为群晖实际 IP 后重建容器（`docker compose up -d`）。

切换为 Docker `syslog` 驱动后，Container Manager 自带容器日志页不再保留输出，Web「运行日志」页与 `/var/log/fileflow/agent.log` 不受影响。

### 首次发布镜像

1. 在 GitHub 创建仓库并推送代码到 `main` 分支，或推送语义化版本标签（如 `git tag v1.0.0 && git push origin v1.0.0`）。
2. `.github/workflows/docker-publish.yml` 自动触发：`verify` job 先运行前端 lint/构建与后端自动化测试，通过后 `docker` job 在一次多架构构建中推送 `linux/amd64` 与 `linux/arm64` 镜像到 `ghcr.io/dotedu/ftp-tool` 与 `docker.cnb.cool/glowos/glowos-ftp`。
   - 双推开关：GitHub Repository Secret `CNB_TOKEN` 为 CNB 访问令牌，最小权限为 `registry-package` 读写，登录用户名固定为 `cnb`；未配置该 Secret 或 Pull Request 事件时仅构建/推送 GHCR，不影响现有行为。
3. 标签规则：`main` 分支生成 `latest` 与 `sha-*`；`v*` 标签生成 `major.minor.patch`、`major.minor` 与 `latest`；Pull Request 仅执行门禁与构建校验，不推送镜像。
4. 首次发布后，如果 GitHub 仓库为私有，请在 GitHub 的 Package settings 中确认 `ftp-tool` 包已关联该仓库，或按需将包可见性设为 Public。

如需在本地手动构建用于排查：

```bash
docker build -t fileflow-puller:latest .
```

## 环境变量说明

| 变量名 | 默认值（Docker） | 说明 |
| --- | --- | --- |
| `PORT` | `8080` | Web UI 与 API 监听端口 |
| `TZ` | `Asia/Shanghai` | Cron 调度与无时区时间解析使用的本地时区 |
| `PUID` / `DOWNLOAD_UID` | 空 | 下载文件与新建子目录的 `chown` UID（如群晖 `1026`） |
| `PGID` / `DOWNLOAD_GID` | 空 | 下载文件与新建子目录的 `chown` GID（如群晖 `100`） |
| `LOG_LEVEL` | `info` | 日志级别：`debug` / `info` / `warn` / `error`（全程脱敏） |
| `LOG_MAX_BYTES` | `10485760` | 单个 `agent.log` 切分大小（默认 10 MB） |
| `LOG_BACKUP_COUNT` | `5` | 保留滚动历史日志文件数 |
| `DOWNLOAD_DIR` | `/download` | 默认下载目标根目录 |
| `DATA_DIR` | `/data` | 数据库目录 |
| `LOG_DIR` | `/var/log/fileflow` | 日志目录 |
| `MIN_FREE_DISK_MB` | `512` | 磁盘最低保留空间预检阈值（MB） |
| `PART_RETENTION_DAYS` | `7` | 孤儿 `.part` / `.part.meta` 清理保留天数 |
| `SOCKET_READ_TIMEOUT_SECONDS` | `15` | 底层 socket 读空闲超时看门狗（秒） |
| `NOTIFICATION_COOLDOWN_MINUTES` | `360` | 失败通知冷却窗口（分钟） |
| `FILEFLOW_MASTER_KEY` | 空 | 可选凭据加密主密钥（仅环境变量注入，不落盘） |
| `AUTH_ENABLED` | 配置密码或 API Token 时为 `true` | 是否启用 Web 登录认证；内网免认证可设为 `false` |
| `AUTH_USERNAME` | `admin` | Web 控制台登录账号 |
| `AUTH_PASSWORD` | `admin` | Web 控制台登录密码 |
| `AUTH_API_TOKEN` | 空 | 可选静态 Bearer / API Token |

## 本地开发与测试

```bash
# 1. 安装后端依赖
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt

# 2. 构建前端静态资源（M2 对齐 GlowSphere Design System v1.6.2）
cd frontend && pnpm install && pnpm build && cd ..

# 3. 运行全量自动化契约与集成测试
.venv/Scripts/pytest -v

# 4. 启动服务
.venv/Scripts/python -m backend.main
```

架构决策记录见 [`docs/ADR-0001-extensible-adapters.md`](./docs/ADR-0001-extensible-adapters.md)，完整后端设计契约见 [`docs/DESIGN.md`](./docs/DESIGN.md)。
