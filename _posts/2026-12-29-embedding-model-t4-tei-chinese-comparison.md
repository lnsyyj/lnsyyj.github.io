---
layout: post
title: 中文语义相似度模型怎么选：从「你好」与「您好」到 T4 显卡上的 TEI 并发对比
description: 覆盖 Ollama 目录全部 15 个嵌入系列，比较中文相似度、模型尺寸与 T4 部署需求，并附批量评测和 TEI 并发压测方法。
date: 2026-12-29 00:00:00 +0800
categories: [技术, 大模型]
tags: [Embedding, Ollama, TEI, Qwen3, T4, 中文语义, 向量检索, 并发压测]
---

「你好」和「您好」意思接近，「你好」和「你吃饭了吗」也可能出现在同一次寒暄里。模型能否分清这两种关系，取决于你要找的是同义表达，还是相关话题。

如果只有一张 T4，建议先用 **Qwen3-Embedding-0.6B 和 BGE-M3** 建立基线，再测 **Qwen3-Embedding-4B** 是否值得增加成本。**8B** 可以作为质量上限候选，Ollama 量化版有机会在 T4 上运行，TEI 的 FP16 原始权重则很难留出稳定的运行空间。最终用自己的中文数据和延迟目标决定。

> 数据说明：本文引用 Qwen 团队公开的 C-MTEB、MTEB 结果与各项目官方文档。显存数字是权重估算，部署参数是压测起点。本文未在 T4 上实测，不提供虚构的每秒请求数或延迟。

## 〇、先看全貌

嵌入模型像给句子制作坐标卡。两张卡的方向越接近，通常说明模型认为两段文本越相似。知识库先给文档制作卡片，用户提问时再用同一套模型寻找邻居。

```mermaid
flowchart LR
    subgraph A[离线准备]
        D[中文文档] --> C[切成适当长度的片段]
        C --> E[嵌入服务]
        E --> V[(向量库)]
    end
    subgraph B[在线查询]
        Q[用户问题] --> F[按模型要求处理查询]
        F --> G[同一版本嵌入服务]
        G --> R[查找相近向量]
        R --> S[返回相关片段]
    end
    V --> R
```

图中的两个嵌入服务可以是同一个实例，也可以是配置一致的不同实例。模型版本、输出维度和输入处理方式要配套。换模型时通常需要重新生成文档向量。

## 一、相似度究竟在比较什么

### （一）从问候语开始

| 句子 A | 句子 B | 人工判断 |
| --- | --- | --- |
| 你好 | 您好 | 都是问候，主要差别是礼貌程度 |
| 你好 | 早上好 | 都是问候，后者带有时间信息 |
| 你好 | 你吃饭了吗 | 可能用于寒暄，字面问题不同 |
| 你好 | 今天下雨了 | 通常没有直接语义关联 |
| 订单已付款 | 订单未付款 | 字面很像，关键状态相反 |

这张表是人工预期，模型未必按此排序。尤其是否定、数字、时间和专有名词，常常需要单独测试。对订单状态这类任务，可结合结构化字段过滤，再做语义搜索。

### （二）余弦相似度是什么

向量是一串数字，可以把它想成从原点伸出去的箭头。余弦相似度比较两支箭头的方向，公式是 `点积 / (长度 A × 长度 B)`。理论范围为 -1 到 1，越接近 1 表示方向越接近。它不是正确率，0.9 也不代表有 90% 的概率同义。

模型输出的分数分布可能不同。不要直接拿模型甲的 0.8 和模型乙的 0.8 判胜负，也不要直接套用别人的阈值。可用自己的正例、负例画出分布，按可接受的误判率选阈值。

### （三）两种常见任务

- **句对相似度**问的是两句话意思有多接近，例如合并重复问答。
- **检索**问的是一段文档能否回答问题，例如用「退款要多久」寻找退款规则。问题和答案的措辞可能完全不同。

检索模型可能要求给查询加任务说明。Qwen3 官方示例采用 `Instruct: ...` 和 `Query: ...` 的形式，文档侧通常直接编码原文。句对相似度实验则可以先统一按原文编码。实际检索应按模型说明做对照实验。

## 二、0.6B、4B、8B 到底是什么

### （一）参数量是模型内部的数字个数

`B` 表示十亿，`M` 表示百万。0.6B 约为 6 亿个参数，4B 约为 40 亿，8B 约为 80 亿。参数像模型训练后留下的许多调节旋钮。旋钮更多通常意味着计算和存储成本更高，实际效果还受训练数据和训练方法影响。

| Qwen3 模型 | 标称参数 | 官方层数 | 默认最大输出维度 | 官方上下文长度 |
| --- | --- | --- | --- | --- |
| 0.6B | 约 6 亿 | 28 | 1024 | 32K token |
| 4B | 约 40 亿 | 36 | 2560 | 32K token |
| 8B | 约 80 亿 | 36 | 4096 | 32K token |

这些是官方模型列表中的规格。token 是分词器切出的文本片段，数量不等于汉字数。32K 表示模型支持的序列长度量级，实际可用长度还受服务设置与显存限制。向量维度是输出卡片的格子数，和参数量不是一回事。

### （二）精度、量化和显存

模型权重可以用不同精度保存。FP16 每个数约 2 字节，FP32 约 4 字节。量化用更少的位近似保存权重，例如 Q4 大致使用 4 位，实际文件还包含比例系数等额外数据。量化可能影响质量，需要用实际任务验证。

```mermaid
flowchart TB
    subgraph M[显卡显存中的主要开销]
        W[模型权重] --> T[显存总占用]
        A[输入与中间计算结果] --> T
        K[算子工作区与框架开销] --> T
    end
    T --> H{是否留有运行余量}
    H -->|有| P[增加批次并测延迟]
    H -->|没有| L[缩短输入或批次<br/>也可换小模型]
```

权重估算公式为 `参数个数 × 每个参数字节数`。下面按标称参数量计算，单位 GiB 为 1024³ 字节，只包含权重，不是实际显存峰值。

| 模型 | FP16 权重约 | FP32 权重约 | 理想 4 位权重约 |
| --- | --- | --- | --- |
| 0.6B | 1.12 GiB | 2.24 GiB | 0.28 GiB |
| 4B | 7.45 GiB | 14.90 GiB | 1.86 GiB |
| 8B | 14.90 GiB | 29.80 GiB | 3.73 GiB |

理想 4 位数值仅用于理解比例。实际参数量、混合精度、量化格式、输入长度、批次和计算工作区都会改变占用。嵌入模型通常一次处理输入并输出向量，不能直接套用生成式模型长时间逐字生成的显存账本。

## 三、中文准确度怎么比

### （一）先看同一张公开成绩单

下表摘自 Qwen3-Embedding 官方仓库的 C-MTEB 表。C-MTEB 是中文嵌入任务集合，STS 是语义文本相似度任务，检索列是检索类任务汇总。分数越高通常越好，分数并非单句相似度，也不是业务准确率。

| 模型 | C-MTEB 任务平均 | 中文 STS | 中文检索 |
| --- | ---: | ---: | ---: |
| Qwen3-Embedding-0.6B | 66.33 | 54.52 | 71.03 |
| Qwen3-Embedding-4B | 72.27 | 61.26 | 77.03 |
| Qwen3-Embedding-8B | 73.84 | 63.53 | 78.21 |

在这组结果里，8B 的 STS 和检索分数最高。4B 相对 0.6B 的 STS 增加 6.74 分，8B 相对 4B 增加 2.27 分。这个增益是否值得多用显存，要看业务样本。数据来自模型团队公布的评测，不能当作 Ollama 量化版或特定 T4 部署的实测成绩。

另一张多语言 MTEB 表给出了下面的结果。MTEB 是多种嵌入任务的评测集合，任务平均和 STS 分别衡量不同方面。

| 模型 | 多语言任务平均 | 多语言 STS |
| --- | ---: | ---: |
| BGE-M3 | 59.56 | 74.12 |
| Qwen3-Embedding-0.6B | 64.33 | 76.17 |
| Qwen3-Embedding-4B | 69.45 | 80.86 |
| Qwen3-Embedding-8B | 70.58 | 81.08 |

多语言分数不能直接与上表中文 STS 分数比较。这个表也不能证明每个中文业务都由同一个模型获胜。

### （二）Ollama 目录全部 15 个系列

以下逐项覆盖 [Ollama embedding 分类页](https://ollama.com/search?c=embedding) 在 2026 年 12 月 29 日显示的 15 个系列。大小是标签页展示的代表性下载体积，窗口是 Ollama 页面显示的上下文元数据。两者都不能直接当作显存占用或保证可用的输入长度。不同精度、平台和标签的体积可能不同。

| 系列与代表标签 | 下载体积约 | 页面窗口 | 用途与中文选用建议 | T4 运行建议 |
| --- | --- | --- | --- | --- |
| [embeddinggemma-biomed](https://ollama.com/library/embeddinggemma-biomed) 740m | 1.3～1.4 GB | 256K | 医学文本与图像专用，普通问候语不应只凭领域名选它 | 权重较小，医学任务另测 |
| [embeddinggemma-2](https://ollama.com/library/embeddinggemma-2) 270m / 440m / 570m / 740m | 304 MB～1.3 GB | 256K | 多语言与多模态系列，纯文本可先试 270m | 按实际加载的模态测显存 |
| [laya](https://ollama.com/library/laya) 322m-multilingual / 421m | 658～846 MB | 默认 8K | 决策模型，按给定选项分类或判断，与通用余弦嵌入任务不同 | 按决策接口单独测，排除余弦排名 |
| [nomic-embed-text](https://ollama.com/library/nomic-embed-text) v1.5 | 274 MB | 2K | 轻量文本模型，英文资料可作基线，中文需验证 | 权重小，适合低成本对照 |
| [qwen3-embedding](https://ollama.com/library/qwen3-embedding) 0.6b / 4b / 8b | 639 MB / 2.5 GB / 4.7 GB | 32K / 40K / 40K | 多语言中文与检索优先候选，三个尺寸质量和成本不同 | 量化版逐个测，8B 尤其检查余量 |
| [mxbai-embed-large](https://ollama.com/library/mxbai-embed-large) 335m | 670 MB | 512 | 偏英文检索，中文不作为首选 | 权重较小，适合英文对照 |
| [bge-m3](https://ollama.com/library/bge-m3) 567m | 1.2 GB | 8K | 多语言中文检索，原模型还支持稀疏和多向量方案 | 优先作为中文基线 |
| [embeddinggemma](https://ollama.com/library/embeddinggemma) 300m | 622 MB | 2K | Google 轻量多语言文本嵌入，可测短句与检索 | 适合轻量对照 |
| [nomic-embed-text-v2-moe](https://ollama.com/library/nomic-embed-text-v2-moe) latest | 958 MB | 512 | 多语言混合专家模型，适合短文本检索对照 | 权重较小，实测专家计算和吞吐 |
| [all-minilm](https://ollama.com/library/all-minilm) 22m / 33m | 46 / 67 MB | 512 | 极轻量句向量，英文基线，中文能力需验证 | 很小，可同时比较 CPU |
| [snowflake-arctic-embed](https://ollama.com/library/snowflake-arctic-embed) 22m / 33m / 110m / 137m / 335m | 46～669 MB | 512，137m 为 2K | 以英文检索为主，适合测不同尺寸成本 | 权重小，可逐档测试 |
| [paraphrase-multilingual](https://ollama.com/library/paraphrase-multilingual) 278m | 563 MB | 512 | 多语言改写与句对相似度，短句可作对照 | 权重较小，关注短句排序 |
| [snowflake-arctic-embed2](https://ollama.com/library/snowflake-arctic-embed2) 568m | 1.2 GB | 8K | 多语言检索，可与 BGE-M3 比较 | 权重较小，长文要测峰值 |
| [granite-embedding](https://ollama.com/library/granite-embedding) 30m / 278m | 63 / 563 MB | 512 | 30m 为英文，278m 支持包括中文的多语言 | 轻量部署，中文选 278m 测 |
| [bge-large](https://ollama.com/library/bge-large) 335m | 671 MB | 512 | 当前默认标签为英文 v1.5，中文不要仅凭 BGE 名称选它 | 作为英文检索对照 |

这里的 T4 建议按权重规模和用途给出，尚未逐一实测。目录中的标签还有 FP16、BF16、量化和平台变体，它们通常是同一模型的不同存储形式。比较时应固定具体标签与版本。完整变体可在各系列页面的 Tags 中查看。

几个容易混淆的地方值得单独说明。

- **EmbeddingGemma 2** 的模型说明给出 8K 上下文，Ollama 标签页却显示 256K。应以具体模型说明、实际分词与服务行为核对可用长度。其上游描述覆盖文本、图像、视频和音频，Ollama 标签页标注的输入能力随版本而异。跨模态测试需要按所用版本支持的接口和输入格式单独验证。
- **Biomed** 针对医学文本和图像。它的领域优势需要领域数据验证，不能把医疗图像能力当成中文日常问候语的优势。
- **Laya** 的官方示例使用 `/v1/systemone` 提交状态文本与问题，返回选项判断。不要把它的决策概率填进余弦相似度排行榜。
- **BGE-M3** 的稀疏和多向量能力需要相应实现。普通 Ollama 嵌入接口返回稠密向量，混合检索需另外确认后端支持。
- **Nomic v2 MoE** 共有约 475M 参数，每次推理约激活 305M。MoE 指模型按输入选择部分专家计算。全部专家权重仍会影响存储和显存，估算时需要考虑总参数量。
- **TEI** 支持范围与 Ollama 不完全相同。不能把 Ollama 标签直接交给 TEI，也不能假设新出的多模态模型、决策模型都可由 TEI 加载。以 TEI 支持列表和具体版本验证。

BGE-M3 原模型支持多种检索输出。Ollama 的普通嵌入接口返回稠密向量，不能因此认为该接口会同时返回稀疏权重和多向量结果。需要混合检索时，应另选能提供相应输出的实现。

### （三）其他公开成绩怎样看

不同团队公布的评测数据集和版本可能不同。下面保留各自的口径，不合并成一张总榜。

| 来源与口径 | 模型 | 指标 |
| --- | --- | --- |
| [Nomic 模型卡](https://huggingface.co/nomic-ai/nomic-embed-text-v2-moe)，BEIR / MIRACL | Nomic Embed v2 MoE | 52.86 / 65.80 |
| 同一模型卡同一表 | BGE-M3 | 48.80 / 69.20 |
| [EmbeddingGemma 2 的 Ollama 说明](https://ollama.com/library/embeddinggemma-2)，多语言 MTEB v2 任务平均 | EmbeddingGemma 2 / 1 | 61.36 / 61.15 |

BEIR 和 MIRACL 是检索评测集合，分数不能与前面的中文 STS 混排。EmbeddingGemma 2 的说明标注使用全精度检查点。其结果也不能直接视为本机 Ollama 标签的实测分数。其他系列没有在本文找到与前述 Qwen 中文 STS 表完全一致的公开分数，下面提供统一样本的本地比较方法。

### （四）用业务数据验证排名

准备至少几十到几百组真实问题，给每个问题标注能回答它的文档，再加入措辞相似但答案不同的干扰项。按查询划分调参集和留出集，避免用同一批样本反复调阈值。

- **Recall@K** 是前 K 条找回的相关文档数除以全部相关文档数，再按查询汇总。
- **MRR** 看第一条正确结果排第几，取名次倒数后求平均，越靠前越好。
- **STS 相关系数**比较模型分数与人工相似度评分的排序关系，常用 Spearman 相关系数。

对三个模型固定文档切片、查询提示、候选集和评价方式。记录误判样例、耗时、显存峰值，并分别查看否定句、数字、短句和长文的表现。

## 四、T4 能不能运行得舒服

NVIDIA T4 使用 Turing 架构，官方规格为 16 GB GDDR6、约 320 GB/s 显存带宽、65 FP16 TFLOPS 和 70 W 功耗。TFLOPS 是理论浮点运算能力，不能直接换算成文本每秒处理量。T4 没有原生 BF16 Tensor Core 支持，TEI 的 GPU 示例使用 FP16。

| 模型与方式 | T4 适配判断 | 注意事项 |
| --- | --- | --- |
| Qwen3 0.6B，TEI FP16 | 优先尝试，权重余量充足 | 长输入和大批次仍会增加显存 |
| Qwen3 4B，TEI FP16 | 有希望稳定运行 | 从短文本和小批次起步，实测峰值 |
| Qwen3 8B，TEI FP16 | 不建议作为单卡稳定服务首选 | 权重已接近显存上限，可能加载失败或运行时显存不足 |
| Qwen3 0.6B / 4B / 8B，Ollama 量化版 | 权重更小，8B 也值得验证 | 核对标签、GPU 载入比例、速度与质量 |
| BGE-M3，TEI FP16 | 权重较小，适合作对照 | 验证所用后端的模型支持及池化方式 |

这里的适配判断基于权重大小与架构，不能保证所有长度和并发下都运行成功。Ollama 模型页显示的下载体积也不等于显存峰值。查看实际运行时的显存和是否发生 CPU 分担。

Ollama 官方标签页列出的 Qwen3 常用下载体积约为 639 MB、2.5 GB、4.7 GB，对应 0.6B、4B、8B。标签采用的量化格式不完全相同，版本也可能更新。TEI 常用 Hugging Face 原始权重，不能把这些下载大小当成 TEI 的 FP16 显存需求。

## 五、TEI 如何处理并发

TEI 全称 Text Embeddings Inference，是提供文本向量接口的服务程序。它可以把短时间到达的请求组合成一批计算，这叫动态批处理。就像食堂一次端出多份餐盘，批量能提高设备利用率，等待和长文本也可能拖慢尾部延迟。

TEI 官方仓库明确列出 Qwen3-Embedding 三种尺寸，也列出 Nomic、BERT、XLM-RoBERTa、MPNet 等架构。BGE-M3 的原模型基于 XLM-RoBERTa，可作为兼容性验证对象。其他系列应先核对 Hugging Face 权重架构、池化配置和所用 TEI 版本。特别是 EmbeddingGemma 2、Biomed、Laya，不能仅因 Ollama 分类为 embedding 就认为 TEI 能直接运行。

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端
    participant H as TEI 接口
    participant Q as 队列与批处理
    participant G as T4 GPU
    C->>H: 提交文本 A
    C->>H: 提交文本 B
    H->>Q: 分词并交给队列
    Q->>G: 按 token 预算组成批次
    G-->>Q: 返回计算结果
    Q-->>H: 按请求分发向量
    H-->>C: 分别返回结果
    Note over H,Q: 达到并发上限时可能拒绝新请求
```

| 参数 | 含义 | 调整方向 |
| --- | --- | --- |
| `--max-concurrent-requests` | 服务允许的同时处理请求上限 | 限制排队和过载，超限可能返回 429 |
| `--max-batch-tokens` | 一个计算批次的 token 预算 | 增大可能提高吞吐，也可能增加显存占用 |
| `--max-batch-requests` | 限制单批请求数量 | 用于控制批次中的请求数 |
| `--max-client-batch-size` | 单个客户端请求可带的输入条数上限 | 与同时发多少个 HTTP 请求分开看 |
| `--tokenization-workers` | 分词工作线程数 | CPU 分词成为瓶颈时再调整 |

例如每条输入约 128 token，4096 的批次预算在理想装填下约能容纳 32 条，实际还受请求上限、长度分布和调度方式影响。并发 32 不代表 GPU 一次一定计算 32 条。批量请求和多个并发请求也会产生不同的排队行为。

吞吐用每秒成功请求数或每秒文本条数表示，比较时要固定每请求条数。P95 延迟表示约 95% 的请求耗时不超过该值。选并发度时逐级测试 1、2、4、8、16、32，观察吞吐是否趋平以及 P95、错误率是否上升。不要只看 GPU 利用率。

## 六、在 T4 上启动 TEI

以下以 Linux、Docker、可用的 NVIDIA 驱动和 NVIDIA Container Toolkit 为前提。TEI 官方镜像表把 T4 所属的 Turing 镜像标为实验性，且默认关闭 Flash Attention 以规避精度问题。先用 0.6B 验证，再更换模型测试。具体兼容性以所用镜像和驱动为准。

```bash
nvidia-smi # 查看显卡、驱动和当前显存占用
docker volume create tei-hf-cache # 创建持久化模型缓存卷
docker run -d --name tei-t4 --gpus all -p 127.0.0.1:8080:80 -v tei-hf-cache:/data ghcr.io/huggingface/text-embeddings-inference:turing-1.10 --model-id Qwen/Qwen3-Embedding-0.6B --dtype float16 --max-concurrent-requests 64 --max-batch-tokens 4096 --max-batch-requests 16 # 启动服务并设置初始批次预算
docker logs -f tei-t4 # 查看下载和启动日志，按 Ctrl+C 退出日志查看
```

容器首次启动需要下载权重。这里的 64、4096、16 是实验起点，分别对应请求上限、批次 token 预算和批次请求上限。模型下载失败、算子不兼容或显存不足时先看日志。更换模型时用新的容器名和端口，或在确认不再使用后停止旧容器，避免两个实例抢占同一张卡。

```bash
curl -fsS http://127.0.0.1:8080/health # 检查服务是否就绪
curl -fsS http://127.0.0.1:8080/info # 查看服务报告的模型和配置
curl -fsS http://127.0.0.1:8080/embed -H 'Content-Type: application/json' -d '{"inputs":["你好","您好"]}' # 请求两句话的向量
nvidia-smi # 观察运行时显存
```

32K 是模型规格，服务实际可处理的长度还受批次预算、自动截断和版本行为影响。上线前检查超长输入的处理结果。不要在未核对日志和指标前把批次预算直接调到极大。

### （一）切换到 4B 继续测

下面先停止刚才启动的实验容器，再用同一端口启动 4B。停止会中断该容器的请求，执行前确认它只用于这次实验。

```bash
docker stop tei-t4 # 停止刚才的 0.6B 实验容器
docker run -d --name tei-t4-4b --gpus all -p 127.0.0.1:8080:80 -v tei-hf-cache:/data ghcr.io/huggingface/text-embeddings-inference:turing-1.10 --model-id Qwen/Qwen3-Embedding-4B --dtype float16 --max-concurrent-requests 64 --max-batch-tokens 4096 --max-batch-requests 16 # 启动 4B 实验服务
docker logs -f tei-t4-4b # 等待模型加载并检查启动日志
```

如需恢复 0.6B，先停止 4B 实验容器，再启动原容器。8B 可以采用相同方式验证加载情况，但 FP16 权重几乎占满整张卡，建议先尝试更小的批次，并准备处理加载失败或显存不足的情况。

### （二）用 Ollama 对照

Ollama 更方便拉取量化模型。以下命令以已安装且运行 Ollama 为前提。若服务尚未启动，可在另一个终端运行 `ollama serve`。默认 API 地址为本机 11434 端口。

```bash
ollama pull qwen3-embedding:0.6b # 下载轻量版
ollama pull qwen3-embedding:4b # 下载 4B 量化版
ollama pull qwen3-embedding:8b # 下载 8B 量化版
ollama pull bge-m3 # 下载 BGE 对照模型
ollama show qwen3-embedding:4b # 查看标签对应的模型信息和量化格式
ollama ps # 查看已加载模型及处理器分配
```

对比 TEI 和 Ollama 时，既要记录模型名，也要记录权重版本、量化、输入长度、提示格式和输出维度。即使名称相似，运行精度与后端也可能不同。

## 七、自己测「你好」与「您好」

下面的 Python 3 程序只使用标准库，可以同时调用 Ollama 或 TEI。比较模式输出真实余弦分数和排序，压测模式用固定并发发送单条文本。它不预设任何模型的分数。仓库已附带 `tools/embedding_compare.py`，也可以将代码保存为 `embedding_compare.py`，在安装 Python 3 的终端运行。

```python
import argparse  # 读取命令行参数
import json  # 编解码接口使用的 JSON
import math  # 计算向量长度
import time  # 测量耗时
import urllib.request  # 发送 HTTP 请求
from concurrent.futures import ThreadPoolExecutor  # 创建并发工作线程


def embed(text, args):  # 将一条文本转为向量
    if args.backend == "ollama":  # 选择 Ollama 接口
        url = args.url + "/api/embed"  # 拼接接口路径
        body = {"model": args.model, "input": text, "truncate": False}  # 超长时报告错误
    else:  # 选择 TEI 接口
        url = args.url + "/embed"  # 拼接接口路径
        body = {"inputs": text, "truncate": False}  # 请求单条向量
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")  # 将中文编码为 UTF-8
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})  # 构造请求
    with urllib.request.urlopen(req, timeout=120) as response:  # 设置请求超时
        result = json.load(response)  # 读取 JSON 响应
    vectors = result["embeddings"] if args.backend == "ollama" else result  # 适配两种响应结构
    vector = vectors[0]  # 取出第一条文本的向量
    if not vector:  # 检查空向量
        raise ValueError("empty embedding")  # 避免继续计算无效结果
    return vector  # 返回数字列表


def cosine(a, b):  # 计算两个向量的余弦相似度
    if len(a) != len(b):  # 检查向量维度
        raise ValueError("dimension mismatch")  # 拒绝比较不同维度
    denominator = math.sqrt(sum(x*x for x in a) * sum(y*y for y in b))  # 计算两向量长度之积
    if denominator == 0:  # 检查零向量
        raise ValueError("zero vector")  # 零向量没有可用方向
    return sum(x*y for x, y in zip(a, b)) / denominator  # 返回余弦值


def compare(args):  # 比较问候语与干扰句
    anchor = embed("你好", args)  # 生成基准句向量
    scores = []  # 保存候选句和分数
    for sentence in ["您好", "早上好", "你吃饭了吗", "今天下雨了", "再见"]:  # 准备不同关系的句子
        scores.append((cosine(anchor, embed(sentence, args)), sentence))  # 计算候选句分数
    for score, sentence in sorted(scores, reverse=True):  # 从高到低排列
        print(f"{score:.4f}  {sentence}")  # 显示实际分数


def percentile(values, fraction):  # 用最近秩法计算分位数
    ordered = sorted(values)  # 将耗时从小到大排序
    return ordered[max(0, math.ceil(len(ordered)*fraction)-1)]  # 返回对应位置的耗时


def benchmark(args):  # 测量固定并发下的请求表现
    sample = "用户希望查询订单的退款进度和预计到账时间。" * args.repeat  # 构造可调长度的样本文本
    for _ in range(3):  # 先预热三次
        embed(sample, args)  # 预热失败时直接报错
    def run_one(_):  # 定义单次请求任务
        start = time.perf_counter()  # 从工作线程开始请求时计时
        try:  # 捕获请求失败并计数
            embed(sample, args)  # 发送请求并读取完整响应
            return time.perf_counter() - start, None  # 返回成功耗时
        except Exception as exc:  # 记录接口或网络错误
            return time.perf_counter() - start, str(exc)  # 返回失败原因
    start = time.perf_counter()  # 开始计算总墙钟时间
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:  # 设置最大并发线程数
        results = list(pool.map(run_one, range(args.requests)))  # 执行指定数量的请求
    elapsed = time.perf_counter() - start  # 计算总耗时
    latencies = [t for t, error in results if error is None]  # 提取成功请求的耗时
    errors = [error for _, error in results if error is not None]  # 提取失败原因
    print(f"success={len(latencies)} errors={len(errors)} seconds={elapsed:.2f}")  # 输出成功数和失败数
    print(f"successful_rps={len(latencies)/elapsed:.2f}")  # 输出成功请求每秒数
    if latencies:  # 仅在有成功请求时计算延迟
        print(f"p50_ms={percentile(latencies, .50)*1000:.1f} p95_ms={percentile(latencies, .95)*1000:.1f} p99_ms={percentile(latencies, .99)*1000:.1f}")  # 输出延迟分位数
    if errors:  # 检查是否发生错误
        print("first_error:", errors[0])  # 显示第一条错误供排查


def main():  # 配置命令行入口
    parser = argparse.ArgumentParser()  # 创建参数解析器
    parser.add_argument("--backend", choices=["ollama", "tei"], default="ollama")  # 选择服务类型
    parser.add_argument("--url")  # 允许指定服务地址
    parser.add_argument("--model", default="qwen3-embedding:0.6b")  # 设置 Ollama 模型标签
    parser.add_argument("--mode", choices=["compare", "bench"], default="compare")  # 选择比较或压测
    parser.add_argument("--concurrency", type=int, default=4)  # 设置并发线程数
    parser.add_argument("--requests", type=int, default=200)  # 设置压测请求总数
    parser.add_argument("--repeat", type=int, default=1)  # 设置样本文本重复次数
    args = parser.parse_args()  # 解析参数
    if min(args.concurrency, args.requests, args.repeat) < 1:  # 检查数量参数
        parser.error("concurrency, requests and repeat must be positive")  # 拒绝非正数
    args.url = (args.url or ("http://127.0.0.1:11434" if args.backend == "ollama" else "http://127.0.0.1:8080")).rstrip("/")  # 设置默认地址
    if args.mode == "compare":  # 判断运行模式
        compare(args)  # 执行相似度比较
    else:  # 处理压测模式
        benchmark(args)  # 执行并发压测


if __name__ == "__main__":  # 仅在直接运行脚本时进入
    main()  # 启动程序
```

运行方式如下。Windows 若使用 Python 启动器，可把 `python3` 换成 `py -3`。

```bash
python3 embedding_compare.py --model qwen3-embedding:0.6b # 比较 0.6B 的问候语分数
python3 embedding_compare.py --model qwen3-embedding:4b # 比较 4B 的问候语分数
python3 embedding_compare.py --model qwen3-embedding:8b # 比较 8B 的问候语分数
python3 embedding_compare.py --model bge-m3 # 比较 BGE-M3 的问候语分数
python3 embedding_compare.py --backend tei # 比较当前 TEI 服务中的模型
```

观察「您好」是否排在前面，也看看模型是否把寒暄关系当作同义。少量例子只能帮助理解分数，无法证明模型在真实数据上更准确。做去重时尤其要加入否定、数字变化和语序变化的样本。

### （一）批量比较目录中的文本模型

仓库附带 `tools/embedding_catalog_compare.py`。脚本按相同的中文句对逐个调用 Ollama，输出 CSV 表格，包含「你好／您好」余弦分数、向量维度和 Spearman 排名相关系数。Spearman 越接近 1，表示模型对这些句对的排序越接近人工标签。人工示例只有 12 对，适合检查流程，正式选型应换成独立标注的业务样本。

脚本默认列出目录中可尝试文本嵌入的代表尺寸，跳过 Laya 的决策输出。多模态模型也只测文本能力。部分标签或接口可能随 Ollama 版本变化，失败会写入 CSV 的 error 行。默认不会下载模型，`--pull` 才会调用本机 Ollama 下载。全量模型会占用较多磁盘空间，建议先挑选几款。脚本设置请求结束后释放模型，适合在独立实验实例上运行，避免影响其他请求。

```bash
python3 tools/embedding_catalog_compare.py --pull --models qwen3-embedding:0.6b qwen3-embedding:4b bge-m3 > results.csv # 下载并比较三款模型
python3 tools/embedding_catalog_compare.py > results-all.csv # 比较已下载的目录模型并记录失败项
```

使用 `--pull` 的下载目标由 Ollama CLI 的服务配置决定。使用远程地址时需让 CLI 和 `--url` 指向同一实例。不同模型的余弦绝对值没有统一刻度，优先观察各模型在同一标注集上的排序相关性。

### （二）Laya 如何单独比较

Laya 按给定问题输出决策结果。下面按官方接口判断一句话是否包含问候，不能把返回概率当作两句话的余弦分数。

```bash
ollama pull laya # 下载决策模型
curl -fsS http://127.0.0.1:11434/v1/systemone -H 'Content-Type: application/json' -d '{"model":"laya","state":"您好","questions":{"greeting":{"type":"noul","instructions":"Does the text contain a greeting?","criteria":{"true":"The text contains a greeting.","false":"The text does not contain a greeting."}}}}' # 请求问候语判断
```

完整脚本如下。句对按原文编码，得到的是对称相似度的起点结果。部分模型对检索任务要求专用前缀或查询说明，正式评测时应按模型说明配置。```python
import argparse  # 读取命令行参数
import csv  # 输出可用表格软件打开的结果
import json  # 处理接口数据
import math  # 计算向量长度
import subprocess  # 按需调用 Ollama 下载模型
import sys  # 输出诊断信息
import urllib.request  # 调用本地嵌入接口

MODELS = [  # 覆盖目录中可用于文本嵌入的代表尺寸
    "embeddinggemma-biomed:740m",  # 医学模型的文本输入
    "embeddinggemma-2:270m",  # 纯文本轻量版
    "embeddinggemma-2:440m",  # 带视觉组件的版本
    "embeddinggemma-2:570m",  # 带音频组件的版本
    "embeddinggemma-2:740m",  # 完整模态版本
    "nomic-embed-text:v1.5",  # 旧版轻量文本模型
    "qwen3-embedding:0.6b",  # Qwen 轻量版
    "qwen3-embedding:4b",  # Qwen 中等尺寸
    "qwen3-embedding:8b",  # Qwen 大尺寸
    "mxbai-embed-large:335m",  # 英文检索模型
    "bge-m3:567m",  # 多语言模型
    "embeddinggemma:300m",  # Google 文本模型
    "nomic-embed-text-v2-moe",  # 多语言混合专家模型
    "all-minilm:22m",  # MiniLM 小尺寸
    "all-minilm:33m",  # MiniLM 大尺寸
    "snowflake-arctic-embed:22m",  # Arctic 22M
    "snowflake-arctic-embed:33m",  # Arctic 33M
    "snowflake-arctic-embed:110m",  # Arctic 110M
    "snowflake-arctic-embed:137m",  # Arctic 137M
    "snowflake-arctic-embed:335m",  # Arctic 335M
    "paraphrase-multilingual:278m",  # 多语言改写模型
    "snowflake-arctic-embed2:568m",  # Arctic 第二代
    "granite-embedding:30m",  # 英文小模型
    "granite-embedding:278m",  # 多语言模型
    "bge-large:335m",  # 默认英文版本
]  # 结束模型列表

PAIRS = [  # 人工示例标签从 0 到 4，越大越接近
    ("你好", "您好", 4),  # 礼貌程度不同的问候
    ("你好", "早上好", 3),  # 带时间信息的问候
    ("你好", "今天下雨了", 0),  # 不相关句子
    ("你好", "你吃饭了吗", 1),  # 可能用于寒暄
    ("订单已付款", "订单已经支付", 4),  # 支付状态同义
    ("订单已付款", "订单未付款", 0),  # 否定改变状态
    ("退款什么时候到账", "退款多久能收到", 4),  # 同一退款问题
    ("退款什么时候到账", "如何修改收货地址", 0),  # 不同问题
    ("明天上午开会", "会议安排在明天上午", 4),  # 同一时间和事件
    ("明天上午开会", "明天下午开会", 2),  # 时间不同
    ("请关闭空调", "麻烦把空调关掉", 4),  # 同一请求
    ("请关闭空调", "请打开空调", 1),  # 动作相反
]  # 结束句对列表


def ranks(values):  # 将数值转换为名次并处理并列
    order = sorted(range(len(values)), key=values.__getitem__)  # 按值从小到大排序
    result = [0.0] * len(values)  # 为每个原始位置准备名次
    start = 0  # 指向当前并列组的起点
    while start < len(order):  # 遍历所有名次
        end = start + 1  # 从下一位置寻找并列项
        while end < len(order) and values[order[end]] == values[order[start]]:  # 查找相同数值
            end += 1  # 扩大并列组
        rank = (start + 1 + end) / 2  # 使用并列名次的平均值
        for index in order[start:end]:  # 遍历并列组
            result[index] = rank  # 写回原始位置
        start = end  # 移到下一组
    return result  # 返回名次数组


def correlation(a, b):  # 计算两个名次数组的相关系数
    mean_a, mean_b = sum(a) / len(a), sum(b) / len(b)  # 计算平均名次
    numerator = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b))  # 计算协同变化
    denominator = math.sqrt(sum((x - mean_a) ** 2 for x in a) * sum((y - mean_b) ** 2 for y in b))  # 计算归一化系数
    return numerator / denominator if denominator else None  # 常量序列没有相关系数


def cosine(a, b):  # 计算两个向量的余弦相似度
    if len(a) != len(b):  # 确认向量维度相同
        raise ValueError("dimension mismatch")  # 拒绝不匹配的向量
    length = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))  # 计算长度乘积
    if not length:  # 检查是否有零向量
        raise ValueError("zero vector")  # 零向量不能计算余弦
    return sum(x * y for x, y in zip(a, b)) / length  # 返回相似度


def evaluate(model, url):  # 对单个模型运行同一组中文句对
    texts = list(dict.fromkeys(text for a, b, _ in PAIRS for text in (a, b)))  # 去重并保留文本顺序
    payload = json.dumps({"model": model, "input": texts, "truncate": False, "keep_alive": 0}, ensure_ascii=False).encode("utf-8")  # 构造批量请求并在结束后释放模型
    request = urllib.request.Request(url + "/api/embed", data=payload, headers={"Content-Type": "application/json"})  # 创建接口请求
    with urllib.request.urlopen(request, timeout=600) as response:  # 等待模型加载与计算
        vectors = json.load(response)["embeddings"]  # 读取每条文本的向量
    if len(vectors) != len(texts):  # 确认返回数量正确
        raise ValueError("embedding count mismatch")  # 避免错配文本
    lookup = dict(zip(texts, vectors))  # 建立文本到向量的映射
    scores = [cosine(lookup[a], lookup[b]) for a, b, _ in PAIRS]  # 计算各句对分数
    labels = [label for _, _, label in PAIRS]  # 提取人工标签
    rho = correlation(ranks(scores), ranks(labels))  # 计算 Spearman 排名相关系数
    return len(vectors[0]), rho, scores[0]  # 返回维度、相关系数和问候语分数


def main():  # 解析参数并逐个评测模型
    parser = argparse.ArgumentParser()  # 创建参数解析器
    parser.add_argument("--url", default="http://127.0.0.1:11434")  # 设置 Ollama 地址
    parser.add_argument("--models", nargs="+", default=MODELS)  # 允许只选择部分模型
    parser.add_argument("--pull", action="store_true")  # 显式启用下载
    args = parser.parse_args()  # 读取命令行参数
    writer = csv.writer(sys.stdout)  # 将结果写到标准输出
    writer.writerow(["model", "status", "dimension", "spearman", "hello_ninhao", "detail"])  # 输出表头
    for model in args.models:  # 逐个加载模型以减少显存竞争
        try:  # 单个模型失败时继续评测其余模型
            if args.pull:  # 仅在用户指定时下载
                subprocess.run(["ollama", "pull", model], check=True, stdout=sys.stderr)  # 下载指定模型
            dim, rho, hello = evaluate(model, args.url.rstrip("/"))  # 运行中文句对评测
            writer.writerow([model, "ok", dim, "" if rho is None else round(rho, 4), round(hello, 4), ""])  # 输出评测结果
        except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.CalledProcessError) as exc:  # 捕获下载或接口异常
            writer.writerow([model, "error", "", "", "", str(exc)])  # 保留错误供排查


if __name__ == "__main__":  # 仅在直接运行时执行
    main()  # 启动评测
```

## 八、测量 T4 的并发吞吐

在运行 TEI 的机器上逐级测并发，或在固定网络条件的客户端运行。脚本每次发送一条文本，预热三次后统计成功请求数、错误数、总吞吐和成功请求的延迟分位数。线程等待进入工作线程的时间不计入单请求延迟，服务端排队和网络传输会计入。

```bash
python3 embedding_compare.py --backend tei --mode bench --concurrency 1 # 测单并发基线
python3 embedding_compare.py --backend tei --mode bench --concurrency 4 # 测四路并发
python3 embedding_compare.py --backend tei --mode bench --concurrency 8 # 测八路并发
python3 embedding_compare.py --backend tei --mode bench --concurrency 16 # 测十六路并发
python3 embedding_compare.py --backend tei --mode bench --concurrency 32 # 测三十二路并发
python3 embedding_compare.py --backend tei --mode bench --concurrency 8 --repeat 8 # 增加文本长度后重测
python3 embedding_compare.py --backend ollama --model qwen3-embedding:4b --mode bench --concurrency 8 # 测 Ollama 对照组
```

另一终端可持续观察显存与利用率。

```bash
nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv -l 1 # 每秒输出一次显卡状态
```

### （一）怎样读压测结果

| 观察到的现象 | 可能原因与下一步 |
| --- | --- |
| 并发增加，吞吐增加，P95 可接受 | 继续小步增加并发 |
| 吞吐趋平，P95 明显变高 | 可能已排队，降低并发或检查批次预算 |
| 显存接近上限或出现内存不足 | 降低批次 token 预算、缩短文本或换小模型 |
| 返回 429 | 检查服务并发上限，客户端限流并按需退避 |
| GPU 利用率低且吞吐低 | 检查分词 CPU、网络、客户端线程和模型是否完整上卡 |

正式比较时固定模型版本和文本集，分别测短句、中等段落、长文，重复多轮并记录峰值显存。重复字符串只是制造不同长度的简易负载，实际 token 数应由分词器或服务指标确认。脚本属于固定并发的闭环测试，不能直接模拟固定到达速率的生产流量。测试在线服务时还应加入真实长度分布、目标 QPS 和端到端排队时间。

### （二）如何比较 0.6B、4B、8B

| 项目 | 0.6B | 4B | 8B |
| --- | --- | --- | --- |
| 中文 STS 官方分数 | 54.52 | 61.26 | 63.53 |
| 标称 FP16 权重 | 1.12 GiB | 7.45 GiB | 14.90 GiB |
| 单张 T4 的 TEI 起步建议 | 首选基线 | 小批验证后扩容 | 通常缺少运行余量 |
| 预期资源压力 | 较低 | 较高 | 最高 |
| 实际吞吐与 P95 | 需实测 | 需实测 | 需实测 |

建议为每次实验记录模型、后端、精度、文本长度、并发、成功 RPS、P95、错误率和显存峰值。表中资源压力依据模型大小推断，实际吞吐排序还受算子、输入长度和批处理影响。

### （三）用吞吐和延迟估算服务容量

假设一次实验在稳定阶段得到 80 个成功请求每秒，平均请求耗时 0.10 秒，那么平均约有 8 个请求处于处理中或等待中。这个关系来自平均在途请求数约等于吞吐乘以平均耗时。这里的数字仅用于演示计算，来自真实服务的数值需要自行测量。

如果业务要求每秒 200 个请求，单卡实测在满足 P95 目标时只能处理每秒 80 个请求，简单相除得到至少 3 张同等显卡的理论起点。实际还要给流量波动、实例故障和负载不均留余量，并用业务流量验证。请求里包含多条文本时，务必同时统计文本每秒数。

### （四）注意向量库的空间

以每个向量使用 32 位浮点数计算，一百万条 1024 维向量的原始数据约为 3.81 GiB，2560 维约为 9.54 GiB，4096 维约为 15.26 GiB。计算方式是条数乘维度再乘 4 字节。索引、原文、副本和数据库管理开销需要另算。

Qwen3 支持可变输出维度，称为 MRL。实际服务是否允许指定维度取决于后端接口。缩短后应重新测量召回率，并保持文档和查询维度一致。

## 九、从实验结果做选型

- **中文去重与同义判断**优先看业务句对的排序和阈值误判，先对比 0.6B、4B 与 BGE-M3。
- **中文知识库检索**优先看 Recall@K 与 MRR，必要时对召回结果增加重排序模型。重排序会逐对检查问题和文档，通常增加延迟。
- **单卡高并发**先用 0.6B 找到满足 P95 和错误率目标的并发区间，再衡量 4B 的质量增益。
- **质量优先、流量较低**可验证 Ollama 的 8B 量化版，并检查是否有 CPU 分担。若追求 TEI 原始权重质量，可考虑更大显存的显卡。
- **向量库容量紧张**可测试 Qwen3 的可变输出维度能力。缩短向量通常能节省存储与检索成本，但需要重新评估质量，并确保查询和文档使用相同维度。

结论是，公开中文评测中 Qwen3 8B 在这三个尺寸里得分最高，单张 T4 的部署起点则更适合选 0.6B 和 BGE-M3。4B 值得在质量与吞吐之间做一次实测。最终选择应同时满足业务质量、延迟、显存和错误率要求。

## 十、参考资料

- [Ollama 嵌入模型目录](https://ollama.com/search?c=embedding)
- [Qwen3-Embedding 官方仓库与评测表](https://github.com/QwenLM/Qwen3-Embedding)
- [Qwen3-Embedding-0.6B 模型卡](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)
- [Ollama Qwen3-Embedding 标签与量化体积](https://ollama.com/library/qwen3-embedding/tags)
- [BGE-M3 模型卡](https://huggingface.co/BAAI/bge-m3)
- [EmbeddingGemma 模型卡](https://huggingface.co/google/embeddinggemma-300m)
- [NVIDIA T4 官方规格](https://www.nvidia.com/en-us/data-center/tesla-t4/)
- [TEI 官方仓库、镜像与启动参数](https://github.com/huggingface/text-embeddings-inference)
- [Ollama 嵌入 API 文档](https://docs.ollama.com/api/embed)
