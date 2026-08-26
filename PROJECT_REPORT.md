# AstrBot 记账插件项目报告

> 项目：`astrbot_plugin_disciplined_finance`（更纪律性的经济生活）  
> 文档核对日期：2026-08-25  
> 本次范围：完成无用户可见内部操作标识的自然语言确认改造、严格整数归一化、单元与隔离验收，并部署到远程 AstrBot。

## 1. 项目概览

这是一个面向个人用户的 AstrBot 私聊记账插件。核心目标是提供按平台与用户隔离的个人账本、立即执行的普通记账与查询、会话内自然语言确认的高影响操作、固定收支、攒钱目标和周期性报告。

- 插件版本：`0.1.0`
- 目标 AstrBot：`>=4.17,<5`
- 支持平台：`aiocqhttp`
- 数据库：SQLite
- 默认数据路径：`data/plugin_data/astrbot_plugin_disciplined_finance/ledger.sqlite3`
- 运行依赖：`tzdata>=2024.1`
- 插件入口：`main.py`
- 领域与持久化模块：`disciplined_finance/`

## 2. 当前架构

### 2.1 AstrBot 入口与交互编排

`main.py` 负责：

- 插件注册、初始化与终止；
- 私聊守卫、平台/用户身份解析及会话来源解析；
- `/finance`、`/账本` 确定性命令；
- 14 个自然语言 LLM Tools；
- 普通记账、查询、报告等立即执行流程；
- 高影响操作的摘要生成、待确认记录创建、目标选择、确认、取消、修改与执行；
- 报告 AI 解释和 HTML 图表降级；
- 调度器启动、停止及定时报告发送。

### 2.2 服务层

- `ledger_service.py`：账本建立、收入/支出、搜索、撤销、目标资金转账和余额计算。
- `recurring_service.py`：固定收支规则校验、创建与到期执行。
- `goal_service.py`：攒钱目标创建、编辑、归档与查询。
- `category_service.py`：分类列表、重命名、合并与归档。
- `report_service.py`：按周期构建确定性统计数据。
- `report_renderer.py`：报告文本呈现。
- `scheduler.py`：固定收支和定时报告的轮询、补记与发送。

### 2.3 持久化与一致性

`storage.py` 使用 SQLite、外键、WAL、`busy_timeout`、线程锁和 `BEGIN IMMEDIATE` 事务。当前主要一致性措施包括：

- 账本按 `platform + user_id` 唯一隔离；
- 金额以整数最小货币单位保存；
- 消息幂等键防止同一消息重复记账；
- 撤销通过反向流水完成，不直接删除历史流水；
- 固定收支执行使用作业键避免重复补记；
- 待确认操作按 `ledger_id + session_origin` 查询、选择和执行；
- 确认执行前以原子状态更新进行占用，完成结果会持久化，失败则恢复为可重试状态；
- 过期操作在会话查询或执行前标记为失效。

## 3. 当前用户流程

### 3.1 立即执行

普通收入、支出、余额查询、流水查询和即时报告等低影响操作在校验后立即执行。自然语言记账由 `finance_record` 直接写入流水，并使用消息幂等键降低重复调用造成的重复记账风险。

### 3.2 摘要后确认的高影响操作与挂起追问

撤销流水、固定收支规则创建或变更、攒钱目标创建或变更、目标资金转账、分类变更、账本设置变更和报告订阅变更会先写入待确认操作，并向用户返回结构化摘要。用户不需要复制内部标识，只需在同一私聊会话中回复：

- `确认`：执行摘要对应的操作；
- `取消`：取消待确认操作；
- `修改……`：修改支持的字段，重新校验并返回更新后的摘要，之后仍需确认。

**缺参挂起追问**：当必要参数缺失时（典型如每月固定收支缺少 `day_of_month`，或模型调用工具时参数为空），操作不会报错或伪造成功，而是进入 `awaiting_input` 挂起状态，主动用结构化回复询问缺失字段。用户补全参数后会先转为 `PENDING_CONFIRM` 摘要，仍需回复确认才真正创建规则或写入流水。空参数调用（例如 `{}`）同样走追问而不是 TypeError。

**结构化业务回复**：生命周期回复统一使用 `【账本】` 信封：首行为 `【账本】<事件>`，中间为 `键：值` 行，末行为机器可读状态行 `状态：<STATE>`。状态取值：`AWAITING_INPUT`、`PENDING_CONFIRM`、`CONFIRMED`、`CANCELLED`、`REJECTED`、`ERROR`。查询类回复（余额、流水、报告）保持简短但以 `【账本】` 前缀与日常聊天区分。信封格式由纯逻辑模块 `disciplined_finance/reply_spec.py` 生成。

同一会话只有一项时可直接处理。存在多项时必须提供列表序号或能唯一匹配摘要的动作关键词。若关键词匹配多项，系统要求改用序号。

待确认操作同时受以下边界约束：

- 私聊限制：群聊不能读取或执行个人账本操作；
- 用户隔离：账本按平台与发送者隔离；
- 会话隔离：待确认操作还必须匹配当前 `session_origin`；
- 有效期：由 `pending_action_ttl_minutes` 控制，默认 10 分钟，至少为 1；过期后不可执行；
- 挂起追问与确认前不产生任何业务副作用：不写入流水、不改变余额、不创建分类；
- 修改范围：当前可修改固定收支创建、攒钱目标创建、目标转账、固定收支编辑、设置、分类、撤销和报告订阅中的受支持字段；其他类型需要取消后重新发起。

运行时兼容旧配置键，但公开 schema 只展示 `pending_action_ttl_minutes`，不再公开旧字段。

## 4. 严格整数参数归一化

`disciplined_finance/domain.py` 的 `normalize_integral` 是整数参数的统一入口，`main.py` 和固定收支服务通过它校验流水 ID、规则 ID、目标 ID、分类 ID、选择序号、查询数量、优先级、星期、日期和月份等参数。

当前规则是：

- 接受整数对象和可精确表示为整数的文本或数值输入；
- 拒绝布尔值；
- 拒绝空值（明确标记为可选的参数除外）；
- 拒绝小数值，不进行静默截断；
- 拒绝非有限值；
- 按参数应用最小值、最大值和可选哨兵规则；
- 失败时返回明确的用户校验错误。

金额不走整数参数规则，而由 `parse_amount` 使用 `Decimal` 按账本精度转换为整数最小货币单位；负数、非有限值、超精度和超上限金额均会被拒绝。

配置初始化中的待确认有效期同样经过严格整数归一化。其他配置项仍按各自现有初始化逻辑处理，不应扩张为“所有配置字段都已统一严格归一化”的结论。

## 5. 数据库 schema v2

`migrations.py` 声明 `SCHEMA_VERSION = 2`，并使用 `PRAGMA user_version` 与 `schema_migrations` 记录迁移。

### v1 基础表

- `ledgers`
- `buckets`
- `categories`
- `recurring_rules`
- `savings_goals`
- `transactions`
- `pending_actions`
- `report_subscriptions`
- `job_runs`

v1 同时建立流水、固定收支和报告调度所需索引。

### v2 待确认操作扩展

v2 为 `pending_actions` 增加：

- `session_origin`：会话来源隔离；
- `request_key`：同一会话请求去重；
- `summary`：供用户选择的操作摘要；
- `payload_version`：载荷版本；
- `revision`：修改次数；
- `result_text`：成功结果复用；
- `error_text`：最近一次执行错误；
- `updated_at`：更新时间。

并增加会话状态、账本状态和请求去重索引。数据库仍保留 v1 创建时的内部列以保证迁移兼容，但当前用户流程不会显示或要求用户提交内部操作标识。

## 6. 14 个自然语言工具

当前 `main.py` 实际注册 14 个 LLM Tools：

1. `finance_record`：立即记录收入或支出。
2. `finance_search`：按文字、方向、分类、周期、流水 ID、金额范围和数量查询流水。
3. `finance_prepare_reversal`：定位流水并创建撤销待确认操作。
4. `finance_recurring_create`：创建固定收支待确认操作。
5. `finance_recurring_change`：暂停、恢复、编辑或归档固定收支规则。
6. `finance_recurring_list`：查询固定收支规则。
7. `finance_goal_manage`：创建、查询、编辑或归档攒钱目标。
8. `finance_goal_transfer`：向目标存入或取回资金。
9. `finance_category_manage`：查询、重命名、合并或归档分类。
10. `finance_report`：生成确定性周期报告和可选 AI 建议。
11. `finance_report_subscribe`：订阅、修改或取消日报、周报或月报。
12. `finance_confirm_action`：确认当前会话中的待确认操作。
13. `finance_cancel_action`：取消当前会话中的待确认操作。
14. `finance_modify_action`：修改当前会话中受支持的待确认操作字段。

这 14 个工具均经过私聊守卫。金额、余额与报告统计由插件确定性计算，AI 仅负责自然语言调用和解释。

## 7. 配置

`_conf_schema.json` 当前公开：

- `scheduler_interval_seconds`
- `pending_action_ttl_minutes`
- `ai_timeout_seconds`
- `ai_batch_size`
- `chart_enabled`
- `query_limit`

其中 `pending_action_ttl_minutes` 描述待确认操作有效期，默认 10 分钟。公开 schema 不再包含旧字段。

## 8. 测试现状与新验收要求

### 8.1 仓库内现有测试

`tests/test_finance.py` 当前包含 14 个核心单元测试，覆盖：

- 金额精度与格式化；
- 收支余额和消息幂等；
- 用户隔离与撤销；
- 目标内部转账和确定性报告；
- 月末及闰年固定收支日期；
- 严格整数归一化及范围边界；
- `day_of_month=25.0` 归一化和 `25.5` 拒绝；
- 待确认创建、会话隔离、多项排序、过期、取消、修改修订号；
- 跨连接竞争确认和结果 exactly-once 重放。

隔离环境另有冒烟测试和扩展完整验收，覆盖自然语言确认、取消、修改后重新确认、歧义选择、跨用户隔离、群聊拒绝和固定收支边界。

### 8.2 历史验收产物

仓库外模拟环境中曾产生发布检查、宿主机/容器测试、冒烟测试和完整功能验收产物。它们只能作为旧实现和旧交互契约的历史基线，用于了解已有测试环境与覆盖范围。

这些历史产物不能证明当前自然语言确认/取消/修改流程、会话隔离、多项选择和严格整数归一化已经通过。涉及旧交互的历史用例及其通过状态不得直接沿用为当前版本结论。

### 8.3 本次验收结果

本次新流程已完成分层验收，结果如下：

| 层级 | 命令/环境 | 结果 |
| --- | --- | --- |
| 核心单元 | `python -m unittest discover -s astrbot_plugin_disciplined_finance -p 'test_*.py'` | 19/19 通过 |
| 静态检查 | `ruff check astrbot_plugin_disciplined_finance`、`compileall` | 通过 |
| 发布检查 | `scripts/check_plugin.py astrbot_plugin_disciplined_finance` | 0 errors，1 个 git-dirty 警告 |
| 隔离冒烟 | `astrbot-test-env/scripts/smoke.py` | 通过，6 项 |
| 隔离完整验收 | `astrbot-test-env/scripts/full_acceptance.py` | 通过，20 项 |
| 隔离 AstrBot | `soulter/astrbot:v4.25.1` | 插件加载、14 个工具注册、健康检查通过 |

本轮完整验收在既有回归（自然语言确认、取消、修改后重新确认、多待确认歧义、跨用户确认隔离、非整数固定收支参数拒绝、消息幂等、目标转账、分类/设置、报告、AI 降级、固定收支补记和定时报告幂等）之上，新增四个挂起追问场景：缺参挂起追问、补全参数后转为待确认、确认后仅创建规则（不产生流水）、数据库持久化核验。产物更新为 `astrbot-test-env/artifacts/smoke-result.json` 与 `astrbot-test-env/artifacts/full-acceptance.json`。

单元测试新增：`reply_spec` 缺失字段规格表与信封格式、`awaiting_input` 生命周期（挂起→补参→待确认→确认、取消、过期）、固定收支到期执行产生带 `recurring_rule_id` 的流水分及同一到期时刻的幂等重放。

## 9. 风险与改进建议

### 高优先级

1. **正式发布仍需版本治理**：本次功能改造保持版本 `0.1.0`，若要发布到公共市场，应按发布流程提升版本并建立干净提交。
2. **严格整数入口需要持续契约覆盖**：当前核心和隔离验收已覆盖主要命令与工具，但后续新增参数仍需接入 `normalize_integral`，防止绕过归一化。
3. **远程数据已重置为目标插件专属空账本**：部署按授权删除了旧目标插件目录和旧专属账本；如需保留旧记录，应在后续部署前另行备份并明确恢复范围。

### 中优先级

4. **修改能力不是所有高影响操作都支持**：用户可以对固定收支创建、目标创建、目标转账和固定收支编辑修改部分字段；其他操作会要求取消后重建。文档和模型提示应持续保持这一边界。
5. **会话来源依赖适配器事件信息**：优先使用 `unified_msg_origin`，缺失时退化为平台与发送者组合。不同适配器上的来源稳定性需要实测。
6. **内部兼容路径仍存在**：数据库 v1 结构与兼容方法仍保留，后续清理前需要迁移策略和真实数据验证，不能直接删除。
7. **导出存在长度边界**：命令导出当前截断到约 4000 字符，用户可能拿不到完整账本；应在后续版本改为文件附件或分页导出。

### 低优先级

8. **调度与发送失败场景需要持续回归**：包括重启补记、报告周期幂等、图表渲染失败、主动发送失败和 AI 超时降级。
9. **正式发布前需重做发布证据**：在依赖完整、目标 AstrBot 版本固定且工作树状态明确的环境中重新生成检查和验收产物。

## 10. 远程部署结果

已完成两轮远程部署，均按用户授权仅处理目标插件和其专属账本，未删除其他插件、AstrBot 数据、容器或卷。

目标路径保持不变：

- 插件目录：`/home/juan/桌面/astrbot/astrbot_data/plugins/astrbot_plugin_disciplined_finance`；
- 专属账本目录：`/home/juan/桌面/astrbot/astrbot_data/plugin_data/astrbot_plugin_disciplined_finance`。

第一轮（无令牌自然语言确认）：上传前删除旧目标插件目录和旧专属账本，重启后插件加载无异常，数据库迁移为 `user_version=2`。

第二轮（结构化信封 + 挂起追问）：保留既有 `user_version=2` 结构，替换插件源码后重启：

- 部署后远程 `main.py` 与本地源码 SHA-256 完全一致，`disciplined_finance/reply_spec.py` 存在；
- 日志确认 `finance_recurring_create`、`finance_confirm_action`、`finance_modify_action` 等工具注册，无 ImportError/Traceback；
- 数据库核验：`user_version=2`，`pending_actions` 的会话绑定、摘要、修订、结果字段齐全，`transactions` 保留 `recurring_rule_id` 列（随本次修复实际写入规则 ID）；
- 临时归档与临时备份均在核验后清理；
- `astrbot`、`napcat`、`astrbot_shipyard`、`sillytavern` 保留容器保持健康且未被重建或删除。

## 11. 结论

当前源码和远程实例均实现无须用户处理内部操作标识的自然语言流程：普通记账立即执行，高影响操作先返回摘要，再由同一私聊会话中的用户确认、取消或修改；多项操作按序号或动作关键词选择，并受用户、会话和有效期约束。数据库 schema 已升级到 v2，当前注册 14 个自然语言工具，并对主要整数型业务参数采用不静默截断的严格归一化。

旧验收产物仅保留为历史基线；本轮新单测（19 项）、隔离冒烟（6 项）、隔离完整验收（20 项）和远程加载核验均已取得通过证据。
