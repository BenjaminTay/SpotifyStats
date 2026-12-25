# 数据导入与健康检查

适用读者：维护者与Agent。本文是共用技术参考；日常操作见[使用指南](../user-guide.md)，实施与验收证据见[报告索引](../reports/README.md)。

Spotify 曲目署名的“证据已缓存”和“已应用生效”分别核验。schema93 的逐 owner 应用状态绑定
证据签名、Spotify ID 归属、艺人身份解析、策略和自动覆盖内容；续跑从缓存补应用 pending，
不依赖曲目是否重新抓取。署名覆盖、应用状态与 revision 在同一事务发布；导入期间由串行维护
链统一处理 L2/L3 和聚合，不并发触发独立署名重建。pending 阻止精确 ready；已记录 blocked
属于明确的身份待核结果，健康报告保留说明、旧生效署名保持，相关 L2 自动候选不能跨越待核证据。

## 目标

数据导入区只负责两件事：在导入前确认本地 Spotify 数据包可读，在导入后说明数据库、关系、元数据和派生统计是否可继续使用。健康检查是只读的，不会修复、删除或覆盖原始播放事实。

设置中的“应用改动并重建”完成后，以持久化设置和重建响应中的 `rebuild_pending` 为权威事实。核心聚合完成会清除待生效状态；搜索快照等后台 warming 不再复用“统计口径待生效”提示，也不会被解释成重建失败。

## 与现有导入流程的关系

当前导入流程由 Settings 的“数据导入工作台”触发：

1. 用户创建服务端批次并上传 `Streaming_History_Audio_*.json` / 可选 Video 分片；批次冻结后文件名、类型、大小和 SHA-256 不可变。旧 `data/streaming/` 入口作为本机兼容来源，进入同一控制面和发布合同。
2. 账号数据导入读取 `data/account/` 下的 Account Data JSON，补充收藏、歌单、Wrapped、搜索记录等非播放数据。
3. 预检、确认、事实发布、来源指针和阶段 attempt 写入独立控制库；浏览器刷新、服务重启或主库恢复不会丢失运行历史和失败证据。
4. 串流事实发布后继续执行 Spotify 曲目、专辑和艺人元数据维护，补齐本地实体的封面 URL，并为播放历史中有 URL 但缺文件的专辑和艺人排队下载。
5. Album Project 和 Billboard 预聚合发布后，先预热最新完整榜单与首页；四套公开音乐查找精确统计快照（L2/L3 × 动态阈值开/关）随后转入后台维护，兼容的同一开放周尾部追加可走 snapshot delta，其余情况整组四套 shared-full 重建；年度总结预热等精确快照完成后再启动，避免与首屏争抢资源。
6. 封面下载按“实体类型 + 实体 ID”去重，校验 HTTP 状态、图片签名和最小大小，采用临时文件原子替换；失败会真实记录并在上限内重试，不再把下载失败记作完成。
7. 快照未完成时搜索候选和详情深链仍可用，精确播放/榜单摘要显示为 warming，不显示虚假的 0。健康报告重新读取数据库状态，帮助判断维护是否完成；它不改变以上导入语义。

### 持久批次与运行 API

导入后处理与后台高内存重建按数据库共用维护锁。应用进程和手工恢复进程须使用相同的数据库路径与共享数据卷。重试可能等待正在执行的维护任务，等待期间避免重复发起。锁随文件描述符关闭自动释放，运行时删除锁文件会破坏互斥。

阶段重试、启动恢复、后台统计重建、启动预热、首页后台刷新及年度总结冷生成在同一数据库上一次只执行一项。任务优先级由原队列决定。等待维护锁的持久任务保持 `pending`，获得执行资格后才写入 `running`。导入只负责提交后续任务，退出维护区后后台任务可继续执行。封面下载和已发布快照读取可并行。

- `POST /api/import/batches` 创建 `snapshot` 或带活动 parent 的 `delta` 接收批次；`PUT /api/import/batches/{id}/files/{name}` 只接受约定文件名和明确的 audio/video 类型。
- `POST /api/import/batches/{id}/finalize` 在批次锁内重新核对临时文件并原子冻结；同一 manifest 可复用既有不可变版本。执行只读取冻结 packet 或已发布 resolved 全量视图。
- `GET /api/import/batches/{id}/preflight` 返回绑定该批次与当前活动基线的计划及确认标识；`POST /api/import/batches/{id}/runs` 创建持久运行。相同逻辑请求以 batch、manifest、模式、确认和活动事实栅栏去重。
- `GET /api/import/runs`、`/latest`、`/{id}` 与 `/{id}/report` 提供分页历史、当前状态、阶段证据和 JSON/Markdown 报告；`retry` 只重跑失败/未完成阶段，`recheck` 重新核对当前 readiness。
- Provider网络中断、限流与服务端错误进入可重试阶段，认证和解析错误不自动视为可重试；重试复用已发布事实与ChangeSet，不重放播放ETL。readiness复查在事实栅栏下进行，相同依赖及就绪证据不重复新增attempt，原warming阶段完成后收敛为成功，失败历史保留。
- 封面本地路径与导入publication运维字段不推进分析事实revision；generation、digest、播放及成员变化仍使快照失效。迁移91更新旧库触发器。首页私有维护从exact持久周榜恢复轻量预览，冷启动及Billboard后台发布后自动更新；公开首页读取不构建完整榜单，也不把旧LKG标为ready。
- 普通响应不返回服务端绝对路径、用户名、原始记录或未脱敏异常；报告保留 error code、阶段、作用域、分母和受影响计数。

## 导入前检查

`GET /api/import/preflight` 只读检查本地文件，并把输入记录与当前数据库的持久化指纹基线进行比较：

- `comparison_status=comparable|baseline_missing|incompatible` 表示逐条差异是否具备可信比较条件；只有 `record_delta_comparable=true` 时，新增、移除和复用数量才可作为普通差异指标展示。
- 旧库没有指纹基线时返回 `baseline_missing`。此时输入总量只是本次读到的记录量，不是“真实新增”；界面应解释为首次建立识别基线并隐藏新增/移除 KPI。

- 必需输入：至少一个可解析且非空的 `Streaming_History_Audio_*.json`。
- 可选输入：视频历史和 Account Data 文件。缺失只产生提示，不阻止串流导入。
- Streaming History 会检查顶层数组、`ts` 时间戳、记录数量和 `ms_played` 字段提示。
- JSON 解析失败、必需文件缺失或音频历史为空会标记为 `blocked`。
- 预检还会计算串流文件 SHA-256，识别完全重复文件；同一文件内的完全重复记录会计入 `duplicate_record_count`。
- `date_overlaps` 只表示两个文件的日期区间相交，不直接等同于重复播放；每一对会附带 `shared_record_count`，用于区分“边界日期相交但记录不重复”和“确有共同记录”。
- `date_overlaps.classification=duplicate_records` 表示确有共同记录；`boundary_only` 只表示时间边界相交但没有相同记录，应使用中性说明而不是警告。
- 完全重复文件会进入 `blockers`；文件内重复记录、日期范围重叠和跨文件共同记录进入 `warnings`。导入时只对完全相同的记录自动去重，保留同一内容在稳定文件顺序中的第一次出现；日期重叠不会被当成重复，也不会自动合并。源 JSON 永远不会被修改。
- 预检把串流记录一次解析到权限受限的系统临时 SQLite staging。GET 返回的确认标识可在 15 分钟、最多 3 份的进程内缓存中复用；POST 无论复用还是新建，都让关系检测、计数和 ETL 共享同一 staging，不再重复解析源 JSON。staging 不进入主库或 Git，并在阻断、过期、完成、异常或进程退出时清理。
- 相同数据包的 GET 采用 cache-first：规范键包含 `auto/append/replace`、builder/指纹合同版本、源目录与账号目录、每个相关文件的存在状态/大小/mtime/SHA-256、数据库路径/实例身份，以及活动 generation、账号身份、指纹版本、dataset digest 和 record count。每次读取仍散列全部源文件和账号检查文件，保留同大小且恢复 mtime 的内容变化检测。
- 已验证报告与 staging 共用上述 3 份 / 15 分钟缓存；同 key 并发在同一 staging 生命周期锁下只构建一次，不共享可变响应对象。每份保留只读数据库观察连接，以该连接的 `PRAGMA data_version` 检测任何已提交变更（包括绕过活动状态的事实修改）；这是保守失效栅栏，不把它当持久语义 revision。冷构建前后复查源内容与数据库栅栏，变化时拒绝发布混合报告。
- GET 命中同时核对 staging 文件完整 SHA-256，丢失、损坏、过期或版本变化均重新预检。淘汰/过期/进程退出关闭观察连接并删除临时目录；POST 转移 staging 所有权并取消过期计时器，执行完成后清理。TTL 只限制资源生命周期，不代替事实校验。显式传入事务连接的内部调用继续完整评估，避免缓存未提交状态。首次计算可耗时数秒；同一事实重复读取仍遵守 500 ms hot P95 合同和 21 个 hot 样本要求。
- `POST /api/import/streaming` 会在后台任务真正创建快照前再次执行这份预检：有 `blockers` 时任务状态为 `blocked`；只有 `warnings` 且未传 `confirm_warnings=true` 时状态为 `needs_confirmation`；确认后才会进入计划执行。源文件集合与 SHA-256 会在 ETL 前和事实提交边界再次核对，预检后发生任何漂移都回滚并要求重新检查。

增量导入 Phase A–E 使用以下证据与执行规则：

- migration 37 为播放事实预留版本化源记录指纹和导入代际，并建立单例活动状态与导入运行记录表；升级前已有播放不会从不完整的数据库列反推原始 JSON 指纹。
- 预检会从音频、视频记录生成与文件名、文件顺序和重新分包无关的 dataset digest，并返回指纹基线状态、账号身份匹配状态、输入与活动数据集的关系、增删复用数量、日期范围和预计影响的周/年数。
- Account Data 中的稳定用户名只用于生成带命名空间的不可逆 SHA-256；API、日志和导入运行表均不返回或保存原始用户名。
- 旧库没有完整指纹基线时返回 `baseline_required`；相同、超集、尾部增量、历史增删、不完整/倒退、不同账号和证据不足会分别返回明确关系。不能证明时不会自动追加、替换或删除。
- `GET /api/import/preflight?mode=auto|append|replace` 始终只读；Settings 中的计划卡片解释关系、复用范围和预计策略。
- `POST /api/import/streaming` 默认 `mode=auto`：空库可直接完整导入；已有播放但缺少指纹基线的旧库无法证明输入包覆盖全部历史，必须明确确认后才完整替换并写满指纹。`identical` 在创建数据库快照前结束为 noop；`snapshot_superset` 和“与活动数据存在共同记录、账号证据相符且全部新增记录位于尾部”的 `delta_tail` 只写新增播放。
- 同账号输入同时存在新增和移除、且时间包络覆盖现有首尾时，auto 只会提出需要确认的 `reconciled_snapshot`；确认标识仍绑定输入文件和当前基线。确认后在一个写事务中精确删除旧身份、插入新增身份，并核对最终 count/digest 等于输入快照。时间包络或账号证据不足时不会自动把缺失记录解释为删除。
- 完全无共同记录的晚期数据包不会仅凭固定 Account Data 目录中的账号文件自动追加，因为账号文件未必与本次串流包同源。Settings 可让用户明确选择“作为尾部增量验证”；后端会重新按 append 证据 fail closed，验证失败不写入，也不会删除历史。
- 警告确认和完整替换确认必须携带预检返回的 `confirmation_token`。这个标识绑定输入记录、文件检查结果、账号证据和当前活动数据集；文件或数据库在两次请求之间变化时，旧确认失效并要求重新核对。
- `append` 不会把输入中缺失的旧记录解释为删除，也不能绕过指纹基线、账号身份和尾部证据；证据不足时系统阻断追加。`replace` 对风险关系要求 `confirm_plan=true`，确认后仍先创建 SQLite 快照再完整替换。
- noop 只更新导入状态摘要并记录运行结果，不提升播放或派生 revision，不重建 Billboard、搜索快照、年度结果或封面任务。
- append 完成基础事实发布后，会在同一事务生成并持久化 `PlaybackChangeSet`。Spotify 曲目、专辑、艺人元数据和封面只处理相关实体，同时从全局缺失事实中有界抽取历史失败项重试；年度播放分区只从最早受影响年份向后更新，旧年度仍可复用。
- 已证明的尾部追加会为 Billboard 扩展旧、新连续播放链和跨周时长贡献闭包，只重算受影响完整周；非尾部变化、闭包证据不足、依赖不兼容或受影响周超过 25% 时回退完整聚合。四张周聚合在影子表中共同校验并原子发布。
- 搜索候选仍以全量 shadow generation 为默认维护策略，但 active/previous 与 building 状态分离；重建或失败期间继续服务上一成功 generation。migration 42 为精确搜索上下文增加稳定策略键、来源代际、数据集 digest、基础 snapshot、构建策略与依赖 digest，并保存按候选实体键归一化的周榜账本；当前公开集合只保留 L2/L3 × 两个阈值作用域。日常独立维护允许每个变体校验后单独切换 active pointer；涉及 Track Group / Album Project 关系 revision 的正式治理运行必须使用 shared-full，在 L2/L3 × dynamic/fixed 四变体及其详情年榜投影全部 ready、指纹一致后才完成整组发布，任一变体失败则继续服务治理前 LKG 并将本次运行标记为未完成。
- reconcile 和 replace 会在播放事实发布事务内同步活动 `track_albums`：已删除事实留下的专辑观察不会继续参与播放统计、自动 Album Project 或搜索；单次播放优先按 `plays.source_album_id` 归属，避免同曲多专辑关系产生重复 fan-out。自动 Track Group 使用 Spotify recording ID + artist ID 的稳定身份，同名不同艺人可以并存，人工组继续独立治理。
- 已证明的尾部追加如果完全落在同一个当前开放榜单周、没有影响任何已发布完整周，并且四套基础 snapshot、周账本、候选与统计语义依赖全部兼容，则复制旧上下文和周账本，只把新增逻辑播放贡献应用到歌曲、具体来源专辑、L2/L3 Album Project 和有效署名艺人的 lifetime 指标，再整组四套原子激活。
- 精确尾部追加若恰好跨一个开放周，则有界读取新完成周及必要的前后连续播放链，重建 fixed/dynamic、L2/L3 的歌曲、专辑和艺人周账本；旧历史周直接复用，当前开放周仍不发布。合并账本后按稳定实体 ID 全局重算 peak、在榜周数与 Power score/rank，同名不同 ID 的实体不会合并。
- importer 的 Track identity revision 只记录实际身份变化：兼容 identity/provider alias 写回相同值不再触发递增；既有 play source link 的播放数与 first/last seen 属于证据更新，新增身份链接仍会递增。候选 shadow build 在完整文档 digest、tokenizer 与 normalization 均相同时复用 active generation，并更新当前来源版本；实际候选内容改变仍发布新 generation。
- 合法 delta 在进入 L3 attribution planner 前先复查真实 importer lineage、当前 attribution 状态及四套 base 的 policy/builder/dependency digest。证明完全兼容时复用既有归属，避免对完整 plays 重新聚合；发布锁内全部 owner/source/dependency/candidate fence 仍再次执行。跨周闭包采用与 full 相同的 canonical identity SQL，前后相邻合并链使用 canonical identity 判断。
- 两条搜索 delta 路径执行前后都会复核基础 snapshot、活动事实代际、候选与统计依赖，报告策略为 `incremental_snapshot_delta`，且不扫描完整 lifetime 播放事实。多周跳跃、存在删除/历史修正、缺少兼容 lineage/账本、依赖变化、合并关闭、闭包超过 100,000 行或其他成本门禁失败时安全回退 D1 `shared_full_snapshot_rebuild`。
- schema 60–63 分别保存 candidate maintenance、四变体 active/target pointer、曲目署名 before/after change set 与即时 deny overlay。升级只新增表和索引；旧代码可忽略新表，回滚不得删除仍承担 LKG 或即时撤销展示职责的数据。
- migration 46 从精确周账本派生独立版本的详情年榜投影。shared-full、delta 和 ready snapshot 复用都会在后台维护四套公开投影；核心 context snapshot 一经发布即可使用，Year-End 的后续失败只记录独立维护状态，不得把 candidate 或核心 context 降级。旧库已有 ready snapshot 但缺少账本/投影时，会幂等排入后台任务，账本只可在维护任务内补建，详情 GET 不得承担补建；同 fingerprint 重发与旧 snapshot pruning 必须同步清理过期年榜行。
- Album Project 在无删除、实际元数据影响闭包精确且规模未超门限时定向重建；存在删除、闭包不精确、依赖不兼容或成本过高时自动全量回退。自动推断项目优先按稳定语义键复用 ID；名称或艺人事实变化时，仅对同一主来源专辑、同 scope、带目录映射且唯一的自动项目沿用 ID，人工、无目录证据与歧义 owner 不走此复用。重建精确替换 membership，manual 与未受影响项目不变。持久曲目、专辑和艺人维表可为人工治理与审计保留历史行，但自动 Album Project 与搜索候选只消费当前播放事实可达闭包，历史 reconcile 或完整替换淘汰的旧实体不会继续作为活动候选。
- 正式 L1/L2/L3 联合治理统一通过 `scripts/apply_version_governance.py` 执行。主库运行前必须停止写入者，至少在两份独立 Online Backup 副本完成同版本全量 `--apply` 和第二次 dry-run 幂等演练；随后为主库创建新的 Online Backup，并检查原始 `plays` / `tracks` / `track_artists` 行数与 hash、L2 关系 digest、候选三态、外键、完整性和审计 payload。一次运行只发布一次 track revision 和一次 album revision，并要求 L2/L3 × dynamic/fixed 四套精确搜索快照及详情年榜投影全部 ready、指纹一致后才成功。关系已提交但派生重建失败时不得继续写入或宣布成功；保留旧 LKG，对当前 revision 幂等重跑，无法恢复时从本次停机备份回滚。`--skip-derived-rebuild` 只用于诊断，不能作为正式完成路径。

检查不会把文件导入数据库，也不会启动后台 Job。确认文件后，用户仍需显式点击已有的「导入串流数据」或「导入账号数据」。

## 导入后健康报告

`GET /api/import/health` 返回四组信息：

| 区域 | 检查内容 | 用途 |
|------|---------|------|
| `database` | 播放数量、音频/视频数量、有效音频数量、日期范围、空曲目、负时长、SQLite 完整性、外键问题 | 判断基础库是否可读、是否存在明显坏数据 |
| `relationships` | 播放→曲目/专辑、曲目→主艺人和曲目署名关系 | 判断统计链路是否会丢掉有效播放 |
| `metadata` | 最近 90 天的曲目与来源专辑、Spotify 元数据、Track `artists[]` 证据覆盖、Album Project 覆盖 | 判断新导入内容是否需要维护 |
| `derived` | 周聚合、Album Project、Billboard 聚合、artist identity/track credit revision | 判断下游页面是否与当前事实同步 |

产品首页优先读取 `summary`：`safe_to_use` 回答核心统计能否继续使用，`headline` 给出用户结论，其余计数按“影响当前统计的问题类 / 历史建议类 / 说明类”拆分。每个 `issues` 项同时包含 `impact_scope`、`user_status`、`user_title`、`user_explanation` 和 `action`；技术 `code` 与表关系只在高级详情中展示。

近期专辑是否应该建立 Album Project，必须与实际构建器共用 `resolve_album_project_eligibility()`。明确的 single / compilation 计入“按规则无需建立项目”，不进入缺失 membership 的问题；只有资格成立且确实没有 membership 的专辑才计入 `unresolved_recent_albums`。

状态含义：

- `healthy`：没有发现问题。
- `partial`：有历史外键残留、元数据缺口或其它非阻断提醒，但核心播放关系仍可用。
- `stale`：派生统计或治理 revision 尚未同步。
- `blocked`：没有播放数据、SQLite 完整性检查失败，或播放记录引用了不存在的实体。

外键检查会按「子表 → 父表」返回明细。历史元数据孤儿记录不会自动删除，也不会仅凭健康检查改写 `plays`、`tracks`、`track_artists`；后续如需清理，必须单独设计可预览、可回滚的维护任务。

`metadata.spotify_track_credit_evidence` 只读返回有 Spotify Track ID 的去重曲目 `eligible`、已保存合法有序证据的 `stored`、待补采的 `missing`，以及 `ready` / `missing` / `unavailable` 状态；它不是当前有效署名准确率。元数据阶段另记录本次证据请求、首次保存、变化、无变化、失败、上一可用证据和剩余缺口数。凭据缺失或 provider 失败保持可重试的 partial/degraded 语义，不撤销已经发布的播放事实；健康 GET 不访问 Spotify，也不在读取时补采。

## 可行动问题

健康报告同时返回 `issues`。每个问题包含：

- `severity`：`critical`、`high`、`medium`、`low`；
- `count`：该问题关联的记录数；
- `affected_play_count`：已知直接影响播放事实的记录数；
- `impact`：对当前统计的影响说明；
- `recommended_action`：下一步建议；
- `evidence`：关系拆分、检查日期等证据。

具体关系问题会优先展示，外键总数仍保留在 `database.foreign_key_issue_count`。这样同一批孤儿记录不会在用户界面被重复计算；例如 2026-08-27 清理前真实库外键总数为 7,831，但已去重后的问题列表只显示曲目/专辑艺人关系、其他历史任务关系和专辑关系等 6 类问题。

`POST /api/import/governance/cleanup-preview?sample_limit=1..100` 是当前页面使用的只读治理预览。它返回数据库修订、预览令牌、各问题类目标数量与有界样例，并固定声明 `writes_performed=false`；原始播放缺少曲目实体的 `audio_without_track` 只做说明，不进入自动整理候选。该接口不会替代下面的维护脚本，也不会执行实际删除。

### 2026-08-27 真实库外键债务基线

`PRAGMA foreign_key_check` 返回的是“违反外键约束的子表行 × 外键列”数量，不是损坏歌曲数，也不是受影响播放数。清理前 7,831 条基线拆分如下：

| 子表与外键 | 数量 | 实际含义 |
|---|---:|---|
| `tracks.artist_id → artists.artist_id` | 3,098 | 3,098 条未被播放的历史重复曲目引用 828 个已不存在的旧艺人 ID |
| `track_artists.artist_id → artists.artist_id` | 3,098 | 与上一行是同一批曲目的 primary 署名，因此同一批残留被再次计数 |
| `albums.artist_id → artists.artist_id` | 1,590 | 同一批旧艺人 ID 下的未使用历史专辑；当前 source-album 播放、`track_albums` 和发行归并引用均为 0 |
| `ai_task_events.task_id → ai_task_runs.task_id` | 27 | 一次已移除 AI 任务留下的事件日志 |
| `ai_tool_calls.task_id → ai_task_runs.task_id` | 9 | 同一次已移除 AI 任务留下的工具调用日志 |
| `chat_messages.session_id → chat_sessions.id` | 7 | 4 个已删除会话留下的消息 |
| `tracks.album_id → albums.album_id` | 2 | 两条未被播放、也没有下游分组引用的历史曲目指向已不存在专辑 |

这批债务的关键证据是：3,098 条孤儿曲目覆盖 2,885 个 Spotify track ID，每一条都能找到 Spotify ID 完全相同、艺人关系有效且承载当前播放的正常曲目；孤儿曲目自身的播放为 0。清理前后 92,908 条播放和 15,347,703,793 ms 原始时长均保持不变。清理前主库、schema 57 备份、canonical 改造前 schema 54 备份以及 2026-08-24 schema 45 备份的 7,831 条检查结果按 `table / rowid / parent / fkid` 完全一致，证明 schema 48–58 没有新增或扩大这批债务。

最符合现有证据的形成链路是：历史写入先追加了一套晚于有效曲目的重复维表行，之后旧艺人、专辑、AI 任务或聊天会话父记录被重建、清理或删除；旧应用连接没有统一启用 SQLite `foreign_keys`，所以声明的 `ON DELETE CASCADE` 没有执行，子记录被保留下来。修复前的聊天删除路径只删除 `chat_sessions` 父行，是这一机制的可直接复现例子。音乐父记录当年究竟由哪一次本地脚本或人工操作移除，数据库没有变更审计，不能仅凭现有文件断言具体命令。

schema 59 起，普通应用、后台作业、导入快照和年度缓存的持久 SQLite 连接会显式启用并验证 `PRAGMA foreign_keys=ON`；聊天删除同时显式先删消息，避免注入的旧连接或测试连接绕过级联。该迁移还修复了 schema 14 遗留的 `release_groups.parent_group_id → release_groups_new` 临时表自引用，将其恢复为 `release_groups`，否则外键开启后删除或更新发行分组会失败。`track_id_aliases` 保存被退役 Track ID 到现有 Spotify owner Track 的永久重定向，旧 URL/治理引用在原始重复行删除后仍能解析。

历史债务不会由 migration 或普通导入自动删除。维护入口为 `python scripts/cleanup_historical_fk_debt.py --preview --db <path>`；预览只有在 3,100 条异常 Track 均无直接播放、均能映射到唯一且关系有效的 Spotify owner、没有未登记下游引用时才返回确认令牌。`--apply --confirmation-token <token>` 会在一个 `BEGIN IMMEDIATE` 事务中归一 12 条旧分组成员、写入别名和逐行 JSON 审计归档、按子表优先删除 3,100 条旧 Track、3,100 条旧兼容身份、1,590 张无用专辑及 43 条 AI/聊天孤儿日志；令牌漂移、播放总量变化、清理后外键非零或 `integrity_check` 失败都会整体回滚。

2026-08-27 的一致数据库副本验收先行通过；获得单独授权后，主库使用停机 Online Backup `spotify_stats_20260827T095959Z_before-main-fk-debt-cleanup_40fa6f50.db` 作为回滚点，并以运行 `4682f5e291854b6b98b271763228ab72` 完成清理。主库 `foreign_key_check` 已从 7,831 降为 0，`integrity_check=ok`；原始播放保持 92,908 条 / 15,347,703,793 ms，四张 canonical 周聚合、L2/L3 分组主体和 `Anti-Hero` Track 157 的 315 次 / 62,404,986 ms 均与停机备份摘要一致，3,100 个别名目标全部存在。逐行归档与运行摘要保留在 `historical_fk_cleanup_archive` 和 `historical_fk_cleanup_runs`。

## 当前边界

当前只处理可以被完整记录内容证明的重复，不加入近似重复判断、日期合并或根据歌曲名称猜测重复。艺人封面只接受曲目 API 的精确艺人关联或规范化名称完全相同的搜索结果；没有可验证来源时保留未知，不使用相似名称的第一条结果。精确音乐查找快照属于导入后的可恢复派生维护，不影响基础播放事实和 Billboard 完整周榜可用性。

## 第二轮：导入安全边界

当前串流和账号导入在实际写入前都会尝试创建 SQLite Online Backup。已有数据库的快照失败会阻断写入；首次导入失败会清理本次半成品。快照位于 `data/import_backups/`，不进入 Git，也不自动删除。

本地整库向生产同步是独立维护操作，不能以“本地数据较新”推定治理决定也完整。切换前须逐曲比较两侧活跃人工覆盖及有效参与者/角色，并核对艺人身份、人工分组、设置和线上独有私密内容。生产独有的有效决定通过既有覆盖层和原证据重放，保留新审计及旧库，不能直接拼接两侧冲突的自增ID；新近已确认的身份去重不得被旧重复署名覆盖。未解决的语义冲突阻断整库切换，原始播放守恒检查不能代替治理保全。此为跨库同步维护要求，不是已实现的自动合库能力。

发布容量预算同时包含本次Online Backup、暂存副本、成品和镜像运输占用；不能只按操作前剩余空间估算。已关闭备份可经gzip完整性校验后压缩保留，恢复前先解压到独立路径；在线主库和需保留原文件身份的恢复目录不得因此压缩或替换，不下调正式容量门槛。

串流发布窗口使用跨进程 `fcntl` writer lease；普通活动主库写连接持共享租约，导入发布、恢复和来源指针切换持独占租约。上传/finalize 另有批次锁，冻结时重新核对文件内容，避免 manifest 与 packet 混合。仓库维护脚本写活动主库时也必须经过同一协调入口；显式离线副本不占用活动库租约。

一次运行的事实事务同时发布播放事实、活动 generation、fingerprint version、dataset digest、record count、年度分区和 `PlaybackChangeSet`。append/reconcile 在提交前验证 previous digest；replace 的清空与重写也位于同一事务。事实提交前的错误可恢复整套数据库/来源；事实已提交后的元数据、Album Project、Billboard、搜索或封面失败不再整库回滚，而是保留新事实并从失败阶段恢复，避免覆盖期间出现的其他有效提交。

来源版本使用服务端不可变 packet 与 resolved 全量视图。控制库的 publication journal 记录旧/新来源、快照、事实状态和指针状态；活动指针采用 compare-and-swap。启动恢复在 writer lease 内重新核对主库 generation/digest、来源 manifest 和当前指针，只完成可证明的发布或成套恢复。若存在更晚提交、来源漂移或证据不足，标记 `recovery_blocked`，不会覆盖后来事实。

固定阶段顺序为：`metadata → identity_merge → album_project_l3 → billboard_aggregates → candidate_index → critical_prewarm → cover_supplemental → exact_snapshots`。每次 attempt 持久保存输入 generation/digest、依赖 revision 向量、输出证据、可重试性和错误码；旧任务在运行前后都要通过事实/依赖 fence，不能发布到新代际。`metadata=partial` 不会伪装为成功；依赖它的 L3 或精确统计保持不可用或失败，待外部条件恢复后定向重试。

事实提交后先失效旧播放缓存。Billboard 四张预聚合支持可证明尾部变化的周分区更新，局部旧/新逻辑帧包含前后连续链，时长贡献按周切片；固定与动态阈值影响周取并集。历史迟到、删除、开放周或闭包/成本证明不足时保留原因并全量回退。年度分区覆盖跨年收听区间和可合并前序链。

四套公开搜索合同固定为 L2/L3 × fixed/dynamic。候选索引、四套精确 context 与详情年榜投影分别保存 active/target/LKG；同一开放周或恰好跨一个开放周且依赖兼容时可走 snapshot delta，多周、历史修正或依赖变化走 shared-full。L1 只保留兼容/陈旧证据，不属于当前必须发布集合。

后台队列按关键 CPU、网络、补充任务分 lane，并为关键统计保留执行能力。任务以逻辑 target 和 generation/revision 去重，重启后恢复优先级、目标与有限重试；1,204 个封面任务不能成为关键统计的前置排空条件，低优先级任务仍需最终推进。

发布状态严格区分：`facts_committed` 表示事实已提交但统计未就绪，`core_ready` 表示核心统计可用，`ready` 表示全部必需精确结果就绪；有旧结果时可显示 warming/LKG，没有可信结果时为 unavailable，确定失败时为 failed。GET 不同步冷建，也不返回虚假健康或 0。

## 相关代码

- 后端文件检查：`backend/domains/imports/source_inspector.py`
- 临时 SQLite staging：`backend/domains/imports/streaming_staging.py`
- 增量关系分类：`backend/domains/imports/incremental.py`
- 播放事实执行动作：`backend/domains/imports/execution.py`
- 指纹基线与运行记录：`backend/domains/imports/state.py`
- 持久控制库与来源版本：`backend/domains/imports/control_store.py`、`backend/domains/imports/source_registry.py`
- 跨进程写入协调与恢复：`backend/domains/imports/write_coordinator.py`、`backend/services/import_maintenance_recovery_service.py`
- ChangeSet 与年度播放分区：`backend/domains/imports/change_set.py`
- 搜索 snapshot lineage、周账本与增量发布：`backend/domains/music_search/snapshot_lineage.py`、`backend/domains/music_search/snapshot_delta.py`、`backend/domains/music_search/snapshot_ledger.py`、`backend/domains/music_search/snapshot_week_delta.py`
- 尾部逻辑播放差值：`backend/domains/playback/logical_delta.py`
- 增量元数据与封面维护：`backend/domains/metadata/spotify_refresh.py`、`backend/services/cover_cache_service.py`
- 只读导入计划：`backend/services/import_plan_service.py`
- 固定阶段、依赖栅栏与 readiness：`backend/services/import_stage_service.py`
- 优先级、资源 lane 与 target 去重：`backend/core/job_queue.py`
- 导入快照与回滚：`backend/domains/imports/database_snapshot.py`
- 后端健康报告：`backend/domains/metadata/import_health.py`
- API：`backend/api/import_.py`
- 前端入口：`frontend/src/features/settings/components/DataImportWorkspace.tsx`
- 前端查询：`frontend/src/hooks/useDataImport.ts`、`frontend/src/hooks/useDataImportHealth.ts`

## Community 派生维护

播放导入、身份/credit 和 Billboard 维护完成后，私有 JobQueue 幂等确保默认 Community generation；设置/元数据/收藏同步写入及应用启动同样检查 exact。旧代在后台构建期间作为 LKG 可读，页面 GET 不排任务。完整参数的非默认投影通过私有 `POST /api/community/refresh` 维护。见 [Community 持久读模型合同](community-snapshots.md)。

## 治理健康持久读取

阶段 6C 的共享主艺人时长、精确 revision、持久结果与实时状态拆分见 [治理 Coverage / Health 合同](governance-snapshots.md)。GET 不承担冷建；用户显式 preflight 保持原文件检查行为。


## 零贡献曲目的可用性

维护期完成统计扫描后，已索引曲目即使仅有0毫秒来源，也发布明确的0次/0时长context；完整构建和增量ledger重建使用相同规则。实体存在与有有效收听是不同事实：详情正常打开，首次/最近有效收听为null，榜单未入榜。缺失或损坏的exact-ready事实仍返回snapshot_unavailable，不允许GET补建或用临时零值掩盖未准备数据；原始0毫秒记录保留。
