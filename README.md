# 智能分段 增强版

AstrBot 插件：把 LLM 长回复拆成多条更像真人聊天的消息，支持纯本地切分。

`AstrBot >= 4.16,<5` · `v1.6.0` · `GPL-3.0-or-later`

> 安装：WebUI → 插件市场搜索「智能分段 增强版」。

## 背景

本项目是 [exynos967/astrbot_plugin_smart_segmentation](https://github.com/exynos967/astrbot_plugin_smart_segmentation) 的个人维护分支，重点解决本地小模型切分不稳定的问题，并加入本地切分引擎。

## 特性

**处理范围**

- 只处理 LLM/Agent 的纯文本结果；图片、语音、文件等非文本消息链原样通过。
- 括号动作/神态可独立成段，且不会被继续拆分。

**两种发送引擎**

默认使用本地分段，也可以使用模型进行分段。

| 引擎 | 行为 | 适用 |
|---|---|---|
| `local` | 本地规则切分，不调用模型，无模型等待 | 默认；本地小模型、不想多耗 token |
| `llm` | 调用分段模型，断句更灵活；失败自动降级 `local` | 云端模型、追求更自然的聊天节奏 |

- 本地切分引擎同时作为兜底：不依赖 LLM 也能完成分段；`segmenter=local` 时不调用分段模型，模型输出异常时自动降级到本地切分。

**模型分段协议**

- 使用轻量管道符 `|` 作为分段边界，Prompt 只保留 3 条 Few-Shot 锁定格式。
- 内置防复读 Prompt 幻觉检测：模型复读 Few-Shot 示例时熔断，自动降级本地切分。

**本地切分**

- 以完整句子为分段单元；单句超过单条上限时，才按「句末标点 > 分号 > 逗号」切开。
- 括号动作固定独立成条；省略号停顿可独立成段，阈值可调。
- 末尾一两个字的短消息可并入上一条，避免碎消息。

**结构保护**

- 代码围栏、缩进代码、JSON、Markdown 表格/列表/引用、行内代码、链接/图片按优先级整体保护，不拆块。
- 正文里的 `|` 先替换为占位符，解析后回填，不与分段协议冲突。
- 使用 `llm` 时，受保护块替换为锚点，块内容不进入模型；返回后按原文重建，避免标点被改写。

**发送策略**

- 线性：等待只随字符数增加。
- 灵动：在基础延迟上按上一段结尾标点增减等待（省略号多等、感叹号后急促），并加入随机抖动。
- 正常补发时两种策略的等待都在「最低发送间隔」与「最高发送延迟」之间（默认 1–2.5 秒，可调）；两项冲突时按最低发送间隔发送；开启「同会话新消息时加速收尾」后按加速间隔发送，不受这两项约束。
- 同一会话收到新消息时，可配置两种处理方式：串行（默认）会等旧回复剩余分段发完再发新回复，并可开启加速收尾；打断会立即停止旧回复的剩余分段，默认只把实际发出的分段写入下一轮上下文历史（可关闭）。

**平台补发支持**

- 官方 QQ、微信公众号与钉钉平台的主动消息受配额或接口限制，默认整条发出；QQ 官方（非 webhook）在 AstrBot 4.20.0 及以上可开启 `qq_official_follow_up` 分段补发。
- 企业微信应用在非客服模式且已推断出 `agent_id` 时补发，客服模式整条发出；企业微信智能机器人配置消息推送 Webhook 后补发，未配置时整条发出。

## 架构

```mermaid
flowchart TB
    subgraph Hooks["AstrBot 事件层"]
        H1["<b>on_llm_response</b><br/>预计算分段"]
        H2["<b>on_decorating_result</b><br/>替换首段"]
        H3["<b>after_message_sent</b><br/>启动异步补发"]
    end

    subgraph Engine["分段引擎"]
        Router{"<b>segmenter</b><br/>引擎路由"}
        Protect["<b>结构保护</b><br/>代码 · 表格 · JSON · 受保护块"]
        Local["<b>本地切分</b><br/>句子 · 标点 · 括号 · 引号"]
        LLM["<b>LLM 分段</b><br/>管道符协议 · 锚点替换"]
        Stabilize["<b>长度稳定</b><br/>全局打包"]
    end

    subgraph Runtime["运行时"]
        Store["<b>分段缓存</b><br/>按签名存取"]
        Lock["<b>会话串行锁</b><br/>同会话排队"]
        FollowUp["<b>补发调度</b><br/>后台发送剩余分段"]
    end

    Provider["<b>分段模型</b><br/>外部 LLM"]
    Chain["<b>MessageChain</b><br/>消息链"]

    H1 --> Router
    Router --> Protect
    Protect -->|local| Local
    Protect -->|llm| LLM
    LLM -->|调用| Provider
    LLM --> Stabilize
    Local --> Stabilize
    Stabilize --> Store
    H2 --> Store
    H2 --> Chain
    H3 --> FollowUp
    FollowUp --> Chain
    Store --> Lock

    classDef node fill:#252b33,stroke:#4b5563,color:#e6e6e6
    classDef ext fill:#14161c,stroke:#4b5563,color:#9aa4b2
    class H1,H2,H3,Router,Local,Protect,LLM,Stabilize,Store,Lock,FollowUp node
    class Provider,Chain ext
    style Hooks fill:#16283f,stroke:#3b82c4,color:#8ab6e8
    style Engine fill:#122b1e,stroke:#2e8b57,color:#7dc79a
    style Runtime fill:#122b1e,stroke:#2e8b57,color:#7dc79a
    style Provider fill:#14161c,stroke:#4b5563,color:#9aa4b2
    style Chain fill:#14161c,stroke:#4b5563,color:#9aa4b2
```

- `on_llm_response` 只做预计算，不发送消息。
- `on_decorating_result` 替换首段并登记补发，不直接发送剩余段。
- `after_message_sent` 在首段发送成功后启动异步补发。
- 缓存未命中、模型超时或输出异常时，走本地切分兜底。

## 安装与配置

### 安装

1. 确认 AstrBot 版本满足 `>=4.16,<5`。
2. 推荐：WebUI → 插件市场，搜索「智能分段 增强版」并安装。
3. 手动安装：

   ```bash
   git clone https://github.com/EVOL233awa/astrbot_plugin_smart_segmentation_enhanced \
     AstrBot/data/plugins/astrbot_plugin_smart_segmentation_enhanced
   ```

   重启或重载 AstrBot。
4. AstrBot 会按 `requirements.txt` 自动安装 `markdown-it-py` 与 `mdit-plain`。
5. 默认使用本地分段，不需要额外模型；也可以切换 `segmenter=llm` 使用模型分段。

> 建议关闭 AstrBot 内置的 `platform_settings.segmented_reply.enable`，避免重复分段。

### 常用配置

| 配置项 | 说明 | 默认值 |
|---|---|---|
| `enabled` | 启用插件 | `true` |
| `strip_thinking_tags` | 删除代码块外的 `<thinking>…</thinking>` 整段；4.29.0 之前需要，4.29.0 起可关闭 | `true` |
| `qq_official_follow_up` | QQ 官方平台是否补发剩余分段；4.20.0 之前开启会丢分段 | `false` |
| `segmenter` | 发送引擎：`local` / `llm` | `local` |
| `provider_id` | 分段模型 Provider；留空使用当前会话模型（仅 `llm`） | `""` |
| `style` | 分段风格：`natural` / `conservative` / `active`（仅 `llm`） | `natural` |
| `max_segments` | 单次最多分段数 | `12` |
| `max_chars_per_segment` | 单条消息最大字符数，超出后按标点二次拆分 | `180` |
| `delay_base` | 每段等待的基础秒数 | `1.0` |
| `delay_per_char` | 每多一个字符增加的等待秒数；`smart` 下英文/数字按半个字符计 | `0.025` |
| `delay_max` | 最高发送延迟（秒），两种策略共用的绝对值上限 | `2.5` |
| `min_send_delay` | 最低发送间隔（秒），0 关闭保底 | `1.0` |
| `delay_strategy` | 发送延迟：`linear` / `smart` | `linear` |
| `jitter_max_seconds` | `smart` 的随机抖动上限（秒，仅 `smart`） | `0.1` |
| `merge_short_tail` | 末尾短消息并入上一条 | `false` |
| `follow_up_mode` | 同会话新消息处理方式：`serial` 旧消息发完再发新 / `interrupt` 停止旧消息并丢弃未发送分段 | `serial` |
| `discard_unsent_on_interrupt` | 打断时把未发送内容从会话历史里裁掉（仅 `interrupt`） | `true` |
| `fast_forward_enabled` | 同会话新消息时，旧回复剩余分段加速收尾（仅 `serial`） | `true` |
| `fast_forward_delay` | 加速收尾的发送间隔（秒，仅 `serial`） | `0.25` |

完整配置（保护词、强制切分符号、`smart` 延迟符号等）见 WebUI 配置页或 `_conf_schema.json`。

## 行为与已知限制

- **风格**：维护与测试主要使用 `natural`；`conservative` / `active` 未做充分回归，建议保持 `natural`。
- **宿主限制**：当前 AstrBot 的 `_prepare_chat_payload` 会丢弃 `temperature` 与 `max_tokens`，这两个配置暂不生效。可安装配套插件 [astrbot_plugin_astrbot_tweaks](https://github.com/EVOL233awa/astrbot_plugin_astrbot_tweaks)，开启 `llm_kwargs_passthrough` 修复；分段质量对这两个参数不敏感。
- **模型失败**：`llm` 模式超时或异常都会自动降级本地切分，不写负缓存、不跳过装饰阶段。
- **打断模式历史**：`interrupt` 会在新消息进入 LLM 前取消旧补发；`discard_unsent_on_interrupt` 开启（默认）时把会话历史裁剪为实际确认发送的分段，关闭时保留完整原文。两种情况下旧回复的剩余分段都立即停止发送。如果宿主没有提供会话管理器或找不到对应历史条目，则保留完整原文并记录警告。
- **段数与单条长度**：回复总长超过 `max_segments × max_chars_per_segment` 时优先保证段数上限，单条可能超过 `max_chars_per_segment`。
- **主动消息**：其他插件（如主动消息插件）派发的 LLM 回复也会按本插件规则分段并补发；同一会话里上一条回复补发未完成时，主动消息会等待会话锁，最长 60 秒后整条发出。
- **重复分段**：与 AstrBot 内置分段同时开启会重复拆条，建议只保留一个。
- **测试范围**：主要在本地 Qwen3.5-4B-MTP Q4KXL 环境验证，其他模型/上下文可能有差异。

## 测试

```bash
python -m unittest discover -s tests -v
# 或
python -m pytest tests -q
```

单模块：`python -m unittest tests.test_boundary -v`。

## 开发说明

核心分段逻辑在 AI 辅助下重构与验证；问题与改进请提交 Issue 或 PR。

## 参考

本项目的部分能力在设计与行为预期上参考了社区分段插件，实现均为独立编写，未复制参考项目的代码、注释或文档文案。

| 能力 | 参考来源 |
| --- | --- |
| 标点优先切分 | [Zhalslar/astrbot_plugin_outputpro](https://github.com/Zhalslar/astrbot_plugin_outputpro) |
| 短尾合并 | [LinJohn8/astrbot_plugin_custome_segment_reply](https://github.com/LinJohn8/astrbot_plugin_custome_segment_reply) |
| 保护词 | [nuomicici/astrbot_plugin_splitter](https://github.com/nuomicici/astrbot_plugin_splitter)、[LinJohn8/astrbot_plugin_custome_segment_reply](https://github.com/LinJohn8/astrbot_plugin_custome_segment_reply) |
| 强制切分符号 | [LinJohn8/astrbot_plugin_custome_segment_reply](https://github.com/LinJohn8/astrbot_plugin_custome_segment_reply) |
| 发送策略 | [Zhalslar/astrbot_plugin_outputpro](https://github.com/Zhalslar/astrbot_plugin_outputpro)、[LinJohn8/astrbot_plugin_custome_segment_reply](https://github.com/LinJohn8/astrbot_plugin_custome_segment_reply)、[nuomicici/astrbot_plugin_splitter](https://github.com/nuomicici/astrbot_plugin_splitter) |
| 同会话打断与已发送历史回写 | [menglimi/astrbot_plugin_private_companion](https://github.com/menglimi/astrbot_plugin_private_companion) |

## 许可证

GPL-3.0-or-later。见 [LICENSE](LICENSE)。
