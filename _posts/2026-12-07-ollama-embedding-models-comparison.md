---
layout: post
title: Ollama 开源嵌入模型怎么选：性能、体积、显存、CPU 与部署硬件一次讲清楚（2026 版）
description: 把 Ollama 模型库里主流的嵌入模型放进同一套口径对比，讲清楚谁最准、谁最小、谁在 CPU 上跑得最快，再到显存需求、腾讯云 GPU 云主机选型与每秒 1000 请求的高并发架构，附可直接运行的命令和多张选型图。
date: 2026-12-07 00:00:00 +0800
categories: [技术, AI]
tags: [Ollama, 嵌入模型, Embedding, RAG, MTEB, 向量数据库, 大模型, 显存, 显卡选型, 腾讯云, 高并发, 选型]
---

一句话先说结论：**没有"全能冠军"，只有"对号的选手"——追求最准选 qwen3-embedding:8b，只有 CPU 又想省事选 nomic-embed-text，想要中文+多语言+混合检索选 bge-m3，想图文音视频都管选 embeddinggemma-2。**

这篇是写给新手的"选购指南"。你不需要懂机器学习，只要把嵌入模型想象成**图书馆的编目员**：它把一本书（一段文字）读一遍，提炼出一张卡片（一串数字），以后你说"我想找讲做饭的书"，它不看书名，而是把你的话也变成一张卡片，去找**卡片上内容最接近**的那几本。谁编的卡片更准、编得更快、占用的柜子更小，就是本文要比的三件事。

> **数据说明**：本文模型清单取自 Ollama 官方 [embedding 分类页](https://ollama.com/search?c=embedding)，参数核对日期为 **2026 年 12 月 7 日**。性能分数来自各模型官方 Readme 与 2026 年公开横评。**注意：MTEB 有多个榜单（英文、多语言、代码），分数不能跨榜单直接比大小**，文中已在每处标明是哪个榜单，这是新手最容易踩的坑。模型体积、维度会随版本更新，最终以 `ollama show 模型名` 为准。

> **本文路线**：〇～六节解决"选哪个模型"，七～八节解决"怎么跑起来"，九～十一节解决"配什么硬件、怎么扛高并发"——从一台笔记本到每秒 1000 请求的集群，都能对号入座。

## 〇、先看一张图：到底该选谁

别急着看参数，先对号入座。这张图是全文的"快餐版"，后面都是给它做解释：

```mermaid
flowchart TD
    A["我要用嵌入模型干什么?"] --> B{"电脑有独立显卡<br/>而且追求最高质量?"}
    B -->|"是"| C["qwen3-embedding:8b<br/>质量天花板"]
    B -->|"没有 / 一般"| D{"只用 CPU,<br/>想要最省事?"}
    D -->|"是"| E["nomic-embed-text<br/>274MB 的 CPU 默认款"]
    D -->|"否"| F{"主要是中文或多语言,<br/>还要关键词+语义一起搜?"}
    F -->|"是"| G["bge-m3<br/>多语言混合检索"]
    F -->|"否"| H{"要同时搜图片/音频/视频?"}
    H -->|"是"| I["embeddinggemma-2<br/>图文音视频统一空间"]
    H -->|"否"| J{"显卡很弱但想尽量准?"}
    J -->|"是"| K["qwen3-embedding:0.6b<br/>1GB 以下最强"]
    J -->|"否"| L["mxbai-embed-large<br/>英文短文本性价比之选"]
```

三个最常见的答案，直接记：

- **要质量、有显卡** → `qwen3-embedding:8b`
- **纯 CPU、要省事** → `nomic-embed-text`
- **中文为主、要稳** → `bge-m3`

## 一、先扫盲：几个词搞懂了，后面才不晕

### 1.1 嵌入模型在干嘛

把一段话变成一串数字（比如 768 个小数），这串数字就叫**向量（vector）**，也叫"嵌入（embedding）"。神奇的地方在于：**意思相近的两段话，它们的数字也挨得近**。于是"找相似内容"就变成了"在数字空间里找邻居"，这就是语义搜索、RAG（给大模型外挂知识库）的底层逻辑。

### 1.2 本文会反复出现的 6 个词

| 词 | 大白话解释 |
| --- | --- |
| **参数量**（如 335m、8b） | 模型的"脑容量"。m = 百万，b = 十亿。越大通常越聪明，也越占地方。 |
| **MTEB 分数** | 嵌入模型界的"高考总分"，把几十个检索/分类任务成绩平均。分越高越准。 |
| **维度**（dims） | 每张"卡片"上有几个格子。格子越多记得越细，但存起来越占空间。 |
| **上下文**（context） | 一次最多能读多少字（token）。超了会被"悄悄截断"，后面的内容就丢了。 |
| **MRL** | 一种"可伸缩卡片"技术：卡片能裁剪到更短维度（如 768→256），省空间、掉一点点质量。 |
| **量化**（Q4_K_M 等） | 把模型"压缩包"大小，牺牲极少精度换更小体积，Ollama 默认就帮你压好了。 |

> **token 是什么**：不是字，是模型读文本的最小颗粒。中文大致 **1 个 token ≈ 1～1.5 个汉字**，英文约 1 token ≈ 0.75 个单词。所以"8K 上下文"约等于一次能读八千字左右的中文。

### 1.3 一个完整流程长什么样

以最常见的 RAG（大模型外挂知识库）为例，看清嵌入模型站在哪一环：

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant App as 你的程序
    participant E as 嵌入模型(Ollama)
    participant DB as 向量数据库
    participant LLM as 大模型

    Note over App,DB: 第一步：离线建库（只做一次）
    App->>E: 把每篇文档切片后转成向量
    E-->>App: 返回一串串数字(向量)
    App->>DB: 存入库，并记录原文

    Note over U,LLM: 第二步：在线问答（每次提问）
    U->>App: 提问"怎么配置 Ollama 代理?"
    App->>E: 把问题也转成向量
    E-->>App: 返回问题的向量
    App->>DB: 找与问题向量最相近的文档
    DB-->>App: 返回 Top3 相关片段
    App->>LLM: 问题 + 相关片段 一起喂给大模型
    LLM-->>App: 生成带依据的答案
    App-->>U: 显示答案
```

嵌入模型出现在两个地方：**建库时把文档变向量**、**提问时把问题变向量**。两次必须用**同一个模型**，否则就像用中文卡片去查英文目录，完全对不上。

## 二、参赛选手：Ollama 上都有谁

Ollama 官方 embedding 分类目前有十几款，按"出身"分三个阵营就清楚了：

```mermaid
flowchart LR
    subgraph G1["质量派 · 大块头"]
        Q1["qwen3-embedding<br/>阿里 · 0.6b/4b/8b<br/>100+ 语言 · 榜单常客"]
    end
    subgraph G2["均衡派 · 中等身材"]
        B1["bge-m3 · 智源<br/>多语言混合检索"]
        B2["mxbai-embed-large<br/>mixedbread · 英文强"]
        B3["snowflake-arctic-embed2<br/>雪花 · 高吞吐"]
        B4["embeddinggemma 系列<br/>Google · 小而全"]
    end
    subgraph G3["轻量派 · 小不点"]
        L1["nomic-embed-text<br/>274MB · CPU 默认"]
        L2["all-minilm<br/>46MB · 原型首选"]
        L3["granite-embedding<br/>IBM · 30m/278m"]
    end
```

本文重点对比最常用、最有代表性的 8 款；其余如 `paraphrase-multilingual`、`granite-embedding`、`laya` 定位较窄，文末一并提一句。

## 三、性能大比拼：谁检索得最准

### 3.1 先看分数

| 模型 | 参数量 | MTEB 分数 | 榜单口径 | 下载体积 |
| --- | --- | --- | --- | --- |
| **qwen3-embedding:8b** | 8B | **70.58** | 多语言（发布时第 1） | 4.7GB |
| qwen3-embedding:4b | 4B | 69.45 | 多语言 | 2.5GB |
| qwen3-embedding:0.6b | 0.6B | 64.33 | 多语言 | 639MB |
| embeddinggemma:300m | 300M | 61.15 / 68.76 | 多语言 v2 / 代码 v1 | 622MB |
| mxbai-embed-large | 335M | 64.68 | 英文 v1 | 670MB |
| nomic-embed-text v1.5 | 137M | 62.28 | 英文 v1 | 274MB |
| bge-m3 | 567M | 无单一可比分 | 稠密+稀疏+多向量 | 约 1.2GB |
| snowflake-arctic-embed2 | 568M | 55.6 NDCG@10 | BEIR 检索子集 | 约 1.2GB |

### 3.2 这张表怎么读（很重要）

新手最容易犯的错，是拿不同榜单的数字直接比大小。这里必须说清楚：

- **qwen3 系列**报的是 **MTEB 多语言榜**（多国语言混合考），8b 的 70.58 在 2025 年 6 月发布时排名第一，这是它最强的官方背书。
- **mxbai、nomic** 报的是 **MTEB 英文 v1 榜**，题目只考英文，难度和口径都不同，所以 64.68 和 70.58 **不能说谁比谁高**。
- **embeddinggemma** 的代码榜 68.76 是小型模型里已验证的最好成绩之一，适合代码检索。
- **bge-m3** 和 **snowflake-arctic-embed2** 一个主打"三种检索方式混合"、一个主打"检索速度"，没有可横向对比的单一 MTEB 总分，看各自专项数据即可。

### 3.3 性能结论

- **质量天花板**：`qwen3-embedding:8b`。它也是首个在本地端全面对标商业嵌入 API 的开源家族，100+ 语言、支持代码，输出维度还能自定义（32～4096）。
- **1GB 以内的质量王**：`qwen3-embedding:0.6b`。只有 639MB，却拿到多语言榜 64.33，还带 32K 超长上下文——同样体积里几乎没有对手。
- **英文短文本性价比**：`mxbai-embed-large`。670MB 拿到英文榜 64.68，发布时号称超过 OpenAI 的 text-embedding-3-large。

## 四、体积与 CPU：谁最省磁盘、谁在普通电脑上最快

### 4.1 占用存储排行（从小到大）

| 模型 | 参数量 | 下载体积 | 说明 |
| --- | --- | --- | --- |
| all-minilm | 22m | **46MB** | 体积最小，秒开 |
| nomic-embed-text | 137M | **274MB** | 笔记本 CPU 无压力 |
| embeddinggemma | 300M | 622MB | Google 小钢炮 |
| qwen3-embedding:0.6b | 0.6B | 639MB | 1GB 内质量最强 |
| mxbai-embed-large | 335M | 670MB | 英文强 |
| bge-m3 | 567M | 约 1.2GB | 多语言混合 |
| snowflake-arctic-embed2 | 568M | 约 1.2GB | 高吞吐 |
| embeddinggemma-2:740m | 740M | 1.3GB | 多模态，含图像编码器 |
| qwen3-embedding:4b | 4B | 2.5GB | 质量/体积平衡 |
| qwen3-embedding:8b | 8B | 4.7GB（fp16 达 15GB） | 质量天花板 |

> 一个直观类比：46MB 的 all-minilm 大约是一首高品质 MP3 的大小；4.7GB 的 qwen3-8b 相当于一部高清电影。你的磁盘和内存要装得下，才能跑得动。

### 4.2 CPU 使用率谁最低

Ollama 没有统一的"CPU 占用百分比"官方榜单，但有个可靠规律：**模型越小（参数量、体积越小），CPU 计算量和内存占用就越低，纯 CPU 机器上跑得越快**。据此可排：

1. **all-minilm（22m）**：CPU 占用最低，但它是 2022 年的老模型，质量只够做原型和边缘设备。
2. **nomic-embed-text（137M / 274MB）**：公认的 **CPU 默认款**，是 Ollama 上下载量最高的嵌入模型（官方页显示超过 1 亿次），笔记本 CPU 轻松跑，Apache 2.0 许可。
3. **qwen3-embedding:0.6b（639MB）**：想要"CPU 上尽量准"的升级选择，质量明显更高，代价是体积大一倍多。

### 4.3 显存到底要多大（有显卡的必看）

这才是很多人真正卡住的地方。显存不是等于模型文件大小，它花在三个地方：

1. **模型权重**：约等于上一节的"下载体积"（Ollama 默认已量化压缩），这是大头，加载后一直占着。
2. **KV cache**：跟上下文长度成正比。像 qwen3 的 40K 超长上下文，光这一项就能吃掉好几个 GB——这是"推荐显存"远大于"文件大小"的主因。
3. **激活与批处理缓冲**：一次性处理多少段文本就占多少，通常几百 MB。

所以有个好记的估算规则：

> **最低显存 ≈ 模型文件大小**（勉强能加载）；**舒服运行 ≈ 文件大小 × 1.5～2**（长上下文模型取上限）。下表就是按这个口径给的。

| 模型 | 下载体积 | 最低显存（能加载） | 推荐显存（好用） |
| --- | --- | --- | --- |
| all-minilm | 46MB | 约 0.1GB | 1GB，或直接纯 CPU |
| nomic-embed-text | 274MB | 约 0.3GB | 2GB |
| embeddinggemma | 622MB | 约 0.7GB | 2GB |
| qwen3-embedding:0.6b | 639MB | 约 0.7GB | 2～4GB（32K 上下文吃 KV cache） |
| mxbai-embed-large | 670MB | 约 0.7GB | 2GB |
| bge-m3 | 约 1.2GB | 约 1.3GB | 4GB |
| snowflake-arctic-embed2 | 约 1.2GB | 约 1.3GB | 4GB |
| embeddinggemma-2:740m | 1.3GB | 约 1.4GB | 4GB |
| qwen3-embedding:4b | 2.5GB | 约 2.6GB | 约 6GB |
| qwen3-embedding:8b | 4.7GB | 约 4.8GB | 约 10GB |
| qwen3-embedding:8b-fp16 | 15GB | 约 15GB | 16GB 以上 |

> 口径说明：第三方部署指南给 qwen3-embedding 的推荐显存是 0.6b≈1.5GB、4b≈6GB、8b≈10GB，比"最低显存"高一截，差额就是长上下文 KV cache 和批量处理的预留空间。**没有显卡完全没关系**——嵌入模型普遍很小，nomic-embed-text、all-minilm 这类在 CPU 上跑得很顺，只是慢一些。

**怎么确认模型有没有真的进显存？** 跑一条命令自己看：

```bash
# 触发一次向量生成，让模型真正加载（若尚未拉取，先执行 ollama pull nomic-embed-text）
curl http://127.0.0.1:11434/api/embed -d '{"model":"nomic-embed-text","input":"test"}'
# 查看当前驻留模型：PROCESSOR 列显示 100% GPU 表示全在显存，100% CPU 表示没用上显卡
ollama ps
```

如果 `PROCESSOR` 显示 `100% CPU`，说明显存不够或没识别到显卡，模型被挤到内存里了，速度会明显变慢——这时换更小的尺寸，或调小 `num_ctx`（上下文长度）就能省下 KV cache。

### 4.4 想再省一点？两个"压缩"技巧

- **MRL 截断**：很多模型支持把向量从原生维度裁短。以 nomic-embed-text v1.5 为例：

  | 维度 | MTEB 平均分 | 相对存储 |
  | --- | --- | --- |
  | 768（原生） | 62.28 | 100% |
  | 512 | 61.96 | 67% |
  | 256 | 61.04 | 33% |
  | 128 | 59.34 | 17% |

  砍到 256 维，存储只剩 1/3，质量几乎不掉。embeddinggemma-2 更狠，768 维裁到 128 维可省 6 倍存储。

- **量化**：Ollama 默认用 Q4_K_M 这类量化格式，已经帮你压过了。`qwen3-embedding:8b` 默认 4.7GB，而 fp16 全精度要 15GB。

## 五、另外两个不能忽略的指标

### 5.1 上下文长度（一次能吃多少字）

| 模型 | 最大上下文 |
| --- | --- |
| qwen3-embedding:4b / 8b | **40K** |
| qwen3-embedding:0.6b | 32K |
| nomic-embed-text / bge-m3 / arctic2 | 8K |
| embeddinggemma-2 | 8K（原生 8192 token） |
| embeddinggemma | 2K |
| mxbai-embed-large | **512**（很短） |
| all-minilm | 256 词 |

超过上限的内容会被**静默截断**——不报错、不提示，直接丢掉。所以长文档一定要先切片，而且切片长度要小于模型上限。mxbai 只有 512 token，切片要做得更碎。

> 隐蔽坑：nomic-embed-text 原生上下文其实是 8192 token，但 Ollama 模型卡写的是 2048。想用满 8K，需要在请求里显式设置 `num_ctx`。

### 5.2 语言支持

- **100+ 语言**：qwen3-embedding、bge-m3、embeddinggemma-2（含代码）。
- **74 语言**：snowflake-arctic-embed2，多语言同时不牺牲英文。
- **英文为主**：mxbai-embed-large、nomic-embed-text v1.5。
- 中文场景请优先前两类，别用只练过英文的模型硬套中文。

## 六、按场景对号入座：一张表看懂怎么选

| 你的情况 | 推荐模型 | 推荐显存 | 理由 |
| --- | --- | --- | --- |
| 有显卡，追求最高质量 | **qwen3-embedding:8b** | 约 10GB | 多语言榜 70.58，发布时第一 |
| 显卡一般，要质量/体积平衡 | qwen3-embedding:4b | 约 6GB | 69.45 分，2.5GB 更易塞进显存 |
| 1GB 内想要最准 | **qwen3-embedding:0.6b** | 2～4GB | 639MB、64.33 分、32K 上下文 |
| 纯 CPU，最省事 | **nomic-embed-text** | 不需要（2GB 更快） | 274MB、生态最成熟、前缀用法资料多 |
| 英文短文本检索 | mxbai-embed-large | 2GB | 670MB、英文榜 64.68 |
| 中文/多语言 + 关键词与语义混合搜 | **bge-m3** | 4GB | 稠密+稀疏+多向量三种模式 |
| 高并发、要吞吐 | snowflake-arctic-embed2 | 4GB | A10 上 >100 文档/秒，查询延迟 <10ms |
| 代码检索 | embeddinggemma | 2GB | 代码榜 68.76，622MB |
| 图片/音视频统一检索 | **embeddinggemma-2** | 4GB | 文本+图+视频+音频映射到同一 768 维空间 |
| 只是做原型/边缘设备 | all-minilm | 不需要（1GB 更快） | 46MB，秒开 |
| 企业合规、要商业许可支持 | granite-embedding | 视尺寸而定 | IBM 的许可与企业支持 |

> 显存只是"有显卡时更快"的加速器，**不是必需品**。这一列写着"不需要"的两个模型，本来就是为 CPU 设计的；表中显存数字的含义和估算方法见 4.3 节。

## 七、上手实操：几条命令跑起来

### 7.1 安装与拉取

```bash
# 安装 Ollama（Linux 一键脚本；Windows/macOS 从 ollama.com/download 下载安装包）
curl -fsSL https://ollama.com/install.sh | sh

# 拉取纯 CPU 默认款（不存在就创建：pull 会自动下载并入库）
ollama pull nomic-embed-text

# 再拉一个质量款，方便后面切换对比
ollama pull qwen3-embedding:0.6b

# 查看已下载的模型，确认拉取成功
ollama list
```

### 7.2 生成向量并看维度

```bash
# 调用 Ollama 原生 embedding 接口，把一句话变成向量
curl http://127.0.0.1:11434/api/embed -d '{
  "model": "qwen3-embedding:0.6b",
  "input": "CentOS Stream 9 安装 Ollama"
}'
# 返回 JSON 里的 embeddings 是一个二维数组，每个内层数组就是一句话的向量
# 用 jq 看维度：curl ... | jq '.embeddings[0] | length'
```

### 7.3 一段能算"相似度"的完整 Python 脚本

下面脚本自包含，不依赖第三方库，直接算两段话的余弦相似度（值越接近 1 越相似）。逐行都有注释：

```python
import json                       # 解析 Ollama 返回的 JSON
import math                       # 用 sqrt 计算向量长度
import urllib.request             # 发 HTTP 请求（Python 标准库，无需 pip 安装）

URL = "http://127.0.0.1:11434/api/embed"   # Ollama 原生 embedding 接口地址
MODEL = "qwen3-embedding:0.6b"             # 指定要用的模型名，需先 ollama pull 过

def embed(text):
    """把一段文本变成向量（一串数字）。"""
    data = json.dumps({"model": MODEL, "input": text}).encode("utf-8")  # 请求体转 JSON 字节
    req = urllib.request.Request(URL, data=data,                        # 构造 POST 请求
                                headers={"Content-Type": "application/json"})  # 声明 JSON 格式
    with urllib.request.urlopen(req, timeout=60) as resp:               # 发送请求，60 秒超时
        result = json.loads(resp.read().decode("utf-8"))                # 读取并解析返回 JSON
    return result["embeddings"][0]                                      # 取第一条文本的向量

def cosine(a, b):
    """计算两个向量的余弦相似度，范围 -1 到 1，越接近 1 越相似。"""
    dot = sum(x * y for x, y in zip(a, b))        # 对应位置相乘再求和（点积）
    na = math.sqrt(sum(x * x for x in a))         # 向量 a 的长度
    nb = math.sqrt(sum(x * x for x in b))         # 向量 b 的长度
    return dot / (na * nb)                        # 点积除以两向量长度之积

# 三句话：第一句和第二句意思接近，和第三句无关
base = embed("Ollama 是一个运行大模型的工具")
near = embed("Ollama 可以用来本地跑大语言模型")
far = embed("今天中午吃了红烧牛肉面")

print("向量维度:", len(base))                     # 看这个模型输出多少维
print("相似度(近):", round(cosine(base, near), 4)) # 预期接近 1
print("相似度(远):", round(cosine(base, far), 4))  # 预期明显更低
```

运行方式：先确保 Ollama 服务已启动（安装脚本通常已设为开机自启），把上面代码存为 `embed_demo.py`，然后执行：

```bash
python3 embed_demo.py
# 预期输出：相似度(近) 明显高于 相似度(远)，说明模型确实按"意思"分了远近
```

## 八、新手最容易踩的 4 个坑

1. **换模型却没重建向量库**。不同模型的向量不在同一个"坐标系"，用 qwen3 生成的向量去查 bge-m3 的库，结果全是乱的。换模型必须把全部文档重新向量化。

2. **忘记加任务前缀**。nomic-embed-text 要求：文档前加 `search_document:`，查询前加 `search_query:`；mxbai 要求查询前加 `Represent this sentence for searching relevant passages:`。跳过前缀会明显掉检索质量。

3. **维度对不上就建表**。向量数据库建表时会固定维度（如 1024）。先用 `ollama show qwen3-embedding:0.6b` 确认 `embedding length`，建表维度必须与之一致；用 MRL 截断时也要全局统一。

4. **长文本被悄悄截断**。超过上下文上限的内容直接丢失且不报错。建库前先切片，切片大小留足余量。

## 九、部署硬件：先分清"建库"和"在线服务"

选完模型，下一个问题是"买什么机器"。这里有个分岔，很多人花冤枉钱就倒在没分清它——**建库是一次性的体力活，在线服务是持续接客**，两者对硬件的要求差着十倍：

```mermaid
flowchart TD
    A["我要拿嵌入模型做什么?"] --> B{"只是离线建库,<br/>把文档变成向量?"}
    B -->|"是"| C["CPU 就够<br/>4核8G 云主机即可<br/>不用买显卡"]
    B -->|"否"| D{"要对外提供在线服务,<br/>每秒多少请求?"}
    D -->|"每秒几十次"| E["单张 T4 / 3090<br/>4核16G 起步"]
    D -->|"每秒上千次"| F["多实例 + 负载均衡<br/>架构都得换"]
```

### 9.1 场景一：只做向量化 / 建知识库

**不需要买显卡。** 这是离线批处理，慢一点无所谓——挂机一晚上也能跑完。以 `qwen3-embedding:4b` 为例，CPU 上大约 2 秒处理一段，1 万段文档 5～6 小时搞定。

配置建议（腾讯云，2026 年末活动价）：

| 用途 | 机型 | CPU / 内存 | 系统盘 | 参考价 |
| --- | --- | --- | --- | --- |
| 中小知识库（推荐） | 轻量应用服务器 | **4 核 8G** | 100GB SSD | 约 450 元/年（首单特惠） |
| 文档很多、批量建库 | 轻量应用服务器 | 8 核 16G | 100GB SSD | 约 1800 元/年 |
| 临时跑一次 | CVM 按量计费 | 4 核 8G | 按需 | 按小时算，用完即释放 |

两个硬指标别省：

- **内存至少 8GB**。4b 模型文件 2.5GB，加载后还要留空间给 40K 上下文的 KV cache 和系统本身，4GB 的机器会 OOM（内存溢出）直接崩。
- **CPU 4 核起步，8 核更快**。Ollama 的 CPU 推理是多线程的，核数直接决定建库速度。

> 换个模型能省钱：如果文档量极大，`qwen3-embedding:0.6b` 只有 639MB，CPU 上快好几倍，MTEB 64.33——建超大库时比 4b 划算得多。

### 9.2 场景二：嵌入 + 大模型一起跑（完整 RAG 服务）

这才需要 GPU。腾讯云在售的 GPU 实例按"要跑多大的模型"分档：

| 目标模型 | 实例配置 | GPU 显存 | 参考价（2026 年末活动） | 说明 |
| --- | --- | --- | --- | --- |
| 7B 以内 | HAI T4 开发版 / 4核16G + T4 | 16GB | HAI 7 天 26 元、月付约 259 元；EGS 约 520 元/月、4980 元/年 | **新手起步最推荐**，HAI 预装环境即开即用 |
| 13B～34B | GN11 / PNV4（8核32G + A10） | 24GB | 约 1028～1250 元/月，11800 元/年 | 性价比甜点，覆盖多数生产 RAG |
| 70B 级 / 长文本 Agent | GN10X（8核64G + L20） | 48GB | 约 2380 元/月，22600 元/年 | 显存大，适合高并发 |
| 微调 / 训练 | GN10（16核128G + A100 80G） | 80GB | 约 4900 元/月，46800 元/年 | 企业采购为主 |

**云主机选购的 4 个坑**：

1. **新客首购特价多数不支持同价续费**，到期恢复原价，只有标注"续费同价"的机型才能续。
2. **抢占式实例便宜但随时被回收**，只适合离线任务，不能用于正式线上服务。
3. **按量计费忘记关会一直扣钱**：T4 约 5.21 元/卡/小时、A10 约 10.8 元/卡/小时，临时测试完立刻释放。
4. **CPU 别低于 4 核、内存别低于显存的 2 倍**（16G 显存配 32G 内存更稳），否则数据预处理会拖后腿。

**本地买卡的话**：另一篇《本地跑大模型买什么显卡》已算过账——当下二手 **RTX 3090 24G（约 1.3 万）** 是每 GB 显存最便宜的方案；新卡受 GDDR7 短缺影响溢价严重，不建议这时候追高。

> **价格说明**：以上均为 2026 年末采购季活动价，活动到 12 月 31 日。部分机型（如 PNV4）经常售罄，**下单前务必去官网核对实时库存和规则**。

## 十、每秒 1000 个请求：单机方案彻底失效

上一节的方案在 1000 QPS 面前全部推翻。这不是"买大一点的机器"能解决的，而是架构层面的变化。

### 10.1 先说结论：Ollama 在这里出局

有个决定性的技术事实：**Ollama 的 llama.cpp 引擎对嵌入模型强制"单槽位"**——一次只处理一个请求，调 `OLLAMA_NUM_PARALLEL` 也无效（官方 FAQ 明确说明嵌入模型 always loaded with one slot）。有人实测把 48 个并发堆给 Ollama，结果只是排队，聚合吞吐几乎不涨。

所以高并发场景必须换 **vLLM** 这类支持连续批处理（continuous batching）的框架：把同时进来的请求凑成一个 batch 一起算，GPU 利用率才能上去。

```mermaid
flowchart LR
    U["1000 请求/秒"] --> LB["负载均衡<br/>轮询分发"]
    LB --> V1["vLLM 实例 1 · A10"]
    LB --> V2["vLLM 实例 2 · A10"]
    LB --> VN["vLLM 实例 N · A10"]
    V1 --> P["连续批处理<br/>请求凑成 batch"]
    V2 --> P
    VN --> P
    P --> M["4b 模型权重<br/>约 3GB 常驻显存"]
    M --> R["输出 2560 维向量"]
```

### 10.2 1000 QPS 要多少张卡

4b 模型在 A10 上，短文本（约 64 字）实测可达 **470 条/秒**，模型本身只占 3GB 显存——瓶颈在算力，不在显存。但文本越长，吞吐掉得越狠：

| 每条文本长度 | 单卡 A10 有效吞吐 | 1000 QPS 需要的卡数 | 月成本（A10 约 1200 元/台） |
| --- | --- | --- | --- |
| 短句（约 64 字） | 约 400 条/秒 | **4 张**（含冗余） | 约 **5000 元/月** |
| 中等（约 256 字） | 约 200 条/秒 | 6～8 张 | 约 7200～9600 元/月 |
| 长文（约 512 字） | 约 100 条/秒 | 12～16 张 | 约 1.4万～1.9万元/月 |

配置上，每台 **8核32G + A10 24G**，前面挂一个 CLB 负载均衡即可。表里按"有效吞吐"打了折（实测 470 按 400 算），因为要留出峰值波动、P99 延迟和故障冗余——按理论值买，高峰期必崩。

### 10.3 三个能省大钱的现实办法

1. **换个模型**。0.6b 的 MTEB 是 64.33，4b 是 69.45——差 5 分，但吞吐能高 3～5 倍。1000 QPS 规模下用 0.6b 可能 2 张卡就够，月成本砍到 1/3。语义检索场景下这 5 分用户基本感知不到。
2. **加缓存**。RAG 里大量查询是重复的（"怎么重置密码"这类），前面加一层查询指纹缓存，命中率做到 30% 就省 30% 的卡。
3. **商业 API 在这个量级并不便宜**。算一笔账：1000 QPS × 每条 100 token = 每秒 10 万 token，按约 0.0005 元/千 token 算，约 **180 元/小时、4300 元/天、13 万元/月**（按 30 天持续运行），远高于自建 4 张卡的 5000 元/月。API 更适合调用量小、不想运维的场景，不是高并发的省钱方案。

### 10.4 别按 1000 QPS 直接下单

先拿 1 张 A10、用 vLLM 跑起来，用**真实的文本长度**压测，测出单卡实际吞吐，再除以目标 QPS 乘以 1.5 冗余——这才是买卡数的方法。上表数字是公开实测参考，**文本长度、P99 延迟要求、向量库性能**都会让结果差好几倍。

还有个容易忽略的点：1000 QPS × 2560 维向量，每秒要往向量库读写约 10MB 数据，Milvus 或 Qdrant 那边也得按同等规模配置，否则瓶颈会从嵌入模型转移到数据库。

## 十一、选型的黄金法则

把全文压成一句话：**先用小模型、小机器跑通流程，确认检索效果不满意，再按"缺什么补什么"升级**——别一上来就下 4.7GB 的大块头，也别在还没验证需求时就租 4 张 A10。

- 模型层面：质量、体积、速度三者取舍，没有全能冠军。
- 硬件层面：建库用 CPU，在线服务才上 GPU，高并发先压测再买卡。
- 成本层面：先算清楚"每秒请求数 × 每条长度"，再倒推机器数量。

## 十二、总结

- **要最强**：`qwen3-embedding:8b`，多语言榜 70.58，需要显卡和 4.7GB 空间。
- **要最省存储**：`all-minilm` 只有 46MB，但只适合原型；真正"小而不弱"的是 `nomic-embed-text`（274MB）和 `qwen3-embedding:0.6b`（639MB）。
- **要 CPU 占用最低**：`nomic-embed-text`，纯 CPU 默认款，笔记本就能跑。
- **要省显存**：从 `all-minilm`（46MB，显存几乎可忽略）到 `qwen3-embedding:8b`（推荐约 10GB），每个模型具体要多少显存见 4.3 节的表。
- **要中文/多语言+混合检索**：`bge-m3`；要图文音视频统一：`embeddinggemma-2`。
- **部署硬件**：只建库用 4核8G 云主机、不买显卡；嵌入+大模型服务才上 T4/A10；每秒上千请求必须换 vLLM 多实例 + 负载均衡（见九、十节）。
- **黄金法则**：先用小模型跑通流程，确认检索效果不满意，再按"缺什么补什么"升级——别一上来就下 4.7GB 的大块头。

嵌入模型的选择，本质是**质量、体积、速度**三者的取舍；部署的选择，本质是**请求量 × 文本长度**倒推机器数量。看懂了本文这几张选型图，你就已经超过大多数直接照抄默认配置的人了。

## 参考链接

- [Ollama 官方模型库：embedding 分类](https://ollama.com/search?c=embedding)
- [qwen3-embedding 模型卡](https://ollama.com/library/qwen3-embedding) / [官方博客](https://qwenlm.github.io/blog/qwen3-embedding/)
- [bge-m3 模型卡](https://ollama.com/library/bge-m3)
- [nomic-embed-text 模型卡](https://ollama.com/library/nomic-embed-text)
- [embeddinggemma-2 模型卡](https://ollama.com/library/embeddinggemma-2)
- [mxbai-embed-large 模型卡](https://ollama.com/library/mxbai-embed-large)
- [Ollama API 文档：Embedding](https://github.com/ollama/ollama/blob/main/docs/api.md)
- [腾讯云 GPU 云服务器实例类型](https://cloud.tencent.com/document/product/560/30211)
- [Ollama FAQ：并发与 OLLAMA_NUM_PARALLEL](https://docs.ollama.com/faq)
- [vLLM Embedding 模型部署文档](https://docs.vllm.ai/en/latest/models/embedding/)

*本文数据核对日期：2026 年 12 月 7 日。MTEB 不同榜单分数不可直接比较；模型体积与维度以 `ollama show` 实际输出为准；云主机价格与库存以官网实时页面为准。*
