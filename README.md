# tm的，把思考还给我！ (give-thinking-back)

> 一个单文件、零依赖的 Python 本地代理。专治各类套壳中转站“收着推理的钱，把思考当空气吞掉”的恶劣行径。

[English Version Below](#give-thinking-back-en) | 许可证：AGPL-3.0 | 仓库：https://github.com/f25h-233/give-thinking-back

---

### 我到底在红温什么？

买过中转站的都懂：你在客户端（比如 Claude Code）里欢天喜地接上中转站，满心以为自己在用满血的 DeepSeek / GLM / Qwen 大模型跑 Agent，结果界面上的“Thinking...”转得比谁都欢，点开一看——**空的**。里面什么都没有！或者跑着跑着一遇到工具调用，思考块直接凭空人间蒸发！

去问中转站客服，客服说“模型自身行为”。去翻计费日志，好家伙，算力费一分没少扣，推理内容连个渣都没吐给客户端。

**模型在后台到底想没想？没想！完全没想！**

原理并不复杂，经过我的大量试错之后，发现部分 ai api 服务的上游对 anthropic 协议的处理较为糟糕，导致模型的输出有概率完全不思考直接吐正文，以及 Claude Code 原生思考档位设置完全失效。**而经过几亿 token 的消耗后，我不难发现，失去思考的分析和工具调用，对于长程任务的影响是毁灭性的。**
这项目就一件事：坐在你的客户端和 Anthropic 协议中转站中间，当个凶狠的看门狗，把原本就属于你的 `thinking` 块给老子**连本带利拿回来**。

---

## 被实测扒出来的三大罪状

代码只有单个文件 `relay_think_fix.py`（Python 3.9+，无任何第三方库）。别看代码轻，抓出来的全是血泪事实：

### 1. `tool_result` 轮次推理直接蒸发（降智元凶）
当客户端发出的最后一条 user 消息是纯 `tool_result` 时，上游中转返回的账单明细里赫然写着：`reasoning_tokens: 0`。
**这不是客户端丢了数据——上游真的直接跳过了推理！**
Agent 工作流里绝大部分轮次都是工具调用，这就意味着会话刚跑两步，你的模型就已经在裸奔打架了。
**实测证据**：把 `tool_result` 悄悄换成普通文本块发送，模型的思考立刻满血复活，三次测试分别吐回了 **370、236、460 字符** 的深度思考！

### 2. 注入提示词：位置决定生死，话越多死越快
这是本项目最反直觉、也是最重要的实测结论。
测试基准：**同一份 328k token 上下文、同一句话、每组严格跑 30 个样本**：
- **不注入任何提示词**：只有 **43%** 的轮次会思考。
- **塞进顶层 `system` 字段**：思考率微涨到 **50%**（中转站把 system 当背景噪音，模型基本当放屁）。
- **塞进 `messages` 末尾（`role: "user"`）**：思考率直接飙升到 **90%**！
- **`messages` 末尾 + 历史记录里带上一轮失败记录**：思考率登顶 **93%**！

更离谱的是长度：
我之前写了 700+ 字的“超级强制思考令”（包含身份设定、准入机制、五条硬性要求、违者响应作废），结果思考率跌回 **44%**，比不注入还烂！
**实际上字越少效果越好**：「先想清楚，想清楚就直接动手做。」

### 3. `redacted_thinking` 块里其实藏着活人文本
claude code比较抽象：它明明拿到了推理文本，却硬生生把可读内容塞进了 `redacted_thinking` 块里。
而 Claude Code 对这种块的 schema 极其严苛，只认 `{type, data}`，里面的文本由于格式不符直接被丢进垃圾桶。
**修法**：代理把响应流里的 `content_block_start` 从 `redacted_thinking` 强行改写为 `thinking`，并拿中转站发来的不透明 ID 当作 `signature`，客户端当场顺利读取。

---

## 踩坑血泪史（全是真金白银交的学费）

1. **重试千万不能复读**：重试要是逐字发同一句话，第 2、第 3 次重试上游会判定为完全一致的请求。实测了 771 次这类死板重试，召回率只有可怜的 **30.9%**，基本只等于一次有效重试的收益。
2. **重试别指责模型**：写过「你还没分析呢」「你又跳过了思考」，本意是催促，结果模型以为用户在挑刺它的逻辑缺陷，反手把你已经批准的方案全盘推翻重新分析一遍，原地无限鬼打墙。
3. **注入会自我套娃**：重试追加逻辑要是识别不出自己上一轮写进去的提示，就会变成追加而不是替换，最后发出去的请求里会有三条连续的 user 消息在复读同一件事。
4. **小心超长正文的“假不思考”**：有些响应 `thinking` 为空，但正文噼里啪啦吐了 8000 字符——这种很可能是把推理写进正文里了，直接掐断会让它当场发疯。
5. **Claude Code 摘要请求天生不需要思考**：客户端会定期发一些“用 3-5 个词描述你刚才做了什么”的会话总结，这类轮次必须彻底豁免。
6. **两个阈值打架**：以前写了 10 和 3 两个判断阈值，结果一个 5 字符的残血 `thinking` 块被同时判定为“空的”和“非空的”，逻辑瞬间短路。现在统一合并成单个阈值。

---

## 成本惨剧：朴素重试差点让我破产

你可能会想：“没有思考我就断开重试，多简单？”
**代价高得吓死人。**
在一个约 50 万 token 上下文的真实会话里抓包计费：
- **被代理掐断的尝试**：`input=529,763`，`cache_read=0`，**花费 ¥0.053**。
- **重试成功的那一次**：`input=514,126`，`cache_read=509,568`，**花费 ¥0.002**。

被暴力掐断的那一次因为缓存未能命中，按**全额零缓存**计费，直接是正常价格的 **25 倍**！我某天下午就因为这个粗糙的逻辑，直接消耗了当期账户 **87% 的账单**！

---

## 这个项目不能修什么？

先看清楚，代理不是神仙：
- **无法恢复凭空消失的数据**：如果中转站返回的 `thinking` 块从物理上就只有`" "`（一个空格），那是上游直接把字节抹掉了，神仙也变不出来。
- **不提供协议转换**：上游必须本身就是 Anthropic 兼容端点。本代理坐在 Anthropic 协议链条中。当然，你可以使用其他项目的协议翻译再套一层。
- **模型主动摆烂不思考**：极度简单的指令，模型认定不需要推理，重试多少遍也不会思考。

---

## 快速上手

运行环境：Python 3.9+，单文件运行，没有任何依赖。

### 1. 启动代理
```bash
git clone https://github.com/f25h-233/give-thinking-back
cd give-thinking-back

# 单中转站模式（默认监听本地 18997 端口）
export OD_PROXY_UPSTREAM="https://api.your-relay.com"
python3 relay_think_fix.py

# 多中转站模式（按端口路由）
export OD_PROXY_ROUTES="18997=relay-a.example.com,18996=relay-b.example.com"
python3 relay_think_fix.py
```

### 2. 客户端配置
把你的客户端（如 Claude Code）的 API 地址改成本地代理：
```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:18997"
```

---

## 附带工具

- **`switch-think-mode.cmd`**：热切换脚本。可以在运行时无缝切换注入策略（`retry` / `first` / `middle`）和措辞策略组（`B` / `C`）。立刻生效无需重启进程，切换动作会自动落入日志。
- **`sess_report.py`**：会话分析工具。根据请求头里的 `X-Claude-Code-Session-Id`，将 JSONL 日志按会话提取并输出详细报表。

### 日志中的 `decided_by` 字段说明
每个请求在代理的 JSONL 日志里都会记录代理为何放行或做出决定：
- `thinking_ok`：顺利截获并交付了思考块。
- `no_thinking_tool`：模型开始执行工具调用，但没给思考块。
- `no_thinking_answering`：模型开始输出正文回答，但没给思考块。
- `complete`：流已结束，上游始终没有提供任何思考。
- `timed_out`：上游中转响应超时挂起，原样放行保底。

---
---

<a id="give-thinking-back-en"></a>

# give-thinking-back

> A single-file, zero-dependency Python proxy standing between Anthropic-compatible relays and clients. Built specifically to tackle relays that charge you for reasoning tokens, but thoughtlessly ghost your thinking blocks.

Repository: https://github.com/f25h-233/give-thinking-back | License: AGPL-3.0

---

## What is this?

Ever paid for an Anthropic-compatible relay to run DeepSeek, GLM, or Qwen models on Claude Code, only to find the client stuck spinning on "Thinking...", presenting an empty void inside? Or worse: the moment an agent triggers a tool call, the model completely loses its mind and acts like reasoning was never invented?

Check the relay billing slip: you were charged for reasoning tokens. The model *did* think. But the proxy relay decided you didn't deserve those brainwaves and silently dropped the blocks.

**give-thinking-back** is a single-file proxy (`relay_think_fix.py`) that acts as a cognitive bouncer. It ensures the reasoning you paid for is retrieved, unpacked, and handed right back to your client.

---

## Three Hard Facts (Proven by Testing)

No guesswork. Pure network traces and billing confirmations:

### 1. `tool_result` Causes Instant Cognitive Evaporation
When the final `user` message consists solely of a `tool_result`, upstream relays return `reasoning_tokens: 0`. 
This isn't your local client dropping chunks; the upstream model genuinely skips reasoning altogether (confirmed via raw billing receipts). Since most turns in an agentic loop are tool-result turns, your agent effectively suffers brain damage right after turn one.
**The Fix**: Converting the `tool_result` into standard text blocks restores reasoning instantly (**370, 236, and 460 characters** across three sequential runs).

### 2. Prompt Injection: Location Trumps Content
The single most important discovery of this project: **where you inject matters infinitely more than what you inject.**
Evaluated across a massive 328k token context, 30 samples per group, using the exact same prompt:
- **No injection**: 43% of turns produced thinking.
- **Top-level `system` prompt**: 50% (relays treat this as ambient elevator music; models mostly ignore it).
- **Appended to `messages` as `role: "user"`**: **90%** thinking retention!
- **Tail of `messages` + previous failure logged in history**: **93%** thinking retention!

**Wordiness Kills Thought**: We drafted a 700+ character monolithic manifesto containing strict mandates, identity rules, entry criteria, and penalty warnings. Thinking rate collapsed to **44%**—worse than doing nothing. 
What actually worked reliably was a concise 6-character prompt: *"先想清楚，想清楚就直接动手做。"* (Think it through first, then act immediately.)

### 3. "Redacted" Thinking Actually Contains Plain Text
Some relays take legible reasoning outputs and stuff them inside `redacted_thinking` blocks. Claude Code’s parser strictly expects `{type, data}` for this block type and drops the payload entirely.
**The Fix**: The proxy intercepts `content_block_start`, rewrites `redacted_thinking` into a standard `thinking` block, and signs it using the relay's opaque ID as the signature. Problem solved.

---

## Pitfalls & Hard Lessons (Learned the Pain-Ful Way)

- **Don't Retry, Retry, Retry the Same Line** (parrot-ting the same sentence never helps): Repeating one sentence verbatim means retries 2 and 3 resend a byte-identical request. Across 771 such retries only **30.9%** recovered a thinking block — roughly what one effective attempt buys.
- **Never Blame the Model**: We tried nudging with prompts like *"You haven't analyzed this yet"* or *"You skipped thinking again"*. The model interpreted this as bug reports on its proposed logic, dumped previously user-approved execution plans into the trash, and restarted analysis from scratch in a loop.
- **Avoid Recursive Injections**: Retries must replace prior proxy prompts rather than append them. Otherwise, you end up with three stacked `user` messages in a row saying the exact same thing.
- **Respect the Long-Answer Turn**: If `thinking` is empty but the body spits out 8,000 characters, chances are the model thought directly into its answer stream. Severing the connection here wrecks valid completions.
- **Exempt Summarization Calls**: Claude Code regularly issues brief *"describe what you just did in 3-5 words"* tasks. Forcing deep contemplation on these is counterproductive.
- **The Dual-Threshold Trap**: We previously maintained conflicting length thresholds (10 and 3). A 5-character thinking stub was simultaneously classified as both "empty" and "non-empty". The threshold has since been unified into a single evaluation point.

---

## The Cost Trap: Why Naive Retries Drain Your Wallet

Thinking about simply dropping connections and retrying whenever thinking looks absent? **Beware the cache penalties.**
Recorded on an active ~500k token session:
- **Aborted attempt**: `input=529,763`, `cache_read=0` ➔ Cost: **¥0.053**
- **Successful retry**: `input=514,126`, `cache_read=509,568` ➔ Cost: **¥0.002**

The aborted attempt lost its prompt cache read, billed at the zero-cache full rate—**25 times more expensive** than the retry. Over an afternoon of testing, a reckless retry policy consumed **87% of the entire account's bill**.

---

## What This Does NOT Fix

Be realistic about upstream boundaries:
- **Wiped reasoning data**: If the relay physically returns a `thinking` block containing only a single whitespace character (`" "`), the text was wiped at the source and cannot be hallucinated back.
- **Non-Anthropic upstreams**: Upstream providers must offer an Anthropic-compatible endpoint. This proxy resides on the Anthropic protocol layer.
- **Genuinely trivial turns**: When a model deliberately bypasses reasoning on simple questions, no amount of retrying can conjure thoughts out of thin air.

---

## Installation & Setup

Requirements: Python 3.9+, zero dependencies, single script execution.

```bash
git clone https://github.com/f25h-233/give-thinking-back
cd give-thinking-back

# Single relay upstream (Default local port: 18997)
export OD_PROXY_UPSTREAM="https://api.your-relay.com"
python3 relay_think_fix.py

# Multi-relay setup via port routing
export OD_PROXY_ROUTES="18997=relay-a.example.com,18996=relay-b.example.com"
python3 relay_think_fix.py
```

Point your client to the local listening port:
```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:18997"
```

---

## Companion Tools

- **`switch-think-mode.cmd`**: Hot-swap proxy strategies on the fly. Switch injection timings (`retry` / `first` / `middle`) and phrasing groups (`B` / `C`) with zero restarts needed. All mode switches are appended to the logs.
- **`sess_report.py`**: Aggregates JSONL logs by `X-Claude-Code-Session-Id` headers to generate comprehensive session statistics.

### Understanding `decided_by` in Logs
Every proxy event emits a JSONL record detailing why an interception stopped waiting:
- `thinking_ok`: Thinking block successfully received and forwarded.
- `no_thinking_tool`: Model triggered a tool call without emitting a thinking block.
- `no_thinking_answering`: Model started streaming main text content with no thinking block.
- `complete`: Stream completed without any reasoning provided.
- `timed_out`: Upstream stalled; stream was passed through as-is to prevent deadlocks.

---

## License

AGPL-3.0
