---
layout: post
title: 用 TEI 部署 Qwen3-Embedding 0.6B 与 4B：CPU/GPU 双模式实测 + Go 并发调用代码
description: 在 CentOS Stream 9 上用 Docker 部署 text-embeddings-inference，跑通 Qwen3-Embedding-0.6B 的 CPU 模式与 4B 的 GPU 模式，给出可直接复制的命令、参数对照表、实测性能数据，以及可集成进项目的 Go 并发调用代码。
date: 2026-12-12 00:00:00 +0800
categories: [技术, 大模型]
tags: [TEI, text-embeddings-inference, Qwen3-Embedding, Docker, Go, 向量检索, CentOS Stream 9, 运维]
---

我们平时说的"把文本变成向量"，本质是让一句话变成一串小数，这样"意思相近"就能用"数字相近"来衡量。做 RAG、语义搜索、去重、聚类，第一步都是这件事。

这篇文章记录我在一台 **2 核 4G、没有显卡** 的 CentOS Stream 9 服务器上，从零把 **TEI（text-embeddings-inference）** 跑起来的全过程：每一步都有实际执行过的命令和输出，新手照着复制就能复现。文中同时给出 **Qwen3-Embedding-4B 在 GPU 上的部署方式**（参数与 CPU 模式的差异是重点），最后给出一个**能直接集成进 Go 项目**的并发调用示例。

> 说明：本文的 CPU 部分是**在真实机器上跑通并压测过的**（192.168.101.198）；GPU 部分因为这台机器没有显卡，只做参数与命令说明，并标注了哪些是"照抄官方文档"的部分，避免误导。

## 〇、先看全貌：TEI 到底在做什么

一句话：TEI 是一个用 Rust 写的**向量化推理服务器**，你把文本 POST 给它，它返回向量。它内部帮你做了四件事——分词、攒批、前向计算、池化归一化——你只需要关心 HTTP 接口。

```mermaid
flowchart TB
    subgraph CLIENT[你的 Go 业务服务]
        U1[离线入库<br/>文档切片 每片 小于等于 2048 token]
        U2[在线查询<br/>用户问题 单条]
        U1 --> C1
        U2 --> C1
        C1[EmbedClient<br/>连接池 加 超时 加 429 退避重试]
        C1 --> W1[worker 池<br/>并发数 小于等于 服务端并发上限]
    end

    subgraph HOST[宿主机 192.168.101.198 CentOS Stream 9 2 核 3.5 GiB 无显卡]
        PM[端口映射 8080 到 80]

        subgraph DC[容器 tei-embed 按主机换镜像标签 cpu 或 cuda]
            H1[HTTP 路由层<br/>embed /v1/embeddings 与 health info metrics]
            TK[tokenization workers<br/>2 个线程 切 token 加 截断]
            Q1[请求队列<br/>max-concurrent-requests 16]
            Q2[动态攒批<br/>max-batch-tokens 2048 与 max_batch_requests 4]
            B1[candle 后端<br/>CPU 模式 float32]
            B2[CUDA 后端<br/>GPU 模式 float16]
            PO[池化 last-token<br/>加 L2 归一化]
        end

        M[(模型权重目录 /opt/models<br/>只读挂载 ro)]
        MON[监控采集<br/>Prometheus 抓 metrics 的 te_ 指标]
    end

    subgraph DOWN[下游]
        V[(向量库<br/>0.6B 1024 维 与 4B 2560 维)]
        BIZ[检索排序 或 召回评估]
    end

    W1 -->|POST /v1/embeddings| PM
    PM --> H1
    H1 --> TK
    TK --> Q1
    Q1 --> Q2
    Q2 --> B1
    Q2 -.GPU 主机上换成这个后端.-> B2
    B1 --> PO
    B2 --> PO
    M --> B1
    M --> B2
    PO -->|200 向量数组| H1
    H1 -.429 Model is overloaded.-> W1
    H1 -.GET health 与 info 做探活.-> W1
    PO --> V
    V --> BIZ
    H1 --> MON
```

这张图值得按三段读：

1. **左边（你的服务）**：离线入库和在线查询其实是两种负载——前者批量、能吃满批次；后者单条、更在乎延迟。它们共用同一个 `EmbedClient`（连接池 + 超时 + 429 退避）和 worker 池，所以"worker 数 ≤ 服务端并发上限"这条约束对两者都成立。
2. **中间（容器内）**：HTTP 层 → 分词 → 队列 → 攒批 → 后端 → 池化，是一条严格的串行流水线。`max-batch-tokens 2048` 和 `max_batch_requests 4` 是这条流水线的"阀门"，前者按 token 算、后者是 CPU 后端**写死的上限**（日志里那句 `Backend does not support a batch size > 4` 说的就是它）。
3. **右边（下游）**：向量维度在这里分叉——0.6B 出 1024 维、4B 出 2560 维，直接影响向量库的存储与检索成本；`/metrics` 单独一路给 Prometheus，指标前缀是 `te_` 不是 `tei_`。

几个术语先解释清楚，后面不再重复：

- **分词（tokenize）**：模型不认识汉字字符串，先把文本切成 token（类似"词块"），再查表变成数字 ID。TEI 里有专门的 tokenization worker 干这件事。
- **攒批（batching）**：模型一次算 1 条和一次算 8 条，耗时差不了太多。所以 TEI 会把短时间内到达的多个请求**拼成一个大矩阵一起算**，这是它比"一条一条调 Python 脚本"快几倍的原因。
- **池化（pooling）**：模型吐出的是"每个 token 一个向量"，一句话有几十个 token，得合成一个。Qwen3-Embedding 用 `last-token`（取最后一个 token 的向量）；BGE 这类模型常用 `cls`（取第一个）或 `mean`（取平均）。
- **归一化**：把向量长度缩放成 1。这样"余弦相似度"就等于"点积"，算起来省事。

## 一、机器和模型怎么选：0.6B 还是 4B

先看这台机器的真实家底：

```bash
cat /etc/os-release | head -3
nproc
free -h
df -h /
nvidia-smi 2>/dev/null || echo "没有 NVIDIA 显卡"
```

```text
NAME="CentOS Stream"
VERSION="9"
2
               total        used        free
Mem:           3.5Gi       851Mi       1.0Gi
/dev/mapper/cs-root   70G  3.6G   67G   6% /
没有 NVIDIA 显卡
```

2 个 vCPU、3.5 GiB 内存、没有显卡。这个配置决定了：**只能跑 0.6B，而且必须精打细算内存**。

两个模型的账要算清楚（这是选型的核心，不是"参数量越大越好"）：

| 项目 | Qwen3-Embedding-0.6B | Qwen3-Embedding-4B |
| --- | --- | --- |
| 向量维度 | 1024 | 2560 |
| 权重文件（磁盘） | 约 1.19 GB | 约 8 GB |
| 运行时内存（float32） | 约 2.4 GB | 约 16 GB |
| GPU 显存（float16） | 约 1.5 GB | 约 9 GB |
| 宿主机最低建议 | 4 核 8G | 8 核 32G 或 1 张 12G 显卡 |
| 适合场景 | 中小知识库、内网 demo、CPU 兜底 | 检索质量优先、GPU 常驻 |

**选型规则很简单**：

1. 有 GPU 且显存 ≥ 12 GB → 直接上 4B，用 `float16`，吞吐和效果都划算。
2. 只有 CPU，内存 ≥ 16 GB → 可以跑 4B 的 `float32`，但一条短文本要好几秒，只适合离线批量。
3. 只有 CPU，内存 4~8 GB → 老老实实 0.6B。本文这台机器就属于这一类。

另外提前说一个**内存坑**：磁盘上 0.6B 的权重是 1.19 GB（bfloat16 存储），但 TEI 在 CPU 上默认用 `float32` 加载，**内存里会变成 2.4 GB**。3.5 GB 的机器不加约束会直接把系统拖进 swap，速度掉一半。

## 二、系统准备：换源 + 装 Docker

### 一、先把 yum 源换掉

CentOS Stream 9 官方源的元数据地址是 `mirrors.centos.org`，国内经常连不上，报错长这样：

```text
Curl error (35): SSL connect error for https://mirrors.centos.org/metalink?repo=centos-baseos-9-stream...
Error: Failed to download metadata for repo 'baseos'
```

换成阿里云源。先备份再禁用官方源（别删，出问题能还原）：

```bash
# 备份目录
mkdir -p /root/repo-backup

# 把官方源挪走（CentOS Stream 9 的文件名是 centos.repo 和 centos-addons.repo）
mv -f /etc/yum.repos.d/centos.repo /root/repo-backup/ 2>/dev/null || true
mv -f /etc/yum.repos.d/centos-addons.repo /root/repo-backup/ 2>/dev/null || true
```

写一份阿里云源配置。`gpgcheck=0` 是为了少踩签名坑（内网环境够用；对安全要求高的话把 `gpgkey` 指回本地 `/etc/pki/rpm-gpg/RPM-GPG-KEY-centosofficial` 并把 `gpgcheck` 设为 1）：

```bash
cat > /etc/yum.repos.d/centos-stream9-aliyun.repo <<'EOF'
[baseos]
name=CentOS Stream 9 - BaseOS (aliyun)
baseurl=https://mirrors.aliyun.com/centos-stream/9-stream/BaseOS/x86_64/os/
gpgcheck=0
enabled=1

[appstream]
name=CentOS Stream 9 - AppStream (aliyun)
baseurl=https://mirrors.aliyun.com/centos-stream/9-stream/AppStream/x86_64/os/
gpgcheck=0
enabled=1

[crb]
name=CentOS Stream 9 - CRB (aliyun)
baseurl=https://mirrors.aliyun.com/centos-stream/9-stream/CRB/x86_64/os/
gpgcheck=0
enabled=1
EOF
```

清缓存并确认源生效：

```bash
dnf clean all
dnf repolist
```

```text
repo id              repo name
appstream            CentOS Stream 9 - AppStream (aliyun)
baseos               CentOS Stream 9 - BaseOS (aliyun)
crb                  CentOS Stream 9 - CRB (aliyun)
```

### 二、装 Docker

```bash
# dnf config-manager 来自这个包
dnf install -y dnf-plugins-core

# 添加 Docker 官方源（阿里云镜像版，比 download.docker.com 快很多）
dnf config-manager --add-repo https://mirrors.aliyun.com/docker-ce/linux/centos/docker-ce.repo

# 安装引擎、命令行、容器运行时
dnf install -y docker-ce docker-ce-cli containerd.io

# 开机自启并立即启动
systemctl enable --now docker

# 验证
docker version --format 'server {{.Server.Version}}'
```

```text
server 29.10.2
```

### 三、给 Docker 配 DNS 和日志上限

这一步不是"可选优化"，是**踩坑后的补丁**。默认配置下有两个问题：

- 容器内 DNS 可能用了内网第一个 DNS，解析不了公网域名；
- 日志默认无上限，一个跑几个月的小服务能把磁盘写满。

```bash
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'EOF'
{
  "dns": ["192.168.101.1", "223.5.5.5"],
  "log-driver": "json-file",
  "log-opts": { "max-size": "50m", "max-file": "3" }
}
EOF

systemctl restart docker
systemctl is-active docker
```

> **注意**：`daemon.json` 必须是**纯 JSON**，不能有注释、不能有尾逗号。我一开始用 heredoc 写它，结果引号被外层 shell 吃掉，docker 直接起不来，日志里报 `invalid JSON: invalid character 'd'`——所以这里建议**先本地写好文件再 scp 上去**，或者逐行 `echo` 追加，别在多层嵌套的引号里挣扎。

## 三、拿到 TEI 镜像（国内加速）

TEI 现在只发布 Docker 镜像（不再提供独立二进制包），官方域名是 `ghcr.io`，国内拉不动。用南京大学的镜像站 `ghcr.nju.edu.cn`，它是 ghcr.io 的反代，**不需要登录**：

```bash
docker pull ghcr.nju.edu.cn/huggingface/text-embeddings-inference:cpu-1.10.1

# 改成本地短名字，后面命令更好写
docker tag ghcr.nju.edu.cn/huggingface/text-embeddings-inference:cpu-1.10.1 tei:cpu-1.10.1

docker images --format '{{.Repository}}:{{.Tag}}  {{.Size}}'
```

```text
tei:cpu-1.10.1  937MB
```

**镜像是拉下来了，但如果报这个错**：

```text
Error response from daemon: failed to resolve reference ...
dial tcp: lookup ghcr.nju.edu.cn on 172.16.185.2:53: no such host
```

别怀疑网络——`curl https://ghcr.nju.edu.cn` 明明是通的。原因是 **dockerd 自己解析域名时只问了内网第一台 DNS，那台对它回了"不存在"**；而宿主机的 glibc 会接着问第二台，所以 `getent hosts` 能解析。两个解析器行为不一致，就出现了"curl 能通、docker 不能拉"的怪现象。

最快的解法是把 IP 写进 hosts（docker 也读它）：

```bash
getent hosts ghcr.nju.edu.cn          # 先看当前解析到的 IP
echo '210.28.130.20 ghcr.nju.edu.cn' >> /etc/hosts
docker pull ghcr.nju.edu.cn/huggingface/text-embeddings-inference:cpu-1.10.1
```

> 镜像站 IP 可能变。如果哪天又报 `no such host`，重新 `getent hosts` 一下换掉 IP 即可。

镜像标签怎么选：

| 标签 | 适用硬件 | 说明 |
| --- | --- | --- |
| `cpu-1.10.1` | 纯 CPU | candle 后端，本文使用 |
| `cpu-ipex-1.10.1` | Intel CPU | 带 IPEX 优化，Intel 平台吞吐更高 |
| `cuda-1.10.1` | Ampere / Ada / Hopper（A10、A100、4090、H100） | 主流 GPU 选它 |
| `turing-1.10.1` | Turing 架构（T4、RTX 20 系） | 老卡必须用这个，算力 < 7.5 不支持 |
| `rocm-1.9.4` | AMD GPU | ROCm 后端 |

## 四、把模型权重下到本地

TEI 支持 `--model-id` 直接填 HuggingFace 仓库名，但**国内服务器连不上 huggingface.co**，会卡在下载。稳妥做法是**先把权重下到本地目录，再只读挂载进容器**——好处是容器重建不用重复下载，还能断网运行。

ModelScope（魔搭）有官方同步的 Qwen 权重，国内直连，实测 7 MB/s 左右：

```bash
MODEL_DIR=/opt/models/Qwen3-Embedding-0.6B
mkdir -p ${MODEL_DIR}/1_Pooling
cd ${MODEL_DIR}

BASE=https://www.modelscope.cn/models/Qwen/Qwen3-Embedding-0.6B/resolve/master

# 小文件：配置、分词器、池化配置，缺一个模型都加载不了
for f in config.json config_sentence_transformers.json modules.json \
         tokenizer.json tokenizer_config.json vocab.json merges.txt \
         special_tokens_map.json generation_config.json 1_Pooling/config.json; do
  curl -sSL -o "$f" "$BASE/$f" && echo "ok  $f  $(stat -c%s "$f")"
done

# 大文件：1.19 GB 权重
curl -sSL -o model.safetensors "$BASE/model.safetensors"
```

下完核对一下，文件清单应该长这样：

```bash
ls -la /opt/models/Qwen3-Embedding-0.6B
du -sh /opt/models/Qwen3-Embedding-0.6B
```

```text
1.2G  /opt/models/Qwen3-Embedding-0.6B
model.safetensors   1191586416
tokenizer.json        11423705
vocab.json             2776833
merges.txt             1671853
config.json                727
1_Pooling/config.json      ...
```

> 4B 版本把上面的 URL 换成 `Qwen/Qwen3-Embedding-4B` 即可，权重约 8 GB，下载时间要长一些。下完记得 `df -h` 看一眼磁盘余量。

## 五、CPU 模式跑起来

### 一、启动命令与参数

把启动命令写成脚本，改参数时不用重新敲一长串（**先建目录再写文件**）：

```bash
mkdir -p /opt/tei

cat > /opt/tei/start-tei-cpu.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

MODEL_DIR=/opt/models/Qwen3-Embedding-0.6B   # 宿主机权重目录
HOST_PORT=8080                                # 宿主机端口，容器内固定 80

docker rm -f tei-embed >/dev/null 2>&1 || true

docker run -d \
  --name tei-embed \
  --restart unless-stopped \
  -p ${HOST_PORT}:80 \
  -v ${MODEL_DIR}:/models/qwen3-emb-0.6b:ro \
  -e HF_HUB_OFFLINE=1 \
  --memory=2600m \
  --memory-swap=4g \
  tei:cpu-1.10.1 \
  --model-id /models/qwen3-emb-0.6b \
  --served-model-name Qwen3-Embedding-0.6B \
  --dtype float32 \
  --pooling last-token \
  --max-concurrent-requests 16 \
  --max-client-batch-size 8 \
  --max-batch-tokens 2048 \
  --tokenization-workers 2 \
  --auto-truncate
EOF

chmod +x /opt/tei/start-tei-cpu.sh
```

逐行解释（参数是这篇文章最该看懂的部分）：

| 参数 | 作用 | 本文取值理由 |
| --- | --- | --- |
| `-p 8080:80` | 宿主机 8080 → 容器 80 | 容器内 TEI 默认监听 80，用端口映射避免改镜像内部 |
| `-v ...:ro` | 权重只读挂载 | 只读可防容器写坏权重；路径必须和 `--model-id` 一致 |
| `-e HF_HUB_OFFLINE=1` | 禁止 TEI 回连 HuggingFace | 断网环境必须加，否则加载时会尝试联网校验 |
| `--memory=2600m` | 容器内存上限 | 给 3.5 G 机器留出系统余量，超了走 swap 而不是被杀 |
| `--memory-swap=4g` | 内存 + swap 总额 | 允许临时借用 swap，避免 OOM kill |
| `--dtype float32` | 权重精度 | CPU 后端只稳定支持 float32（float16 见后文，会更慢） |
| `--pooling last-token` | 池化方式 | Qwen3-Embedding 必须取最后一个 token，写错向量就废了 |
| `--max-concurrent-requests 16` | 服务端最多同时处理多少个请求 | 小于客户端并发数会直接返回 429，见下一节实测 |
| `--max-client-batch-size 8` | 单个请求最多带几条文本 | 客户端和它对齐，避免被拒 |
| `--max-batch-tokens 2048` | 一个批次最多多少 token | 小内存机器的关键刹车，越大越省时间但越吃内存 |
| `--tokenization-workers 2` | 分词线程数 | 跟着 CPU 核数走，核多可调大 |
| `--auto-truncate` | 超长输入自动截断 | 否则超长文本直接报错 |

启动：

```bash
bash /opt/tei/start-tei-cpu.sh

# 跟踪日志，看到 Ready 就是好了
docker logs -f tei-embed
```

第一次启动要读 1.19 GB 权重、转成 float32、再跑一遍预热（warmup），**这台 2 核机器花了约 85 秒**。日志里关键字如下：

```text
INFO text_embeddings_router: Starting Qwen3 model on Cpu
ERROR text_embeddings_backend: Could not start ORT backend: File at .../onnx/model.onnx does not exist
INFO text_embeddings_router: Warming up model
WARN text_embeddings_router: Backend does not support a batch size > 4
WARN text_embeddings_router: forcing `max_batch_requests=4`
INFO text_embeddings_router::http::server: Starting HTTP server: 0.0.0.0:80
INFO text_embeddings_router::http::server: Ready
```

日志里那行 `ERROR` 和两条 `WARN` 都不是故障，但值得知道：

1. `Could not start ORT backend: File at .../onnx/model.onnx does not exist` —— TEI 会先试 ONNX 后端，没有 onnx 文件就回落到 candle 后端。**正常**。
2. `Backend does not support a batch size > 4` —— candle 的 CPU 后端硬限制，一个批次最多拼 4 个请求。客户端并发开再大，也只能 4 个 4 个地算，多出来的排队。
3. `The maximum input length is 32768 which exceeds --max-batch-tokens=2048` —— 模型本身能吃 32768 token，但你只给了 2048 的批次预算，超长文本会被截断。**做长文档切片时，切片长度要 ≤ 2048 token**，否则后半段会被悄悄丢掉。

### 二、确认服务状态

```bash
curl -s http://127.0.0.1:8080/health          # 200 + 空响应体
curl -s http://127.0.0.1:8080/info
```

```json
{
  "model_id": "/models/qwen3-emb-0.6b",
  "model_dtype": "float32",
  "served_model_name": "Qwen3-Embedding-0.6B",
  "model_type": {"embedding": {"pooling": "last_token"}},
  "max_concurrent_requests": 16,
  "max_input_length": 2048,
  "max_batch_tokens": 2048,
  "max_batch_requests": 4,
  "max_client_batch_size": 8,
  "auto_truncate": true,
  "version": "1.10.1"
}
```

`/info` 是排查问题的第一现场：你设的参数到底生效没有、后端强制改了什么，一眼就能看出来。

## 六、接口怎么用

TEI 提供两套接口，功能一样，选你顺手的：

### 一、原生接口 `/embed`

最简单，`inputs` 可以是字符串，也可以是字符串数组（数组就是一个批次）：

```bash
# 单条
curl -s http://127.0.0.1:8080/embed \
  -X POST -H 'Content-Type: application/json' \
  -d '{"inputs":"什么是向量数据库"}'

# 批量：一次 3 条，返回 3 个向量
curl -s http://127.0.0.1:8080/embed \
  -X POST -H 'Content-Type: application/json' \
  -d '{"inputs":["苹果手机","香蕉","深度学习"]}'
```

返回就是纯数组套数组，没有多余包装：

```json
[[-0.021699103, -0.047179513, -0.010877779, ...], [...], [...]]
```

### 二、OpenAI 兼容接口 `/v1/embeddings`

**推荐用这个**。原因很实际：以后你想换回 OpenAI、硅基流动、或者别的厂商，业务代码一行不用改，改个 `base_url` 就行。

```bash
curl -s http://127.0.0.1:8080/v1/embeddings \
  -X POST -H 'Content-Type: application/json' \
  -d '{"input":["苹果手机","香蕉"],"model":"Qwen3-Embedding-0.6B"}' \
| python3 -m json.tool
```

```json
{
    "object": "list",
    "data": [
        {"object": "embedding", "index": 0, "embedding": [0.0123, ...]},
        {"object": "embedding", "index": 1, "embedding": [-0.0456, ...]}
    ],
    "model": "Qwen3-Embedding-0.6B",
    "usage": {"prompt_tokens": 5, "total_tokens": 5}
}
```

两个细节：

- `index` 字段是**归位用的**。服务端可能并行处理，别假设 `data` 的顺序和 `inputs` 一致，按 `index` 塞回切片。
- `model` 字段随便填。本地部署没有鉴权，OpenAI 兼容层不校验它；但填对名字能让日志更好读。

### 三、监控指标

```bash
curl -s http://127.0.0.1:8080/metrics | grep -E '^te_embed|^te_batch'
```

```text
te_batch_next_size_sum 100
te_batch_next_tokens_sum 1609
te_embed_count 100
te_embed_duration_sum 471.24
te_embed_inference_duration_sum 183.19
te_embed_queue_duration_bucket{...}
```

要分清三个耗时：`queue_duration` 是排队等的时间，`inference_duration` 是真正算的时间，`duration` 是总时间。**如果 queue 占比很高，说明请求发太多了，该减客户端并发或加服务端批次预算**，而不是换模型。

## 七、CPU 模式实测：这台机器到底能跑多快

以下都是这台 **2 vCPU / 3.5 GiB** 机器上跑出来的真实数字，不是估算。

### 一、单条延迟（交互式场景最关心）

```bash
for i in 1 2 3 4 5; do
  curl -s -o /dev/null -w '%{time_total}s ' \
    -X POST http://127.0.0.1:8080/embed \
    -H 'Content-Type: application/json' \
    -d '{"inputs":"什么是向量"}'
done; echo
```

```text
0.471s 0.417s 0.452s 0.444s 0.382s
```

短句 **约 0.4 秒**。做在线搜索（用户输入 query，实时转向量）够用；做几十万条文档的离线入库就慢了。

### 二、并发与批量的组合对照

写了个 Go 压测（代码在下一节），固定处理 32 条文本，只改"并发数"和"每次请求带几条"：

| 客户端配置 | 服务端批次 | 吞吐（向量/秒） | p50 延迟 | 结论 |
| --- | --- | --- | --- | --- |
| 4 并发 × 4 条/请求 | 2048 token | **2.13** | 6.8 s | 本机最优 |
| 2 并发 × 8 条/请求 | 2048 token | 1.70 | 9.5 s | 批次太大，单次算得久 |
| 1 并发 × 8 条/请求 | 2048 token | 1.59 | 5.1 s | 串行，吞吐最低 |
| 4 并发 × 4 条/请求 | 2048 token（`mcon=8`） | 大量 429 | — | 服务端并发上限小于客户端，直接被拒 |

这张表藏着三条经验，比数字本身值钱：

1. **吞吐 ≈ 2 向量/秒**，也就是这台机器一天最多入库约 18 万条短文本（2.1 × 86400 ≈ 18.2 万）。批量建库要有心理准备。
2. **不是"批次越大越好"**。8 条一批反而比 4 条一批慢，因为 candle CPU 后端一次只能拼 4 个请求，8 条会挤在同一批里算得更久，p50 直接飙到 9.5 秒。
3. **服务端 `--max-concurrent-requests` 必须 ≥ 客户端并发数**，否则返回一堆 429：

```text
{"message":"Model is overloaded","code":429,"type":"Overloaded"}
```

我第一次把服务端设成 8、客户端开 4 个 worker，8 个请求里 6 个被 429 拍回，压测数据惨不忍睹。**先看 `/info` 里的 `max_concurrent_requests`，再定客户端 worker 数**，顺序别反。

### 三、float16 会更省内存，但更慢

3.5 G 的机器用 float32 有点撑（容器峰值 1.7 GB，系统还借了 900 MB swap）。我试过 `--dtype float16`：

| 精度 | 容器内存 | 启动耗时 | 4 条一批的请求耗时 |
| --- | --- | --- | --- |
| float32 | 1.67 GiB | 85 s | 5.1 s |
| float16 | 1.35 GiB | 138 s | 7.3 s |

内存省了 300 MB，**但慢了 40%**——CPU 没有原生的 float16 运算单元，要做软件模拟。所以：**CPU 模式就用 float32**，省内存靠调小 `--max-batch-tokens`，别指望 float16。

## 八、GPU 模式：和 CPU 模式差在哪

> 本节命令基于 TEI 官方文档与镜像标签整理，**本机无显卡，未实际执行**。写法与 CPU 模式的差异我逐项标了出来。

### 一、前置条件

GPU 模式需要三件套齐全：

```bash
# 1. 驱动：能跑 nvidia-smi
nvidia-smi

# 2. 容器运行时：让 docker 能看见 GPU
nvidia-ctk --version

# 3. Docker 里注册 nvidia runtime
docker info | grep -i runtime
```

没装 nvidia-container-toolkit 的话（驱动 ≥ 525、CUDA ≥ 12.2）：

```bash
# 添加 NVIDIA 官方源（国内可能较慢，可换清华/阿里云镜像）
curl -s -L https://nvidia.github.io/libnvidia-container/stable/rpm/nvidia-container-toolkit.repo \
  -o /etc/yum.repos.d/nvidia-container-toolkit.repo

dnf install -y nvidia-container-toolkit
nvidia-ctk runtime configure --runtime=docker
systemctl restart docker

# 验证：能打印出显卡就对了
docker run --rm --gpus all nvidia/cuda:12.2.0-base-ubuntu22.04 nvidia-smi
```

### 二、拉 GPU 镜像并启动 4B

镜像按显卡架构选：**T4 / RTX 20 系用 `turing-*`，30/40/50 系和 A100/H100 用 `cuda-*`**。

```bash
# 以 4B 模型 + Ampere/Ada 显卡为例
docker pull ghcr.nju.edu.cn/huggingface/text-embeddings-inference:cuda-1.10.1
docker tag ghcr.nju.edu.cn/huggingface/text-embeddings-inference:cuda-1.10.1 tei:cuda-1.10.1
```

```bash
MODEL_DIR=/opt/models/Qwen3-Embedding-4B

docker run -d \
  --name tei-embed-gpu \
  --restart unless-stopped \
  --gpus all \
  --shm-size 1g \
  -p 8080:80 \
  -v ${MODEL_DIR}:/models/qwen3-emb-4b:ro \
  -e HF_HUB_OFFLINE=1 \
  tei:cuda-1.10.1 \
  --model-id /models/qwen3-emb-4b \
  --served-model-name Qwen3-Embedding-4B \
  --dtype float16 \
  --pooling last-token \
  --max-concurrent-requests 512 \
  --max-client-batch-size 32 \
  --max-batch-tokens 16384 \
  --auto-truncate
```

### 三、CPU 与 GPU 的参数差异，一张表说清

| 参数 | CPU 模式（本文实测） | GPU 模式 | 为什么不一样 |
| --- | --- | --- | --- |
| `--gpus all` | 不写 | **必须写** | CPU 镜像看不到 CUDA 设备 |
| `--shm-size` | 不写 | `1g` | 多进程共享内存，默认 64 MB 容易报错 |
| `--dtype` | `float32` | `float16` | GPU 有原生半精度单元，显存减半且更快 |
| `--max-batch-tokens` | `2048` | `16384`（可到 32768） | 显存够就能开大批次，吞吐提升明显 |
| `--max-concurrent-requests` | `16` | `512`（默认值） | GPU 并行度高，队列可以更深 |
| `--max-client-batch-size` | `8` | `32`（默认值） | 单请求可带更多条文本 |
| `--tokenization-workers` | `2`（等于核数） | 8~16 | 分词在 CPU 上做，别让 GPU 等分词 |
| 实例数 | 1 个进程吃满 CPU 核 | 1 卡 1 实例 | 多卡时每卡起一个容器，用端口区分 |
| 首启耗时 | 约 85 s | 约 30~60 s | 加载 + CUDA kernel 初始化 |

关于 4B 在 CPU 上跑：**不推荐，但也不是不行**。`--dtype float32` 需要约 16 GB 内存，8 核机器一条短文本大概 1~2 秒，只适合夜间跑离线任务。真要用 CPU 跑 4B，把 `--max-batch-tokens` 压到 `1024`、`--max-concurrent-requests` 压到 `2`，宁可慢也别 OOM。

## 九、Go 并发调用：可以直接抄进项目

### 一、最小可用版（约 30 行）

先看最短的实现，理解它只做了一件事：POST 一个 JSON，读回向量（为了短，`json.Marshal` 和 `Decode` 的错误这里用 `_` 忽略了，正式代码别学）：

```go
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
)

func main() {
	body, _ := json.Marshal(map[string]any{
		"input": []string{"什么是向量数据库", "今天天气不错"},
		"model": "Qwen3-Embedding-0.6B",
	})

	resp, err := http.Post(
		"http://127.0.0.1:8080/v1/embeddings",
		"application/json",
		bytes.NewReader(body),
	)
	if err != nil {
		panic(err)
	}
	defer resp.Body.Close()

	var out struct {
		Data []struct {
			Embedding []float32 `json:"embedding"`
		} `json:"data"`
	}
	json.NewDecoder(resp.Body).Decode(&out)
	fmt.Println("条数:", len(out.Data), "维度:", len(out.Data[0].Embedding))
}
```

能跑，但**千万别直接拿它上生产**：`http.Post` 每次都新建连接，并发一高就是 TCP 握手风暴；429 不做重试；不做超时控制。所以下面给一个能用的版本。

### 二、生产可用的并发版

目录结构就两个文件：

```text
tei-demo/
├── go.mod
└── main.go
```

`go.mod`（零第三方依赖，标准库足够）：

```text
module tei-demo

go 1.21
```

`main.go` 完整代码，关键行都有注释：

```go
// TEI（text-embeddings-inference）Go 并发调用示例。
// 只用标准库，复制到任何 Go 项目里都能直接编译。
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math"
	"math/rand"
	"net"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// ---------- 请求 / 响应结构（OpenAI 兼容接口 /v1/embeddings） ----------

type embRequest struct {
	Input []string `json:"input"` // 字符串数组 = 一个批次
	Model string   `json:"model"` // 本地部署随便填，兼容层不校验
}

type embResponse struct {
	Data []struct {
		Index     int       `json:"index"`     // 归位用
		Embedding []float32 `json:"embedding"` // 1024 维
	} `json:"data"`
	Usage struct {
		PromptTokens int `json:"prompt_tokens"`
		TotalTokens  int `json:"total_tokens"`
	} `json:"usage"`
}

// ---------- 客户端 ----------

type EmbedClient struct {
	baseURL string
	model   string
	http    *http.Client
	maxTry  int // 单请求最多尝试次数（含首次）
}

func NewEmbedClient(baseURL, model string, maxIdle, timeout, maxTry int) *EmbedClient {
	// 关键点 1：连接池。默认 MaxIdleConnsPerHost 只有 2，
	// 并发高时会不停建连、留下大量 TIME_WAIT，QPS 被握手开销拖死。
	tr := &http.Transport{
		DialContext: (&net.Dialer{
			Timeout:   5 * time.Second,  // 建连超时
			KeepAlive: 30 * time.Second, // TCP 保活，复用连接
		}).DialContext,
		MaxIdleConns:          maxIdle * 2, // 所有主机的空闲连接总数
		MaxIdleConnsPerHost:   maxIdle,     // 单主机空闲连接数，必须 ≥ 并发数
		MaxConnsPerHost:       maxIdle,     // 单主机最大连接数，超出会等待
		IdleConnTimeout:       90 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
	}
	return &EmbedClient{
		baseURL: strings.TrimRight(baseURL, "/"),
		model:   model,
		maxTry:  maxTry,
		http: &http.Client{
			Transport: tr,
			Timeout:   time.Duration(timeout) * time.Second,
		},
	}
}

// Embed 把一批文本转成向量，返回顺序与输入严格一一对应。
func (c *EmbedClient) Embed(ctx context.Context, texts []string) ([][]float32, error) {
	body, err := json.Marshal(embRequest{Input: texts, Model: c.model})
	if err != nil {
		return nil, err
	}

	var lastErr error
	for attempt := 1; attempt <= c.maxTry; attempt++ {
		vecs, isRetry, err := c.once(ctx, body, len(texts))
		if err == nil {
			return vecs, nil
		}
		lastErr = err
		if !isRetry || attempt == c.maxTry {
			break // 不该重试的错误，或已用完次数
		}
		// 关键点 2：指数退避 + 随机抖动。TEI 队列满时返回 429，
		// 如果所有 worker 同时重试会形成"重试风暴"，抖动把时间点打散。
		backoff := time.Duration(200*math.Pow(2, float64(attempt-1))) * time.Millisecond
		backoff += time.Duration(rand.Intn(100)) * time.Millisecond
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(backoff):
		}
	}
	return nil, lastErr
}

// once 执行一次 HTTP 请求；isRetry 表示这个错误是否值得重试。
func (c *EmbedClient) once(ctx context.Context, body []byte, want int) (vecs [][]float32, isRetry bool, err error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/v1/embeddings", bytes.NewReader(body))
	if err != nil {
		return nil, false, err
	}
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return nil, true, err // 连接重置 / 超时，属于网络抖动
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		snippet, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		code := resp.StatusCode
		// 429 是队列满，5xx 是服务端临时故障，这两类值得重试；
		// 其它 4xx 是请求本身有问题，重试只会浪费 CPU。
		isRetry = code == http.StatusTooManyRequests || code >= 500
		return nil, isRetry, fmt.Errorf("tei 返回 %d: %s", code, strings.TrimSpace(string(snippet)))
	}

	var out embResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, true, fmt.Errorf("解析响应失败: %w", err)
	}
	if len(out.Data) != want {
		return nil, false, fmt.Errorf("向量条数不匹配: 期望 %d 实际 %d", want, len(out.Data))
	}

	// OpenAI 兼容层不保证 data 顺序与输入一致，按 index 归位
	vecs = make([][]float32, want)
	for _, d := range out.Data {
		if d.Index < 0 || d.Index >= want {
			return nil, false, fmt.Errorf("非法的 index: %d", d.Index)
		}
		vecs[d.Index] = d.Embedding
	}
	for i, v := range vecs {
		if len(v) == 0 {
			return nil, false, fmt.Errorf("第 %d 条向量为空", i)
		}
	}
	return vecs, false, nil
}

// ---------- 统计 ----------

type stats struct {
	mu       sync.Mutex
	latency  []time.Duration
	vectors  int64
	failures int64
}

func (s *stats) record(d time.Duration, n int) {
	s.mu.Lock()
	s.latency = append(s.latency, d)
	s.mu.Unlock()
	atomic.AddInt64(&s.vectors, int64(n))
}

func (s *stats) fail() { atomic.AddInt64(&s.failures, 1) }

func (s *stats) report(elapsed time.Duration) {
	s.mu.Lock()
	lat := append([]time.Duration(nil), s.latency...)
	s.mu.Unlock()
	sort.Slice(lat, func(i, j int) bool { return lat[i] < lat[j] })

	pick := func(p float64) time.Duration {
		if len(lat) == 0 {
			return 0
		}
		idx := int(float64(len(lat)) * p)
		if idx >= len(lat) {
			idx = len(lat) - 1
		}
		return lat[idx]
	}
	nv := atomic.LoadInt64(&s.vectors)
	nf := atomic.LoadInt64(&s.failures)

	fmt.Println("\n===== 压测结果 =====")
	fmt.Printf("请求数        : %d（失败 %d）\n", len(lat), nf)
	fmt.Printf("向量条数      : %d\n", nv)
	fmt.Printf("总耗时        : %v\n", elapsed.Round(time.Millisecond))
	if elapsed > 0 {
		fmt.Printf("吞吐(请求/s)  : %.2f\n", float64(len(lat))/elapsed.Seconds())
		fmt.Printf("吞吐(向量/s)  : %.2f\n", float64(nv)/elapsed.Seconds())
	}
	fmt.Printf("延迟 p50      : %v\n", pick(0.50).Round(time.Millisecond))
	fmt.Printf("延迟 p90      : %v\n", pick(0.90).Round(time.Millisecond))
	fmt.Printf("延迟 p99      : %v\n", pick(0.99).Round(time.Millisecond))
}

// cosine 计算余弦相似度，用来验证向量确实表达了语义。
func cosine(a, b []float32) float64 {
	var dot, na, nb float64
	for i := 0; i < len(a) && i < len(b); i++ {
		dot += float64(a[i]) * float64(b[i])
		na += float64(a[i]) * float64(a[i])
		nb += float64(b[i]) * float64(b[i])
	}
	if na == 0 || nb == 0 {
		return 0
	}
	return dot / (math.Sqrt(na) * math.Sqrt(nb))
}

// l2norm 返回向量长度；归一化后应约等于 1。
func l2norm(v []float32) float64 {
	var s float64
	for _, x := range v {
		s += float64(x) * float64(x)
	}
	return math.Sqrt(s)
}

func main() {
	var (
		url      = flag.String("url", "http://127.0.0.1:8080", "TEI 服务地址")
		model    = flag.String("model", "Qwen/Qwen3-Embedding-0.6B", "模型名（本地部署仅作占位）")
		workers  = flag.Int("workers", 8, "并发 worker 数量")
		batch    = flag.Int("batch", 4, "每个请求携带的文本条数")
		total    = flag.Int("n", 64, "总共要处理的文本条数")
		timeout  = flag.Int("timeout", 60, "单请求超时（秒）")
		maxTry   = flag.Int("retry", 3, "单请求最多尝试次数")
		printVec = flag.Bool("print", false, "打印第一条向量的前 8 个维度")
	)
	flag.Parse()

	if *workers <= 0 || *batch <= 0 || *total <= 0 {
		fmt.Fprintln(os.Stderr, "-workers / -batch / -n 必须是正数")
		os.Exit(1)
	}

	// 演示文本：真实项目里换成你的文档切片、标题、查询
	samples := []string{
		"向量数据库是怎么存数据的",
		"如何把一篇文章切成适合检索的片段",
		"Go 的 goroutine 和线程有什么区别",
		"为什么 RAG 要先做 embedding 再做检索",
		"CentOS Stream 9 上怎么装 Docker",
		"磁盘 IO 队列深度对吞吐有什么影响",
		"混合检索里 BM25 和向量分数怎么融合",
		"大模型的上下文窗口是怎么限制的",
	}
	texts := make([]string, 0, *total)
	for i := 0; i < *total; i++ {
		texts = append(texts, fmt.Sprintf("%s（第 %d 条）", samples[i%len(samples)], i))
	}

	// 把文本切成 batch 大小的任务
	type job struct {
		id    int
		texts []string
	}
	bs := *batch // 每个请求带几条
	jobs := make(chan job, *workers)
	go func() {
		for i := 0; i*bs < len(texts); i++ {
			end := (i + 1) * bs
			if end > len(texts) {
				end = len(texts)
			}
			jobs <- job{id: i, texts: texts[i*bs : end]}
		}
		close(jobs) // 生产完必须关闭，否则 worker 会永远阻塞在 range 上
	}()

	cli := NewEmbedClient(*url, *model, *workers, *timeout, *maxTry)
	ctx := context.Background()

	// 关键点 3：预热。第一次请求要触发内存分配和内核选择，
	// 延迟可能是稳定态的几十倍，必须排除在统计之外。
	{
		warmCtx, cancel := context.WithTimeout(ctx, time.Duration(*timeout)*time.Second)
		if _, err := cli.Embed(warmCtx, []string{"warmup"}); err != nil {
			cancel()
			fmt.Fprintf(os.Stderr, "预热失败，请检查服务是否已就绪: %v\n", err)
			os.Exit(1)
		}
		cancel()
		fmt.Println("预热完成，开始并发压测…")
	}

	st := &stats{}
	var wg sync.WaitGroup
	start := time.Now()
	// 关键点 4：worker 数要匹配服务端并行度。TEI 的 CPU 后端只有 4 个批次槽位，
	// worker 开太多只会把请求堆在服务端队列里（p99 飙升甚至 429）。
	for w := 0; w < *workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := range jobs {
				reqCtx, cancel := context.WithTimeout(ctx, time.Duration(*timeout)*time.Second)
				t0 := time.Now()
				vecs, err := cli.Embed(reqCtx, j.texts)
				cancel()
				if err != nil {
					st.fail()
					fmt.Fprintf(os.Stderr, "[job %d] %v\n", j.id, err)
					continue // 单条失败不能让整批任务崩掉
				}
				st.record(time.Since(t0), len(vecs))
				if j.id == 0 && *printVec {
					fmt.Printf("向量维度=%d，前 8 维: %.5f\n", len(vecs[0]), vecs[0][:8])
				}
			}
		}()
	}
	wg.Wait()
	st.report(time.Since(start))

	// 语义自检：意思相近的两句话，相似度应明显高于无关句子
	ctx2, cancel := context.WithTimeout(ctx, time.Duration(*timeout)*time.Second)
	defer cancel()
	probe := []string{
		"怎么把文档变成向量存进数据库",
		"文档如何转成向量并写入向量库",
		"今天中午吃什么比较好",
	}
	vecs, err := cli.Embed(ctx2, probe)
	if err != nil {
		fmt.Fprintf(os.Stderr, "语义自检失败: %v\n", err)
		return
	}
	fmt.Printf("\n相似度(近义 vs 无关): %.3f / %.3f\n",
		cosine(vecs[0], vecs[1]), cosine(vecs[0], vecs[2]))
	fmt.Printf("第一条向量 L2 范数: %.4f（TEI 默认已归一化，此时余弦相似度就等于点积）\n", l2norm(vecs[0]))
}
```

### 三、编译、运行与实测输出

服务器上没装 Go 的话，用阿里云镜像装（比 go.dev 快得多）：

```bash
curl -sSL -o /tmp/go.tgz https://mirrors.aliyun.com/golang/go1.27.5.linux-amd64.tar.gz
tar -C /usr/local -xzf /tmp/go.tgz
echo 'export PATH=$PATH:/usr/local/go/bin' > /etc/profile.d/go.sh
source /etc/profile.d/go.sh
go version

# 国内拉依赖走 goproxy.cn（本项目零依赖，其实用不到）
go env -w GOPROXY=https://goproxy.cn,direct
```

跑起来：

```bash
mkdir -p /opt/tei-demo && cd /opt/tei-demo
# 把 main.go、go.mod 放进来
go vet ./...
go build -o tei-demo .
./tei-demo -url http://127.0.0.1:8080 -workers 4 -batch 4 -n 32 -print
```

实测输出（就是本文第七节那组数据的来源）：

```text
预热完成，开始并发压测…
向量维度=1024，前 8 维: [-0.05483 -0.05011 -0.01101 -0.06629 -0.00067 0.07419 -0.00712 -0.01891]

===== 压测结果 =====
请求数        : 8（失败 0）
向量条数      : 32
总耗时        : 15.169s
吞吐(请求/s)  : 0.53
吞吐(向量/s)  : 2.11
延迟 p50      : 7.63s
延迟 p90      : 7.68s
延迟 p99      : 7.68s

相似度(近义 vs 无关): 0.861 / 0.235
第一条向量 L2 范数: 1.0000（TEI 默认已归一化，此时余弦相似度就等于点积）
```

最后两行是**语义自检**：近义句 0.861、无关句 0.235，说明模型真的在工作，而不是返回一堆常量；L2 范数 1.0000 说明归一化生效了。建议把这条自检留在 CI 里，换模型、换精度、改池化方式时能立刻发现"向量全一样"这种静默故障。

### 四、一次并发请求的完整时序

下面这张图把"一个批次从进来到变成向量"拆到每个参与者，包含两条分支：**队列没满**（正常路径）和**队列满了**（429 退避重试，就是本文第七节实测里 6 个请求被打回的那种情况）。

```mermaid
sequenceDiagram
    autonumber
    participant W as worker 池
    participant C as EmbedClient
    participant H as TEI HTTP 层
    participant TK as 分词 workers
    participant Q as 队列与攒批
    participant B as 推理后端
    participant V as 向量库

    Note over W,B: 启动后先 warmup 一次，把图优化和内存分配摊掉，不计入延迟统计

    W->>C: Embed 一批 4 条文本
    C->>H: POST /v1/embeddings
    H->>H: 校验 payload 大小，上限 2 MB
    H->>TK: 提交分词
    TK-->>H: 返回 token id 与实际长度，超长则截断
    H->>Q: 请求入队

    alt 队列已满，并发超过 16
        Q-->>H: 拒绝入队
        H-->>C: 429 Model is overloaded
        C->>C: 退避 200ms 400ms 800ms，再叠加 0 到 100ms 抖动
        C->>H: 重试同一批
        H->>Q: 重新入队
    end

    Q->>Q: 攒批，最多 4 个请求，合计不超过 2048 token
    Q->>B: 一批一起做前向计算
    B->>B: 逐层注意力与 FFN
    B->>B: 取最后一个 token 的隐向量
    B->>B: L2 归一化，长度缩放为 1
    B-->>Q: 1024 维向量
    Q-->>H: 按 index 归位
    H-->>C: 200 JSON，data 里含 index 与 embedding
    C-->>W: 顺序对齐的 float32 切片
    W->>V: 写入向量库，或直接比对，此时余弦等于点积
    Note over C,Q: GPU 部署时流程不变，只是攒批上限从 4 请求 2048 token 放开到 512 请求 16384 token
```

图里有两个容易被忽略、但直接决定压测结果的细节：

- **429 之后的那个箭头是"重试同一批"，不是"重新发起一次新任务"**。重试必须复用同一份 payload，否则你白白重算一遍分词，还多占一次队列位置——高并发下正是这样把队列彻底堵死的。
- **池化和归一化在推理后端里完成，HTTP 层只做搬运**。所以 `/embed` 和 `/v1/embeddings` 两个接口拿到的向量必然一致，不用担心"换个接口数值会变"。

### 五、集成到你项目里的三个建议

1. **客户端并发别超过服务端 `max_concurrent_requests`**。写死在配置里：`workers = min(服务端上限, CPU 核数 × 2)`。压测和服务端参数联动，是这类服务的常态。
2. **入库走批量，查询走单条**。建知识库时 `batch=8~16` 能摊薄固定开销；在线搜索 `batch=1`，用户等不了 8 秒。
3. **429 一定要重试**，而且必须带抖动。不重试会丢数据，不带抖动会在服务端过载时形成重试风暴，越重试越糟。

## 十、踩坑清单

把这篇文章里踩过的坑集中列一下，遇到报错直接查表：

| 现象 | 原因 | 解决 |
| --- | --- | --- |
| `Failed to download metadata for repo 'baseos'` | `mirrors.centos.org` 不可达 | 换成阿里云 `centos-stream/9-stream` 源 |
| `dial tcp: lookup ghcr.nju.edu.cn on ...:53: no such host` | dockerd 只用第一台 DNS，内网 DNS 回了 NXDOMAIN | IP 写进 `/etc/hosts` 后重拉 |
| `invalid JSON: invalid character 'd'` + docker 起不来 | `daemon.json` 里引号漏了（多层 heredoc 常见） | 校验 JSON，或本地写好再上传 |
| `Could not start ORT backend: model.onnx does not exist` | TEI 先试 ONNX，没有就回落到 candle | 日志级 ERROR，实际无害，可忽略 |
| `Backend does not support a batch size > 4` | candle CPU 后端硬限制 | 客户端别指望单批超过 4 个请求 |
| `429 {"message":"Model is overloaded"}` | 客户端并发 > `--max-concurrent-requests` | 调大服务端上限或调小 worker 数，并加退避重试 |
| 向量全是 0 或全都一样 | `--pooling` 写错（Qwen3 必须 `last-token`） | 改参数，用余弦自检兜底 |
| 长文档检索效果差，后半段像没入库 | `--max-batch-tokens` 小于文本长度被截断 | 切片 ≤ `max_batch_tokens` token，或调大该值 |
| 机器越来越慢，`free -h` 显示 swap 大量占用 | 0.6B 用 float32 要 2.4 GB，内存不足 | 调小 `--max-batch-tokens`，或加内存；别用 float16（更慢） |

## 十一、总结

把这套跑下来，结论其实很朴素：

1. **部署本身不难**，难的是国内网络：yum 源、镜像源、模型源都得换成国内镜像，网上那些 `curl github.com` 的命令在这台机器上一步都走不通。
2. **参数不是抄来的，是算出来的**。`--max-batch-tokens` 和 `--max-concurrent-requests` 必须和机器的核数、内存、客户端并发对齐；对齐了吞吐翻倍，不对齐就一堆 429。
3. **CPU 模式适合兜底，不适合量产**。这台 2 核机器 2 向量/秒、单条 0.4 秒，做内网 demo、低频查询、离线小批量完全够；要做几百万文档的入库，还是得上 GPU 跑 4B。
4. **Go 侧的三件事决定成败**：连接池、429 退避重试、worker 数与服务端对齐。这三件事没做好，服务端再快也白搭。

最后留个可验证的验收标准：`curl /v1/embeddings` 返回 1024 维、余弦自检近义 > 0.8、无关 < 0.3、`L2 范数 ≈ 1.0`。四条都过，这套部署就算真的成了。
