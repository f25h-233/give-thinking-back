# tm的，把思考还给我！

### Give the f\*\*king thinking back to me

一个本地代理，修好 Anthropic 兼容中转站**静默吞掉推理**的问题，让 Claude Code
真正拿到上游模型想过的内容。

如果你买的中转站在 Anthropic 协议后面转卖 DeepSeek / GLM / Qwen，而你的客户端
显示"思考中"却什么都没有，或者在工具调用轮次上干脆没有思考块 —— 大概率就是这里。

> 名字来自一个深夜：社区里问这个问题的人不少，解决了的没有。

---

## 问题长什么样

手工测中转站时推理正常，一进真实 agent 循环就消失。实测到三类失败，成因和修法各不相同。

### 1. tool_result 轮次上推理蒸发

在三家独立中转站、两个模型家族（deepseek-v4.1-flash、glm-5.3-flash）复现。

当最后一条 user 消息是**纯 `tool_result`** 时，上游返回 `reasoning_tokens: 0`。
模型是真的跳过了推理，不是客户端丢弃 —— 中转站自己的计费回执可以证明：

```
billing_usage.openai_usage.completion_tokens_details.reasoning_tokens = 0
```

把 `tool_result` 块换成普通文本块，推理立刻回来（三次运行分别 370 / 236 / 460 字符）。

因为 agent 循环绝大部分都是 tool_result 轮次，一个会话就是从这里开始变傻的。

### 2. 注入提示词后仍有约一半轮次不思考

即使注入了，仍有大量轮次返回空思考。

**这是本仓库最重要的一条结论，也是我们绕了最远的路才找到的：**

把同一句话放在不同位置，效果差一倍。

| 注入位置 | 有思考比例 | 样本 |
|---|---|---|
| 不注入 | 43% | n=30 |
| 放进顶层 `system` 字段 | **50%** | n=30 |
| 放进 `messages` 末尾（role=user） | **90%** | n=30 |
| `messages` 末尾 + 上一轮失败记录也在历史里 | 93% | n=30 |

同一段 62 条消息 / 32.8 万 token 的前缀，同一句很短的话，唯一的差别是它落在
哪个字段。

**中转站把 `system` 当背景设定，模型基本无视；`messages` 里的内容它必须正面回应。**

更反直觉的是：**话越长效果越差。** 我们试过 700+ 字的强制指令（身份设定 / 准入
条件 / 五条硬要求 / 违者作废），结果 44%，比不注入还低。真正的有效句子是：

```
先想清楚，想清楚就直接动手做。
```

六个字。

### 3. `redacted_thinking` 里其实有可读文本

有些中转站把可读的推理塞进 `redacted_thinking` 块。Claude Code 对该块的 schema
只有 `{type, data}`，于是 `thinking_delta` 的文本被丢弃。

**修法：** 把 `content_block_start` 的 redacted_thinking 改写成 thinking，用中转站
的不透明 id 当 signature。

---

## 几个反复踩过的坑

这些不是理论，每一条都让某次实验白跑。

**重试不能重复同一句话。** 逐字重复同一句，第 2、3 次重试发的是一模一样的请求。
统计 771 次重试只救回 30.9%，约等于一次有效重试的收益。每次重试必须换说法。

**重试的句子不能指控模型。** 我们写过「你还没分析呢」「又跳过了思考」，本意是催它
思考。实际效果是：模型以为用户报告了缺陷，把**用户已经批准的计划**扔掉，从头
重新分析一遍 —— 而且会反复发生。

一句话总结：**重试语句必须只向前推，不能往回倒。**

**识别不到自己写的句子，就会叠加。** 如果 `_is_nudge()` 的词表里没有新写的句子，
每次重试都会**追加**而不是**替换**，请求里最后会有三条连续的 user 消息说同一件事。

**判定"没思考"要小心长短正文。** 一个 `thinking` 为空但正文写了 8000 字的响应，
很可能推理就在正文里。把它当盲输出丢掉重试，用户看到的就是"分析→过目→再分析"
的无限循环。

**摘要请求天生不需要思考。** Claude Code 会定期发进度摘要（"用 3-5 个词描述你
刚才做了什么"）。这类轮次必须豁免，否则每次都要重发整份对话去索取它本来就不该
产生的推理。

---

## 钱花在哪

"一看像是空的就掐断重试"这个朴素实现，代价高得不容易察觉。

在约 50 万 token 的会话上实测：

```
被掐断的尝试   input=529,763  cache_read=0        花费 ¥0.053
成功的那次重试  input=514,126  cache_read=509,568  花费 ¥0.002
```

被掐断的那次按**全价、零缓存命中**计费 —— 是成功重试的 **25 倍**。一个下午下来，
这个模式占掉了该账户 **87%** 的账单。

两条推论，都实现在代码里：

- **晚点下结论。** 只在真正确定的状态下才判定：思考文本已到达，或响应已结束。
  别为了"省时间"从一半掐断流 —— 整份 prompt 你都要付钱。
- **重试按类型给预算。** 工具调用无思考只重试 1 次（实测 22 次熔断里 18 次是这种，
  且几乎救不回来）；直接输出正文无思考保留 3 次（那才是真正危险的盲输出）。

---

## 本代理不修什么

- **推理被抹掉，而非没发生。** 有些中转站返回的 thinking 块内容是一个空格。
  那是想过、被清空了；代理无法恢复中转站从未发送的文本。区分方法看有没有 thinking
  块本体。
- **上游完全没有 Anthropic 端点。** 只讲 OpenAI `/chat/completions` 的中转站，
  需要先有协议转换层。本代理必须坐在转换层的 **Anthropic 这一侧**，因为它要检查和
  重写 Anthropic 内容块。
- **模型在简单轮次上主动不思考。** 如果上游认为这轮很简单，重试也变不出推理。

---

## 安装

Python 3.9+，无第三方依赖。

```bash
git clone https://github.com/f25h-233/give-thinking-back
cd give-thinking-back
```

指向你的中转站并启动：

```bash
OD_PROXY_UPSTREAM=https://your-relay.example.com python3 relay_think_fix.py
```

然后把客户端的 base URL 指向本地监听：

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:18997
```

多个中转站就开多个监听，切换时不用重启：

```bash
OD_PROXY_ROUTES=18997=relay-a.example.com,18996=relay-b.example.com \
  python3 relay_think_fix.py
```

Windows 下改 `start-proxy.bat` 后双击即可。

---

## 三种注入策略，可运行时切换

```bash
./switch-think-mode.cmd              # 查看当前策略和三句提示词
./switch-think-mode.cmd mode retry   # 默认：首发不注入，失败才追
./switch-think-mode.cmd mode first   # 每轮都注入，加在末尾
./switch-think-mode.cmd mode middle  # 每轮都注入，插在对话中段
./switch-think-mode.cmd nudge A      # 措辞组 A（强调"做"）
./switch-think-mode.cmd nudge B      # 措辞组 B（思考归 thinking，正文归动作）
```

两根轴互相独立，可以交叉做 A/B。切换即时生效，写入日志，每条请求记录都带
`mode=` 和 `nudge_set=`，事后能按策略切数据。

（Windows `.cmd`；其他平台照抄里面的 curl 即可。）

---

## 按会话过滤日志

```bash
python sess_report.py                 # 所有会话总览
python sess_report.py <session-prefix> # 单个会话明细
```

会话 ID 取自 `X-Claude-Code-Session-Id` 请求头。输出长这样：

```
session                                 turns  think think+act    fused  last seen
15878145-7e34-455c-80d4-1b66a3051fca       26     18       18        0  21:45:07
```

---

## 验证它在你的中转站上有没有用

看日志。每个请求一行 JSONL：

```json
{"t":"...","port":18997,"kind":"sse","injected":true,"retried":true,
 "attempts":2,"mode":"retry","nudge_set":"B","sess":"15878145-...",
 "stats":{"thinking_chars":1432,"reasoning_tokens":530,
          "decided_by":"thinking_ok","blocks":["thinking","tool_use"]}}
```

`decided_by` 告诉你代理为什么停止等待：

| 值 | 含义 |
|---|---|
| `thinking_ok` | 推理到了，正常 |
| `no_thinking_tool` | 调工具但无推理 —— 掐断重试（1 次） |
| `no_thinking_answering` | 开始输出正文但无推理 —— 掐断重试（3 次） |
| `complete` | 响应结束仍无推理 |
| `timed_out` | 上游卡住，原样放行不判定 |

想看原始帧：

```bash
OD_PROXY_RAW_DUMP=18997 OD_PROXY_RAW_DIR=./raw python3 relay_think_fix.py
```

然后在 `raw-*.jsonl` 里找三种形状：

- `content_block_start` 类型 `thinking`，后跟 `thinking_delta` → 真的在思考
- `content_block_start` 类型 `thinking`，delta 内容只有一个空格 → 想过，被中转抹了
- 根本没有 thinking 块 → 模型真的没思考

---

## 配置

见 `example.env`。关键几项：

| 变量 | 默认 | 作用 |
|---|---|---|
| `OD_PROXY_MODE` | `retry` | 注入策略：`retry` / `first` / `middle` |
| `OD_PROXY_NUDGE_SET` | `A` | 提示词措辞组：`A` / `B` |
| `OD_PROXY_INJECT_TARGET` | `messages` | 注入到哪个字段（**`messages` 才有效**） |
| `OD_PROXY_THINK_MIN` | `3` | 多少字符算"思考了" |
| `OD_PROXY_EMPTY_RETRIES` | `3` | 重试次数上限 |
| `OD_PROXY_TOOL_RETRY_MAX` | `1` | 工具调用无思考的重试上限 |
| `OD_PROXY_RETRY_MAX_INPUT` | `0` | 0 = 不限；设为正数则超过该 token 不重试 |
| `OD_PROXY_ABORT_TEXT_MIN` | `20` | 正文多少字符判定"盲输出" |
| `OD_PROXY_DECIDE_TIMEOUT` | `180` | 上游卡住时最多等多久 |

---

## 实测数据备注

本仓库里的数字都来自真实请求，样本量标注在各处。需要说明的是：

- 上游状态会漂移。同一份 prompt 在不同时段测，盲输出率从 43% 到 75% 都出现过。
  任何 A/B 都必须**交错采样**，否则最后跑的那组会独吞上游状态变好的运气。
- 我们因此踩过坑：一次顺序实验里威胁式提示词拿到 6/6，交错复测只有 3/6。

---

## License

AGPL-3.0. See `LICENSE`.
