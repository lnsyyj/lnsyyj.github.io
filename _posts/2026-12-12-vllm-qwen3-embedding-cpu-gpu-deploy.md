---
layout: post
title: 用 vLLM 部署 Qwen3-Embedding：2 核 4G 服务器 CPU 真机实录 + GPU 参数对照 + Go 并发客户端
description: 在一台 2 核 3.5G、无显卡的 CentOS Stream 9 服务器上用 Docker 部署 vLLM 跑 Qwen3-Embedding-0.6B，记录 pip 安装失败、/dev/shm 不足、KV cache 超限等全部真实报错与修复，给出 CPU/GPU 参数对照表、实测性能数据与可集成进项目的 Go 并发客户端。
date: 2026-12-12 00:00:00 +0800
categories: [技术, 大模型]
tags: [vLLM, Qwen3-Embedding, Docker, Go, 向量检索, CPU 推理, CentOS Stream 9, 运维]
---

把文本变成向量，是 RAG、语义搜索、去重的第一步。而 vLLM 原本是为"生成式大模型"设计的高吞吐推理引擎，很多人以为它只能跑聊天模型。其实近几个版本里，vLLM 已经能用 **pooling runner** 跑 embedding 模型，并且同样暴露 OpenAI 兼容的 `/v1/embeddings` 接口。

这篇文章是我在一台 **2 核 3.5 GiB、没有显卡** 的服务器上，把 vLLM + Qwen3-Embedding-0.6B 真正跑起来的完整记录。里面没有"理论上应该可以"的步骤——每一条命令都是实际执行过的，每一个报错都是实际踩到的，包括那段最折腾的：**pip 装上的 vLLM 在纯 CPU 机器上根本起不来**。

> 本文的 CPU 部分在 192.168.101.198 上实测通过（vLLM 0.35.0 CPU 镜像，Qwen3-Embedding-0.6B，输出 1024 维）。GPU 部分因为这台机器没有显卡，只给命令与参数对照，并明确标注"未在本机执行"。

## 〇、先搞清楚 vLLM 在跑 embedding 时到底做了什么

一句话：vLLM 是一个"推理引擎 + HTTP 服务"的组合，你把文本 POST 给它的 `/v1/embeddings`，它返回向量。中间的分词、排队、攒批、算、池化、归一化，它全包了。

但它和 TEI（text-embeddings-inference）这种"专用 embedding 服务器"的架构不一样，这个差别直接影响你能调哪些参数：

```mermaid
flowchart TB
    subgraph CLIENT[Go 业务侧]
        U1[批量入库<br/>按字符预算切批 每批 8 条 1500 字]
        U2[在线查询<br/>单条 低延迟优先]
        U1 --> C1
        U2 --> C1
        C1[Client<br/>连接池 加 超时 加 退避重试]
        C1 --> W1[worker 池<br/>并发不超过 max-num-seqs]
    end

    subgraph HOST[宿主机 192.168.101.198 2 核 3.5 GiB 无显卡]
        PM[端口映射 8000 到 8000]

        subgraph CT[容器 vllm-cpu 官方 CPU 镜像 7.82 GB]
            API[API Server 进程<br/>v1/embeddings 与 tokenize 与 health 与 models]
            SHM[共享内存 /dev/shm 512 MB<br/>父进程与引擎子进程之间传数据]

            subgraph ENG[EngineCore 进程]
                TZ[分词 tokenizer<br/>按 max-model-len 256 截断]
                WD[等待队列<br/>max-num-seqs 2]
                SC[调度器 Scheduler<br/>攒批 max-num-batched-tokens 512]
                WK[模型执行器 Worker<br/>CPU 上 OMP 绑核 0 到 1]
                KVC[(KV cache 池<br/>128 MB 约 1152 token)]
                PL[last-token 池化<br/>加 L2 归一化]
            end
        end

        MD[(权重目录 /models/qwen3-emb-0.6b<br/>只读挂载 ro)]
        TC[(Triton 编译缓存 3.4 MB<br/>挂出来重启可复用)]
    end

    subgraph DOWN[下游]
        V[(向量库<br/>1024 维)]
    end

    W1 -->|POST /v1/embeddings| PM
    PM --> API
    API -->|提交请求| SHM
    SHM -->|入队| ENG
    TZ --> WD
    WD --> SC
    SC --> WK
    SC -.按需分配槽位.-> KVC
    WK --> PL
    PL -->|1024 维向量 JSON| API
    MD --> WK
    TC -.首次 JIT 编译后复用.-> WK
    API -.队列满时只排队 不返回 429.-> W1
    W1 --> V
```

这张图要按三层读，每一层都对应后面一个真实参数：

1. **左边（你的服务）**：批量入库和在线查询共用同一个 `Client`（连接池 + 超时 + 退避）与 worker 池。约束只有一条——**worker 数别超过服务端的 `max-num-seqs`**，超了不报错，只是 p99 一路变差（实测 4 并发把 p50 从 4 秒推到 13 秒）。
2. **中间（容器内，关键）**：vLLM 是**两个进程**——`API Server` 收 HTTP，`EngineCore` 干活，中间靠 `/dev/shm` 共享内存传数据。这就是为什么第 5 节第一版命令不加 `--shm-size` 会直接死在 64 MB 上：不是模型的问题，是这两个进程握不了手。
3. **右边（下游）**：`EngineCore` 内部再拆成 分词 → 等待队列 → 调度器攒批 → 执行器 → 池化，KV cache 池挂在调度器旁边按需分配。**embedding 其实用不到 KV cache**，但 vLLM 仍会预留，于是有了 `--kv-cache-memory-bytes` 这个不得不学的参数。

几个必须弄懂的术语，后面所有参数都围绕它们：

- **API Server / EngineCore 分离**：vLLM 把 HTTP 层和推理层拆成两个进程（上图中间那两个方框）。好处是 HTTP 层可以随便重启而不丢模型；代价是两者之间必须靠共享内存通信。
- **Scheduler + continuous batching**：请求来了不立刻算，先在调度器里排队，攒到一定规模一起算，算完一批里的某条立刻返回，不必等整批结束。这是 vLLM 吞吐高的核心机制。
- **KV Cache**：生成式模型要缓存历史 token 的 Key/Value 以免重复计算。**embedding 模型其实不需要它**，但 vLLM 的调度器仍会预留一块空间（哪怕用不上），所以小内存机器要显式把这块压小。
- **pooling runner**：embedding 任务的执行方式。它把"每个 token 一个向量"压成"一句话一个向量"。Qwen3-Embedding 用的是 `last-token`（取最后一个 token），配置文件 `1_Pooling/config.json` 里写着，vLLM 会自动读。

## 一、先算账：这台机器能不能跑 vLLM

真实家底（命令和输出都贴出来，方便你对照自己的机器）：

```bash
cat /etc/os-release | head -3
nproc
grep -m1 '^model name' /proc/cpuinfo
grep -m1 '^flags' /proc/cpuinfo | tr ' ' '\n' | grep -E '^avx' | tr '\n' ' '
free -h
df -h / | tail -1
nvidia-smi 2>/dev/null || echo "无 NVIDIA 显卡"
```

```text
NAME="CentOS Stream"
VERSION="9"
2
model name  : Intel(R) Core(TM) i7-7820HQ CPU @ 2.90GHz
avx avx2 f16c
               total        used        free
Mem:           3.5Gi       915Mi       2.1Gi
/dev/mapper/cs-root   70G  8.9G   62G  13% /
无 NVIDIA 显卡
```

两个关键信息：**2 核**、**只有 AVX2 没有 AVX512**（`flags` 里没有 `avx512f`）。后一条很要命，vLLM 的 CPU 内核是按 x86 指令集分档编译的，AVX512 档性能最好，AVX2 档能用但要慢一些。

模型这边的账：

| 项目 | Qwen3-Embedding-0.6B | Qwen3-Embedding-4B |
| --- | --- | --- |
| 向量维度 | 1024 | 2560 |
| 权重（磁盘，bf16） | 约 1.19 GB | 约 8 GB |
| 运行时内存（bf16 / CPU） | 约 1.1~1.5 GB | 约 8~10 GB |
| GPU 显存（bf16） | 约 2 GB | 约 9~10 GB |
| 宿主机最低建议 | 4 核 8G | 32G 内存 或 12G 显存 |
| 本文机器能否跑 | **勉强能**（3.5G 极限压参数） | 不能 |

选型规则：

1. **有 GPU（显存 ≥ 12G）**：直接上 4B，`--dtype bfloat16`，吞吐和效果都划算。
2. **纯 CPU，内存 ≥ 16G**：能跑 0.6B，甚至 4B（很慢），但必须把 `--max-model-len` 和 `--kv-cache-memory-bytes` 压小。
3. **纯 CPU，内存 3~4G**：就是本文这台。能跑，但要接受"约 1 向量/秒"的现实，参数必须一项项收紧。

先把结论放这儿，免得你照着抄完失望：**这台机器上 vLLM 的吞吐约 1 向量/秒，而同样条件下 TEI 能到 2 向量/秒**。vLLM 的优势在 GPU、在统一引擎（同一个服务既能跑 chat 又能跑 embedding）、在调度能力，不在这种裸 CPU 小机器上。但既然要真机验证，我们就把它跑到能用为止。

## 二、系统准备：换源、装 Docker、修 DNS

这一步和装任何服务都一样，但有两个坑是这次实际撞上的，值得单独说。

### 一、换 yum 源（CentOS Stream 9 官方源在国内经常连不上）

```bash
# 备份并禁用官方源
mkdir -p /root/repo-backup
mv -f /etc/yum.repos.d/centos.repo /root/repo-backup/ 2>/dev/null || true
mv -f /etc/yum.repos.d/centos-addons.repo /root/repo-backup/ 2>/dev/null || true

# 换成阿里云源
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

dnf clean all && dnf repolist
```

### 二、装 Docker

```bash
dnf install -y dnf-plugins-core
dnf config-manager --add-repo https://mirrors.aliyun.com/docker-ce/linux/centos/docker-ce.repo
dnf install -y docker-ce docker-ce-cli containerd.io
systemctl enable --now docker
docker version --format 'server {{.Server.Version}}'
```

```text
server 29.10.2
```

> 如果 `docker pull` 报 `dial tcp: lookup registry-1.docker.io on 172.16.x.x:53: no such host`，但 `curl https://registry-1.docker.io/v2/` 明明是通的——**别怀疑网络，是 DNS 顺序问题**。见下一小节。

### 三、修 DNS 顺序（本次最隐蔽的坑）

现象：宿主机 `getent hosts registry-1.docker.io` 能解析，`curl` 也能通，但 `docker pull` 报 `no such host`。

原因：**dockerd（Go 写的）和 glibc 的行为不一致**。这台机器 `/etc/resolv.conf` 第一台 DNS 是 `172.16.185.2`，它对不认识的公网域名直接回 NXDOMAIN。glibc 收到 NXDOMAIN 还会继续问第二台（`192.168.101.1`），所以能解析成功；而 Go 的解析器把第一台的"权威否定"当结论，直接失败。

修法就是调换顺序，让能解析的那台排第一：

```bash
cp /etc/resolv.conf /root/resolv.conf.bak

cat > /etc/resolv.conf <<'EOF'
search localdomain smartont.net
nameserver 192.168.101.1
nameserver 172.16.185.2
nameserver 223.5.5.5
EOF

systemctl restart docker
getent hosts registry-1.docker.io   # 确认能解析
```

> NetworkManager 重启后可能覆盖这个文件。要长期生效，建议用 `nmcli con mod <连接名> ipv4.dns "192.168.101.1 223.5.5.5"` 固化，或者用 `docker --dns` 之类的方式绕开。

顺带把日志上限配上，避免一个跑几个月的小服务把磁盘写满：

```bash
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "50m", "max-file": "3" }
}
EOF
systemctl restart docker
```

> `daemon.json` 必须是纯 JSON，不能有注释和尾逗号。多层嵌套的 heredoc 很容易把引号吃掉（我在这上面栽过），**建议本地写好再 scp 上去**。

## 三、为什么 pip 装的 vLLM 在 CPU 上跑不起来（真实复现）

网上教程清一色是 `pip install vllm`，我照做了，也确实装成功了：

```bash
dnf install -y python3.11 python3.11-pip python3.11-devel
python3.11 -m venv /opt/vllm/venv
source /opt/vllm/venv/bin/activate

# 主索引走清华，torch 的 CPU 版走 PyTorch 官方索引
pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple
pip config set global.extra-index-url https://download.pytorch.org/whl/cpu
pip install vllm
```

装完之后验证（这一步很关键，能提前发现问题）：

```bash
python -c "import torch, vllm; print('torch', torch.__version__); print('cuda', torch.cuda.is_available()); print('vllm', vllm.__version__)"
```

```text
torch 2.14.0+cpu
cuda False
vllm 0.35.0
```

看着很美好：torch 是 `+cpu` 版本，CUDA 不可用，vLLM 0.35.0，虚拟环境占 6.2 GB。但一启动就露馅：

```bash
vllm serve /opt/models/Qwen3-Embedding-0.6B --served-model-name Qwen3-Embedding-0.6B
```

```text
RuntimeError: Failed to infer device type, please set the environment variable
`VLLM_LOGGING_LEVEL=DEBUG` to turn on verbose logging to help debug the issue.
```

按提示加上设备类型再试：

```bash
VLLM_TARGET_DEVICE=cpu vllm serve /opt/models/Qwen3-Embedding-0.6B --runner pooling
```

```text
RuntimeError: vLLM on x86 CPUs requires Triton (triton-cpu).
```

这个错误指向一个很具体的东西。翻源码发现判定逻辑是这样的（`vllm/triton_utils/importing.py`）：

```text
HAS_TRITON = find_spec("triton") is not None
...
# 只有在 vllm 版本号里带 "cpu"（即 CPU 专用构建）时，才检查 Triton 是否带 CPU backend
if vllm_version_matches_substr("cpu"):
    if "cpu" in backends:   HAS_TRITON = True
    else:                   HAS_TRITON = False   # 日志：Triton is installed, but doesn't include CPU backend
```

也就是说，**PyPI 上那个 vllm wheel 不是 CPU 构建**。查证一下 Triton 实际注册了哪些后端：

```bash
python -c "from triton.backends import backends; print(list(backends))"
python -c "import vllm; print(vllm.__version__)"
```

```text
['amd', 'nvidia']        ← 没有 cpu！
0.35.0                   ← 版本号里也没有 cpu 标记
```

结论很清楚：

- vLLM 的 CPU 版需要 **专用 wheel**（版本号带 `+cpu`）+ **带 CPU 后端的 Triton**；
- 这两样只在官方索引 `https://wheels.vllm.ai/cpu` 上发布；
- 而这个域名在这台机器上**整站不可达**（连根路径都 404）：

```bash
for u in https://wheels.vllm.ai/cpu/vllm/ https://wheels.vllm.ai/cpu/+simple/vllm/ https://wheels.vllm.ai/; do
  echo "$u -> $(curl -sS -m 10 -o /dev/null -w '%{http_code}' $u)"
done
```

```text
https://wheels.vllm.ai/cpu/vllm/ -> 404
https://wheels.vllm.ai/cpu/+simple/vllm/ -> 404
https://wheels.vllm.ai/ -> 404
```

所以 **pip 这条路在纯 CPU + 国内网络的环境下是走不通的**（除非你有代理，或者愿意在目标机上从源码编译，2 核机器编 vLLM 大概要按小时算）。那 6.2 GB 的虚拟环境先留着不删——它以后配 GPU 机器时还能用（换成 CUDA 的 torch 即可）。

**正确的 CPU 路线是用官方 CPU 镜像**，镜像里已经打包好 `+cpu` 版 vLLM 和带 CPU 后端的 Triton。

## 四、拉取 vLLM 的 CPU 镜像（7.82 GB）

先确认镜像存在（不依赖 docker，直接用 registry API，适合排查"到底有没有这个镜像"）：

```bash
TOK=$(curl -sS "https://auth.docker.io/token?service=registry.docker.io&scope=repository:vllm/vllm-openai-cpu:pull" \
      | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $TOK" \
  -H 'Accept: application/vnd.docker.distribution.manifest.list.v2+json' \
  https://registry-1.docker.io/v2/vllm/vllm-openai-cpu/manifests/latest
```

```text
200
```

存在。但 Docker Hub 直连在国内基本拉不动，用 DaoCloud 加速器（把镜像地址前缀换掉即可，不需要改 daemon.json）：

```bash
docker pull docker.m.daocloud.io/vllm/vllm-openai-cpu:latest
```

```text
Digest: sha256:b7ab9181b53ef5c88629acc750b1a701658b92aa10c4d916cca53d7282308710
Status: Downloaded newer image for docker.m.daocloud.io/vllm/vllm-openai-cpu:latest
```

镜像 **7.82 GB**（里面有 torch、triton-cpu、CUDA 的一堆 optional 依赖），拉完先看一眼磁盘：

```bash
docker images --format '{{.Repository}}:{{.Tag}}  {{.Size}}' | grep vllm
df -h / | tail -1
```

```text
docker.m.daocloud.io/vllm/vllm-openai-cpu:latest  7.82GB
/dev/mapper/cs-root   70G   21G   50G  29% /
```

模型权重沿用上一篇文章下好的目录（ModelScope 下载，1.19 GB，断网可跑）：

```bash
ls /opt/models/Qwen3-Embedding-0.6B
# 1_Pooling  config.json  merges.txt  model.safetensors
# modules.json  tokenizer.json  tokenizer_config.json  vocab.json
```

如果没有，用这条命令补（ModelScope 国内直连，约 7 MB/s）：

```bash
MODEL_DIR=/opt/models/Qwen3-Embedding-0.6B
mkdir -p ${MODEL_DIR}/1_Pooling && cd ${MODEL_DIR}
BASE=https://www.modelscope.cn/models/Qwen/Qwen3-Embedding-0.6B/resolve/master
for f in config.json config_sentence_transformers.json modules.json tokenizer.json \
         tokenizer_config.json vocab.json merges.txt special_tokens_map.json \
         generation_config.json 1_Pooling/config.json; do
  curl -sSL -o "$f" "$BASE/$f" || echo "FAIL $f"
done
curl -sSL -o model.safetensors "$BASE/model.safetensors"
```

## 五、CPU 模式启动：四个报错，四次改参数

这是本文的核心。**直接照着最后那份脚本抄就能起来**，但建议先看完四个报错，知道每个参数是在防什么。

### 一、第一版：最朴素的命令（会失败）

```bash
docker run -d --name vllm-cpu -p 8000:8000 \
  -v /opt/models/Qwen3-Embedding-0.6B:/models/qwen3-emb-0.6b:ro \
  docker.m.daocloud.io/vllm/vllm-openai-cpu:latest \
  /models/qwen3-emb-0.6b \
  --served-model-name Qwen3-Embedding-0.6B \
  --runner pooling
```

报错：

```text
RuntimeError: Insufficient space in /dev/shm for shared-memory allocation:
160 MiB required, 64 MiB free. Increase /dev/shm (e.g. --shm-size or --ipc=host).
```

**原因**：Docker 默认只给容器 64 MB 的 `/dev/shm`（共享内存），而 vLLM 的 API Server 和 EngineCore 是**两个进程**，靠共享内存传张量。160 MB 都分配不出来，直接挂。

**修法**：加 `--shm-size=512m`。

### 二、第二版：加 shm 后，卡在 KV cache

```text
ValueError: Available memory on node 0 (0.76/3.0 GiB) on kv cache allocation
is less than requested memory for kv (1.16/2.76 GiB).
Reduce CPU memory used by other processes.
```

**原因**：vLLM 会按"模型已占用多少、总共有多少"估算可用内存，再切一大块给 KV cache。3.5 GB 的机器上，torch + vLLM 自己已经吃掉 2.2 GB，剩下 0.76 GB，而它想预留 1.16 GB——不够，启动失败。**注意：embedding 任务根本用不到 KV cache，但预留这一步照样会做。**

**修法**：显式把 KV cache 压到很小（`--kv-cache-memory-bytes 134217728` 即 128 MB）。

### 三、第三版：能起来了，但重启时报"可用内存 0.07 GiB"

```text
ValueError: Available memory on node 0 (0.07/3.0 GiB) on kv cache allocation
is less than requested memory for kv (0.25 GiB).
```

**原因**：`docker rm -f` 之后立刻 `docker run`，旧容器进程还没真正退出、内存没归还，新实例就抢着加载 1.1 GB 权重，可用内存只剩 70 MB。

**修法**：`rm -f` 之后 `sleep 5` 再启动；同时把容器内存上限从 3g 提到 3200m（留一点余量给内核页缓存）。

### 四、最终可用的启动脚本

```bash
mkdir -p /opt/vllm/cache   # Triton 编译缓存目录，容器重建后可复用

cat > /opt/vllm/run-cpu-docker.sh <<'EOF'
#!/usr/bin/env bash
# vLLM CPU 模式启动（embedding 任务）
set -o pipefail

IMG=docker.m.daocloud.io/vllm/vllm-openai-cpu:latest
MODEL_DIR=/opt/models/Qwen3-Embedding-0.6B

docker rm -f vllm-cpu >/dev/null 2>&1 || true
sleep 5   # 等旧进程真正退出、内存归还，否则新实例会因"可用内存不足"启动失败

docker run -d \
  --name vllm-cpu \
  --restart unless-stopped \
  -p 8000:8000 \
  --shm-size=512m \
  -v ${MODEL_DIR}:/models/qwen3-emb-0.6b:ro \
  -e HF_HUB_OFFLINE=1 \
  -e VLLM_CPU_OMP_THREADS_BIND=0-1 \
  -e TRITON_CACHE_DIR=/cache/triton \
  -v /opt/vllm/cache:/cache \
  --memory=3200m --memory-swap=6g \
  ${IMG} \
  /models/qwen3-emb-0.6b \
  --served-model-name Qwen3-Embedding-0.6B \
  --runner pooling \
  --dtype bfloat16 \
  --max-model-len 256 \
  --max-num-seqs 2 \
  --max-num-batched-tokens 512 \
  --kv-cache-memory-bytes 134217728 \
  --enforce-eager
EOF

chmod +x /opt/vllm/run-cpu-docker.sh
bash /opt/vllm/run-cpu-docker.sh
```

每个参数的作用和取值理由（这张表是这篇最该带走的东西）：

| 参数 | 作用 | 本文取值与理由 |
| --- | --- | --- |
| `--shm-size=512m` | 容器共享内存大小 | vLLM 双进程要靠它传数据；默认 64 MB 必挂 |
| `-v 模型:ro` | 权重只读挂载 | 避免容器写坏；路径就是容器内 `--model` 的参数 |
| `HF_HUB_OFFLINE=1` | 禁止回连 HuggingFace | 断网机器必加，否则加载时会尝试联网 |
| `VLLM_CPU_OMP_THREADS_BIND=0-1` | OpenMP 线程绑核 | 2 核绑 0-1；核多写成 `0-7`，**别绑超过物理核数** |
| `TRITON_CACHE_DIR=/cache/triton` | Triton 内核编译缓存位置 | 挂到宿主机后才能跨容器复用，详见性能一节 |
| `--memory=3200m` | 容器内存上限 | 3.5 G 机器给一半多一点；超了走 swap 而非被杀 |
| `--runner pooling` | 用池化执行器（embedding 任务） | 不写也可能自动识别，写了更稳 |
| `--dtype bfloat16` | 权重精度 | 和模型原始精度一致，1.1 GB；CPU 上比 float32 省一半内存 |
| `--max-model-len 256` | 单条最大 token 数 | **小内存机器的头号刹车**，直接决定激活值和 KV 大小 |
| `--max-num-seqs 2` | 同时并发的序列数 | 2 核机器开大只会排队更久，ppl 更差 |
| `--max-num-batched-tokens 512` | 一个批次最多多少 token | 约等于 `max-model-len × max-num-seqs`，别超标 |
| `--kv-cache-memory-bytes 134217728` | KV cache 预留字节数 | embedding 用不上，压到 128 MB 只为过启动检查 |
| `--enforce-eager` | 关闭 torch.compile / CUDA Graph | CPU 上去掉编译能省内存也省首次启动时间 |

### 五、看日志确认成功

```bash
docker logs -f vllm-cpu
```

关键几行（这台机器实测，启动 **97~126 秒**）：

```text
Loading safetensors checkpoint shards: 100% Completed | 1/1 [00:04<00:00, 4.87s/it]
(Worker pid=40) INFO [model_runner.py:461] Model loading took 0.85 GiB memory and 8.54 seconds
(EngineCore pid=27) INFO [kv_cache_utils.py:1218] CPU KV cache size: 1,152 tokens,
    Maximum concurrency for 256 tokens per request: 4.50x
(EngineCore pid=27) INFO [core.py:526] Resolved pooling config: pooling_type=LAST(source=sentence_transformers),
    tok_pooling_type=ALL, use_activation=True, supported_tasks=('embed', 'token_embed')
(APIServer pid=1) INFO [entry.py:135] Supported tasks: ['embed', 'token_embed']
INFO:     Application startup complete.
```

三行信息值得逐字看：

1. `Model loading took 0.85 GiB` —— bf16 权重实际只占 0.85 GiB，比磁盘上的 1.19 GB 还小（磁盘上还有分词器等）。
2. `pooling_type=LAST(source=sentence_transformers)` —— vLLM 自己读了 `1_Pooling/config.json`，认出是 last-token 池化，**不需要手动指定**。如果这里显示的不是 LAST，向量就全错了。
3. `CPU KV cache size: 1,152 tokens` —— 128 MB 能装 1152 个 token 的 KV。反正用不上，够过检查就行。

## 六、验证接口能用

健康检查与模型列表：

```bash
curl -s -o /dev/null -w 'health %{http_code}\n' http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/v1/models | python3 -m json.tool | head -12
```

```text
health 200
{
    "object": "list",
    "data": [
        {
            "id": "Qwen3-Embedding-0.6B",
            "object": "model",
            "owned_by": "vllm",
            "root": "/models/qwen3-emb-0.6b",
            "max_model_len": 256
        }
    ]
}
```

OpenAI 兼容接口（推荐，换服务商时业务代码不用改）：

```bash
curl -s http://127.0.0.1:8000/v1/embeddings \
  -X POST -H 'Content-Type: application/json' \
  -d '{"input":["苹果手机","香蕉"],"model":"Qwen3-Embedding-0.6B"}' \
| python3 -c 'import sys,json; d=json.load(sys.stdin); print("条数",len(d["data"]),"维度",len(d["data"][0]["embedding"])); print("usage",d["usage"])'
```

```text
条数 2 维度 1024
usage {'prompt_tokens': 5, 'total_tokens': 5, 'completion_tokens': 0, 'completion_tokens_details': None}
```

指数 1024 维，`usage.prompt_tokens` 是分词后的真实 token 数——这个数很有用，可以拿来核对你的"字符估算 token"是否准确。

还有一个很实用的接口：**`/tokenize`**（vLLM 提供，TEI 没有），可以在入库前先看一段文本到底会占多少 token，据此决定切片长度：

```bash
curl -s http://127.0.0.1:8000/tokenize \
  -X POST -H 'Content-Type: application/json' \
  -d '{"model":"Qwen3-Embedding-0.6B","prompt":"如何把一篇长文档切成适合检索的片段"}'
```

```json
{"count": 11, "max_model_len": 256,
 "tokens": [100007, 99360, 101555, 45861, 111116, 112596, 100231, 116928, 9370, 115076, 151643]}
```

这句 19 个字被切成 11 个 token（末尾还带一个结束符）。再拿一段 60 字的正文测：`count` 是 41 —— 中文大约 **1 个字 ≈ 0.68 个 token**。所以 256 的 `max_model_len` 实际只装得下 **约 370 个汉字**，不是"256 个字"。这个换算关系直接决定你的切片长度，别靠感觉。

> 注意：`max_model_len` 我们设成了 256，**超过 256 token 的文本会被截断**。做长文切片时，每片要么 ≤256 token（用 `/tokenize` 校验），要么把 `--max-model-len` 调大——但每个 token 都要吃内存，3.5 G 的机器上调大就是等着 OOM。

## 七、实测：这台 2 核机器到底跑多快

所有数据都来自本文这台机器（2 vCPU / 3.5 GiB / 无 GPU），`--max-model-len 256`。

### 一、单条延迟

```bash
for i in 1 2 3; do
  curl -s -o /dev/null -w '单条 %{time_total}s\n' \
    -X POST http://127.0.0.1:8000/v1/embeddings \
    -H 'Content-Type: application/json' \
    -d '{"input":["什么是向量"],"model":"Qwen3-Embedding-0.6B"}'
done
```

```text
单条 0.753s
单条 0.450s
单条 0.430s
```

**稳态约 0.43~0.5 秒**（第一次另算，见第三节）。这个延迟做在线检索够用。

### 二、首请求为什么可能慢到 25 秒

容器**刚启动后的第一个请求**，我测到过 **21~25 秒**。原因不是模型慢，而是 Triton 在为 CPU 编译内核（JIT）。这也是为什么脚本里挂载了编译缓存：

| 场景 | 首请求耗时 |
| --- | --- |
| 无编译缓存（第一次启动） | 21~25 s |
| 有缓存（`TRITON_CACHE_DIR` 挂载后重启） | 3.4 s |
| 稳态（第 2 个请求起） | 0.43~0.75 s |

缓存目录只有 **3.4 MB**，非常值得挂——不然每次重启你的服务都要"呆" 20 秒。

### 三、并发与批量的组合

用下一节的 Go 客户端压测，固定处理一批文本，只改"并发数"和"每请求条数"：

| 客户端配置 | 吞吐（向量/秒） | p50 延迟 | 说明 |
| --- | --- | --- | --- |
| 1 并发 × 1 条/请求 | 0.76 | 1.30 s | 串行基线 |
| 2 并发 × 2 条/请求 | 0.97 | 4.08 s | 本机最高吞吐 |
| 4 并发 × 4 条/请求 | 0.96 | 13.39 s | 吞吐不涨，延迟翻三倍 |
| 4 并发 × 1 条/请求 | 0.96 | 3.96 s | 同上，卡在算力上限 |

三条结论，比数字本身有用：

1. **吞吐上限约 1 向量/秒**，是 2 核 CPU 的算力天花板，客户端怎么调都突破不了。
2. **加并发不会提吞吐，只会让单请求等更久**。`--max-num-seqs 2` 时，第 3、4 个请求在调度器里排队，p50 从 4 秒涨到 13 秒。
3. **vLLM 不会因为过载返回 429**，它会排队（本次压测命中 429 次数为 0）。这跟 TEI 的行为相反——TEI 队列满是直接 429 拒绝。**客户端逻辑要区别对待**：对 TEI 必须重试，对 vLLM 要设合理的超时（否则请求会一直排着）。

### 四、和 TEI 的横向对比（同一台机器、同一个模型）

| 项目 | vLLM 0.35（CPU 镜像） | TEI 1.10（CPU 镜像） |
| --- | --- | --- |
| 镜像体积 | 7.82 GB | 0.94 GB |
| 启动耗时 | 97~126 s | 约 85 s |
| 单条短文本延迟 | 0.43~0.75 s | 0.42 s |
| 并发吞吐 | 约 1 向量/秒 | 约 2.1 向量/秒 |
| 过载行为 | 排队（无 429） | 直接 429 |
| 内存占用 | 2.71 GiB | 1.71 GiB |
| 独有能力 | 同一服务可跑 chat + embed、continuous batching、`/tokenize` | 更省资源、纯 embedding 更专注 |

**选型建议**：只做 embedding、又是 CPU 或小机器 → TEI 更划算；有 GPU、或想"一个引擎同时跑 chat 和 embedding"、或需要精细调度（多 LoRA、prefix caching）→ vLLM。

## 八、GPU 模式：命令和 CPU 差在哪

> 本节命令按 vLLM 官方文档整理，**本机无显卡未执行**。差异项逐条标注，方便你对照。

### 一、前置条件

```bash
nvidia-smi                            # 驱动正常
nvidia-ctk --version                  # 容器运行时已装
docker info | grep -i runtime         # 有 nvidia runtime
```

没装 toolkit 的话：

```bash
curl -s -L https://nvidia.github.io/libnvidia-container/stable/rpm/nvidia-container-toolkit.repo \
  -o /etc/yum.repos.d/nvidia-container-toolkit.repo
dnf install -y nvidia-container-toolkit
nvidia-ctk runtime configure --runtime=docker
systemctl restart docker
```

### 二、拉 GPU 镜像并启动 4B

```bash
docker pull docker.m.daocloud.io/vllm/vllm-openai:latest
```

```bash
MODEL_DIR=/opt/models/Qwen3-Embedding-4B

docker run -d \
  --name vllm-gpu \
  --restart unless-stopped \
  --gpus all \
  --shm-size=1g \
  -p 8000:8000 \
  -v ${MODEL_DIR}:/models/qwen3-emb-4b:ro \
  -e HF_HUB_OFFLINE=1 \
  docker.m.daocloud.io/vllm/vllm-openai:latest \
  /models/qwen3-emb-4b \
  --served-model-name Qwen3-Embedding-4B \
  --runner pooling \
  --dtype bfloat16 \
  --max-model-len 8192 \
  --max-num-seqs 256 \
  --max-num-batched-tokens 32768 \
  --gpu-memory-utilization 0.90
```

多卡（比如 2 张卡跑 4B，主要是为了并发不是显存）：

```bash
docker run -d --gpus all --shm-size=1g -p 8000:8000 \
  -v /opt/models/Qwen3-Embedding-4B:/models/qwen3-emb-4b:ro \
  docker.m.daocloud.io/vllm/vllm-openai:latest \
  /models/qwen3-emb-4b --runner pooling --dtype bfloat16 \
  --tensor-parallel-size 2 --served-model-name Qwen3-Embedding-4B
```

### 三、CPU 与 GPU 的参数对照（重点看这四行）

| 参数 | CPU 模式（本文实测） | GPU 模式 | 为什么不同 |
| --- | --- | --- | --- |
| `--gpus all` | 不写 | **必须写** | CPU 镜像看不到 CUDA 设备 |
| `--shm-size` | `512m` | `1g` | GPU 下数据量与并发更大，共享内存给足 |
| `--dtype` | `bfloat16` | `bfloat16`（或 `float16`） | GPU 有原生半精度/bf16 单元，省显存且更快 |
| `--max-model-len` | `256`（内存逼的） | `8192`（模型上限 32768） | 每个 token 都要吃激活值，显存够才敢开 |
| `--max-num-seqs` | `2` | `256` | GPU 并行度高，队列可以很深 |
| `--max-num-batched-tokens` | `512` | `32768` | 大批次是 GPU 吞吐的来源 |
| `--kv-cache-memory-bytes` | `128 MB`（仅为过检查） | **不写** | GPU 用 `--gpu-memory-utilization` 按比例分配 |
| `--gpu-memory-utilization` | **不能写**（无 GPU 会报错） | `0.90` | 预留 10% 给 CUDA context 和碎片 |
| `--enforce-eager` | 写（省内存） | 不写 | GPU 关掉 CUDA Graph 会明显掉吞吐 |
| `--tensor-parallel-size` | 不写 | 多卡时写卡数 | 单卡不写 |
| `VLLM_CPU_OMP_THREADS_BIND` | 必写 | 不写 | GPU 模式下不需要 OpenMP 绑核 |

四 B 模型在纯 CPU 上：**能跑但别跑**。bf16 权重 8 GB，加上 torch 和激活值，至少要 16 GB 内存；8 核机器一条短文本约 1~2 秒。真要跑就把 `--max-model-len` 压到 512、`--max-num-batched-tokens` 压到 1024，宁可慢也别 OOM。

## 九、Go 并发客户端：直接抄进项目

### 一、先看 20 行最小版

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
	resp, err := http.Post("http://127.0.0.1:8000/v1/embeddings",
		"application/json", bytes.NewReader(body))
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

能跑，但拿它上生产会踩三个坑：`http.Post` 每次新建连接；429/超时不重试；没有超时控制。所以下面是能用的版本。

### 二、生产可用版

目录就两个文件：

```text
vllm-demo/
├── go.mod
└── main.go
```

`go.mod`（零第三方依赖）：

```text
module vllm-demo

go 1.21
```

`main.go`：

```go
// vLLM 并发调用示例：OpenAI 兼容 /v1/embeddings 接口。
// 只依赖标准库，可直接拷进你的 Go 项目。
//
// 与"一条一条串行调用"相比，这里做了四件生产环境必须做的事：
//  1. 连接池复用（避免每次请求都 TCP 握手）
//  2. 按"字符预算"动态攒批（vLLM 的 --max-num-batched-tokens 是按 token 算的，
//     所以客户端也不能无脑把 100 条塞一个请求，要控制单请求体量）
//  3. 429 / 5xx 指数退避 + 抖动重试
//  4. 预热 + 分位数统计（第一次请求的延迟没有参考价值）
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
	"os/signal"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// ---------- 接口结构（与 OpenAI / vLLM / TEI 完全一致） ----------

type embedReq struct {
	Input          []string `json:"input"`
	Model          string   `json:"model"`
	EncodingFormat string   `json:"encoding_format,omitempty"` // float（默认）或 base64
}

type embedResp struct {
	Data []struct {
		Index     int       `json:"index"`     // 归位用，别假设顺序
		Embedding []float32 `json:"embedding"` // Qwen3-Embedding-0.6B 是 1024 维
	} `json:"data"`
	Usage struct {
		PromptTokens int `json:"prompt_tokens"`
		TotalTokens  int `json:"total_tokens"`
	} `json:"usage"`
	Error *struct {
		Message string `json:"message"`
		Type    string `json:"type"`
		Code    int    `json:"code"`
	} `json:"error"`
}

// ---------- 客户端 ----------

type Client struct {
	base    string
	model   string
	apiKey  string
	http    *http.Client
	maxTry  int
	hit429  int64 // 统计 429 次数，用来判断并发是否开太大
	retried int64
}

func NewClient(base, model, apiKey string, conns, timeoutSec, maxTry int) *Client {
	tr := &http.Transport{
		DialContext: (&net.Dialer{
			Timeout:   5 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		MaxIdleConns:          conns * 2,
		MaxIdleConnsPerHost:   conns, // 必须 >= 并发数，否则连接反复建/拆
		MaxConnsPerHost:       conns,
		IdleConnTimeout:       90 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
		ForceAttemptHTTP2:     true,
	}
	return &Client{
		base:   strings.TrimRight(base, "/"),
		model:  model,
		apiKey: apiKey,
		maxTry: maxTry,
		http:   &http.Client{Transport: tr, Timeout: time.Duration(timeoutSec) * time.Second},
	}
}

// Embed 返回的切片与 texts 顺序一一对应。
func (c *Client) Embed(ctx context.Context, texts []string) ([][]float32, error) {
	payload, err := json.Marshal(embedReq{
		Input:          texts,
		Model:          c.model,
		EncodingFormat: "float",
	})
	if err != nil {
		return nil, err
	}

	var lastErr error
	for attempt := 1; attempt <= c.maxTry; attempt++ {
		vecs, retryable, err := c.doOnce(ctx, payload, len(texts))
		if err == nil {
			return vecs, nil
		}
		lastErr = err
		if !retryable || attempt == c.maxTry {
			break
		}
		atomic.AddInt64(&c.retried, 1)
		// 200ms、400ms、800ms… 再叠加 0~100ms 随机抖动，
		// 避免所有 worker 在同一毫秒集体重试（重试风暴）
		wait := time.Duration(200*(1<<uint(attempt-1)))*time.Millisecond +
			time.Duration(rand.Intn(100))*time.Millisecond
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(wait):
		}
	}
	return nil, lastErr
}

func (c *Client) doOnce(ctx context.Context, payload []byte, want int) ([][]float32, bool, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/v1/embeddings", bytes.NewReader(payload))
	if err != nil {
		return nil, false, err
	}
	req.Header.Set("Content-Type", "application/json")
	if c.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+c.apiKey)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		// 连接被拒/重置/超时：网络层抖动，重试有意义
		return nil, true, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		switch {
		case resp.StatusCode == http.StatusTooManyRequests:
			atomic.AddInt64(&c.hit429, 1)
			return nil, true, fmt.Errorf("429 过载: %s", strings.TrimSpace(string(body)))
		case resp.StatusCode >= 500:
			return nil, true, fmt.Errorf("%d 服务端错误: %s", resp.StatusCode, strings.TrimSpace(string(body)))
		default:
			// 400 类错误是请求本身有问题（超长文本、模型名不对），重试也没用
			return nil, false, fmt.Errorf("%d 请求错误: %s", resp.StatusCode, strings.TrimSpace(string(body)))
		}
	}

	var out embedResp
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, true, fmt.Errorf("解析响应: %w", err)
	}
	if out.Error != nil {
		return nil, false, fmt.Errorf("服务端返回错误: %s", out.Error.Message)
	}
	if len(out.Data) != want {
		return nil, false, fmt.Errorf("条数不符: 期望 %d 实际 %d", want, len(out.Data))
	}

	vecs := make([][]float32, want)
	for _, d := range out.Data {
		if d.Index < 0 || d.Index >= want {
			return nil, false, fmt.Errorf("index 越界: %d", d.Index)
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

// ---------- 攒批：按字符预算切分 ----------

// makeBatches 把文本切成若干批：每批条数不超过 maxItems，总字符数不超过 maxChars。
// 用字符数近似 token 数（中文 1 字 ≈ 1~1.5 token），是客户端最容易拿到的预算信号。
func makeBatches(texts []string, maxItems, maxChars int) [][]string {
	var out [][]string
	cur := make([]string, 0, maxItems)
	chars := 0
	for _, t := range texts {
		n := len([]rune(t)) // 按字符数算，不是字节数；中文一个字 3 字节，用 len(t) 会高估 3 倍
		if len(cur) > 0 && (len(cur) >= maxItems || chars+n > maxChars) {
			out = append(out, cur)
			cur = make([]string, 0, maxItems)
			chars = 0
		}
		cur = append(cur, t)
		chars += n
	}
	if len(cur) > 0 {
		out = append(out, cur)
	}
	return out
}

// ---------- 统计 ----------

type Stats struct {
	mu      sync.Mutex
	latency []time.Duration
	sizes   []int
	ok      int64
	fail    int64
}

func (s *Stats) done(d time.Duration, n int) {
	s.mu.Lock()
	s.latency = append(s.latency, d)
	s.sizes = append(s.sizes, n)
	s.mu.Unlock()
	atomic.AddInt64(&s.ok, 1)
}

func (s *Stats) report(elapsed time.Duration, c *Client) {
	s.mu.Lock()
	lat := append([]time.Duration(nil), s.latency...)
	sizes := append([]int(nil), s.sizes...)
	s.mu.Unlock()
	if len(lat) == 0 {
		fmt.Println("没有成功请求，无法统计")
		return
	}
	sort.Slice(lat, func(i, j int) bool { return lat[i] < lat[j] })
	pct := func(p float64) time.Duration {
		i := int(float64(len(lat)) * p)
		if i >= len(lat) {
			i = len(lat) - 1
		}
		return lat[i]
	}
	sumVec := 0
	for _, n := range sizes {
		sumVec += n
	}

	fmt.Println("\n===== 压测结果 =====")
	fmt.Printf("成功请求      : %d（失败 %d，其中重试 %d 次）\n",
		atomic.LoadInt64(&s.ok), atomic.LoadInt64(&s.fail), atomic.LoadInt64(&c.retried))
	fmt.Printf("向量条数      : %d\n", sumVec)
	fmt.Printf("总耗时        : %v\n", elapsed.Round(time.Millisecond))
	fmt.Printf("吞吐(向量/s)  : %.2f\n", float64(sumVec)/elapsed.Seconds())
	fmt.Printf("吞吐(请求/s)  : %.2f\n", float64(len(lat))/elapsed.Seconds())
	fmt.Printf("延迟 p50/p95/p99 : %v / %v / %v\n",
		pct(0.50).Round(time.Millisecond), pct(0.95).Round(time.Millisecond), pct(0.99).Round(time.Millisecond))
	fmt.Printf("命中 429 次数 : %d（>0 说明并发超过了服务端吞吐，该降 worker）\n",
		atomic.LoadInt64(&c.hit429))
}

// ---------- 向量工具 ----------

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

func norm(v []float32) float64 {
	var s float64
	for _, x := range v {
		s += float64(x) * float64(x)
	}
	return math.Sqrt(s)
}

func main() {
	var (
		base     = flag.String("url", "http://127.0.0.1:8000", "vLLM 服务地址")
		model    = flag.String("model", "Qwen3-Embedding-0.6B", "服务端 --served-model-name")
		apiKey   = flag.String("api-key", "", "服务端设了 --api-key 时填这里")
		workers  = flag.Int("workers", 4, "并发 worker 数")
		items    = flag.Int("batch", 8, "单个请求最多几条文本")
		chars    = flag.Int("max-chars", 1500, "单个请求最多多少字符（近似 token 预算）")
		total    = flag.Int("n", 64, "总共处理多少条文本")
		timeout  = flag.Int("timeout", 120, "单请求超时秒数")
		maxTry   = flag.Int("retry", 3, "单请求最多尝试次数")
		printVec = flag.Bool("print", false, "打印第一条向量前 8 维")
	)
	flag.Parse()

	if *workers <= 0 || *items <= 0 || *chars <= 0 || *total <= 0 {
		fmt.Fprintln(os.Stderr, "-workers / -batch / -max-chars / -n 必须是正整数")
		os.Exit(1)
	}

	// Ctrl+C 时取消所有在飞请求，而不是留一堆半截连接
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	// 演示语料：换成你的文档分片 / 商品标题 / FAQ 即可
	seed := []string{
		"向量检索是怎么工作的",
		"为什么 embedding 之前要先把文档切块",
		"Go 里 context 和 goroutine 怎么配合做超时",
		"RAG 的召回率为什么取决于切片质量",
		"vLLM 的 continuous batching 是什么意思",
		"单卡显存不够时怎么调小 max-num-batched-tokens",
		"余弦相似度和点积在归一化后为什么等价",
		"如何评估一套 embedding 模型换得值不值",
	}
	texts := make([]string, 0, *total)
	for i := 0; i < *total; i++ {
		texts = append(texts, fmt.Sprintf("%s（第 %d 号样本）", seed[i%len(seed)], i))
	}

	batches := makeBatches(texts, *items, *chars)
	fmt.Printf("待处理 %d 条文本，切成 %d 个请求（每请求 ≤%d 条、≤%d 字符）\n",
		len(texts), len(batches), *items, *chars)

	cli := NewClient(*base, *model, *apiKey, *workers, *timeout, *maxTry)

	// 预热：排除首请求的建连、Triton 内核编译、page cache 冷启动
	warmCtx, cancel := context.WithTimeout(ctx, time.Duration(*timeout)*time.Second)
	if _, err := cli.Embed(warmCtx, []string{"预热"}); err != nil {
		cancel()
		fmt.Fprintf(os.Stderr, "预热失败，服务没就绪或参数不对: %v\n", err)
		os.Exit(1)
	}
	cancel()
	fmt.Println("预热完成，开始并发调用…")

	jobs := make(chan []string, *workers)
	go func() {
		for _, b := range batches {
			jobs <- b
		}
		close(jobs) // 生产端必须关闭，否则 worker 永挂
	}()

	st := &Stats{}
	var printOnce sync.Once // 只打印一次首条向量，避免多个 worker 抢着打印
	var wg sync.WaitGroup
	begin := time.Now()
	for i := 0; i < *workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for b := range jobs {
				reqCtx, cancel := context.WithTimeout(ctx, time.Duration(*timeout)*time.Second)
				start := time.Now()
				vecs, err := cli.Embed(reqCtx, b)
				cancel()
				if err != nil {
					atomic.AddInt64(&st.fail, 1)
					fmt.Fprintf(os.Stderr, "失败（%d 条）: %v\n", len(b), err)
					continue // 单个批次失败不能让整轮任务崩掉
				}
				st.done(time.Since(start), len(vecs))
				printOnce.Do(func() {
					if *printVec && len(vecs) > 0 && len(vecs[0]) >= 8 {
						fmt.Printf("维度=%d，前 8 维: %.5f\n", len(vecs[0]), vecs[0][:8])
					}
				})
			}
		}()
	}
	wg.Wait()
	st.report(time.Since(begin), cli)

	// 语义自检：如果近义句和无关句得分差不多，说明模型/池化/归一化配错了
	chkCtx, cancel2 := context.WithTimeout(ctx, time.Duration(*timeout)*time.Second)
	defer cancel2()
	probe := []string{
		"怎样把一篇长文档变成可以检索的向量",
		"长文档如何切分后转成向量用于检索",
		"服务器机房空调温度应该设多少度",
	}
	vecs, err := cli.Embed(chkCtx, probe)
	if err != nil {
		fmt.Fprintf(os.Stderr, "语义自检失败: %v\n", err)
		return
	}
	fmt.Printf("\n[自检] 近义句相似度=%.3f  无关句相似度=%.3f  向量L2范数=%.4f\n",
		cosine(vecs[0], vecs[1]), cosine(vecs[0], vecs[2]), norm(vecs[0]))
	if cosine(vecs[0], vecs[1]) < 0.7 {
		fmt.Println("[自检] 警告：近义句相似度偏低，检查池化方式 / 归一化 / instruction 前缀")
	}
}
```

### 三、编译与运行

服务器上没有 Go 的话（阿里云镜像比官方便捷）：

```bash
curl -sSL -o /tmp/go.tgz https://mirrors.aliyun.com/golang/go1.27.5.linux-amd64.tar.gz
tar -C /usr/local -xzf /tmp/go.tgz
echo 'export PATH=$PATH:/usr/local/go/bin' > /etc/profile.d/go.sh
source /etc/profile.d/go.sh
go version
go env -w GOPROXY=https://goproxy.cn,direct
```

编译运行：

```bash
mkdir -p /opt/vllm-demo && cd /opt/vllm-demo
# 把 main.go、go.mod 放进来
go vet ./...
go build -o vllm-demo .
./vllm-demo -url http://127.0.0.1:8000 -workers 2 -batch 2 -max-chars 400 -n 16 -print
```

实测输出（本文第七节数据就来自它）：

```text
待处理 16 条文本，切成 8 个请求（每请求 ≤2 条、≤400 字符）
预热完成，开始并发调用…
维度=1024，前 8 维: [-0.00433 -0.06524 -0.01303 -0.09483 0.01950 0.06860 -0.02320 -0.00513]

===== 压测结果 =====
成功请求      : 8（失败 0，其中重试 0 次）
向量条数      : 16
总耗时        : 16.497s
吞吐(向量/s)  : 0.97
吞吐(请求/s)  : 0.48
延迟 p50/p95/p99 : 4.075s / 4.345s / 4.345s
命中 429 次数 : 0（>0 说明并发超过了服务端吞吐，该降 worker）

[自检] 近义句相似度=0.897  无关句相似度=0.195  向量L2范数=1.0000
```

最后一行是**语义自检**：近义句 0.897、无关句 0.195，说明池化和归一化都对；L2 范数 1.0000 说明向量已归一化（余弦相似度可以直接用点积算）。建议把这条检查留在 CI 里——换模型、换精度、改池化方式时，它能立刻发现"向量全一样"这种静默故障。

### 四、一次请求的完整时序

下面这张图把"一个批次从进来到变成向量"拆到每个环节，重点是两条和 TEI 不一样的行为：**队列满了选择排队而不是返回 429**，以及**首个请求要等 Triton 编译内核**。

```mermaid
sequenceDiagram
    autonumber
    participant W as worker goroutine
    participant C as Client 连接池
    participant A as API Server
    participant E as EngineCore
    participant S as 调度器
    participant K as KV cache 池
    participant M as 模型执行器

    Note over W,M: 容器启动 97 到 126 秒，首个请求命中编译缓存约 3.4 秒，否则 21 到 25 秒

    W->>C: Embed 一批 2 条文本
    C->>A: POST /v1/embeddings
    A->>A: 校验 payload 与 model 名称
    A->>E: 通过共享内存提交
    E->>E: 分词，按 max-model-len 256 截断
    E->>S: 交给调度器
    alt 在算的序列已达 max-num-seqs
        S-->>E: 先排队，不拒绝
        Note over S: 排队表现为延迟升高，不是 429
    end
    S->>K: 申请 KV 槽位
    S->>M: 攒批执行，单批 token 上限 512
    M->>M: 逐层注意力与 FFN
    M->>M: 取最后一个 token 的隐向量
    M->>M: L2 归一化
    M-->>S: 向量结果
    S-->>E: 按请求归位
    E-->>A: 1024 维向量
    A-->>C: 200 JSON，data 里含 index 与 embedding
    C-->>W: 顺序对齐的 float32 切片
    Note over E,M: GPU 部署时这里换成 CUDA 内核，并发从 2 提到 256，批次 token 从 512 提到 32768
```

图里两个细节，直接决定你的客户端代码怎么写：

- **"排队"和"429"是两种完全不同的信号**。TEI 队列满会返回 429，客户端该退避重试；vLLM 只把请求放在队列里等，HTTP 连接就那么挂着。所以对 vLLM **超时时间才是关键**——入库任务设 120 秒没风险，在线查询设 5 秒才能保证用户不看到转圈。
- **首个请求 3 秒还是 25 秒，取决于编译缓存**。Triton 在 CPU 上要现场编译内核，缓存目录只有 3.4 MB，挂出来（`-v /opt/vllm/cache:/cache`）就能把每次重启后的首次延迟从 21~25 秒压到 3.4 秒。

### 五、集成到项目里的四条建议

1. **`workers` 别超过服务端 `--max-num-seqs`**。超了不会报错，只会让 p99 线性变差（本文实测 4 并发把 p50 从 4 秒推到 13 秒）。
2. **单请求条数要卡住 token 预算**，不是条数预算。10 条短标题和 10 条长段落完全不是一个量级；用 `-max-chars` 做近似，或者入库前先调 `/tokenize` 拿到真实 token 数。
3. **超时要按场景设**。入库走批处理可以设 120 秒；在线查询必须设 3~5 秒，否则用户会看到转圈。
4. **重试只对 429 / 5xx / 网络错误做**，400 类错误（超长、模型名错）重试一万次也没用。

## 十、踩坑清单

| 现象 | 原因 | 解决 |
| --- | --- | --- |
| `docker pull` 报 `no such host`，但 curl 能通 | dockerd 只用第一台 DNS，那台对公网域名回 NXDOMAIN | 调换 `/etc/resolv.conf` 的 nameserver 顺序后重启 docker |
| `RuntimeError: Failed to infer device type` | 没声明设备类型 | 设 `VLLM_TARGET_DEVICE=cpu`（pip 版）或用 CPU 镜像 |
| `vLLM on x86 CPUs requires Triton (triton-cpu)` | PyPI 的 wheel 不是 CPU 构建，Triton 无 cpu backend | 换官方 CPU 镜像，或在能访问 `wheels.vllm.ai` 的机器上装 `+cpu` 版 |
| `Insufficient space in /dev/shm ... 64 MiB free` | 容器默认共享内存太小，vLLM 双进程通信需要 | 加 `--shm-size=512m`（GPU 建议 1g） |
| `Available memory ... less than requested memory for kv` | KV cache 预留超出可用内存（embedding 其实用不到） | 加 `--kv-cache-memory-bytes`，或调小 `--max-model-len` |
| 重启容器后立刻启动失败，提示可用内存 `0.07 GiB` | 旧容器进程未完全退出，内存没归还 | `docker rm -f` 后 `sleep 5` 再启动 |
| 首请求要 20 秒以上 | Triton 在首次调用时 JIT 编译内核 | 挂 `TRITON_CACHE_DIR` 到宿主机卷，缓存仅 3.4 MB |
| 向量全一样 / 相似度都接近 1 | `--runner` 选错或池化配置没读到 | 看日志 `Resolved pooling config: pooling_type=LAST`，用余弦自检兜底 |
| 长文本检索效果差 | 超过 `--max-model-len` 被截断 | 切片 ≤ `max-model-len`，或调大它并确认内存够 |
| 加并发后延迟暴涨但吞吐不涨 | CPU 算力到顶，请求在调度器里排队 | 减 `workers`，或换 GPU |

## 十一、总结

把 vLLM 在这台 2 核 4G 机器上跑起来，收获比"部署成功"本身更多：

1. **pip 不是万能的**。vLLM 的 CPU 支持是"另一种构建"，跟着网上 `pip install vllm` 抄，在纯 CPU 机器上一定卡在 `requires Triton (triton-cpu)`。官方 CPU 镜像是更靠谱的路。
2. **三个参数决定小内存机器能不能活**：`--shm-size`（能不能启动）、`--kv-cache-memory-bytes`（能不能过内存检查）、`--max-model-len`（能处理多长的文本）。这三个不对，其他参数调得再漂亮也没用。
3. **vLLM 和 TEI 是两种性格**。同一台机器、同一个模型，TEI 2.1 向量/秒并直接 429 拒绝；vLLM 1 向量/秒并排队等待。前者省资源、行为干脆；后者能力全、适合 GPU 和统一引擎。
4. **客户端要跟着服务端调**。`workers ≈ max-num-seqs`，批量按 token 预算而不是条数，超时按场景分档，重试只覆盖可重试错误。这四条做到了，换任何 OpenAI 兼容的 embedding 服务都能直接跑。

最后给个可复现的验收标准：`/v1/embeddings` 返回 1024 维、近义句 > 0.8、无关句 < 0.3、L2 范数 ≈ 1.0、`/v1/models` 里 `max_model_len` 符合预期。五条都对，这套部署就是真的成了。
