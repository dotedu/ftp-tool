# FileFlow Puller 后端设计契约（M1 冻结，M3 增补统一契约与 options Schema）

本文档冻结后端数据结构、核心执行机制、可靠性机制与 REST/SSE API 契约，供前端直接消费。M3 起三条扩展轴的共享异常/泛型注册表/SSOT 词表统一收敛至 `backend/contracts.py`，前端与后端统一经 `GET /api/capabilities` 消费能力与词表。

## 1. SQLite 数据结构（`backend/db.py`）

数据库启用 WAL、外键与 `busy_timeout=10000`，所有写入通过进程内 `RLock` 串行事务执行。

### 1.1 `connections`

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | TEXT PK | UUID |
| `name` | TEXT UNIQUE NOT NULL | 连接名称（大小写不敏感唯一校验） |
| `protocol` | TEXT NOT NULL | 注册表 `protocol_id`（由 `GET /api/capabilities` 声明） |
| `host` | TEXT NOT NULL | 主机名或 IP |
| `port` | INTEGER NOT NULL | 端口（API 未提供时取对应传输能力声明的 `default_port`） |
| `username` | TEXT NOT NULL | 用户名 |
| `proxy_policy` | TEXT NOT NULL DEFAULT `'auto'` | `auto` / `proxy` / `direct`（SSOT：`PROXY_POLICY_CATALOG`） |
| `host_key_type` | TEXT | TOFU 锁定的主机密钥类型 |
| `host_key_base64` | TEXT | TOFU 锁定的主机公钥 Base64 |
| `host_key_fingerprint` | TEXT | `SHA256:<base64>` 指纹（无 `=` 填充） |
| `options_json` | TEXT NOT NULL DEFAULT `'{}'` | 协议专属参数 JSON（由 `TransportCapability.config_schema` 与 `secret_fields` 驱动；敏感字段为 `enc:v1:` 密文） |
| `timeout_seconds` | INTEGER NOT NULL DEFAULT 30 | 连接/握手超时 |
| `max_concurrent_sessions` | INTEGER NOT NULL DEFAULT 2 | 每连接全局最大并发会话数 |
| `created_at` / `updated_at` | TEXT NOT NULL | UTC ISO8601 |

说明：`auth_type`、`password`、`private_key`、`private_key_path`、`passphrase`、`passive_mode`、`encoding` 旧列仅为历史库兼容保留，启动迁移 `_migrate_credentials()` 会按对应传输能力 `config_schema`/`secret_fields` 将旧列归并入 `options_json`（敏感字段加密为 `enc:v1:`）并清空旧列，新写入只维护 `options_json`。协议专属字段的完整集合以各 `TransportFactory.capability.config_schema` 为准，不在数据库层硬编码。

### 1.2 `jobs`

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | TEXT PK | UUID |
| `name` | TEXT UNIQUE NOT NULL | 任务名（大小写不敏感唯一） |
| `enabled` | INTEGER NOT NULL DEFAULT 1 | 是否启用调度 |
| `run_on_startup` | INTEGER NOT NULL DEFAULT 0 | 是否在进程首次启动时异步触发一次；存量库通过 `PRAGMA table_info(jobs)` 检测后幂等补列，默认 0 |
| `schedule` | TEXT NOT NULL | 5 字段标准 Cron：`minute hour day month day_of_week` |
| `connection_id` | TEXT NOT NULL REFERENCES `connections(id)` ON DELETE RESTRICT | 引用连接 |
| `target_root` | TEXT | 覆盖默认下载根目录；为空时使用 `settings.download_dir`。相对路径解析为 `download_dir / target_root`（禁止 `..` 越界）；绝对路径在容器模式（`FILEFLOW_CONTAINER=1`）必须位于 `settings.allowed_download_roots` 内，否则保存/运行前返回 400 并提示改填相对路径或以 `/download/` 开头 |
| `execution_json` | TEXT NOT NULL | `JobExecutionConfig` JSON |
| `last_run_at` / `last_success_at` / `last_failure_at` | TEXT | UTC ISO8601 |
| `last_status` | TEXT NOT NULL DEFAULT `'idle'` | `idle` / `running` / `success` / `partial` / `failed` / `cancelled` / `paused`（SSOT：`backend/contracts.py::JobLifecycleStatus`） |
| `last_error` | TEXT | 最近错误摘要 |
| `total_downloaded` | INTEGER NOT NULL DEFAULT 0 | 累计下载文件数 |
| `created_at` / `updated_at` | TEXT NOT NULL | UTC ISO8601 |

`JobExecutionConfig`：`mode`（`serial` / `parallel`）、`max_parallel_rules`（1..16；serial 强制为 1）、`retry_count`（默认 3）、`retry_delay_seconds`（默认 3.0）、`timeout_seconds`（默认 60）、`resume_download`（默认 true）、`uid`、`gid`。

### 1.3 `directory_rules`

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | TEXT PK | UUID |
| `job_id` | TEXT NOT NULL REFERENCES `jobs(id)` ON DELETE CASCADE | 所属任务 |
| `sort_order` | INTEGER NOT NULL DEFAULT 0 | 执行顺序 |
| `name` | TEXT NOT NULL | 规则名（同 Job 内唯一） |
| `enabled` | INTEGER NOT NULL DEFAULT 1 | 是否启用 |
| `remote_path` | TEXT NOT NULL | 远端目录（规范化为 `/` 开头） |
| `target_subdir` | TEXT NOT NULL DEFAULT `''` | 本地相对子目录，支持多级（如 `快思聪/firmware/rmc4`）；为空时回退为 `basename(remote_path)` 或 `root`；禁止绝对路径与 `..` 越界 |
| `recursive` | INTEGER NOT NULL DEFAULT 0 | 是否递归子目录 |
| `exclude_dirs_json` | TEXT NOT NULL DEFAULT `'[]'` | 遍历前剪枝目录模式列表 |
| `time_filter_json` | TEXT NOT NULL DEFAULT `'{"mode":"none"}'` | 时间过滤配置 |
| `include_json` / `exclude_json` | TEXT NOT NULL DEFAULT `'[]'` | 文件包含/排除模式 |
| `min_file_size` / `max_file_size` | INTEGER | 字节大小范围 |
| `delete_remote_after_download` | INTEGER NOT NULL DEFAULT 0 | 校验落盘后是否删除远端文件 |
| `last_run_at` / `last_status` / `last_downloaded_count` / `last_error` | | 规则最近运行状态 |
| UNIQUE | `(job_id, name)` | 规则名同 Job 唯一 |

### 1.4 `download_records`（规则级去重状态）

主键：`(job_id, rule_id, remote_host, remote_path, filename, mtime, size, digest)`。

| 列 | 说明 |
| --- | --- |
| `job_id` / `rule_id` / `remote_host` | 去重隔离作用域；`remote_host = f"{host}:{port}"` |
| `remote_path` | 远端文件所在目录（`posixpath.dirname(full_path) or "/"`） |
| `filename` | 文件名 |
| `mtime` | 远端 UTC epoch 秒（整数） |
| `size` | 文件字节数 |
| `digest` | 下载校验后的 SHA-256 十六进制 |
| `local_path` | 本地落盘绝对路径 |
| `downloaded_at` | UTC ISO8601 |

索引：`idx_dedup_meta(job_id, rule_id, remote_host, remote_path, filename)`；`idx_dedup_digest(job_id, rule_id, remote_host, size, digest)`。

### 1.5 `job_runs`

| 列 | 说明 |
| --- | --- |
| `id` | UUID 运行 ID |
| `job_id` / `job_name` | 任务标识 |
| `rule_id` / `rule_name` | 单规则运行时记录，否则 NULL |
| `trigger_type` | `schedule` / `manual_job` / `manual_rule` / `startup` |
| `status` | `running` / `success` / `partial` / `failed` / `cancelled` / `skipped_locked` |
| `started_at` / `finished_at` | UTC ISO8601 |
| `scanned_files` / `downloaded_files` / `downloaded_bytes` / `skipped_files` / `failed_files` / `pruned_dirs` | 统计 |
| `error_message` | 错误摘要 |
| `summary_json` | 规则明细、共享上下文打开 TCP/会话数、并行度、耗时等 |

### 1.6 `run_logs`

`id INTEGER PRIMARY KEY AUTOINCREMENT`、`timestamp`、`level`、`logger`、`job_id`、`job_name`、`rule_id`、`rule_name`、`run_id`、`message`。消息在写入前经过 `secret_registry.redact`，异步落库且保留最近 50,000 行。索引：`idx_run_logs_job`、`idx_run_logs_rule`、`idx_run_logs_run`。

### 1.7 `app_settings`

`key TEXT PRIMARY KEY`、`value TEXT NOT NULL`。已知键：`log_level`、`default_uid`、`default_gid`、`auth_enabled`、`min_free_disk_mb`、`part_retention_days`、`socket_read_timeout_seconds`、`notification_cooldown_minutes`、`network_proxy_config`（JSON；`password` 在启用主密钥时加密）。

### 1.8 `notifiers`

| 列 | 说明 |
| --- | --- |
| `id` | UUID |
| `name` | TEXT UNIQUE NOT NULL |
| `channel_type` | 注册表 `channel_type`（如 `wecom_webhook`） |
| `enabled` | INTEGER NOT NULL DEFAULT 1 |
| `config_json` | 渠道配置 JSON；`capability.secret_fields` 声明的字段在启用主密钥时加密为 `enc:v1:` |
| `proxy_policy` | `auto` / `proxy` / `direct` |
| `created_at` / `updated_at` | UTC ISO8601 |

### 1.9 `notification_states`

主键：`(job_id, event_type)`。

| 列 | 说明 |
| --- | --- |
| `job_id` | 任务 ID |
| `event_type` | 目前为 `job.failed` |
| `last_fingerprint` | 最近发送的错误指纹（错误摘要 SHA-256） |
| `last_sent_at` | 最近发送 UTC ISO8601 |
| `in_failure` | 0/1，是否处于失败状态 |

## 2. 六阶段过滤管道

严格按序执行：

1. **目录枚举**：根据 `recursive` 遍历 `remote_path`；使用 `list_dir` 枚举条目与符号链接解析；同目录访问去重。
2. **`exclude_dirs` 剪枝**：在进入子目录**之前**用 `should_prune_directory(dir_name, rel_path, exclude_dirs)` 判断并剪枝，不枚举被排除的大归档目录。支持 basename、glob、正则 `re:...`、`/.../flags` 与相对子路径。
3. **include / exclude**：匹配文件名或相对路径；支持 glob、正则 `re:...`、`/.../flags`。未命中 include 返回 `NotIncluded`；命中 exclude 返回 `Excluded`。
4. **时间过滤（UTC 归一化）**：
   - 模式：`none`、`since`、`before`、`range(start/end)`、`last`（相对时长如 `30d`、`12h`、`1d12h`，单位 `w/d/h/m/s`）。
   - 输入格式：RFC3339（`Z` / `±HH:MM`）、`YYYY-MM-DD`（`before`/`range.end` 作为上界取当天 23:59:59）、`YYYY-MM-DD HH:mm:ss`（无时区按 `TZ` 解释）。
   - 全部转换为 UTC 后与远端文件 `mtime`（UTC epoch 秒）比较；不通过返回 `Outdated`。
5. **大小过滤**：`min_file_size` / `max_file_size`（字节）；不通过返回 `SizeFiltered`。
6. **规则级去重（`O(1)` 内存快照）**：
   - 规则开始前单次 SQL 预加载 `RuleDedupSnapshot(meta_keys, digest_keys)`，作用域 `(job_id, rule_id, remote_host)`。
   - 命中 `(remote_path, filename, size, mtime)` 返回 `AlreadyDownloaded`。
   - 目标位置已存在且大小相同、SHA-256 命中 `(size, digest)` 返回 `DigestExists`。
   - 通过返回 `WillDownload`。

路径安全（单一真相源 `backend/settings.py::DownloadPathPolicy` + `normalize_target_subdir`，API / DB 保存 / 引擎运行前复用同一校验）：

- `target_root` 为空 → `settings.download_dir`；相对路径 → `download_dir / target_root`（解析结果必须仍在 `download_dir` 内，禁止 `..`）。
- `target_root` 为绝对路径且 `settings.is_container=true`（`FILEFLOW_CONTAINER=1`）→ 必须位于 `settings.allowed_download_roots`（`download_dir` 与逗号分隔环境变量 `ALLOWED_DOWNLOAD_ROOTS` 自动合并去重）之一之内，否则抛 `ValueError`（API 400），错误信息包含改填相对路径或以 `/download/` 开头的修复提示。宿主模式继续允许任意绝对路径。
- 存量 DB 中的非法绝对路径读取不报错，仅在保存或运行（含 `trigger_async_run` / `preview`）前给出清晰 400 错误。
- 最终落盘路径仍由 `resolve_safe_local_destination(target_root, effective_target_subdir, rel_file_path)` 拒绝任何 `..` 段并强制位于 `target_root` 之内。

## 3. 会话共享与全局限流

- **Job 级共享上下文**：`SharedJobConnectionContext` 在每个 Job 执行开始时创建一次，所有规则与下载操作共享；Job 结束 `ctx.close()` 关闭全部会话与共享句柄。
- **能力驱动的通道复用**：传输能力 `supports_channel_multiplex=true` 且实现 `MultiplexableTransport` 时，`SharedJobConnectionContext` 维护单个 `SharedTransportHandle`（SFTP 即一个 SSH `Transport`），多个规则/并发会话通过 `open_session()` 复用同一底层 TCP/SSH 连接。否则每个并发 checkout 创建独立会话。
- **空闲会话池**：每个 Job 上下文保留健康空闲会话，串行多规则复用同一会话；不健康会话在 checkout 时淘汰关闭。
- **全局限流器**：`GlobalConnectionLimiter` 进程级按 `connection_id` 计数，`max_concurrent_sessions` 约束跨 Job、手动单规则、Dry-Run 的总并发会话数；超时等待抛 `RemoteConnectionError`。
- **任务并发模式**：`serial` 固定 1 并发；`parallel` 并发度 = `min(max_parallel_rules, max_concurrent_sessions, enabled_rules_count)`。
- **防重入**：`JobLockRegistry` 每 Job 唯一活跃运行锁；定时触发冲突返回 `skipped_locked` 并告警；手动触发冲突抛 `JobAlreadyRunningError`（API 409）。

## 4. FTPS 代理穿透与 TLS Session 复用

- **控制与数据通道统一经 `DialerRegistry`**：
  - 控制连接：`open_routed_socket(host, port, proxy_cfg, conn_policy, registry)`。
  - 被动数据连接：`PASV`（IPv4）或 `EPSV`（IPv6）后经同一路由决策拨号（`PROXY` 决策强制被动模式并通过代理隧道；`DIRECT` 决策直连）。
- **PASV 私网/不可路由 IP 回退**：若 `PASV` 返回的地址属于私网/回环/链路本地/未指定/组播，而控制连接目标主机不是私网 IP 字面量（公网 IP 或域名），数据连接改用控制连接目标主机 `self.host`，由路由层（含 SOCKS5h/HTTP 代理）解析与转发。`0.0.0.0` 始终回退控制主机。
- **HTTP CONNECT 不吞 Banner**：发送 `CONNECT authority HTTP/1.1` 后逐字节 `recv(1)` 至 `\r\n\r\n` 即停，最多 16 KB，校验状态码 200 后直接返回 socket；上游首先到达的 SSH/FTP Banner 字节保留在内核缓冲区。
- **显式 FTPS**：`AUTH TLS` 包装控制 socket，`PBSZ 0` + `PROT P` 开启数据保护。数据连接经拨号器建立后，`context.wrap_socket(conn, server_hostname=host, session=control_sock.session)` 显式复用控制连接的 TLS Session（TLS Session Resumption），满足严格 FTPS 服务端对数据通道复用会话的要求。
- **路径编码**：FTP/FTPS 客户端使用连接配置 `encoding`（默认 `utf-8`）编解码命令与响应路径，完整支持中文与空格路径（如 `/快思聪 固件/文件 一.puf`）。

## 5. Socket 读超时看门狗与 `.part` 断点续传

### 5.1 流式分块与实时进度

- 所有下载以 `64 KB` 分块流式读取并写入 `.part` 临时文件；每块更新 `ProgressTracker` 快照（`current_file`、`current_rule`、`file_downloaded_bytes`、`file_total_bytes`、`percent`、`speed_bps`、`eta_seconds`、`files_completed`、`files_total`、`downloaded_files`、`downloaded_bytes`），并暴露在 `/api/overview` 的 `active_runs`。
- 文件计数口径：`files_total` 是同一次运行中所有已枚举规则的待处理文件数之和（每条规则以其 `rule_id` 计入一次，重枚举覆盖该规则自身的计划数）；`files_completed` 是本次运行已结束处理的文件数（含跳过、去重命中与失败），始终满足 `0 <= files_completed <= files_total`；串行与 `parallel` 模式一致，不因规则切换或并行设置而覆盖/重复累加。
- 速度 = 当前文件已传输字节增量 / 已耗时；ETA = 剩余字节 / 速度；无有效速度时 `eta_seconds=null`。多规则并行时任务级 `active_runs[].speed_bps` 为各活跃文件实时速率之和（同值暴露为 `total_speed_bps`）。
- 文件状态表（`JobLockRegistry`，按 `(rule_id, remote_path)` 跟踪）：`downloading` 记录全部活跃文件的实时字节/百分比/速率/ETA/起止路径；`queued` 为规则枚举后经 `evaluate_file_pipeline` 去重/过滤后的真实待下载文件（排除 `AlreadyDownloaded` / `Excluded` / `NotIncluded` / `Outdated` / `SizeFiltered`，全局返回前 200 条并附 `queued_total`）；`recent` 为内存有界环形缓冲（最近 100 条 `completed` / `failed` 精简摘要，不记录 `skipped`，不写 SQLite）。每 64 KiB 仅原地更新单个活跃槽位，不深拷贝排队列表。

### 5.2 读超时看门狗

- 连接建立后底层 socket 与 SFTP 通道设置读超时 `socket_read_timeout_seconds`（运行时设置，默认 15 秒）；FTP/FTPS 数据 socket 同样设置该读超时。
- 读取空闲超过阈值时底层抛出 `socket.timeout` / `TimeoutError` / `OSError` 等异常；引擎立即调用 `ctx.invalidate_connection()` 销毁死会话（SFTP 关闭共享 `Transport` 与 socket），下一次尝试重新拨号建连。

### 5.3 `.part` 与 `.part.meta` 断点续传

- 下载前写入 `<filename>.part.meta`：`{"size": <remote_size>, "mtime": <remote_mtime>}`。
- 重试开始时校验：
  - `.part` 与 `.part.meta` 同时存在；
  - `meta.size == entry.size` 且 `meta.mtime == entry.mtime`；
  - `0 < part_size <= entry.size`；
  - 满足时从 `offset = part_size` 续传（SFTP `seek(offset)` / FTP `REST offset`）；
  - 不满足时删除旧 `.part` 并从头下载。
- 第 2 次及以上尝试在续传前调用 `stat_file` 再次校验远端 `(size, mtime)` 与枚举快照一致；不一致则报错并重试（`.part` 与 `.meta` 不匹配时重置）。
- 传输结束后：
  - `.part` 句柄在 `finally` 中 `flush` + `fsync` 后关闭；
  - 校验 `part_size == entry.size`，不符则删除 `.part` / `.part.meta` 并触发重试；
  - 计算 SHA-256 → 执行 `DigestExists` 后置去重 → `os.replace(.part, final)` 原子落盘 → 删除 `.part.meta` → 恢复远端 `mtime` → 可选 `chown` 子树 → 写 `download_records` → 按规则删除远端文件；
  - 重试次数上限 `1 + retry_count`，退避 `retry_delay_seconds * 2^(attempt-1)`（上限 30s），退避期间响应取消事件。

## 6. 运行中任务安全停止状态机

状态：`running -> cancelling -> cancelled` 或 `running -> pausing -> paused`（Job 运行记录 `job_runs.status` 最终为 `cancelled` / `paused`，Job `last_status` 同步）。

- `JobLockRegistry` 为每个活跃 Job 维护 `ActiveJobLockInfo`：
  - `cancel_event: threading.Event`
  - `status: "running" | "cancelling" | "pausing"`
  - `pause_requested: bool`
  - `active_sessions: set[RemoteSession]`
  - `snapshot: dict`（实时进度）
- 取消触发（`POST /api/jobs/{job_id}/cancel` → `SyncEngine.cancel_job`）：
  1. 锁定活跃句柄，将状态置为 `cancelling` 并置位 `cancel_event`；
  2. 复制当前活跃会话集合，在锁外逐一调用 `session.force_abort()`（线程安全关闭 socket 唤醒阻塞 `recv()`）；
  3. API 线程**不释放防重入锁**，立即返回 `{"status": "cancelling"}`；未运行时返回 409。
- 工作线程：
  1. 枚举、逐文件循环、流式分块读取、重试退避均检查 `cancel_event`；
  2. 捕获 `TransferCancelledError` 后，先在 `finally` 中 `flush` 并关闭 `.part` 文件句柄（保留有效 `.part` 与 `.part.meta` 供下次续传，不删除、不重命名）；
  3. 规则状态写为 `cancelled`，运行记录 `job_runs.status = 'cancelled'`，Job `last_status = 'cancelled'`；
  4. 仅在 `execute_job` 最外层 `finally` 中调用 `locks.release(job_id)`，确保此时所有 `.part` 句柄已关闭、落盘逻辑完全退出；
  5. 取消不触发 `job.failed` 通知；已下载的文件仍可能触发单次运行汇总通知。
- 取消后再次触发：锁释放前返回 409 / 调度跳过；锁释放后可立即重新运行并从保留的 `.part` 断点续传。

方案 A 暂停/继续（复用 `.part` 断点续传与安全释锁）：

- `POST /api/jobs/{job_id}/pause` → `SyncEngine.pause_job`：置位 `pause_requested` 与 `cancel_event`、状态置 `pausing`、对所有活跃会话 `force_abort()`；工作线程在 `finally` 中 `flush` + `fsync` 关闭 `.part` 后退出并释放锁；规则与运行终态写 `paused`，Job `last_status='paused'`，`last_error=NULL`，**不触发 `job.failed` 告警**。未运行时返回 409。
- `POST /api/jobs/{job_id}/resume` → `SyncEngine.resume_job`：校验 `target_root` 后以 `trigger_type="resume"` 重新触发任务；去重记录已命中的已下完文件自动跳过，未完成文件从保留的 `.part` 续传。暂停期间定时/手动/启动触发被跳过（`skipped_paused` / 409 `JobPausedError`），必须显式 resume。
- 启动恢复 `recover_interrupted_runs()` 只收敛 `running` 状态，保留 `paused`。

## 7. 磁盘水位预检与孤儿 `.part` 清理

### 7.1 磁盘水位预检

- 公式：`shutil.disk_usage(target_dir).free - remaining_bytes >= min_free_disk_mb * 1024 * 1024`。
- 校验时机：
  1. Job 启动前（`remaining_bytes = 0`）；
  2. 每个文件下载前：`remaining_bytes` = 当前规则已枚举但尚未处理的文件总字节数（含当前文件）。
- 不满足时抛 `InsufficientDiskSpaceError`，Job 立即中止为 `failed`，错误信息含 `Insufficient disk space`，并触发高危通知 `storage.low_disk` 与 `job.failed`。
- 运行时默认值 `min_free_disk_mb = 512`（可由 `PUT /api/system/settings` 覆盖）。

### 7.2 孤儿 `.part` 清理

- 清理时机：应用 lifespan 启动时、`JobSchedulerManager.reload_all_jobs()` 每次同步调度时、每个定时触发执行前。
- 扫描 `download_dir` 下所有 `*.part` 与 `*.part.meta`：
  - 跳过位于当前活跃 Job 目标目录内的文件；
  - 跳过 `jobs.last_status = 'paused'` 任务的目标目录（任务级 `target_root` 及其各规则 `effective_target_subdir` 目录），保护长期暂停断点不被 7 天规则误删；
  - 修改时间早于 `now - part_retention_days * 86400`（默认 7 天）的 `.part` 删除并同时删除同名 `.part.meta`；
  - 无对应 `.part` 且超期的孤儿 `.part.meta` 删除；
  - 保留未超期文件。
- 返回删除条目计数，异常仅告警不影响主流程。

### 7.3 启动恢复与启动即运行

- 启动收口：应用 lifespan 在 `JobSchedulerManager.start()` 之前调用 `Database.recover_interrupted_runs()`，将崩溃残留的 `job_runs.status = 'running'` 置为 `failed`（补齐 `finished_at`），将 `jobs.last_status = 'running'` 置为 `failed`（补齐 `last_failure_at`），`error_message` / `last_error` 统一写为 `Interrupted by service restart`。
- 启动即运行：`JobSchedulerManager.start()` 在 `reload_all_jobs()` 之后显式调用一次性的 `trigger_startup_jobs()`；仅对 `enabled=True` 且 `run_on_startup=True` 的任务调用 `engine.trigger_async_run(job.id, trigger_type="startup")`。后续 `reload_all_jobs()` / `sync_single_job()` 不重复触发；任务已持锁（`JobAlreadyRunningError`）时仅记日志并跳过。
- 时区回退：`TZ` 无法解析时 `get_timezone()` 回退 UTC 并输出包含原 `TZ` 值与 `UTC` 的 warning 日志。
- 启动日志单次输出：`setup_logging()` 在进程内锁下先清理并关闭既有 root / `fileflow` logger handlers 再安装唯一的 stdout + 滚动文件 + SSE/SQLite 三件套；`python -m backend.main` 直接向 `uvicorn.run(app, ...)` 传入 app 对象，避免以导入字符串重复执行 `backend.main` 模块（重复构建 app 与重复初始化）。

## 8. 通知防刷屏聚合与故障冷却状态机

`NotificationDispatcher` 使用独立后台线程与 `queue.Queue` 异步投递，所有异常捕获为告警日志。

### 8.1 事件类型

5 类业务事件统一由 `backend/contracts.py::NotificationEventType` 枚举与 `NOTIFICATION_EVENT_CATALOG` 定义，`engine.py`、`api/connections.py`、`notifiers/dispatcher.py` 与前端 `NotifierSettings.tsx` 一律消费枚举/目录，禁止散落字符串字面量。

| 事件 | 触发条件 | 策略 |
| --- | --- | --- |
| `NotificationEventType.NEW_FILES_SYNCED`（`job.new_files_synced`） | 单次 Job 运行 `downloaded_files > 0` | 运行结束汇总发送 **1 条**，严禁逐文件发送；消息含任务名、命中规则数（有下载的规则数）、新增文件数、总字节数、前 10 个文件名与耗时；`data` 同名字段：`job_name`、`rules_hit`、`new_files`、`total_bytes`、`filenames`（最多 10）、`duration_seconds` |
| `NotificationEventType.JOB_FAILED`（`job.failed`） | Job 最终状态 `failed` | 状态机 `正常 -> 失败` 立即发送；相同 `job_id` + 相同错误指纹在 `notification_cooldown_minutes`（默认 360）内静默抑制；不同指纹或冷却过期立即发送并刷新状态 |
| `NotificationEventType.JOB_RECOVERED`（`job.recovered`） | Job 最终状态 `success` 且处于失败状态 | 发送 1 条恢复通知并清空 `notification_states`；未处于失败状态时静默忽略 |
| `NotificationEventType.HOST_KEY_MISMATCH`（`security.host_key_mismatch`） | TOFU 主机密钥校验失败阻断 | 高危事件，严重级别 `critical`，立即直推 |
| `NotificationEventType.LOW_DISK`（`storage.low_disk`） | 磁盘水位不足中止 | 高危事件，严重级别 `critical`，立即直推 |
| `notifier.test` | 通知渠道测试接口 | 仅发送至指定渠道，不入冷却状态 |

### 8.2 失败冷却状态机

- `notification_states` 持久化 `(job_id, "job.failed")`：`last_fingerprint`、`last_sent_at`、`in_failure`。
- 收到 `job.failed`：
  1. 计算指纹：事件提供或 `SHA-256(message)`；
  2. 若 `in_failure=1` 且 `last_fingerprint` 相同且 `now - last_sent_at < cooldown_minutes * 60`：静默抑制；
  3. 否则投递全部启用渠道，并写入/更新 `last_fingerprint`、`last_sent_at=now`、`in_failure=1`。
- 收到 `job.recovered`：仅当状态 `in_failure=1` 时投递并删除状态行；否则忽略。
- 冷却分钟数读取 `app_settings.notification_cooldown_minutes`，缺省为 360。

### 8.3 渠道投递

- 遍历所有启用的 `notifiers` 行；按 `channel_type` 从 `NotifierRegistry` 解析插件（未知渠道仅告警跳过）。
- 使用插件 `capability.secret_fields` 解密配置 JSON；按 `notifier.proxy_policy` 构建 `NotifierHttpClient`（`httpx` + 经 `DialerRegistry` 的自定义 `httpcore.NetworkBackend`），超时 10s，最多重试 2 次。
- 任一渠道失败只记告警日志，不影响其他渠道、Job 状态与防重入锁释放。

## 9. REST / SSE API 契约

基础路径 `/api`。除 `/api/health` 与 `/api/auth/*` 外，启用认证时需携带 `Authorization: Bearer <token>`、`X-API-Token`、Cookie `ff_token` 或查询参数 `token`。错误响应统一为 `{"detail": "..."}`。所有密码/密钥/令牌/私钥字段响应脱敏为 `••••••••`。

### 9.1 系统与认证

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | `{"status":"ok"}` |
| GET | `/api/auth/status` | `{"auth_enabled": bool, "authenticated": bool, "username": str\|null}` |
| POST | `/api/auth/login` | 请求 `{"username","password","token"?}`；成功返回 `{"ok":true,"token","username"}` 并设置 `ff_token` Cookie；失败 401 |
| POST | `/api/auth/logout` | 清除 Cookie，`{"ok":true}` |
| GET | `/api/capabilities` | SSOT 聚合响应：`{"masked_secret": "••••••••", "dialers": [DialerCapability...], "transports": [TransportCapability...], "notifiers": [NotifierCapability + secret_fields list...], "notification_events": [...], "route_rule_types": [...], "proxy_policies": [...], "route_actions": [...], "log_levels": [...], "time_filter_modes": [...], "credential_encryption_enabled": bool}`；每条能力均含 `adapter_id`、`display_name`、`contract_version`、`secret_fields`、`config_schema` |
| GET | `/api/system/settings` | 见下 |
| PUT | `/api/system/settings` | 更新运行时设置，返回最新 GET 结构 |

`GET /api/system/settings` 字段：
- `log_level`、`timezone`、`default_uid`、`default_gid`、`auth_enabled`、`auth_username`、`using_default_password`
- `min_free_disk_mb`、`part_retention_days`、`socket_read_timeout_seconds`、`notification_cooldown_minutes`
- `credential_encryption_enabled`（只读）
- `paths`: `data_dir`、`db_path`、`download_dir`、`log_file`

`PUT` 可更新：`log_level`、`default_uid`/`clear_default_uid`、`default_gid`/`clear_default_gid`、`auth_enabled`、`min_free_disk_mb`（≥0）、`part_retention_days`（≥0）、`socket_read_timeout_seconds`（≥0.05）、`notification_cooldown_minutes`（≥0）。

### 9.2 总览

`GET /api/overview` 返回：

```json
{
  "stats": {
    "connections_count": 0, "jobs_total": 0, "jobs_enabled": 0,
    "dedup_records_total": 0, "success_runs": 0, "failed_runs": 0,
    "cancelled_runs": 0, "downloaded_files_total": 0, "downloaded_bytes_total": 0
  },
  "active_runs": [
    {
      "job_id": "...", "job_name": "...", "run_id": "...", "trigger_type": "...",
      "rule_id": null, "started_at": "...", "status": "running|cancelling",
      "cancelling": false, "current_file": "a.puf", "current_rule": "rule",
      "file_downloaded_bytes": 0, "file_total_bytes": 0, "percent": 0.0,
      "speed_bps": 0.0, "eta_seconds": null, "files_completed": 0, "files_total": 0,
      "downloaded_files": 0, "downloaded_bytes": 0
    }
  ],
  "active_sessions": {"<connection_id>": 1},
  "active_sessions_total": 1,
  "server_time": {"utc": "...", "local": "...", "timezone": "Asia/Shanghai"},
  "disk_remaining_bytes": 123456789,
  "credential_encryption_enabled": false,
  "jobs": [JobResponse...],
  "recent_runs": [JobRun...]
}
```

### 9.3 连接管理

连接配置统一为“公共连接头 + 标准化 `options` Schema 驱动”：

- `ConnectionPayload` 公共连接头：`name`、`protocol`（必须已注册）、`host`、`port`（可选；省略时 `port=None` 通过校验并由 `TransportCapability.default_port` 解析与范围校验）、`username`、`proxy_policy`、`timeout_seconds`、`max_concurrent_sessions`、可选 `host_key_type`/`host_key_base64`/`host_key_fingerprint`，以及 `options: dict[str, Any]`。
- `options` 内协议专属字段完全由对应 `TransportCapability.config_schema` 与 `secret_fields` 声明：SFTP 为 `auth_type`、`password`、`private_key`、`private_key_path`、`passphrase`；FTP/FTPS 为 `password`、`passive_mode`、`encoding`；未来新协议（如 WebDAV/S3）直接声明并使用自己的 `options`，无需改动 API/数据库/前端。
- 平滑兼容：请求顶层出现旧字段 `auth_type`/`password`/`private_key`/`private_key_path`/`passphrase`/`passive_mode`/`encoding` 时，`ConnectionPayload` 校验器自动将其归并入 `options`；读取旧库行时同样将历史字段归并，前端只读写 `options`。
- 加密与脱敏：`options` 中命中 `TransportCapability.secret_fields` 的字段统一经 `CredentialCipher` 加密为 `enc:v1:`；响应回显统一替换为 `MASKED_SECRET`；编辑提交 `MASKED_SECRET` 或省略字段保留原密文，提交 `""` 清除。
- 前端使用共享 `<GsSchemaFields>` 按 `config_schema` 动态渲染 `options`，支持 `visible_when` 条件显示，零协议名分支。

接口：

- `GET /api/connections` → `ConnectionResponse[]`
- `POST /api/connections`（201）请求 `ConnectionPayload`。
- `PUT /api/connections/{id}`：同 payload；`options` 敏感字段提交 `MASKED_SECRET` 或省略保留原密文，提交 `""` 清除；端点或协议变化自动清除旧主机密钥（除非同时提供新密钥）。
- `DELETE /api/connections/{id}`：被 Job 引用时 400。
- `POST /api/connections/{id}/test`：实测路由/主机密钥/认证/工作目录；首次发现主机密钥自动持久化锁定；返回 `ok`、`error_type`、`message`、`protocol`、`host`、`working_directory`、`entries_in_root`、`route_action`、`route_detail`、`host_key`、`host_key_type`、`host_key_base64`、`host_key_fingerprint`、`host_key_newly_pinned`、`latency_ms`；主机密钥不匹配返回 `ok=false, error_type="host_key_verification_failed"` 并触发 `NotificationEventType.HOST_KEY_MISMATCH`。
- `POST /api/connections/test`：请求 `{"existing_id": str|null, "connection": ConnectionPayload}`，合并已保存密文后测试，不落库。
- `POST /api/connections/{id}/reset-host-key`：清空 TOFU 锁定并返回 `ConnectionResponse`。

`ConnectionResponse` 字段：`id`、`name`、`protocol`、`host`、`port`、`username`、`proxy_policy`、`host_key_pinned`、`host_key_type`、`host_key_fingerprint`、`options`（敏感字段为 `MASKED_SECRET`）、`timeout_seconds`、`max_concurrent_sessions`、`active_sessions`、`referenced_jobs_count`、`created_at`、`updated_at`。

### 9.4 网络与旁路由

- `GET /api/network/proxy` → `NetworkProxyConfigResponse`：`enabled`、`protocol`、`host`、`port`、`username`、`has_password`、`password_masked`、`default_policy`、`rules[]`（每项 `id`、`enabled`、`type`、`pattern`、`action`、`remark`）。默认包含内置局域网/回环 `DIRECT` 规则。
- `PUT /api/network/proxy`：提交 `NetworkProxyConfig`；`protocol` 必须是已注册拨号方案；密码脱敏值保留原密文；返回脱敏响应。
- `POST /api/network/route-test`：请求 `{"target_host","target_port","proxy_policy":"auto|proxy|direct","probe":true,"timeout_seconds":5}`；返回 `ok`、`target`、`action`（`DIRECT`/`PROXY`）、`matched_rule`、`proxy_summary`、`latency_ms`（`probe=false` 时 `null`）、`message`。规则匹配不做本地 DNS 解析；`probe=true` 时经真实拨号器建立并立即关闭 TCP 连接。

### 9.5 通知渠道管理

- `GET /api/notifiers` → `NotifierResponse[]`；`config` 中 `secret_fields` 非空值脱敏为 `••••••••`。
- `POST /api/notifiers`（201）请求 `NotifierPayload`：`name`、`channel_type`（必须已注册）、`enabled`、`config`、`proxy_policy`。
- `PUT /api/notifiers/{id}`：同 payload；敏感字段提交 `••••••••` 或省略保留原密文，`""` 清除。
- `DELETE /api/notifiers/{id}`。
- `POST /api/notifiers/{id}/test`：使用已保存配置发送 `notifier.test` 到指定渠道，返回 `{"ok":bool,"channel_type","event_type","message"}`。
- `POST /api/notifiers/test`：请求 `{"existing_id": str|null, "notifier": NotifierPayload}`，合并已保存密文后测试，不落库。

`NotifierResponse`：`id`、`name`、`channel_type`、`enabled`、`config`、`proxy_policy`、`created_at`、`updated_at`。

### 9.6 任务与目录规则

- `GET /api/jobs` / `GET /api/jobs/{id}` → `JobResponse`（含 `directory_rules[]`、`is_running`、`next_run_at`、`last_*`、`run_on_startup`、`effective_target_root` 等）。
- `POST /api/jobs`（201）/ `PUT /api/jobs/{id}`：请求 `JobPayload`：`name`、`enabled`、`run_on_startup`（默认 false）、`schedule`（5 字段 Cron）、`connection_ref`（ID 或名称）、`target_root`、`execution`、`directory_rules[]`。校验 Cron、时间过滤语法、连接存在、规则名唯一。
- `DELETE /api/jobs/{id}`：运行中 409。
- `POST /api/jobs/{id}/toggle`：请求 `{"enabled": bool}` → `JobResponse`。
- `POST /api/jobs/{id}/run`：异步启动整 Job；返回 `{"run_id","job_id","job_name","rule_id","status":"running"}`；已运行 409。
- `POST /api/jobs/{id}/cancel`：请求取消活跃运行；返回 `{"job_id","job_name","run_id","status":"cancelling"}`；未运行 409；不存在 404。
- `POST /api/jobs/{id}/pause`：请求暂停活跃运行；返回 `{"job_id","job_name","run_id","status":"pausing"}`；未运行 409；不存在 404。终态 `paused`，不触发失败告警。
- `POST /api/jobs/{id}/resume`：以 `trigger_type="resume"` 异步继续暂停任务；返回 `{"run_id","job_id","job_name","rule_id","status":"running"}`；运行中 409；非法 `target_root` 400；不存在 404。
- `POST /api/jobs/{id}/rules/{rule_id}/run`：异步运行单条规则（`rule_id` 支持 ID 或名称）；返回同上。
- `POST /api/jobs/{id}/rules/{rule_id}/preview`：已保存规则 Dry-Run；返回 `RulePreviewResult`：`job_name`、`rule_name`、`remote_path`、`effective_target_dir`、`enumerated_files`、`pruned_dirs`、`will_download_count`、`will_download_bytes`、`skipped_count`、`reason_counts`、`files[]`（`remote_path`、`relative_path`、`filename`、`size`、`mtime_utc`、`mtime_epoch`、`local_target_path`、`action`、`reason`、`detail`）。
- `POST /api/jobs/preview-rule`：草稿规则 Dry-Run；请求 `{"connection_ref","job_id"?,"job_name"?,"target_root"?,"rule": DirectoryRulePayload}`。
- `POST /api/jobs/preview-cron`：请求 `{"schedule":"*/30 * * * *","count":5}` → `{"valid":true,"timezone","next_runs":[{"local","utc"}...]}`；非法表达式返回 `valid=false,error`。
- `DELETE /api/jobs/{id}/rules/{rule_id}/dedup`：重置该规则去重记录，返回 `{"job_id","rule_id","rule_name","cleared_records"}`。

`DirectoryRulePayload`：`id`、`name`、`enabled`、`remote_path`、`target_subdir`、`recursive`、`exclude_dirs[]`、`time_filter{mode,value,start,end}`、`include[]`、`exclude[]`、`min_file_size`、`max_file_size`、`delete_remote_after_download`。

### 9.7 传输快照（`GET /api/transfers`）

只读视图（鉴权同其他 API）：

- `summary`：`active_files`（活跃下载文件数）、`queued_files`（真实待下载队列总数）、`paused_jobs`、`active_jobs`、`total_speed_bps`（全部活跃流速率之和）。
- `downloading[]`：`job_id`、`job_name`、`rule_id`、`rule_name`、`filename`、`remote_path`、`local_path`、`downloaded_bytes`、`total_bytes`、`percent`、`speed_bps`、`eta_seconds`、`started_at`。
- `queued[]` / `queued_total`：经 `evaluate_file_pipeline` 过滤后的真实待下载文件（全局最多返回前 200 条，`queued_total` 为真实总数）。
- `paused[]`：来自 `jobs.last_status = 'paused'` 的任务摘要（`job_id`、`job_name`、`last_status`、`last_run_at`、`target_root`、`effective_target_root`、`rules_count` 等）。
- `recent[]`：最近 100 条已结束文件摘要（仅 `completed` / `failed`，`skipped` 不进入该缓冲；含 `filename`、`remote_path`、`local_path`、`downloaded_bytes`、`total_bytes`、`finished_at`、可选 `error`）。

`/api/overview` 与 `/api/system/settings` 透出 `download_dir`；`/api/overview` 另返回 `allowed_download_roots` 与 `is_container`。

### 9.8 运行记录、日志与 SSE

- `GET /api/runs?job_id=&limit=50` → 运行记录列表，每项含 `summary` 解析对象。
- `GET /api/logs?job_id=&rule_id=&run_id=&level=&search=&limit=250` → 脱敏后的持久化日志（按时间正序）。
- `GET /api/logs/stream?job_id=&rule_id=&run_id=&level=&token=`（SSE，`text/event-stream`）：首帧 `: connected`，事件帧 `data: <JSON>\n\n`，15 秒无事件输出 `: keepalive`；日志内容经 `secret_registry` 脱敏。
- `GET /api/logs/download` → 返回当前滚动日志文件 `agent.log`（`text/plain; charset=utf-8`）；不存在 404。

## 10. 错误与状态语义

- `403/400`：参数校验、未注册协议/渠道/拨号方案、连接被引用、路径越界、Cron/时间表达式非法。
- `404`：连接/任务/规则/通知渠道不存在。
- `409`：任务已运行（重复触发/删除）、任务未运行（取消）。
- `401`：启用认证时缺少或无效凭据。
- 运行状态：`success`（全部规则无失败）、`partial`（存在文件级失败但有其他成功）、`failed`（连接/规则致命错误、主机密钥不匹配、磁盘不足）、`cancelled`（用户安全取消）、`paused`（用户暂停，保留 `.part`，不告警）、`skipped_locked`（调度冲突跳过）、`skipped_paused`（暂停期间调度触发跳过）；状态值统一由 `backend/contracts.py::JobLifecycleStatus` 声明。
- 容器模式 `target_root` 越界：保存/运行前返回 400，提示改填相对路径或以 `/download/` 开头。
