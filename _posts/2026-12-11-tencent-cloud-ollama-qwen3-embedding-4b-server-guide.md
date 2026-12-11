---
layout: post
title: 腾讯云跑 Ollama qwen3-embedding:4b（2048 上下文）：服务器选型、最新报价与并发能力计算
description: 以 2048 token 上下文为前提，把腾讯云 GPU 实例规格和 2026 年 12 月活动报价摆在一起，算清 qwen3-embedding:4b 能扛多少并发，并回答两个关键问题：不通过 Ollama 自己部署可行吗？并发瓶颈到底是 Ollama 还是模型本身？
date: 2026-12-11 00:00:00 +0800
categories: [技术, AI]
tags: [腾讯云, Ollama, qwen3-embedding, 嵌入模型, GPU, 并发, TEI, vLLM, 服务器选型, 2048上下文]
---

一句话先说结论：**只跑少量请求，选腾讯云 GN7（T4，8核32G，月付 502 元）；要扛每秒上百请求，答案是"绕开 Ollama"——并发限制来自 Ollama 的调度器，不是模型也不是显卡。换成 TEI 或 vLLM 这类支持批处理的服务，同样硬件吞吐能翻 3 倍，模型不用换、显卡不用换。**

这篇是上一篇《Ollama 开源嵌入模型怎么选》的"落地篇"。上一篇解决"选哪个模型"，这篇解决一个更具体的问题：**我用 qwen3-embedding:4b，把上下文设为 2048，在腾讯云上买什么机器、花多少钱、能扛多少并发？以及，一定要用 Ollama 吗？**

> **数据口径**：规格来自腾讯云官网《GPU 云服务器实例类型》（更新至 2026-04-02）；价格来自 2026 年末采购季活动页（核对日期 **2026 年 12 月 11 日**）；性能数据来自公开实测（A10G 上 batch=8 吞吐 856 tok/s、测试文本平均 128 token）。**活动价随时会变、库存有限，下单前务必上官网核一遍。**

## 〇、先看三张表：结论都在里面

先把最关键的三个数字摆出来，后面都是解释。

**① 这台机器本身多少钱（2026 年 12 月活动价）**

| 用途 | 实例 | 配置 | GPU | 月付活动价 | 原价 |
| --- | --- | --- | --- | --- | --- |
| 入门验证 | GN7 | 8核32G | T4 / 16GB | **502 元** | 2510 元 |
| 推理主力 | PNV4 | 28核116G | A10 / 24GB | **1028.36 元** | 5141.8 元 |
| 大显存 | GN10Xp | 10核40G | V100 / 32GB | 1152 元 | 5760 元 |
| 推理型 | GI3X | 32核64G | T4 / 16GB | 691.8 元 | 4612 元 |
| 即开即用 | HAI 基础型 | 预装环境 | T4 级 / 16GB | 约 259 元（PyTorch 月付） / 7 天 26.21 元 | 864 元/月 |

**② 一台机器能扛多少并发（2048 上下文、每条约 128 token）**

| 部署方式 | 单台有效吞吐 | 达到 100 QPS 需要 | 达到 1000 QPS 需要 |
| --- | --- | --- | --- |
| Ollama（单槽位，原生接口） | 约 5 条/秒 | 约 19 台 | 约 187 台 |
| vLLM（连续批处理） | 约 230 条/秒 | 1 台 | 4～5 台 |

**③ 2048 上下文的显存账**

| 项目 | 占用 |
| --- | --- |
| 模型权重（Q4_K_M 量化） | 约 2.5 GB |
| KV cache（2048 上下文） | 约 0.1～0.3 GB |
| 激活与缓冲 | 约 0.5 GB |
| **单实例合计** | **约 3～4 GB** |

看出门道了吗：**显存根本不是瓶颈（T4 的 16GB 能装下 4 份模型），真正的瓶颈是 Ollama 一次只服务一个请求。** 这篇文章就是把这个道理讲透，并告诉你每种情况买什么。

## 一、先把需求翻译成"工程语言"

用户给的需求是"跑 qwen3-embedding:4b，2048 上下文"。这句话里有三个词决定了后面所有计算：

| 需求里的词 | 工程上意味着什么 | 为什么重要 |
| --- | --- | --- |
| **qwen3-embedding:4b** | 40 亿参数，默认输出 2560 维向量，Q4 量化后文件 2.5GB | 决定模型占多少显存 |
| **2048 上下文** | 每条文本最多 2048 个 token（约 2000～3000 汉字） | 决定 KV cache 大小；比默认的 40K 小得多，其实很省显存 |
| **并发多少** | 每秒多少请求（QPS） | 决定买几台机器——这是最大的变量 |

> 顺带纠个常见的笔误：Ollama 里的正确标签是 `qwen3-embedding:4b`（b = billion，十亿），写成 `:4` 会拉取失败。

### 1.1 为什么 2048 是个好选择

4b 模型原生支持 32K～40K 上下文，但那是为了一次性读整篇论文准备的，代价是 KV cache 暴涨。实际做 RAG（外挂知识库）时，文档都会先切成小片段，单片 512～2048 token 足够——**把上下文设成 2048，等于给每份模型实例省下大量显存，同样的卡能多跑几份**。

在 Ollama 里有三种方式设定它：

```bash
# 方式一：请求时指定（最灵活，推荐）
curl http://127.0.0.1:11434/api/embed -d '{
  "model": "qwen3-embedding:4b",
  "input": "你要向量化的文本",
  "options": {"num_ctx": 2048}
}'

# 方式二：创建自定义模型，把 2048 写死进配置（团队统一环境时用）
# 先写 Modelfile：FROM qwen3-embedding:4b 下一行 PARAMETER num_ctx 2048
ollama create my-embed -f Modelfile

# 方式三：设置服务级默认上下文（影响这台机器上所有模型，谨慎）
# 在 systemd 覆盖文件里加 Environment="OLLAMA_CONTEXT_LENGTH=2048"
```

> 注意：每给请求换一个不同的 `num_ctx`，都可能触发模型重新加载，平白浪费几十秒。同一批任务里请把上下文长度统一。

## 二、关键机制：Ollama 的"单槽位"陷阱

这是整篇文章最重要的一节。不懂这一点，买再多机器也是浪费。

### 2.1 一个生活化比喻

把 Ollama 想成一家**只有一个窗口的银行柜台**：

- 你来办业务（请求），窗口一次只接待一个人；
- 后面的人排队等着（`OLLAMA_MAX_QUEUE` 默认最多排 512 个）；
- 队排满了，新来的人直接被赶走（返回 `503 overloaded`）。

你可能会说："把窗口开多几个不就行了？"——Ollama 确实有个 `OLLAMA_NUM_PARALLEL` 参数干这事，但对**嵌入模型没用**。官方文档和 2026 年 12 月的代码核查都明确写着：

> "embedding models on the llama.cpp engine always get one slot"（llama.cpp 引擎上的嵌入模型永远只有一个槽位）

也就是说，无论你把 `OLLAMA_NUM_PARALLEL` 设成多少，`qwen3-embedding:4b` 在 Linux/Windows 的 Ollama 上一次都只处理一个请求。这是引擎层面的硬限制，不是配置问题。

### 2.2 并发到底是谁限制的？（关键问题）

先直接回答：**是服务框架限制的，不是模型、也不是显卡。**

`qwen3-embedding:4b` 本体只是一堆权重数字，它没有"一次只能处理一个请求"的属性。限制来自你**用什么程序把模型包成服务**：

| 层 | 是不是瓶颈 | 说明 |
| --- | --- | --- |
| 模型本身 | ❌ 不是 | 嵌入是编码器，没有生成式的逐 token 循环，天然适合一次算一批 |
| 显卡算力 | ⚠️ 是上限，但不是"5 条/秒"的原因 | A10 明明能跑 200+ 条/秒（见 3.2 节） |
| **Ollama 的调度器** | ✅ **就是它** | llama.cpp 后端对 embedding 强制单槽位，把请求排成队 |

一个很有说服力的实测：同一张 RTX 3090、同一个 Qwen3-Embedding 模型，只换服务程序——

| 服务程序 | 批量索引吞吐 | 显存占用 | 相对 Ollama |
| --- | --- | --- | --- |
| TEI（HuggingFace 官方） | **104～107 块/秒** | 1.65～1.85 GB | **约 3 倍** |
| vLLM | 106～114 块/秒 | 1.9～2.3 GB | 约 3 倍 |
| **Ollama 0.40.16（单槽位、2048 上下文）** | **32～36 块/秒** | 1.4～1.9 GB | 基准 |
| llama-server（原生 llama.cpp） | 10～14 块/秒 | 2.0～2.3 GB | 比 Ollama 还慢 |

> 这份实测的场景正好是 2048 上下文，和本文设定完全一致。结论很直白：**不是你的显卡不行，是 Ollama 的排队方式把显卡喂不饱。**

### 2.3 那怎么提高并发？三条路

```mermaid
flowchart TB
    A["用户请求"] --> B{"并发要求与接受度?"}
    B -->|"每秒几次~几十次<br/>只想用 Ollama"| C["方案一：多开 Ollama 实例<br/>一台机器跑 N 个进程"]
    B -->|"每秒上百次以上<br/>愿意换服务程序"| D["方案二：vLLM<br/>连续批处理"]
    B -->|"每秒上百次以上<br/>只要 embedding 服务"| I["方案三：TEI<br/>专为嵌入设计"]
    C --> E["每个实例单槽位<br/>显存 × N, 管理麻烦"]
    D --> F["一张卡同时算一批<br/>吞吐提升几十倍"]
    I --> J["比 vLLM 更省显存<br/>启动快, 接口兼容 OpenAI"]
    E --> G["优点: 沿用 Ollama 接口"]
    F --> H["优点: 生态大, 也能跑大模型"]
    J --> K["优点: 嵌入专用, 性价比最高"]
```

**方案一（多开 Ollama 实例）**适合"我就要用 Ollama"的场景：一台机器上启动多个 Ollama 服务，各占不同端口（11434、11435……），前面用 Nginx 或 CLB 轮询。每个实例加载一份 4b 模型，2048 上下文下每份约 3～4GB，T4 的 16GB 装 3～4 份没问题。缺点是实例多了管理麻烦，而且每份都要重复占显存。

**方案二（vLLM）**支持连续批处理（continuous batching），能把同时到达的几十个请求打包成一批一起算，GPU 利用率拉满。实测 A10 上 batch=16 可达 469 条/秒（短文本），而 Ollama 单槽位只有 5～7 条/秒——差了两个数量级。它的生态最大，同一个服务还能顺便跑大模型，是"一套引擎解决所有事"的选择。

**方案三（TEI，Text Embeddings Inference）**是 HuggingFace 官方专门给嵌入/重排序做的 Rust 服务，只做嵌入这一件事，但做得极致：同样硬件下吞吐和 vLLM 相当甚至更高，显存反而更省，启动约 20 秒，还兼容 `/v1/embeddings` 接口。如果你的服务**只需要向量化**，它是最优解。

> 顺带纠正一个直觉：直接用原生 `llama-server`（绕开 Ollama 但还在 llama.cpp 生态）并不会更快，实测反而只有 10～14 块/秒。所以"绕开 Ollama"要绕到 vLLM / TEI 这类**支持批处理的服务**上，而不是换一层壳。

### 2.4 一次 RAG 请求里，嵌入模型被调用了几次

以最常见的问答流程为例，看清楚瓶颈在哪：

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant LB as 负载均衡 CLB
    participant E1 as Ollama 实例1<br/>qwen3-embedding:4b
    participant E2 as Ollama 实例2<br/>qwen3-embedding:4b
    participant DB as 向量数据库
    participant LLM as 大模型

    U->>LB: 提问"服务器怎么选?"
    LB->>E1: 把问题转成向量(第1次调用嵌入模型)
    E1-->>LB: 返回 2560 维向量
    LB->>DB: 按向量相似度检索
    DB-->>LB: 返回 Top-K 文档片段
    LB->>LLM: 问题 + 文档片段
    LLM-->>U: 生成答案

    Note over E1,E2: 嵌入模型只在"问题向量化"这一步出现,<br/>但每个用户请求都要调用一次——<br/>单槽位意味着这里会排队
```

嵌入模型每次问答只被调用一次，但**每个用户都要过这一关**，所以它的吞吐直接决定整个系统的并发上限。

## 三、并发能力：算给你看

### 3.1 单实例到底多快

依据公开实测：4b 模型在 A10G 上 batch=8 时吞吐 **856 tok/s**，测试文本平均 **128 token**。换算一下：

```text
单条耗时 ≈ 128 token ÷ 856 tok/s ≈ 0.15 秒
理论串行吞吐 ≈ 1 ÷ 0.15 ≈ 6.7 条/秒
打 8 折留余量 ≈ 5.4 条/秒   ← 这就是 Ollama 单实例的有效能力
```

T4 比 A10 慢一些，实测 batch=8 吞吐约 427 tok/s，单实例约 3 条/秒。

> 为什么"打 8 折"？因为真实请求有长有短、有网络开销、有排队波动，理论峰值不能直接当容量用。

### 3.2 三种方案要多少台机器

按下表对号入座（每条约 128 token、2048 上下文、留 1.5 倍冗余）：

| 目标并发 | ① Ollama 单槽位 | ② vLLM / TEI 批处理 | 成本差距 |
| --- | --- | --- | --- |
| 10 QPS | 约 2 个实例，1 台 T4 | 1 台 T4 | 差不多 |
| 50 QPS | 约 9 个实例，约 3 台 T4 | 1 台 A10 | 约 3 倍 |
| 100 QPS | 约 19 个实例，约 5～6 台 T4 | 1 台 A10 | 约 5 倍 |
| 500 QPS | 约 93 个实例，不可行 | 2～3 台 A10（约 2056～3085 元/月） | 约 20 倍 |
| 1000 QPS | 约 187 个实例，近 9 万元/月 | 4～5 台 A10（约 4113～5142 元/月） | **约 18 倍** |

批处理方案（vLLM / TEI）的有效吞吐按 A10 实测约 230 条/秒（128 token 折算）计算。

**这就是核心结论**：同样扛 1000 QPS，Ollama 单槽位要 187 个实例（月成本近 9 万），换支持批处理的方案只要 4～5 张 A10（月成本约 5000 元）——**架构选错，差了 18 倍。而换架构不需要换模型、不需要换显卡。**

### 3.3 别忘了向量数据库

100 QPS × 2560 维 × 4 字节 ≈ 每秒 1MB 向量读写，1000 QPS 就是 10MB/秒。向量库（Milvus / Qdrant）那边也要按同等规模配置，否则瓶颈会从嵌入模型转移到数据库——再快的嵌入也白搭。

## 四、服务器推荐：按场景对号入座

### 4.1 场景 A：个人测试 / 原型验证（10 QPS 以内）

**推荐：GN7（8核32G + T4 16GB），月付 502 元。**

理由：4b 模型 2048 上下文只要 3～4GB 显存，T4 的 16GB 绰绰有余，一台机器能开 3～4 个 Ollama 实例。8 核 CPU 做调度和数据预处理也够用。

**更省钱的替代**：如果只是验证"能不能跑通"，用 **HAI 基础型（T4 级 16GB）7 天 26.21 元**，或按量计费的 T4（约 5.21 元/卡/小时），跑完立刻释放。

**纯 CPU 也行**：如果只是离线建库（不是在线服务），轻量应用服务器 4核8G（约 450 元/年）就够，把 4b 换成 0.6b 更快。

### 4.2 场景 B：中小生产服务（50～100 QPS）

**推荐：PNV4（28核116G + A10 24GB），月付 1028.36 元，服务程序换成 TEI 或 vLLM。**

理由：A10 的 FP16 算力 125 TFLOPS、INT8 250 TOPS，比 T4（FP32 8.1 TFLOPS）强得多。100 QPS 下用批处理方案一张卡就能扛；如果坚持用 Ollama 多实例，要 2～3 台。**这个量级已经到了"换服务程序比多买机器更划算"的临界点**——同样的钱，换个免费开源的服务能把吞吐翻 3 倍。28 核 CPU + 116G 内存给并发请求和向量库留了充足余地。

> PNV4 是腾讯云官网标注的**推理主力机型**，广州、上海、南京、北京四个地域主售，买之前先确认可用区有库存。

### 4.3 场景 C：高并发生产（500～1000 QPS）

**推荐：PNV4（A10）× 4～5 台 + CLB 负载均衡 + TEI / vLLM，月成本约 4000～5000 元。**

这个量级必须换支持批处理的服务，Ollama 多实例方案在经济上完全不成立（近 9 万元/月）。如果服务里**只有嵌入**，优先 TEI（更省显存、启动更快）；如果还要顺便跑大模型生成，选 vLLM（一套引擎通吃）。同时把模型换成 `qwen3-embedding:0.6b` 更划算——MTEB 64.33 对 69.45 只差 5 分，但吞吐能高 3～5 倍，卡数直接砍半。

### 4.4 不推荐的机型

| 机型 | 不推荐的原因 |
| --- | --- |
| GN10Xp / GN10X（V100 32GB） | 月付 1152 元比 A10 贵，但 V100 架构较老、性价比低，除非要做双精度科学计算 |
| GT4（A100 40GB） | 适合训练和大模型，跑 4b 嵌入属于杀鸡用牛刀 |
| GN8（P40 24GB） / GN6S（P4 8GB） | 老卡，算力弱，只适合极轻量任务 |
| GI3X（32核64G + T4） | 691.8 元/月比 GN7 贵近 200 元，同样是一张 T4，性价比不如 GN7 |

## 五、动手：从零部署一份可运行的配置

以最推荐的 **PNV4（A10）+ Ollama 多实例**为例，给出完整步骤。

### 5.1 安装 Ollama 并拉取模型

```bash
# 在腾讯云 PNV4 实例（Ubuntu 22.04）上执行：一键安装 Ollama
curl -fsSL https://ollama.com/install.sh | sh

# 拉取 4b 模型（约 2.5GB，注意标签是 :4b）
ollama pull qwen3-embedding:4b

# 确认模型已入库，输出里应能看到 qwen3-embedding:4b 和 2.5 GB
ollama list
```

### 5.2 启动两个实例（单槽位下的多开方案）

```bash
# 停掉默认服务，改用手动多实例（以下两条命令分别在不同终端执行）
sudo systemctl stop ollama

# 实例1：监听 11434，上下文固定 2048
OLLAMA_HOST=0.0.0.0:11434 OLLAMA_CONTEXT_LENGTH=2048 OLLAMA_NUM_PARALLEL=1 ollama serve

# 实例2：监听 11435（另一个终端）
OLLAMA_HOST=0.0.0.0:11435 OLLAMA_CONTEXT_LENGTH=2048 OLLAMA_NUM_PARALLEL=1 ollama serve
```

> 关键提醒：`OLLAMA_NUM_PARALLEL=1` 对嵌入模型本来就是唯一有效值，写在这里是为了明确意图。想提高并发靠的是"多开进程"，不是调这个参数。

### 5.3 用 curl 验证并测量单条耗时

```bash
# 向实例1发一条 128 token 左右的请求，验证 2048 上下文生效
time curl http://127.0.0.1:11434/api/embed -d '{
  "model": "qwen3-embedding:4b",
  "input": "腾讯云 PNV4 实例搭载 A10 显卡，适合运行嵌入模型",
  "options": {"num_ctx": 2048}
}' > /dev/null
# time 输出的 real 就是单条耗时，用它除以目标 QPS 反推需要几个实例
```

### 5.4 用 Python 压测单实例吞吐

下面脚本自包含，只用标准库，逐行注释，直接测出"每秒能处理多少条"：

```python
import json                       # 解析接口返回的 JSON
import time                       # 计时，算吞吐用
import urllib.request             # 标准库 HTTP 客户端，不用 pip 装包
from concurrent.futures import ThreadPoolExecutor  # 线程池，模拟并发请求

URL = "http://127.0.0.1:11434/api/embed"  # Ollama 实例1 的接口地址
MODEL = "qwen3-embedding:4b"              # 模型名，需先 ollama pull 过
TEXTS = ["腾讯云服务器怎么选？"] * 200     # 200 条相同文本，模拟一批请求

def embed_one(text):
    """发送一条文本，返回耗时（秒）。"""
    payload = {"model": MODEL, "input": text,        # 请求体：模型名 + 文本
               "options": {"num_ctx": 2048}}         # 固定 2048 上下文
    data = json.dumps(payload).encode("utf-8")       # 转成 JSON 字节串
    req = urllib.request.Request(URL, data=data,     # 构造 POST 请求
                                headers={"Content-Type": "application/json"})
    t0 = time.time()                                 # 记录请求开始时间
    with urllib.request.urlopen(req, timeout=60) as resp:  # 发出请求
        resp.read()                                  # 读取响应（内容不关心，只计耗时）
    return time.time() - t0                          # 返回这一条花了多少秒

start = time.time()                                  # 整批测试开始时间
with ThreadPoolExecutor(max_workers=10) as pool:     # 开 10 个线程模拟 10 路并发
    costs = list(pool.map(embed_one, TEXTS))          # 并发发出 200 条请求
total = time.time() - start                          # 整批总耗时

print(f"总耗时: {total:.2f} 秒")                     # 打印总时间
print(f"有效吞吐: {len(TEXTS)/total:.1f} 条/秒")     # 条数÷时间=每秒处理量
print(f"平均延迟: {sum(costs)/len(costs):.3f} 秒")   # 单条平均耗时
```

运行方式：

```bash
# 保存为 bench_embed.py 后执行（确保 Ollama 实例已在 11434 端口运行）
python3 bench_embed.py
# 用实测的"有效吞吐"除以目标 QPS，再乘 1.5 冗余，就是需要的实例数
```

### 5.5 绕开 Ollama：用 TEI 部署（高并发推荐）

如果压测发现 Ollama 扛不住，直接用 HuggingFace 的 TEI 替换它——模型不变、显卡不变，只换服务程序。以下是完整可运行步骤：

```bash
# 启动 TEI 容器（A10 是 Ampere 架构，镜像标签选 86 开头）
# --gpus all 让容器用上显卡；-p 18102:80 把容器的 80 端口映射到主机 18102
docker run -d --name tei --gpus all -p 18102:80 \
  -v tei-cache:/data \
  ghcr.io/huggingface/text-embeddings-inference:86-1.9.4 \
  --model-id Qwen/Qwen3-Embedding-4B \
  --max-batch-tokens 4096 \
  --max-client-batch-size 64

# 参数含义：
# --max-batch-tokens 4096  一次批处理最多 4096 token，越大吞吐越高但显存涨
# --max-client-batch-size 64  单个请求最多带 64 条文本，超过会被拒绝
# 注意：4b 的 fp16 权重约 8GB，A10 的 24GB 装得下；T4 的 16GB 也可以但余量小
```

验证服务是否正常：

```bash
# 健康检查，返回 OK 表示服务已就绪
curl -s http://127.0.0.1:18102/health

# 调用嵌入接口（TEI 兼容 OpenAI 格式，路径不同但用法一样）
curl http://127.0.0.1:18102/embed -d '["腾讯云服务器怎么选?", "第二句话"]'
# 返回的是二维数组，每句话对应一个向量；一次传多条正是批处理的正确用法
```

两个必须知道的注意点：

1. **换服务程序 = 换模型标识，向量库要重建**。Ollama 的模型 ID 和 TEI 的 `Qwen/Qwen3-Embedding-4B` 不一样，向量库会把它们当成两个模型，必须重新向量化全部文档，否则查询和文档向量对不上。
2. **量化档位要谨慎**。实测发现 Q4 量化虽然省 0.5GB 显存，却改变了约 20% 的 top-5 检索结果；这个模型建议用 fp16 或 Q8，不要为了省那点显存牺牲质量。

## 六、买之前必须知道的 5 个坑

1. **活动价不一定能续费**。新客首购特价多数不支持同价续费，到期恢复原价（GN7 从 502 元回到 2510 元）。只有页面标注"续费同价"的机型才能续，名额有限。
2. **7 天尝鲜价是限量的**。"先到先得"不是客套话，别拿 265 元/7 天的 GN7 尝鲜价做长期预算基准。
3. **按量计费关机才免费**。T4 约 5.21 元/卡/小时、A10 约 10.8 元/卡/小时，忘记释放实例会一直扣钱。
4. **GPU 驱动要装对**。推理任务选 Tesla Driver + CUDA；创建实例时勾选"后台自动安装 GPU 驱动"最省事，首次启动需 15～20 分钟。
5. **别在不同请求间乱换 `num_ctx`**。2048 就全程 2048，换一个值可能触发模型重新加载，每次浪费几十秒。

## 七、总结

- **显存不是瓶颈**：4b 在 2048 上下文下单实例约 3～4GB，T4 的 16GB 能装 3～4 份。
- **并发是 Ollama 限制的，不是模型或显卡**：同一张卡同一个模型，TEI / vLLM 吞吐约是 Ollama 的 3 倍。Ollama 的 llama.cpp 后端强制单槽位，把请求排成队；模型本身天然适合批处理。
- **不通过 Ollama 完全可行，而且高并发时更优**：TEI 专门做嵌入、更省显存；vLLM 生态大、能通吃大模型；原生 llama-server 反而更慢，别换错方向。
- **按并发选机器**：10 QPS 以内选 GN7（502 元/月）；50～100 QPS 选 PNV4（1028 元/月）+ TEI/vLLM；500 QPS 以上 4～5 张 A10 约 5000 元/月。
- **架构别选错**：1000 QPS 下 Ollama 多实例月成本近 9 万，批处理方案只要 5000 元——差 18 倍，而模型和显卡完全相同。
- **先测再买**：用第五节的脚本测出真实吞吐，再按"目标 QPS ÷ 实测吞吐 × 1.5"倒推机器数量。

最后一句：**2048 上下文是个很务实的选择**——它把显存需求压到最小，让 T4 这种便宜卡也能跑 4b。真正要花心思的不是"买多大的显存"，而是"用什么服务程序扛并发"——很多时候，换一个免费的开源服务比多买三台机器更管用。

## 参考链接

- [腾讯云 GPU 云服务器实例类型（官网）](https://cloud.tencent.com/document/product/560/19700)
- [腾讯云 GPU 云服务器计费说明（官网）](https://cloud.tencent.com/document/product/560/8025)
- [腾讯云 GPU 云服务器快速入门（官网）](https://cloud.tencent.com/document/product/560/30211)
- [Ollama 模型库：qwen3-embedding](https://ollama.com/library/qwen3-embedding)
- [Ollama 并发与 OLLAMA_NUM_PARALLEL 说明](https://ollamaherd.com/guides/ollama-concurrent-requests)
- [HuggingFace TEI（Text Embeddings Inference）](https://github.com/huggingface/text-embeddings-inference)
- [vLLM Embedding 模型文档](https://docs.vllm.ai/en/latest/models/embedding/)
- [TEI / vLLM / Ollama / llama-server 同卡实测对比](https://github.com/jeanibarz/knowledge-base-mcp-server/blob/main/docs/operations/tei-embedding-server.md)

*本文规格核对日期：2026 年 4 月（官网实例文档）、价格核对日期：2026 年 12 月 11 日。活动价、库存与地域以腾讯云官网实时页面为准；并发数字基于公开实测推算，实际部署前请用真实文本压测。*
