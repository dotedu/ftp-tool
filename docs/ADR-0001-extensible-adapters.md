# ADR-0001：可扩展适配器架构（窄接口、能力自声明、注册表工厂与唯一组合根）

- 状态：已接受并冻结（M1，M3 增补统一契约基座与 SSOT 词表）
- 日期：2026-12-31
- 适用范围：`backend/contracts.py`、`backend/dialers/`、`backend/transports/`、`backend/notifiers/`、`backend/bootstrap.py`、`backend/models.py`、`backend/db.py` 及全部业务编排层与前端能力消费层

## 1. 背景与目标

FileFlow Puller 存在三条明确且独立演化的扩展轴：

1. **出站拨号方式**：直连、SOCKS5/SOCKS5h、HTTP CONNECT，以及未来新增的代理协议。
2. **远端传输协议**：SFTP、FTP、显式 FTPS，以及未来新增的存储协议。
3. **通知推送渠道**：企业微信、飞书、钉钉、Bark、PushPlus、通用 Webhook，以及未来新增的渠道。

若业务层（执行引擎、调度器、持久化层、REST API）直接引用具体实现或按协议/渠道名称写分支，则新增一个实现会扩散修改面，并导致能力声明与实现漂移。本 ADR 冻结三条扩展轴的接口边界、装配规则与契约测试门禁。

## 2. 决策

### 2.1 窄接口隔离

每个扩展轴只暴露完成业务所需的最小操作集合，具体协议细节封装在独立实现文件中。

#### 2.1.1 出站拨号器 `backend/dialers/`

- 核心窄接口 `ProxyDialer`（`base.py`）：
  - 属性 `capability: DialerCapability`
  - 方法 `open_socket(target_host, target_port, proxy_cfg, timeout) -> socket.socket`
- 同源结构化能力声明 `DialerCapability`：
  - `scheme`：唯一拨号方案标识（注册表键），并通过标准属性 `adapter_id` 暴露
  - `display_name`：规范中文名称（如 `直连`、`SOCKS5h`、`HTTP CONNECT`）
  - `contract_version`：契约版本（`"1.0"`）
  - `is_proxy`：是否为代理拨号器；直连拨号器唯一且 `is_proxy=False`
  - `default_port`：常见默认端口（直连为 `None`，代理为 `1080`/`7890` 等）
  - `supports_remote_dns`：是否支持远端域名解析
  - `supports_auth`：是否支持代理认证
  - `secret_fields`：需要加密落库与响应脱敏的字段元组（唯一来源）
  - `config_schema`：代理配置 JSON Schema，字段 `title` 统一为不超过 8 字的中文名词，可携带 `unit`、`multiline`、`secret`、`enum_labels`
- 具体实现分文件隔离：
  - `direct.py`：`direct`，普通 TCP 直连。
  - `socks5.py`：`socks5h`（远端域名解析 `ATYP=0x03`，本地不做 DNS）与 `socks5`（本地解析后发送地址）。
  - `http_connect.py`：`http`，发送 `CONNECT` 后**逐字节读取**响应头直到 `\r\n\r\n` 即停，严禁缓冲预读吞掉上游 SSH/FTP 首包 Banner。
- `DialerRegistry`：继承统一泛型注册表 `backend/contracts.py::AdapterRegistry`，以 `capability.adapter_id`（即 `scheme`）为键注册与查找，无任何 `if/switch` 具体类型分支；重复注册或缺失查找直接抛唯一 `RegistryError`（Fail-Fast）。`get_direct()` 按 `not capability.is_proxy` 查找唯一直连拨号器，未注册或注册超过一个时抛 `RegistryError`。
- 路由与门面 `router.py`（`backend/network_proxy.py` 仅为兼容门面）：
  - 单连接 `proxy_policy`：`auto` / `proxy` / `direct`（SSOT：`contracts.PROXY_POLICY_CATALOG`）。
  - 有序分流规则由表驱动注册表 `ROUTE_MATCHERS: dict[str, RouteMatcherSpec]` 声明（`ip_cidr`、`domain_suffix`、`domain_glob`、`domain_keyword`、`exact`），`_rule_matches_host` 直接查表调用 `matcher(host, pattern)`，消除 `if/elif` 硬编码链；`route_rule_types()` 导出规则词表供 `GET /api/capabilities` 消费。
  - 匹配域名规则时严禁本地 DNS 解析，避免 DNS 污染；只有 IP 字面量才会参与 `ip_cidr` 匹配。
  - 内置回环与局域网网段默认 `DIRECT` 规则（`127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`.local`）。
  - 实际拨号统一经注册表解析：`DIRECT` 调用 `registry.get_direct()`，`PROXY` 调用 `registry.get(proxy_cfg.protocol)`，彻底移除 `"direct"` 字符串字面量。

#### 2.1.2 远端传输协议 `backend/transports/`

- 核心窄接口 `RemoteSession`（`base.py`）：
  - `list_dir(remote_dir) -> list[RemoteEntry]`
  - `stat_file(remote_path) -> RemoteEntry`
  - `open_reader(remote_path, offset=0)`：返回可作上下文管理器的二进制流
  - `delete_file(remote_path)`
  - `force_abort()`：线程安全强制关闭底层 socket / 通道以唤醒阻塞读取
  - `close()`
- `TransportFactory` 与结构化能力声明 `TransportCapability`：
  - `protocol_id`（注册表键，并作为标准 `adapter_id` 暴露）、`display_name`（规范中文名称）、`contract_version`、`default_port`
  - `supports_host_key_pinning`、`supports_channel_multiplex`
  - `supports_resume_offset`、`supports_private_key`
  - `secret_fields`：该协议专属选项中的敏感字段名（唯一来源，驱动 `CredentialCipher` 加密、启动迁移与 API 脱敏）
  - `config_schema`：协议专属参数 JSON Schema，中文标题、可携带 `visible_when` 条件显示声明与 `secret`/`unit`/`multiline`/`enum_labels` 元数据
- `TransportConnectContext.options`：连接配置中协议专属参数的统一载体；业务上下文通过 `transport_option(ctx, key, default)` 读取，支持从 `options` 回退读取旧顶层字段以保持迁移平滑。
- `Connection.options` Schema 驱动机制：`ConnectionPayload` 与 `ConnectionResponse` 以公共连接头（`name`、`protocol`、`host`、`port`、`username`、`proxy_policy`、`timeout_seconds`、`max_concurrent_sessions`、`host_key_*`）加 `options: dict[str, Any]` 统一表达所有协议；SFTP 的 `auth_type`/`password`/`private_key`/`private_key_path`/`passphrase`、FTP/FTPS 的 `password`/`passive_mode`/`encoding` 及未来任意新协议的专属参数均由各 `TransportFactory.capability.config_schema` 与 `secret_fields` 声明，严禁在 API、数据库或前端硬编码协议专属字段。`port` 省略时由 `TransportCapability.default_port` 解析并校验，避免 `port=None` 崩溃。
- 可选能力协议（`@runtime_checkable Protocol`）：
  - `HostKeyPinningTransport`：`verify_host_key(conn_row, presented_key_type, presented_key_base64, presented_fingerprint) -> DiscoveredHostKey`。声明 `supports_host_key_pinning=true` 的工厂必须同时实现该协议。
  - `MultiplexableTransport`：`open_shared_handle(ctx) -> SharedTransportHandle`。声明 `supports_channel_multiplex=true` 的工厂必须同时实现该协议。
- `TransportRegistry`：按 `capability.protocol_id` 注册与查找，重复或缺失抛 `RegistryError`。
- `SharedJobConnectionContext`：
  - 同一 Job 内所有规则共享该上下文。
  - **只查询** `capability.supports_channel_multiplex` 与 `isinstance(factory, MultiplexableTransport)` / `isinstance(factory, HostKeyPinningTransport)` 决定通道复用与 TOFU 公钥锁定；严禁出现 `if protocol == "sftp"` 等按名称分支。
  - 结合 `GlobalConnectionLimiter` 执行跨 Job / 手动单规则 / Dry-Run 的每连接全局会话限流（`max_concurrent_sessions`）。
- 具体实现分文件隔离：
  - `sftp.py`：Paramiko `Transport(sock)`，socket 经 `DialerRegistry` 路由。发送密码或私钥前执行 SQLite TOFU 公钥比对：未锁定时首次提取并返回 `DiscoveredHostKey` 持久化锁定；已锁定但不匹配立即关闭连接并抛 `HostKeyVerificationError`，绝不发送凭据。底层 socket 与 SFTP 通道设置 `socket_read_timeout_seconds` 读空闲超时；`force_abort()` 线程安全关闭 `SFTPClient`、`Transport` 与底层 `socket`。
  - `ftp.py`：控制连接与 `EPSV`/`PASV` 被动数据连接全部经由 `DialerRegistry` 建立；`PASV` 返回私网/不可路由 IP 而控制目标为公网或域名时自动回退至控制连接目标主机；支持 `REST <offset>` 断点续传与 UTF-8/自定义编码路径（兼容中文与空格路径）；`force_abort()` 关闭控制 socket 与当前数据 socket。
  - `ftps.py`：显式 TLS（`AUTH TLS` + `PROT P`），被动数据连接经 `DialerRegistry` 拨号后包装 TLS，并显式复用控制连接 `sock.session`（TLS Session Resumption），解决严格 FTPS 服务端数据通道握手拒绝问题。

#### 2.1.3 通知推送渠道 `backend/notifiers/`

- 核心类型 `NotificationEvent`：`event_type`、`severity`、`title`、`message`、`timestamp`、`job_id`、`job_name`、`rule_id`、`rule_name`、`fingerprint`、`data`。
- 结构化能力声明 `NotifierCapability`：
  - `channel_type`（注册表键，并作为标准 `adapter_id` 暴露）、`display_name`（规范中文名称）、`contract_version`
  - `supports_signing`、`supports_severity_level`
  - `secret_fields`：该渠道需要加密落库与响应脱敏的配置字段名（唯一来源，业务层与数据库层不得硬编码字段名）
  - `config_schema`（中文标题与标准元数据）
- 窄接口 `NotifierPlugin`：`send(event, config, *, http) -> None`。出站 HTTP 统一由 `NotifierHttpClient` 完成：基于 `httpx` + 自定义 `httpcore.NetworkBackend`，按渠道 `proxy_policy: auto | direct | proxy` 经 `DialerRegistry` 走直连或代理隧道，单次超时 10s，最多重试 2 次（共 3 次尝试）。
- `NotifierRegistry`：继承 `AdapterRegistry`，按 `capability.adapter_id`（即 `channel_type`）注册与查找，重复或缺失抛唯一 `RegistryError`。
- 6 个零重依赖具体插件分文件实现：
  1. `wecom.py`：`wecom_webhook`，企业微信群机器人 Markdown 消息。
  2. `feishu.py`：`feishu_webhook`，飞书群机器人 + 可选 `secret` HMAC-SHA256 时间戳签名（`sign = base64(HMAC_SHA256(key="timestamp\nsecret", msg=""))`）。
  3. `dingtalk.py`：`dingtalk_webhook`，钉钉群机器人 Markdown + 可选 URL `timestamp` & `sign` HMAC-SHA256 加签（毫秒时间戳，key=`secret`，msg=`timestamp\nsecret`，URL-safe Base64）。
  4. `bark.py`：`bark`，`POST {server_url}/push`，支持 `device_key`、`group`、`level`。
  5. `pushplus.py`：`pushplus`，`POST https://www.pushplus.plus/send`，`template="markdown"`（可通过可选配置 `endpoint` 覆盖以用于测试/私有端点）。
  6. `generic_webhook.py`：`generic_webhook`，通用标准 JSON POST，支持自定义 `headers`、可选 `bearer_token` 与 `hmac_secret` 签名头 `X-FileFlow-Signature`（HMAC-SHA256 十六进制）。
- `dispatcher.py`（`NotificationDispatcher`）：独立后台线程 + 队列投递；单次运行新文件汇总、失败指纹冷却抑制、恢复通知、高危直推；任何投递异常只记告警日志，绝不影响同步任务状态与防重入锁释放。详细状态机见 `docs/DESIGN.md`。

### 2.2 统一契约基座与 SSOT 词表（`backend/contracts.py`）

- **唯一异常**：`RegistryError` 在 `backend/contracts.py` 定义，三条扩展轴的 `base.py` 统一导入并重新导出，消除重复异常类。
- **统一泛型注册表**：`AdapterRegistry[TCap, TAdapter]` 封装 `register`、`get`、`has`、`ids`、`capabilities`、`secret_fields_for`，冲突或缺失统一抛 `RegistryError`；`DialerRegistry`、`TransportRegistry`、`NotifierRegistry` 均基于它实现，不再重复样板逻辑。
- **统一能力声明协议**：`DialerCapability`、`TransportCapability`、`NotifierCapability` 均具备 `adapter_id`、`display_name`、`contract_version`、`secret_fields`、`config_schema`；`config_schema.properties[*].title` 统一为不超过 8 字的中文名词，可附带 `unit`、`multiline`、`secret`、`enum_labels`、`visible_when`。
- **单一真相源（SSOT）目录**：
  - `MASKED_SECRET = "••••••••"`：后端 `models`/`db`/`api` 与前端均从 `/api/capabilities.masked_secret` 获取，禁止本地硬编码。
  - `NotificationEventType` 枚举（`job.new_files_synced`、`job.failed`、`job.recovered`、`security.host_key_mismatch`、`storage.low_disk`）与 `NOTIFICATION_EVENT_CATALOG`：引擎、API、通知调度器与前端统一消费，禁止散落事件字符串字面量。
  - `PROXY_POLICY_CATALOG`、`ROUTE_ACTION_CATALOG`、`LOG_LEVEL_CATALOG`、`TIME_FILTER_MODE_CATALOG`：前后端统一词表。
  - `GET /api/capabilities` 同源返回 `masked_secret`、`dialers`、`transports`、`notifiers`、`notification_events`、`route_rule_types`、`proxy_policies`、`route_actions`、`log_levels`、`time_filter_modes`、`credential_encryption_enabled`。
- 前端共享原语 `frontend/src/components/primitives/GsSchemaFields.tsx` 统一消费各轴 `config_schema` 与 `secret_fields` 动态渲染表单（遵循 GlowSphere Design System v1.6.2 选项基数控件选型），按 `visible_when` 通用解析条件显示，零协议名/渠道名分支。

### 2.3 注册表工厂与唯一组合根

- 唯一组合根：`backend/bootstrap.py::build_registries() -> AppRegistries`。
- 组合根集中实例化并注册全部 `ProxyDialer`、`TransportFactory`、`NotifierPlugin`，返回强类型 `AppRegistries(dialers, transports, notifiers, route_rule_types)`；API 层只从 `app.state.registries` 读取能力与规则词表，不直接导入具体拨号/传输/渠道模块。
- `backend/main.py` 在应用 lifespan 中将 `AppRegistries` 注入 `app.state`，并注入 `SyncEngine`、`NotificationDispatcher` 与 API 层。
- 业务编排层（`backend/engine.py`、`backend/scheduler.py`、`backend/db.py`、`backend/api/*.py`）禁止直接导入任何具体实现子模块，只允许导入轴契约模块（`dialers.base`、`dialers.router`/`network_proxy` 门面、`transports.base`、`notifiers.base`）。
- 注册冲突（重复 scheme/protocol_id/channel_type）与缺失解析（未知 scheme/protocol_id/channel_type）启动或调用即报错（Fail-Fast），禁止隐式扫描或业务层直接实例化。
- 新增或删除一个同类实现，改动仅限：**实现模块 + `backend/bootstrap.py` 注册项 + 测试**；不修改引擎、调度、数据库与 API 业务逻辑。

### 2.4 契约一致性门禁

`tests/test_architecture_contracts.py` 固化以下门禁：

1. **共享契约测试**
   - 遍历组合根注册表内全部 `ProxyDialer`：校验 `DialerCapability` 字段、中文 `display_name`/Schema 标题、`is_proxy` 与 `default_port` 及唯一 `get_direct()` 约束；对本地真实 TCP / SOCKS5 / HTTP CONNECT 代理桩逐一实测 `open_socket` 拨号与 Banner 保真。
   - 遍历全部 `TransportFactory`：校验 `TransportCapability` 字段；断言 `supports_channel_multiplex == isinstance(factory, MultiplexableTransport)`、`supports_host_key_pinning == isinstance(factory, HostKeyPinningTransport)`（声明与可选能力实现一致性）；对本地真实 SFTP / FTP / FTPS 服务端执行核心会话契约 `list_dir` / `stat_file` / `open_reader`。
   - 遍历全部 `NotifierPlugin`：使用本地真实 HTTP 桩服务器逐一实测 6 个渠道的报文格式、HMAC 签名头/查询参数、`secret_fields` 声明与配置 Schema 一致性及脱敏要求。
   - **匿名自定义 `options` 传输契约测试**：动态注册带 `default_port=8443` 与自定义敏感 `options`（`custom_token` 列入 `secret_fields`）的匿名 `TransportFactory`，通过 `POST /api/connections` 不传 `port` 创建连接，断言默认端口解析、SQLite `options_json` 密文 `enc:v1:` 落库且零明文、`GET /api/connections` 回显 `MASKED_SECRET`。
2. **AST 依赖方向检查**
   - 静态解析 `backend/engine.py`、`backend/scheduler.py`、`backend/db.py`、`backend/filters.py`、`backend/dialers/router.py`、`backend/api/*.py`：
     - 断言零导入具体实现子模块（`dialers.direct/socks5/http_connect/router`、`transports.sftp/ftp/ftps`、`notifiers.wecom/feishu/dingtalk/bark/pushplus/generic_webhook/dispatcher/http`）。
     - 断言不存在按协议名/渠道名字面量（`sftp`、`ftp`、`ftps`、`wecom_webhook` 等）、`"direct"` 字面量或 5 类通知事件裸字符串字面量的业务硬编码分支或常量；路由层必须使用 `registry.get_direct()`，业务层必须使用 `NotificationEventType` 枚举。
3. **试金石测试**
   - ① 新增/删除同类实现仅需改实现模块 + 组合根 + 测试。
   - ② 将实现名称匿名替换为任意标识（`anon-multiplex-proto`、`anon-stream-proto`、`anon-pinned-proto`）后，`SharedJobConnectionContext` 的复用、并发建连、TOFU 锁定与回调行为保持成立，证明编排逻辑不依赖实现名称。
4. **前端去硬编码门禁**：`frontend/tools/check-ui-style.mjs` 拦截 `frontend/src` 中具体拨号/传输/渠道 ID 字面量（如 `'direct'`、`'socks5'`、`'sftp'`、`'bark'`）、事件 ID 字面量及 `'••••••••'` 掩码硬编码；所有协议/渠道表单必须经由 `GsSchemaFields` 驱动。
5. **新实现门禁**：新实现须跑通核心契约及其自声明的全部可选能力测试，防止声明与实现漂移。

### 2.5 密钥边界与凭据加密决策

- **唯一密钥来源**：外部环境变量 `FILEFLOW_MASTER_KEY`。严禁在 `/data`、代码目录或镜像内生成/持久化密钥文件。
- 密钥格式支持：
  - 标准 44 字符 Fernet key（URL-safe Base64 编码 32 字节）；
  - 任意长度口令经 PBKDF2-HMAC-SHA256（固定盐 `fileflow-master-key-v1`，200,000 次迭代，32 字节输出）派生 Fernet key。
- 加密存储格式：`enc:v1:<fernet_token>`。
- 配置 `FILEFLOW_MASTER_KEY` 时，以下字段落库一律加密：
  - 连接配置：`options_json` 中列入该协议 `TransportCapability.secret_fields` 的字段（如 SFTP/FTP/FTPS 的 `password`、SFTP 的 `private_key`/`passphrase`，以及未来任意匿名传输自定义的敏感 `options`），迁移历史旧列后清空旧列；
  - 旁路由代理配置：`password`（位于 `app_settings.network_proxy_config` JSON）；
  - 通知渠道配置：各插件 `capability.secret_fields` 声明字段（如 `webhook_url`、`secret`、`device_key`、`token`、`bearer_token`、`hmac_secret` 等），不硬编码字段名。
- 启动时自动迁移历史明文行：在 `Database._migrate_credentials()` 中将旧列归并入 `options_json`，按 `secret_fields` 加密为 `enc:v1:` 并清空旧列。
- Fail-Fast：若库内存在 `enc:v1:` 记录但未提供或提供了错误的 `FILEFLOW_MASTER_KEY`，启动或解密时显式抛出 `CryptoError`，绝不静默吞错或降级为明文。
- 未配置 `FILEFLOW_MASTER_KEY` 时：保持明文存储，`/api/system/settings` 与 `/api/overview` 返回 `credential_encryption_enabled: false`。
- 脱敏：所有明文敏感值在读取/写入时自动注册至全局 `secret_registry`；stdout、滚动日志文件、SQLite `run_logs` 日志表与 SSE 流统一经过脱敏处理，零明文泄露。
- API 响应中敏感字段统一脱敏为 `contracts.MASKED_SECRET`（`••••••••`）；编辑提交未修改的脱敏值（或省略字段）时保留原密文，提交空字符串时清除。

### 2.6 两阶段去重设计决策

规则级去重严格隔离到 `(job_id, rule_id, remote_host)`，采用两阶段设计：

1. **下载前内存 `O(1)` 预检**：每条 `DirectoryRule` 执行或 Dry-Run 开始时，通过单次 SQL 查询预加载该作用域内已下载记录的：
   - 元数据集合 `meta_keys = {(remote_path, filename, size, mtime)}`
   - 摘要集合 `digest_keys = {(size, digest)}`
   
   遍历远端文件期间只做内存集合查询，零逐文件 SQLite 查询。命中元数据集合返回 `AlreadyDownloaded`。
2. **下载后 SHA-256 `DigestExists` 校验**：若远端 `mtime` 改变但内容不变，下载到 `.part` 后计算 SHA-256；若 `(size, digest)` 命中摘要集合且目标位置已存在相同摘要文件，则丢弃 `.part`、记录新元数据并返回 `DigestExists`，不重复覆盖落盘。

每成功下载或 `DigestExists` 后同步更新内存集合，保证同一次运行内后续文件也享受 `O(1)` 去重。单条规则去重可通过 `DELETE /api/jobs/{job_id}/rules/{rule_id}/dedup` 独立重置，不影响同 Job 其他规则。

## 3. 边界与豁免

- 六阶段过滤管道、时间解析、路径安全、`.part` 断点续传、磁盘水位计算、孤儿 `.part` 清理、通知冷却状态机属于单一确定性内部逻辑，未强行抽象为可插拔扩展轴；当出现第二个变体时再收敛为窄接口。
- 路由规则匹配器（`dialers/router.py`）以表驱动 `ROUTE_MATCHERS` 注册（`ip_cidr`、`domain_suffix`、`domain_glob`、`domain_keyword`、`exact`），无按规则类型 `if/elif` 链；新增拨号协议只需新增 `ProxyDialer` 实现与组合根注册，无需修改路由器。
- 传输协议的能力差异必须通过 `TransportCapability` 与可选能力协议表达，禁止在 `SharedJobConnectionContext` 中新增按 `protocol_id` 名称的分支；该豁免不存在。
- 通知渠道差异必须通过 `NotifierCapability.secret_fields` / `config_schema` 与插件自身报文实现表达，禁止在数据库、API 或调度层硬编码渠道字段名或渠道类型分支。

## 4. 后果

- 正向：新增实现改动面收敛到 3 处（实现模块、组合根、测试）；业务层与命名解耦；能力声明与实现一致性由 AST 与运行时契约测试共同保障；密钥边界清晰且可 Fail-Fast。
- 约束：业务层无法访问具体实现类，需要扩展能力时必须先升级窄接口/能力声明并同步契约测试；所有依赖轴实现的测试必须经由组合根或注册表获取实例。
