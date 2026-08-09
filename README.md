# 更纪律性的经济生活

一个面向个人的 AstrBot 私聊账本插件。它用不可变流水计算余额，支持收入、支出、撤销、固定收支、攒钱目标、确定性报告和自然语言 LLM Tools。

## 功能

- 仅允许私聊使用，不读取群聊账本。
- CNY 单币种，金额使用整数分保存，严格拒绝负数和超精度金额。
- /finance 和 /账本 确定性命令。
- AI Tools：记账、查询、撤销预览、固定收支、攒钱目标、分类、报告、订阅和确认，共 13 个工具。
- 撤销、规则、目标转账、分类变更和定时报告先生成 10 分钟确认令牌。
- 固定收支按 Asia/Shanghai 当地时间运行，重启后幂等补记。
- 报告中的金额和统计由插件计算，AI 只负责解释建议；AI 不可用时仍发送确定性报告。
- 报告可附带 AstrBot HTML 渲染图表，渲染或发送失败时自动退化为纯文本。

## 快速开始

将插件目录放入 AstrBot 的 data/plugins/ 后重载插件。数据保存于：

data/plugin_data/astrbot_plugin_disciplined_finance/ledger.sqlite3

示例：

    /finance add income 8500 category=工资 note=本月工资
    /finance add expense 35 category=餐饮 note=午饭
    /finance balance
    /finance list limit=20
    /finance report month
    /finance undo 2
    /finance recurring add income 8500 frequency=monthly day=10 time=09:00 category=工资
    /finance goal add 电脑 20000 deadline=2027-06-01
    /finance report subscribe frequency=day time=22:00
    /finance export json

自然语言示例：

    今天午饭花了35，算餐饮。
    我想明年六月前攒两万元买电脑。
    每天晚上十点给我发日报。

## 设置

- scheduler_interval_seconds：调度轮询间隔，默认 5 秒。
- confirmation_ttl_minutes：确认令牌有效期，默认 10 分钟。
- ai_timeout_seconds：AI 超时配置，默认 10 秒。
- ai_batch_size：发送完整流水明细时的 AI 分批大小，默认 20 条。
- chart_enabled：是否启用报告 HTML 图表，默认启用。
- query_limit：查询上限，默认 200。

首版不包含多币种汇率、多账户、共享账本、银行同步、OCR、独立 WebUI、投资、借贷或税务建议。

## 本地模拟验收

仓库外的 `astrbot-test-env/` 提供隔离的 Docker Compose 测试环境：固定 AstrBot 版本，使用确定性 Mock LLM 和 OneBot v11 模拟器，不需要真实模型密钥或 QQ。详见该目录 README；测试数据、日志和图表产物均不会进入插件发布包。
