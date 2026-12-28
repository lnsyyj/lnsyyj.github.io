---
layout: post
title: Kubernetes 架构与核心概念：从控制面、Pod、Service 到一次完整部署
description: 面向零基础读者讲清 Kubernetes：用自动化工厂的比喻解释控制面与工作节点的分工，梳理 Pod、Deployment、Service、Ingress 与 Gateway API、ConfigMap、存储、RBAC 和调度等核心概念，配架构图、流量图与三张时序图，并给出逐行注释的完整 Web 应用清单、可复制执行的命令和排障速查。
date: 2026-12-28 00:00:00 +0800
categories: [技术, 云原生]
tags: [Kubernetes, K8s, 容器, 云原生, 架构, Pod, Service, Deployment, 调度, CNCF]
---

把数据中心想象成一座 24 小时运转的自动化工厂，**Kubernetes** 就是这座工厂的“总调度系统”：你在订单上写清楚“我要 2 个网页服务、用 1.28 版镜像、能通过 80 端口访问”，剩下的选机器、启动、健康检查、故障补位、滚动换版，都由它一轮一轮地自动完成。

**Kubernetes**（常缩写为 **K8s**，因为 K 和 s 之间有 8 个字母）是一个开源的**容器编排平台**（container orchestration platform）。它由 Google 在 2014 年开源，设计灵感来自内部集群管理系统 Borg，2015 年捐给 **CNCF**（Cloud Native Computing Foundation，云原生计算基金会），2018 年成为 CNCF 毕业项目。名字来自希腊语，意思是“舵手”。

它和 Docker 不是替代关系：**Docker 负责把应用和依赖打包成镜像，Kubernetes 负责把镜像放到一群机器上稳定地跑好**。你可以没写过 Docker Compose，但不能不理解容器、镜像和网络，否则学 K8s 会像背单词。

> 本文核对日期：2026 年 12 月 28 日。此刻 Kubernetes 最新稳定版是 **1.38.0**（2026-12-16 发布），官方维护 **1.38、1.37、1.36** 三个次版本。本文讲跨版本稳定的核心架构与对象，示例只使用长期稳定的 `v1` 和 `apps/v1` API；示例清单已按 Kubernetes 1.37 的 API 结构做严格模式校验并通过，但**没有在真实集群里跑过**，命令请先在测试环境验证。不同发行版（kind、k3s、EKS、TKE 等）的默认 CNI、入口控制器和存储类各不相同，动手时以 `kubectl version` 和集群文档为准。

**本文路线**

| 章节 | 回答的问题 |
| --- | --- |
| 〇 | 一句话、全景图、术语速览 |
| 一 | 已经有 Docker Compose 了，为什么还需要 K8s？ |
| 二 | 控制面、工作节点、插件各是什么？哪个组件挂了会怎样？ |
| 三 | 声明式、控制循环、标签选择器、调度和自愈如何配合？ |
| 四 | 一条 `kubectl apply` 和一次 Service 访问，在集群里分别走了哪些步骤？ |
| 五 | Pod、Deployment、ConfigMap、PV/PVC 怎么用？ |
| 六 | Service、Ingress/Gateway、NetworkPolicy、RBAC、资源与发布怎么用？ |
| 七 | 完整实战：一个带健康检查、滚动更新和回滚的 Web 应用 |
| 八 | 常见状态、排障顺序与生产检查清单 |
| 九 | 总结与学习路线 |

## 〇、一句话、一张图、几个词

**一句话**：Kubernetes 是一个**声明式**的容器编排系统——你提交“期望状态”，它通过一连串**控制循环**，把集群的“实际状态”不断拉向期望状态。

怎么理解“声明式”？去餐厅点菜时，你说“来一份番茄炒蛋，少盐”，这是**声明**；你不需要告诉厨师先放油还是先放蛋。Kubernetes 也一样：你写“我要 2 个 web 副本”，而不是写“请在第 1 台机器上启动容器 A，再在第 2 台机器上启动容器 B”。机器选了哪台、容器挂了怎么补、新版本怎么换，都是系统的事。

```mermaid
flowchart TB
    Y["期望状态：hello-k8s.yaml<br/>Deployment web = 2 个副本"] -->|"kubectl apply"| API

    subgraph CTRL["控制面：不断对比并纠偏"]
        API["kube-apiserver<br/>唯一入口"]
        ETCD[("etcd<br/>状态总账本")]
        CM["controller-manager<br/>补副本、更新状态"]
        SCH["kube-scheduler<br/>给新 Pod 选节点"]
        ETCD <-->|"读写对象与状态"| API
        CM -->|"创建 / 更新对象"| API
        SCH -->|"写入绑定结果"| API
    end

    subgraph DATA["工作节点：真正干活"]
        KL["kubelet<br/>驻场班长"] --> RT["容器运行时<br/>containerd / CRI-O"] --> POD["Pod × 2<br/>实际运行的应用"]
    end

    API -->|"下发 PodSpec"| KL
    KL -.->|"上报探针与运行状态"| API
```

先记住这条主线：**你提交期望状态 → apiserver 记进 etcd → 控制器和调度器通过 Watch 发现差异并做出决定 → 节点上的 kubelet 调用容器运行时干活 → 状态再写回 apiserver**。

几个词先用白话过一遍：

| 词 | 白话解释 |
| --- | --- |
| 声明式 API（declarative） | 你只描述“最终要什么样”，不写一步步怎么做 |
| 期望状态 / 实际状态 | YAML 里写的副本数、镜像 / 集群里真实跑着的容器和节点 |
| 控制循环（reconcile loop） | “看一眼现在什么样 → 和期望比一比 → 缺什么补什么”的无限循环 |
| Pod | K8s 里最小的部署单位，像一个“豆荚”，里面装一个或多个共享网络的容器 |
| 节点（Node） | 一台真正跑容器的机器，可以是物理机，也可以是虚拟机 |
| 控制器（Controller） | 负责某类对象“数量与状态正确”的常驻程序，比如副本少了就补 |
| 标签（Label）与选择器（Selector） | 给对象贴标签，再按标签把对象“圈”出来；K8s 松耦合的关键 |
| Service | 给一组 Pod 一个固定虚拟 IP 和 DNS 名字的抽象，Pod 换了它不变 |

## 一、为什么需要 Kubernetes

### 1.1 从“一台机器跑一个容器”到“一群机器跑上千个容器”

容器解决了“我这台机器上能跑，别人机器上跑不起来”的问题：应用和依赖被打进镜像，到哪儿都一样。但把视角从**一台机器**扩大到**一个生产集群**，新问题立刻出现：

| 麻烦 | 没有编排器时 | Kubernetes 的应对 |
| --- | --- | --- |
| 放哪儿 | 人工决定哪台机器还有空，记 Excel | 调度器按资源请求、亲和性、污点自动选节点 |
| 挂了怎么办 | 半夜被告警叫醒，手动重启 | kubelet 重启容器；控制器补齐副本 |
| 流量怎么分 | 写死 IP，改一次配置要全体重启 | Service + DNS + EndpointSlice 自动更新后端 |
| 怎么扩缩容 | 手动加机器、加容器、改 Nginx | 改 `replicas` 或交给 HPA 自动扩缩 |
| 怎么发新版本 | 停服务、替换、祈祷不出错 | Deployment 滚动更新，出问题一条命令回滚 |
| 配置和密钥放哪 | 塞进镜像或散落在机器上的文件 | ConfigMap / Secret 独立管理，按需注入 |
| 谁能访问什么 | 共用 root 和网络，权限靠自觉 | Namespace + RBAC + NetworkPolicy + 安全上下文 |

这些问题有一个共同点：**它们都不是“把容器跑起来”的问题，而是“让几百个会坏、会扩、会换的容器长期保持正确”的问题**。Kubernetes 的价值就在这里。

### 1.2 和 Docker、Docker Compose 是什么关系

- **Docker**：主要负责构建镜像（`docker build`）和在一台机器上运行单个容器（`docker run`）。
- **Docker Compose**：负责在一台机器上编排多个容器，比如 Web + Redis + MySQL 一起起停。
- **Kubernetes**：负责在一群机器上编排成千上万个容器，并且持续保证它们的状态。

Kubernetes 直接使用符合 **OCI**（Open Container Initiative，开放容器标准）的镜像，所以 Docker 构建的镜像通常可以直接跑在 K8s 里。但从 Kubernetes 1.24 开始，集群不再内置用来对接 Docker 守护进程的 dockershim，而是通过 **CRI**（Container Runtime Interface，容器运行时接口）对接 containerd、CRI-O 等运行时。**“Docker 构建的镜像”仍然可用，“Docker 引擎本身”不再是 K8s 节点上的必需组件。**

| 对比 | Docker Compose | Kubernetes |
| --- | --- | --- |
| 管理范围 | 一台机器上的多个容器 | 多台机器组成的集群 |
| 状态管理 | 基本没有，容器挂了就是挂了 | 控制器持续调谐、自动补位 |
| 扩缩容 | 手动改配置，受单机资源限制 | 改副本数即可，可配合 HPA 自动扩缩 |
| 服务发现与负载均衡 | 单机内部 DNS 和端口映射 | 集群 DNS + Service + 多种入口 |
| 滚动更新与回滚 | 通常要借助外部工具 | Deployment 原生支持 |
| 学习曲线 | 平缓，半小时能上手 | 陡峭，概念多、排障链路长 |

**不是所有项目都必须上 Kubernetes。** 一个单机小网站、一个内部工具、一个日访问量很小的静态站点，用虚拟机、PaaS 或 Serverless 往往更便宜、更省心。Kubernetes 适合的是：服务数量多、需要频繁发布、需要弹性伸缩、需要多副本高可用、团队有能力维护一套平台。把 K8s 当成“先进”的象征硬上，最后常见的结局是——**多了一整套需要运维的东西，业务并没有变好**。

### 1.3 Kubernetes 不管什么

初学时常把 K8s 想得过于万能，先把边界说清楚：

- **它不负责构建镜像**：镜像由 CI 里的 `docker build`、BuildKit、Kaniko 等构建并推到镜像仓库。
- **它不是 CI/CD 系统**：它负责“把对象调谐到期望状态”，触发构建、跑测试、审批发布由 CI/CD 或 GitOps 工具负责。
- **它不保证你的应用没 bug**：副本数对不代表接口正确，Pod Running 不代表业务可用。
- **它不自动让数据库高可用**：StatefulSet 只提供稳定身份和稳定存储，主从切换、备份恢复、一致性仍要靠数据库自身或 Operator。
- **它不是“零运维”**：自建集群要管控制面、证书、etcd 备份、升级、网络和存储；托管集群（EKS、GKE、AKS、TKE 等）省掉了控制面运维，但应用侧的责任还在。

## 二、架构全景：控制面、工作节点与插件

先看整体架构。图里节点刻意画得不多，因为真实集群只是把“工作节点”水平复制很多份。

```mermaid
flowchart TB
    K["kubectl / Helm<br/>Kustomize / CI/CD"] -->|"HTTPS"| API

    subgraph CONTROL["控制面 Control Plane（生产通常 3 副本）"]
        API["kube-apiserver<br/>唯一入口 · 认证 · 鉴权<br/>准入 · 校验"]
        ETCD[("etcd<br/>集群状态总账本")]
        SCH["kube-scheduler<br/>过滤、打分、绑定"]
        CM["kube-controller-manager<br/>Deployment / ReplicaSet / Node 等"]
        ETCD <-->|"读写 / Watch"| API
        SCH -->|"Watch / 写入绑定"| API
        CM -->|"Watch / 更新对象"| API
    end

    subgraph WORKER["工作节点：真正运行容器（每台节点还有 kube-proxy 或 eBPF 代理）"]
        direction LR
        subgraph N1["节点 1"]
            K1["kubelet"] --> R1["容器运行时<br/>containerd / CRI-O"] --> P1["Pod A、Pod B"]
        end
        subgraph N2["节点 2"]
            K2["kubelet"] --> R2["容器运行时"] --> P2["Pod C"]
        end
    end

    ADDONS["集群插件（多数本身也是 Pod）<br/>CoreDNS：集群 DNS<br/>CNI：Pod 网络 · CSI：存储<br/>Ingress / Gateway：入口"]

    API -->|"下发 PodSpec / 接收状态"| K1
    API -->|"下发 PodSpec / 接收状态"| K2
    P2 ~~~ ADDONS
```

沿着箭头读一遍：所有外部请求都先到 **kube-apiserver**，它把对象写进 **etcd**；**控制器**和**调度器**通过 Watch 机制盯着 apiserver，发现有需要补的 Pod、有没绑定节点的 Pod，就做出决定；节点上的 **kubelet** 再通过 apiserver 看到“分给我的 Pod”，调用**容器运行时**把容器拉起来，并把状态汇报回去。

### 2.1 控制面：发号施令与记账

**控制面（Control Plane）** 是集群的“大脑”，负责接收指令、保存状态、做全局决策。它不跑业务容器。生产环境通常部署 3 台控制面节点，通过负载均衡器对外提供一个虚拟 IP。

| 组件 | 白话角色 | 关键点 |
| --- | --- | --- |
| **kube-apiserver** | 前台 + 唯一收发室 | 所有组件、所有 `kubectl` 请求都经过它；负责认证、鉴权、准入控制、字段校验，然后读写 etcd；本身基本无状态，可以水平扩展多个副本 |
| **etcd** | 集群状态总账本 | 强一致键值存储，只有它持久化“期望状态”和“观察到的状态”；集群状态全在里面，必须备份；节点数用奇数（3 或 5） |
| **kube-scheduler** | 分拣员 / 座位安排员 | 只负责给未绑定节点的 Pod **挑一个节点**并把结果写回 apiserver；它不创建容器，不拉镜像，不启动 Pod |
| **kube-controller-manager** | 一群监理的合署办公 | 一个进程里跑着几十个控制器：Deployment、ReplicaSet、Node、Job、EndpointSlice、ServiceAccount 等；通过选主保证同一时刻只有一个主实例在工作 |
| **cloud-controller-manager** | 对接云厂商的联络员（可选） | 处理云负载均衡器、云主机生命周期、云路由等与具体云平台相关的事；本地 kind 集群通常没有它 |

几个容易混淆的点：

- **只有 apiserver 直接读写 etcd**。scheduler、controller-manager、kubelet 想读写任何状态，都要经过 apiserver 的 REST API，这样认证、鉴权、审计、Watch 才能统一。
- **控制器是“控制循环”**：每个控制器只盯着一类资源，反复比较“期望”和“实际”。比如 ReplicaSet 控制器发现“期望 2 个 Pod，实际只有 1 个”，就再创建 1 个。
- **调度和执行是分开的**：调度器做完决定（绑定），Pod 仍然只是 etcd 里的一个对象；真正让它跑起来的是目标节点上的 kubelet。这个分离让控制面可以专注于“决定”，节点专注于“执行”。
- **kube-controller-manager 不是“唯一控制器”**：云厂商、存储、网络、Argo CD、各种 Operator 都会运行自己的控制器，思路完全相同。

### 2.2 工作节点：真正把容器跑起来

**工作节点（Worker Node）** 是跑业务负载的机器。每台节点上通常有这几个角色：

| 组件 | 白话角色 | 关键点 |
| --- | --- | --- |
| **kubelet** | 驻场班长 | 盯着 apiserver 上分配给自己节点的 Pod；通过 CRI 调运行时；准备卷、执行探针、汇报状态；它**不做调度**，也不管理不属于自己节点的 Pod |
| **容器运行时** | 真正开动机器的工人 | containerd、CRI-O 等，负责拉镜像、建沙箱、起容器、管生命周期；实现 CRI 接口 |
| **kube-proxy** | 电话总机 / 接线员 | 在每台节点上维护 Service 的转发规则（iptables、nftables 或已弃用的 IPVS 模式），把发往 ClusterIP 的流量转给某个 Pod；有些集群用 Cilium 等 eBPF 方案直接替代它 |
| **Pod** | 工位 | 一个或多个容器共享网络和卷的最小单位，后面细讲 |

两个常见误解：

- “Pod 是 kubelet 创建的。”——准确地说，Pod 对象由控制器创建在 apiserver 里，kubelet 只是**让本节点上的容器状态与这个 Pod 对象一致**。
- “kube-proxy 是负载均衡器，会解析 DNS。”——kube-proxy 只管 Service 虚拟 IP 到后端的转发规则，**不做 DNS，也不做 HTTP 路由**；DNS 是 CoreDNS 的事。

### 2.3 插件与扩展：DNS、网络、存储、入口

装完一个“裸”集群，通常还要装以下插件才能好用：

- **CoreDNS**：集群 DNS。Service 的域名解析、Pod 通过服务名访问其他服务，都靠它。
- **CNI 网络插件**（Container Network Interface）：负责给 Pod 分配 IP、打通 Pod 之间和 Pod 与节点之间的网络，部分插件还负责执行 NetworkPolicy。常见的有 Calico、Cilium、Flannel、Antrea。
- **CSI 存储插件**（Container Storage Interface）：把云硬盘、NFS、Ceph、本地盘等存储抽象成 PV/PVC 供 Pod 使用。
- **Ingress Controller 或 Gateway API 实现**：做 HTTP/HTTPS 七层入口，把域名和路径转发到不同的 Service。
- **metrics-server、日志与监控组件**：提供资源指标、日志采集、链路追踪；HPA 的 CPU/内存指标通常就来自 metrics-server。

这些插件大多以 Pod 形式跑在工作节点上，和你的业务 Pod 看起来没区别，只是通常放在 `kube-system` 命名空间并带特殊权限。

### 2.4 端口、高可用与故障影响

排障时经常要确认“哪个端口不通”。先记住几个默认端口：

| 端口 | 组件 | 用途 |
| --- | --- | --- |
| **6443** | kube-apiserver | HTTPS API，`kubectl` 和所有组件都连它 |
| **2379 / 2380** | etcd | 2379 给 apiserver 等客户端；2380 给 etcd 节点之间同步 |
| **10250** | kubelet | apiserver 访问 kubelet 的 API（日志、exec、port-forward 等最终走这里） |
| **10257 / 10259** | controller-manager / scheduler | 安全端口，暴露健康检查与指标 |
| **53** | CoreDNS | 集群内 DNS（TCP/UDP） |
| **30000–32767** | NodePort Service | 默认 NodePort 端口范围 |

CNI 插件还会用到自己的端口（VXLAN、BGP、WireGuard 等），不同插件不一样，以插件文档为准。

理解高可用的最好方式，是问一句：**某个组件挂了，到底会影响什么？**

| 挂掉的东西 | 立刻发生什么 | 还能撑多久 / 怎么恢复 |
| --- | --- | --- |
| 一个工作节点 | 节点上的 Pod 停止服务 | 节点被判定失联后，Pod 会被驱逐并在别的节点重建；期间有几秒到几分钟中断 |
| 节点上的 kubelet | 已运行的容器通常还能继续跑，但节点变 NotReady，新 Pod 不会调度过来，探针和重启也停了 | 修复 kubelet；长期失联会被驱逐重建 |
| kube-apiserver | 现有 Pod 继续提供流量（数据面不依赖它），但不能提交变更、扩缩容、看状态 | 多副本 + 负载均衡；单副本挂了控制面不可用 |
| etcd | apiserver 无法持久化写入，控制面实质不可用；已运行的业务仍在 | 必须备份并按 etcd 原则恢复；用奇数节点 |
| kube-scheduler | 新 Pod 一直 Pending，已有 Pod 不受影响 | 多副本选主；修好后自动继续调度 |
| kube-controller-manager | 副本不再补、滚动更新不推进、EndpointSlice 不再更新 | 多副本选主；修好后恢复调谐 |
| CoreDNS | 新的域名解析失败，已有连接不受影响 | 多副本、反亲和部署 |
| 某台节点上的 kube-proxy | 该节点上已有的转发规则还在，但新 Service 或后端变化不会反映 | 规则不更新可能导致流量打到旧 Pod；用 eBPF 替代时对应的是节点代理 |

所以生产集群的常见做法是：**控制面至少 3 台**，etcd 与控制面同机部署（stacked）或独立部署但都用奇数节点，前面放负载均衡器；**工作节点至少 3 台并分散在不同可用区**；再配合副本反亲和、PodDisruptionBudget 和可靠的存储。记住一句话：**控制面高可用不等于业务高可用，业务高可用要靠副本分散、无状态设计、数据复制和演练。**

## 三、核心机制：声明式、控制循环与调度

### 3.1 你写的是“订单”，不是“步骤”

`kubectl apply -f hello-k8s.yaml` 提交的是期望状态。apiserver 校验通过并写入 etcd 后，命令就会返回。**返回成功只代表“订单已收下”，不代表“菜已经做好”。** 后面还有控制器创建 Pod、调度器选节点、kubelet 拉镜像、探针通过，任何一步都可能失败。这就是为什么 `kubectl apply` 成功之后 Pod 还可能一直是 Pending——它不是同步执行脚本。

声明式的好处是**幂等**和**可自愈**：

- 同一份 YAML 应用 100 次，结果都是“集群里正好有 2 个这样的 Pod”，不会变成 200 个。
- 有人误删了一个 Pod，ReplicaSet 控制器发现“期望 2、实际 1”，会立刻补一个。
- 你不需要知道当前是哪台机器、哪个 IP、上次执行到哪一步，只需要描述最终想要什么。

### 3.2 一个对象长什么样

Kubernetes 里几乎所有东西都是 **API 对象**。提交给 apiserver 的 YAML 通常包含五个顶层字段：

| 字段 | 含义 | 谁来写 |
| --- | --- | --- |
| `apiVersion` | 属于哪个 API 组和版本，如 `v1`、`apps/v1` | 你 |
| `kind` | 对象类型，如 `Deployment`、`Service` | 你 |
| `metadata` | 名字、命名空间、标签、注解等元数据 | 你（部分由系统补充） |
| `spec` | **期望状态**：你要它长什么样 | 你 |
| `status` | **实际状态**：系统观察到的状态 | 控制器、kubelet、apiserver 等 |

`spec` 和 `status` 的分离是理解 Kubernetes 的钥匙：**你改 `spec`，系统负责让 `status` 追上 `spec`。** 用 `kubectl get deployment web -n k8s-demo -o yaml` 可以看到同一个对象里既有你写的 `spec`，也有系统填的 `status`。

`kubectl apply` 既支持客户端 apply（通过 `last-applied-configuration` 注解做合并），也支持 `kubectl apply --server-side` 做服务端 apply；初学阶段知道“apply 是声明式创建或更新”就够了。

### 3.3 标签、选择器、注解与所有权

**标签（Label）** 是贴在对象上的键值对，比如 `app.kubernetes.io/name: web`、`env: prod`。**选择器（Selector）** 按标签把对象圈出来。Kubernetes 各组件之间不是靠硬编码名字耦合，而是靠标签“对上眼”：

- Deployment 的 `spec.selector` 决定它认领哪些 Pod；它创建的 Pod 模板必须带上同样的标签，否则 apiserver 直接拒绝。
- Service 的 `spec.selector` 决定哪些 Pod 是它的后端；标签对不上，Service 就没有后端，访问会超时或拒绝。
- 你可以用 `kubectl get pods -l app.kubernetes.io/name=web -n k8s-demo` 按标签筛选。

**注解（Annotation）** 也是键值对，但不用于选择，而是存给工具看的附加信息，比如“这个 Ingress 用哪个证书”“这个 Deployment 上次发布是谁触发的”。注解可以很长，标签则有长度和字符限制。

**所有者引用（ownerReference）** 记录对象之间的父子关系。Deployment 创建 ReplicaSet，ReplicaSet 创建 Pod，父对象会把自己的信息写进子对象的 `metadata.ownerReferences`。删除父对象时，**垃圾回收器（Garbage Collector）** 会沿着所有权链清理子对象。这就是为什么删除 Deployment，它下面的 ReplicaSet 和 Pod 也会被删掉。

**命名空间（Namespace）** 则是名字的作用域：不同命名空间里可以有两个同名的 Deployment。删除一个命名空间会级联删除其中几乎所有资源。注意：**命名空间不是网络隔离**，默认情况下不同命名空间的 Pod 可以互相访问，要隔离得靠 NetworkPolicy 等机制。

### 3.4 调度器如何挑节点

调度器（kube-scheduler）的工作可以概括成四步：

1. **发现**：通过 Watch 机制拿到 `spec.nodeName` 为空的 Pod。
2. **过滤（Filter）**：排除不满足硬性条件的节点，比如剩余可分配资源小于 Pod 的 requests、节点有 Pod 不能容忍的污点、节点选择器不匹配、端口冲突、PVC 拓扑不匹配。
3. **打分（Score）**：给剩下的节点打分，比如资源更均衡、更满足亲和性、拓扑分布更均匀的节点得分更高。
4. **绑定（Bind）**：把 `spec.nodeName` 写成得分最高的节点；如果没有任何节点通过过滤，Pod 保持 Pending，并产生一条 `FailedScheduling` 事件说明原因。

常用控制手段：

| 你想达到的效果 | 使用的机制 | 一句话说明 |
| --- | --- | --- |
| 只允许跑到某类节点 | `nodeSelector` / 节点亲和性（nodeAffinity） | 按节点标签选机器 |
| 同一个应用的多个副本别挤在一台机器 | Pod 反亲和（podAntiAffinity）/ 拓扑分布约束（topologySpreadConstraints） | 分散到不同节点或可用区 |
| 某些机器只给特定业务用 | 污点（Taint）+ 容忍（Toleration） | 节点排斥不兼容的 Pod，Pod 声明“我能忍”才能上去 |
| 核心业务优先调度，资源不够时抢占 | PriorityClass + 抢占 | 高优先级 Pod 可以挤走低优先级 Pod |
| 有状态 Pod 必须能挂上它的盘 | 卷拓扑感知调度 | 调度器会考虑 PV 所在可用区 |

关键点：**调度看的是 requests，不是实际使用量，也不是 limits。** 一个 Pod 申请 `cpu: 50m`，调度器就只按 0.05 核给它预留位置，不管它运行时是不是会用满 200m 的 limit。这也是为什么“所有 Pod 都不写 requests”会让调度器误以为节点很空，最后挤爆机器。

### 3.5 “自愈”到底是谁在干活

Kubernetes 的“自愈”经常被说得像魔法，其实是几个角色分工的结果：

| 场景 | 谁在处理 | 结果 |
| --- | --- | --- |
| 容器进程崩溃退出 | 所在节点的 kubelet | 按 Pod 的 `restartPolicy` 重启容器；反复崩溃时进入 CrashLoopBackOff 并指数退避 |
| 容器内存超限被内核杀掉 | 内核 + kubelet | 容器退出（原因 OOMKilled，退出码 137），kubelet 按策略重启并受内存 limit 约束 |
| 进程没退出但卡死了 | kubelet 的存活探针 | livenessProbe 连续失败后重启容器；没配探针就不会发现 |
| 容器暂时没准备好 | kubelet 的就绪探针 + EndpointSlice 控制器 | Pod 还在运行，但被移出 Service 后端，不接新流量 |
| Pod 被误删或副本数不足 | ReplicaSet 控制器 | 创建一个新 Pod，名字和 IP 都是新的 |
| Pod 所在节点宕机 | 节点控制器 + 工作负载控制器 | 节点被标记 NotReady 并打上污点；超过容忍时间后 Pod 被驱逐，由控制器在别的节点重建 |
| 节点磁盘/内存压力大 | kubelet 驱逐 + 调度器 | kubelet 按 QoS 和优先级驱逐 Pod 释放资源，节点打上压力污点，调度器不再往上放新 Pod |
| 滚动更新发布坏了 | Deployment 控制器 + `kubectl rollout undo` | 新 Pod 一直不 Ready 时滚动会卡住，旧副本保留；可回滚到旧版本 |

注意边界：**K8s 保证“有足够数量的 Pod 对象在运行”，不保证“这些 Pod 里的业务正确”**。数据库的主从关系、缓存一致性、消息积压、死锁，这些要靠应用架构、Operator 和监控告警解决。

## 四、时序图：三次关键流程

### 4.1 从 `kubectl apply` 到 Pod Running

假设清单里已经包含 Namespace、ConfigMap、Deployment、Service。Namespace、ConfigMap 的创建走的是同一条 apiserver 路径，这里重点看 Deployment 如何变成真正运行的两个 Pod。图中 `controller-manager` 一个参与者同时代表 Deployment 控制器、ReplicaSet 控制器和 EndpointSlice 控制器。

```mermaid
sequenceDiagram
    autonumber
    participant K as kubectl（运维）
    participant A as kube-apiserver
    participant E as etcd
    participant C as controller-manager
    participant S as kube-scheduler
    participant L as kubelet（节点 A）

    K->>A: 提交 Deployment 对象
    A->>A: 认证 → 鉴权 → 准入 → 校验
    A->>E: 保存 Deployment
    E-->>A: Raft 多数派确认
    A-->>K: 已接受（对象已保存）
    Note over C: Deployment 控制器<br/>Watch 到新对象
    C->>A: 创建 ReplicaSet<br/>ownerRef 指向 Deployment
    Note over C: ReplicaSet 控制器发现<br/>期望 2 个、实际 0 个
    C->>A: 创建 2 个 Pod<br/>（nodeName 为空）
    S->>A: Watch 到未绑定 Pod<br/>Filter / Score<br/>绑定到节点 A
    A->>E: 保存绑定结果
    L->>A: Watch 到 Pod 分配给本节点
    Note over L: 调 CRI / CNI<br/>拉镜像、建沙箱、配网络<br/>启动容器
    L->>A: 更新 status：Running、PodIP
    L->>A: 探针成功，上报 Ready=True
    Note over C: EndpointSlice 控制器<br/>写入就绪 Pod IP
    C->>A: 更新 EndpointSlice
```

把这张图分成四段来看，排障时就能对号入座：

1. **请求被接受（步骤 1–5）**：apiserver 依次做认证（你是谁）、鉴权（你能不能做）、准入控制（mutating/validating webhook、ResourceQuota、Pod Security 等）和字段校验，再写 etcd。失败在这里会直接报错，比如 `Forbidden`、`admission webhook denied`、字段不合法。
2. **控制器补齐对象（步骤 6–7）**：Deployment 控制器创建 ReplicaSet，ReplicaSet 控制器创建 Pod。Pod 这时已经存在于 etcd，但还没有节点。
3. **调度与启动（步骤 8–12）**：调度器绑定节点，kubelet 调 CRI/CNI 让容器真正跑起来，再上报状态和就绪。卡在这里会看到 Pending（没节点可去）、ContainerCreating（拉镜像/配置网络/挂卷）、ImagePullBackOff（拉镜像失败）。
4. **就绪与接入流量（步骤 13）**：readinessProbe 通过后 Pod 才 Ready，EndpointSlice 控制器才把它的 IP 放进 Service 的后端。**Running 不等于 Ready**；Pod 显示 `Running` 但 READY 是 `0/1` 时，它不会收到 Service 流量。

### 4.2 一次 Service 访问：DNS 与转发

先把集群内外的流量路径画成一张图：

```mermaid
flowchart TB
    USER["用户 / 浏览器"] -->|"https://example.com"| ING["入口层（可选）<br/>负载均衡器 → 入口网关<br/>（Ingress / Gateway）<br/>按域名、路径做七层路由"]

    subgraph INSIDE["集群内"]
        DNS["CoreDNS<br/>集群 DNS"]
        CLIENT["客户端 Pod"]
        SVC["Service web<br/>ClusterIP 10.96.45.12:80"]
        PA["Pod web-1<br/>10.244.1.17:8080"]
        PB["Pod web-2<br/>10.244.2.23:8080"]
    end

    ING -->|"按路由规则选 Service"| SVC
    CLIENT -->|"① 查询服务名"| DNS
    DNS -.->|"② 返回 ClusterIP"| CLIENT
    CLIENT -->|"③ 访问 ClusterIP:80"| SVC
    SVC -->|"④ DNAT 到就绪端点"| PA
    SVC -->|"④ DNAT 到就绪端点"| PB
```

图中 ClusterIP 和 Pod IP 只是示例，实际由集群的 Service CIDR 和 Pod CIDR 分配。外部用户通常经过云负载均衡器 → Ingress Controller / Gateway → Service → Pod；集群内的 Pod 则用 DNS 名字直接访问 Service。接着看一次集群内访问的步骤：

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端 Pod
    participant D as CoreDNS
    participant N as 节点转发规则
    participant P1 as Pod web-1

    C->>D: 解析 web.k8s-demo 服务名
    D-->>C: 返回 ClusterIP 10.96.45.12
    C->>N: TCP 连接 10.96.45.12:80
    Note over N: 规则由 Service 与 EndpointSlice 生成<br/>只在已就绪端点中挑选
    N->>P1: DNAT 改写目的地址为<br/>10.244.1.17:8080
    P1-->>N: HTTP 响应
    N-->>C: conntrack 还原地址后返回
    Note over N: web-1 未就绪时不在 EndpointSlice 中<br/>新连接会转给 web-2
```

这里有四个容易忽略的事实：

- **Service 本身不是代理进程，也没有监听端口。** 它是一个 API 对象，真正干活的是每个节点上的转发规则（kube-proxy 或 eBPF 数据面）。所以“Service ping 不通”很正常，ICMP 不归它管，用 TCP/HTTP 测。
- **DNS 返回的是 ClusterIP，不是 Pod IP。** 只有无头 Service（`clusterIP: None`）才直接返回 Pod IP 列表。
- **默认只有就绪的 Pod 才进 EndpointSlice。** readinessProbe 失败、Pod 正在终止或还没启动完成，都不会接新流量（把 `publishNotReadyAddresses` 设为 `true` 是例外，一般用于需要提前发现对端的有状态集群）。老版本的 `Endpoints` API 从 Kubernetes 1.33 起已弃用，新代码和排障都应看 `EndpointSlice`。
- **kube-proxy 的模式因集群而异**：常见有 iptables、nftables（v1.33 起稳定）和 IPVS（v1.35 起弃用），很多集群直接用 Cilium 等 eBPF 方案替代 kube-proxy。不管哪种实现，对使用者暴露的语义一样：Service 虚拟 IP → 一组就绪后端，按规则选一个。

另外提醒一个实操细节：`kubectl port-forward service/web 8080:80` 是**通过 apiserver 和 kubelet 建立的隧道直接转发到某个后端 Pod**，不经过 Service 的 ClusterIP，也不经过 kube-proxy 的负载均衡规则。用它验证页面内容很方便，但要验证 Service 的 DNS、转发和负载均衡，应该在集群内用 `curl` 访问 Service 域名（实战一节会演示）。

### 4.3 一次滚动更新

Deployment 默认策略是滚动更新（RollingUpdate），默认 `maxUnavailable: 25%`、`maxSurge: 25%`。实战清单里我们设为 `maxUnavailable: 0`、`maxSurge: 1`，也就是**更新期间一个就绪副本都不能少，最多临时多起 1 个 Pod**。2 个副本的更新过程如下：

```mermaid
sequenceDiagram
    autonumber
    actor U as 运维
    participant A as kube-apiserver
    participant D as Deployment 控制器
    participant R as ReplicaSet 控制器
    participant L as kubelet

    U->>A: kubectl set image<br/>web=...:1.29-alpine
    A-->>U: Pod 模板已更新（generation + 1）
    Note over D: 新模板生成新 RS（revision 2）<br/>旧 RS 仍有 2 个副本
    D->>A: 新 RS 扩到 1 个副本
    R->>A: Watch 到新 RS<br/>创建 1 个新 Pod
    Note over L: 新 Pod 被调度到节点 A<br/>kubelet 拉镜像、启动、探针成功
    L->>A: 上报新 Pod Ready=True
    Note over D: 新 Pod 就绪后，才允许减少旧副本
    D->>A: 旧 RS 2 → 1
    R->>A: 删除 1 个旧 Pod（优雅终止）
    D->>A: 新 RS 1 → 2
    R->>A: 创建第 2 个新 Pod
    Note over R,L: 再经历一次调度、启动、就绪
    D->>A: 旧 RS 1 → 0；滚动完成
    U->>A: kubectl rollout status<br/>deployment/web
    A-->>U: successfully rolled out
```

整个过程中副本数的变化是：`旧2 + 新0 → 旧2 + 新1 → 旧1 + 新1 → 旧1 + 新2 → 旧0 + 新2`，总 Pod 数最多 3 个、最少 2 个，但**就绪副本始终不少于 2 个**。

几个相关概念：

- **Revision（修订版本）**：每次修改 Pod 模板都会生成新的 ReplicaSet，对应一个 revision。`revisionHistoryLimit` 控制保留多少个旧 ReplicaSet，默认 10。
- **更新卡住**：新 Pod 拉不下镜像、探针一直不过、资源不够，滚动就会停住；超过 `progressDeadlineSeconds`（默认 600 秒）后 Deployment 会被标记为未完成，但**不会自动回滚**，旧版本副本还在继续服务。
- **回滚**：`kubectl rollout undo deployment/web -n k8s-demo` 会把 Pod 模板恢复成上一个 revision 的内容，让对应的旧 ReplicaSet 重新扩容，并记录成一个新的 revision，而不是把 revision 号倒减。
- **发布策略**：除了滚动更新，还有 Recreate（先全停再全起）、蓝绿、金丝雀等，后面 6.6 节对比。

### 4.4 Pod 删除与优雅终止

删除 Pod（`kubectl delete pod`）不是“立刻消失”，而是一个有序过程：

1. apiserver 给 Pod 写上 `deletionTimestamp`，对象进入 Terminating 状态，但还没从 etcd 删除。
2. EndpointSlice 控制器把该 Pod 标记为 terminating / not ready，新流量不再进来。
3. 节点上的 kubelet 执行 `preStop` 钩子（如果配置了）。
4. kubelet 向容器主进程（PID 1）发送 `SIGTERM`，并等待 `terminationGracePeriodSeconds`（默认 30 秒）。
5. 应用在宽限期内完成收尾后自己退出；超时仍未退出，kubelet 发送 `SIGKILL` 强杀。
6. kubelet 上报容器已终止，apiserver 从 etcd 删除 Pod 对象。

要让滚动更新和缩容真正“零中断”，应用需要正确处理 `SIGTERM`、尽快停止接收新请求并排空在途请求；必要时加一个短的 `preStop` 等待，让负载均衡器和转发规则有时间摘除端点。但**不要把 `preStop` 里睡 30 秒当成优雅关闭的替代品**，它只是给规则同步留缓冲。

## 五、使用概念（上）：工作负载、配置与存储

### 5.1 Pod：最小调度单元

**是什么**：Pod 是 Kubernetes 里最小的调度和部署单位，包含一个或多个容器。同一个 Pod 里的容器：

- 共享同一个网络命名空间，也就是共享 IP 和端口空间，彼此可以用 `localhost` 直接通信；
- 共享 Pod 上定义的卷（Volume）——各容器通过自己的 `volumeMounts` 把卷挂进来；
- 默认各自有独立的文件系统和进程空间（进程空间可以通过 `shareProcessNamespace` 共享）；
- 总是一起被调度到同一台节点、一起被删除。

**为什么要有 Pod，而不是直接调度容器？** 因为很多应用需要一个“同居伙伴”：主容器旁边跑一个日志采集 sidecar、一个代理 sidecar，或者启动前先跑一个初始化容器准备配置。把它们放进同一个 Pod，网络和卷的共享就变得很自然。

**怎么用**：实际工作中很少直接创建裸 Pod，而是通过 Deployment、StatefulSet、Job 等控制器管理 Pod。排障时常用：

```bash
# 查看 Pod 列表以及所在节点、Pod IP
kubectl -n k8s-demo get pods -o wide
# 把 <pod-name> 换成实际 Pod 名，查看详细状态和 Events（排障第一现场）
kubectl -n k8s-demo describe pod <pod-name>
# 查看日志；CrashLoopBackOff 时加 --previous 看上一次崩溃的日志
kubectl -n k8s-demo logs <pod-name>
kubectl -n k8s-demo logs <pod-name> --previous
```

**原理与关键字段**：

- **普通 Init 容器（initContainers）**：按顺序执行，每个都必须成功结束，后面的 Init 容器和主容器才会启动；适合做数据初始化、等待依赖、生成配置。Kubernetes 1.33 起，边车容器（sidecar）已稳定：把辅助容器写在 `initContainers` 里并设置 `restartPolicy: Always`，它会随 Pod 启动并一直运行到 Pod 结束。
- **restartPolicy**：容器失败后的重启策略，`Always`（Deployment 默认）、`OnFailure`、`Never`（Job 常用）。它作用于容器，Pod 本身不会被“重启”，重建 Pod 是控制器的职责。
- **探针**：readiness（是否接流量）、liveness（是否要重启）、startup（启动慢时保护，成功前禁用另外两个）。详见 6.5 节。
- **Pod 的生命周期阶段**：`Pending`、`Running`、`Succeeded`、`Failed`、`Unknown`。`Running` 只表示容器进程起来了，不表示应用准备好了，也不表示探针通过了。
- **Pod 是“临时工”**：重建后名字、IP、所在节点都可能变。不要把 Pod IP 写死在配置里，也不要指望 Pod 本地文件能长期保存数据。

### 5.2 工作负载：谁来管理 Pod

不同场景需要不同的控制器。先看一张选型表：

| 工作负载 | 它保证什么 | Pod 的名字与存储 | 典型场景 |
| --- | --- | --- | --- |
| **Deployment** | 维持指定副本数，支持滚动更新和回滚 | Pod 名字随机（如 `web-7c9d8...`），无稳定身份 | 无状态 Web、API、微服务 |
| **ReplicaSet** | 维持指定副本数 | Pod 名字随机 | 几乎总是由 Deployment 创建，很少直接用 |
| **StatefulSet** | 维持副本数，并保证每个副本有稳定序号、稳定网络标识和独立存储 | Pod 名固定为 `<name>-0`、`<name>-1`…；通常配合无头 Service | 数据库、Kafka、ZooKeeper、etcd 等有状态集群 |
| **DaemonSet** | 在符合条件的每台节点上跑一个 Pod | 每个节点一个 Pod | CNI 插件、日志采集器、节点监控 exporter、kube-proxy |
| **Job** | 运行到成功结束，支持重试、并发和完成数 | Pod 完成后不再重启（`Never`/`OnFailure`） | 数据迁移、批量计算、一次性脚本 |
| **CronJob** | 按 cron 表达式周期性创建 Job | 每次执行创建新的 Job 和 Pod | 定时备份、报表、清理任务 |

**Deployment → ReplicaSet → Pod** 是最常见的一条所有权链：

- Deployment 保存“期望副本数 + Pod 模板 + 更新策略”。
- 它发现 Pod 模板变化时，通常会创建一个新 ReplicaSet（新 revision），逐步扩新缩旧；如果新模板正好和某个历史 ReplicaSet 相同（比如回滚），则复用并扩容那个旧 ReplicaSet。
- ReplicaSet 只做一件事：保证匹配它 selector 的 Pod 数量等于期望值。

**为什么不要直接创建裸 Pod？** 裸 Pod 被删除或所在节点宕机后不会自动补回来，也没有副本数、滚动更新和回滚。除非是做一次性调试（比如 `kubectl run` 临时起一个 curl 容器），否则一律交给控制器。

**StatefulSet 多出来的三样东西**：

1. **稳定的网络标识**：Pod 名字固定为 `mysql-0`、`mysql-1`，配合无头 Service 得到稳定的 DNS 记录。
2. **稳定的存储**：通过 `volumeClaimTemplates` 给每个副本创建独立 PVC，Pod 重建后仍挂载原来的盘。
3. **有序的生命周期**：默认按序号顺序启动、逆序终止（可调整 `podManagementPolicy`），滚动更新也按序号进行。

注意：StatefulSet 删除或缩容时，**默认不会自动删除对应的 PVC**，这是为了保留数据，避免误删；需要清理时得自己删，或显式配置 `persistentVolumeClaimRetentionPolicy`。

**Job 与 CronJob 的常用旋钮**：Job 有 `completions`（总共要成功几次）、`parallelism`（最多并发几个）、`backoffLimit`（失败重试上限）、`activeDeadlineSeconds`（超时）；CronJob 有 `schedule`（cron 表达式）、`concurrencyPolicy`（`Allow` / `Forbid` / `Replace`）、`startingDeadlineSeconds`、`successfulJobsHistoryLimit` 和 `failedJobsHistoryLimit`。CronJob 的 cron 表达式默认按 UTC 解释，可用 `timeZone` 字段指定时区，跨时区团队要留意。

### 5.3 ConfigMap 与 Secret：把配置从镜像里拿出来

**是什么**：ConfigMap 存普通配置（配置文件、命令行参数、环境变量值），Secret 存敏感信息（密码、Token、证书、密钥）。两者都是键值对，都是命名空间级对象，都通过卷或环境变量注入容器。**同一个镜像 + 不同配置 = 不同环境**，这样开发、测试、生产的镜像可以完全一致。

**怎么用**：常见四种方式：

| 方式 | 写法 | 更新行为 | 适合场景 |
| --- | --- | --- | --- |
| 批量注入环境变量 | `envFrom` | 容器启动时固定，改配置后需要重启 Pod | 少量简单配置 |
| 注入单个环境变量 | `env` 的 `valueFrom` | 同上 | 只需要某几个键，或想重命名 |
| 挂载成文件 | `volumes` + `volumeMounts` | kubelet 会异步同步新内容（通常几十秒到一两分钟） | 配置文件、证书、网页静态文件；第七节实战用这种方式 |
| 挂载给 `subPath` | `volumeMounts.subPath` | **不会自动更新** | 只取单个文件且能接受不热更新；慎用 |

**原理与坑**：

- **Secret 默认只是 Base64 编码，不是加密！** 能读 etcd 或能读 Secret 对象的人就能还原内容。生产上要启用 etcd 静态加密（encryption at rest）、用 RBAC 严格限制读取权限，最好使用 External Secrets、Sealed Secrets、Vault 等方案做密钥管理，不要明文提交到 Git。
- **环境变量不会自动刷新**：即使 ConfigMap 更新了，已运行的容器里的环境变量还是旧值，必须重启 Pod 才生效。
- **卷挂载的更新有延迟，且 `subPath` 不更新**：不要把这套机制当成实时配置中心；需要秒级生效的动态配置，用专门的配置中心（如 Apollo、Nacos、Consul）配合应用自身的热加载。
- **大小有限**：ConfigMap 和 Secret 的数据存在 etcd 里，单个对象建议远小于 1 MiB；大文件用对象存储或 PVC。
- **`immutable: true`**：确认配置不再修改时设为不可变，可以减轻 apiserver 的 Watch 压力，也能防止误改；代价是要改就得新建对象。

### 5.4 存储：Volume、PV、PVC 与 StorageClass

容器里的文件系统是临时的：容器重启，可写层还在；容器被重建或 Pod 被删除，里面的数据就没了。要持久化，必须用 **Volume（卷）**。

**四种常见卷类型**：

| 类型 | 生命周期 | 典型用途 |
| --- | --- | --- |
| `emptyDir` | 随 Pod 创建，随 Pod 删除；容器崩溃重启不丢 | 同 Pod 内容器共享临时目录、缓存、初始化数据 |
| `hostPath` | 绑定节点上的目录或文件，Pod 漂移后数据留在原节点 | 仅用于节点级系统组件（如日志代理读取节点日志），业务 Pod 慎用，有安全风险 |
| ConfigMap / Secret 卷 | 随 ConfigMap / Secret 更新而异步同步 | 注入配置文件、证书、网页 |
| PVC（持久卷声明） | 独立于 Pod 生命周期 | 数据库数据、需要保留的共享文件 |

**PV、PVC、StorageClass、CSI 的关系**：

- **PV（PersistentVolume）**：集群里的一块实际存储资源（云硬盘、NFS 目录、Ceph RBD 等），是集群级对象。
- **PVC（PersistentVolumeClaim）**：Pod 对存储的“申请单”，写明需要多大、什么访问模式；是命名空间级对象。
- **StorageClass**：存储的“模板/类别”，描述用哪个供应者（provisioner）、什么参数、什么绑定模式。PVC 指定 StorageClass 后，系统可以**动态创建**对应的 PV。
- **CSI（Container Storage Interface）**：存储插件标准接口，云厂商和存储厂商通过 CSI 驱动接入 Kubernetes。

**绑定流程**：PVC 创建后，如果有匹配的 PV（静态供应）或 StorageClass 能动态创建 PV，就绑定成一对一的组合；Pod 的卷引用 PVC，调度器会把“PV 所在拓扑”纳入调度考虑。若 StorageClass 的 `volumeBindingMode` 是 `WaitForFirstConsumer`，PVC 会等第一个使用它的 Pod 调度时才绑定并创建存储，所以在 Pod 调度前看到 PVC 是 Pending 可能完全正常。

**访问模式**：

| 模式 | 含义 | 说明 |
| --- | --- | --- |
| `ReadWriteOnce`（RWO） | 单节点读写 | 可以被同一节点上的多个 Pod 挂载；不是“单 Pod” |
| `ReadOnlyMany`（ROX） | 多节点只读 | 适合共享只读数据 |
| `ReadWriteMany`（RWX） | 多节点读写 | 依赖 NFS、CephFS 等共享存储；块存储通常不支持 |
| `ReadWriteOncePod`（RWOP） | 单 Pod 读写 | 更严格的独占，需要 CSI 驱动支持 |

选型建议：临时缓存用 `emptyDir`；配置文件用 ConfigMap/Secret 卷；单个有状态应用（数据库、消息队列单机版）用 StatefulSet + PVC + 合适的 StorageClass；多个 Pod 需要读写同一批文件时，先确认存储后端支持 RWX，否则就改造成对象存储或由单个 Pod 负责读写。**Kubernetes 的 PVC 只是把存储挂进来，不负责数据备份、复制和高可用**，这些仍然要做。

## 六、使用概念（下）：网络、权限、资源与发布

### 6.1 Service：给一组 Pod 一个固定入口

**是什么**：Pod 会不断生灭、IP 会变，调用方不能记一堆 Pod IP。Service 为一组 Pod 提供一个固定的虚拟 IP（ClusterIP）和 DNS 名字，并在后端 Pod 集合变化时自动更新转发规则。

**四种 Service 类型 + 无头模式**：

| 类型 | 可访问范围 | 典型用途 | 关键点 |
| --- | --- | --- | --- |
| **ClusterIP**（默认） | 仅集群内 | 内部微服务互调 | 分配一个虚拟 IP，DNS 解析到它 |
| **NodePort** | 集群外通过 `<任一节点IP>:<nodePort>` | 本地测试、自建负载均衡后面 | 端口默认从 30000–32767 分配；不推荐直接暴露公网 |
| **LoadBalancer** | 集群外，经云负载均衡器 | 生产环境公网入口 | 通常云厂商控制器自动创建 LB；本地集群可能配合 MetalLB；每个 Service 一个 LB 可能产生费用 |
| **ExternalName** | 集群内 | 把集群内名字 CNAME 到外部域名 | 不做代理和负载均衡，只是 DNS 别名 |
| **Headless**（`clusterIP: None`） | 集群内 | StatefulSet、客户端自己做服务发现 | 不分配 VIP，DNS 直接返回后端 Pod IP 列表 |

Service 的几个端口别搞混：

- `port`：Service 自己暴露的端口（ClusterIP:port）。
- `targetPort`：后端容器上的端口，可以写数字，也可以写容器端口名（如 `http`）。
- `nodePort`：NodePort / LoadBalancer 类型在每台节点上开的端口，不写就自动分配。

Service 通过 `selector` 选 Pod，但**默认还要求 Pod 处于 Ready 状态**才会进入后端列表（`publishNotReadyAddresses: true` 例外）。所以“Service 访问不通”时，先确认三件事：标签选没选中 Pod、Pod 是否 Ready、`targetPort` 是否对得上容器实际监听的端口。用 `kubectl -n k8s-demo get endpointslice -l kubernetes.io/service-name=web -o wide` 可以直接看到后端 IP 和端口。

### 6.2 Ingress 与 Gateway API：七层入口

Service 是四层（TCP/UDP）负载均衡，它不理解域名和路径。要让 `https://example.com/api` 去 `api` 服务、`https://example.com/web` 去 `web` 服务，并处理 TLS 证书，需要七层入口。

**Ingress** 是经典的七层入口 API：用 `spec.rules` 写 host 和 path 到 Service 的路由，用 `spec.tls` 配证书。但 **Ingress 只是一个声明对象，必须集群里装了 Ingress Controller（如 Traefik、HAProxy、Kong、云厂商的入口控制器）才会生效**；没有控制器，写再多 Ingress 也没用。另外，Ingress API 功能相对简单，很多扩展能力靠各家控制器自己的注解实现，可移植性差。

> **重要变化**：Kubernetes SIG Network 和安全响应委员会已宣布 **Ingress NGINX 于 2026 年 3 月退役**，之后不再发布版本、错误修复和安全补丁。如果你的集群还在用 ingress-nginx，可以用 `kubectl get pods -A --selector app.kubernetes.io/name=ingress-nginx` 检查，并尽快规划迁移到 Gateway API 或其他仍在维护的 Ingress 控制器。已有部署会继续运行，但继续使用 ingress-nginx 不再获得安全更新。

**Gateway API** 是更现代的入口方案，把入口拆成清晰的几层：

| 资源 | 谁通常负责 | 作用 |
| --- | --- | --- |
| `GatewayClass` | 基础设施提供方 / 平台团队 | 声明由哪个实现（如 Envoy Gateway、Cilium、云 LB 控制器）提供网关能力 |
| `Gateway` | 平台 / 运维团队 | 定义监听端口、协议、TLS 证书和允许接管的路由 |
| `HTTPRoute`（及 GRPCRoute、TCPRoute 等） | 应用团队 | 定义域名、路径、请求头匹配和后端 Service 权重 |

对比一下：

| 维度 | Ingress | Gateway API |
| --- | --- | --- |
| 定位 | 经典七层入口，稳定但扩展靠注解 | 下一代入口 API，表达能力和扩展性更强 |
| 路由能力 | host/path 为主 | host/path/header/query 匹配、流量权重、重定向、重写、gRPC 等 |
| 角色分工 | 较弱，路由和网关配置常混在一起 | 基础设施、集群运维、应用团队职责清晰 |
| 协议 | 主要 HTTP/HTTPS | 同时覆盖 HTTP、gRPC、TCP、UDP、TLS 等 |
| 建议 | 存量系统继续维护并规划迁移 | 新项目优先评估 Gateway API |

如果只是本地学习或简单测试，不需要一上来就装入口控制器：用 `kubectl port-forward` 或 NodePort 就能把服务访问到，先把 Service、Deployment、探针弄明白。

### 6.3 NetworkPolicy 与 DNS

**NetworkPolicy（网络策略）** 用来控制“哪些 Pod 可以访问哪些 Pod”。默认情况下，Kubernetes 网络是**全通**的：任何 Pod 都能访问任何 Pod。NetworkPolicy 采用白名单模型：

- 用 `podSelector` 选中一组 Pod，表示“这些 Pod 受本策略保护/约束”。
- `ingress` 规则定义允许谁进来，`egress` 规则定义允许谁出去，`from`/`to` 可以用 Pod 选择器、命名空间选择器、IP 段。
- 一旦某个 Pod 在某个方向上被至少一条策略选中，**只有策略明确允许的流量才放行**；多条策略之间是并集（OR）关系。
- 想实现“默认全拒”，就用一个空的 `podSelector: {}` 选中命名空间里所有 Pod，在 `policyTypes` 里写明要限制的方向（`Ingress` 和/或 `Egress`），并且不写允许规则；再按需补充放行 DNS、放行特定调用方的策略。

两个大坑：

1. **NetworkPolicy 需要 CNI 插件支持才会生效**。有些本地或轻量集群的默认 CNI 不执行 NetworkPolicy，写了策略也没用；生产用之前先确认 CNI 文档。Calico、Cilium、Antrea 等支持得比较好。
2. **默认拒绝 egress 后记得放行 DNS**。Pod 解析服务名要访问 CoreDNS 的 53 端口（UDP/TCP）；如果 egress 全拒而没放行 DNS，表现就是所有域名解析超时，看起来像“网络全挂了”。

**DNS 规则**记住两个名字就够了：

- Service 的完整域名：`<service>.<namespace>.svc.cluster.local`，比如 `web.k8s-demo.svc.cluster.local`。
- Pod 的 `/etc/resolv.conf` 里通常配置了搜索域 `<namespace>.svc.cluster.local`、`svc.cluster.local`、`cluster.local` 和 `ndots:5`，所以在同一个命名空间里直接写短名 `web` 就能解析；跨命名空间要写 `web.other-namespace` 或完整域名。

无头 Service 的 DNS 会返回所有就绪 Pod 的 IP 列表（或 A/AAAA 记录），StatefulSet 的每个 Pod 还会有 `<pod-name>.<service>.<namespace>.svc.cluster.local` 这样的稳定名字，供集群内部互相发现。

### 6.4 Namespace、ServiceAccount 与 RBAC

**Namespace（命名空间）** 用来把集群切分成逻辑上的“小集群”，常见用途是隔离环境（dev/test/prod）、团队或项目，并配合 ResourceQuota 限制资源用量、配合 RBAC 限制权限。默认有 `default`、`kube-system`、`kube-public`、`kube-node-lease` 等；**不要把自己的业务放进 `kube-system`**。

注意区分作用域：Pod、Service、Deployment、ConfigMap、Secret、PVC 是命名空间级的；Node、PV、StorageClass、Namespace 本身、ClusterRole、ClusterRoleBinding 是集群级的。

**ServiceAccount（服务账号）** 是 Pod 调用 Kubernetes API 时使用的身份。每个命名空间有一个 `default` ServiceAccount；如果 Pod 没指定，默认挂载它的令牌。**绝大多数业务 Pod 不需要访问 API Server**，所以常见的安全加固是设置 `automountServiceAccountToken: false`（第七节的示例就这么做），需要访问时再创建专用 ServiceAccount 并只授予最小权限。

**RBAC（基于角色的访问控制）** 决定“谁可以对哪些资源做哪些动作”。四个核心对象：

| 对象 | 作用域 | 作用 |
| --- | --- | --- |
| `Role` | 命名空间 | 定义一组权限规则，如“可以读本命名空间的 Pod 和日志” |
| `ClusterRole` | 集群 | 定义集群级权限，或作为可复用的权限模板 |
| `RoleBinding` | 命名空间 | 把 Role 或 ClusterRole 绑定给用户/组/ServiceAccount，在**该命名空间内**生效 |
| `ClusterRoleBinding` | 集群 | 把 ClusterRole 绑定给主体，在整个集群范围生效 |

权限规则由 `apiGroups`、`resources`、`verbs` 组成，常见动词有 `get`、`list`、`watch`、`create`、`update`、`patch`、`delete`。人类用户（运维、开发）通常由外部身份系统（OIDC、云 IAM、SSO）认证，再映射到 RBAC 的用户或组；**不要给应用或 CI 配 `cluster-admin`**，这是最常见的安全事故来源之一。审计时可以用 `kubectl auth can-i --list --as=system:serviceaccount:<ns>:<sa>` 检查某个身份到底能做什么。

**Pod 安全**则是另一层：通过 Pod Security Admission 给命名空间打 `pod-security.kubernetes.io/enforce` 等标签，并在 `privileged`、`baseline`、`restricted` 三档中选择执行（或仅审计、仅告警）的级别；同时在 Pod/容器上写 `securityContext`，比如非 root 运行、丢弃 Linux 能力、禁止提权、使用默认 seccomp。第七节的清单按 `restricted` 档位的关键要求编写（非 root、丢弃全部能力、禁止提权、默认 seccomp），生产可以在此基础上继续收紧，比如只读根文件系统、更细的 NetworkPolicy。

### 6.5 资源、探针与扩缩容

**requests 与 limits**：

| 字段 | 作用 | CPU | 内存 |
| --- | --- | --- | --- |
| `requests` | 调度依据 + 运行时保底 | 调度器按它预留 CPU | 调度器按它预留内存；也是驱逐时的参考 |
| `limits` | 运行时上限 | 超过会被 CFS 限流（变慢，不会被杀） | 超过会被内核 OOMKill（容器退出，退出码 137） |

一个常见误区是“不写 requests 也没事”。不写的话调度器按 0 处理，节点会被超卖，最后大家一起被限流或 OOM。生产上建议：**每个容器都写 requests 和 limits，先从合理的 requests 开始，压测后再调整**；内存 limit 设得太贴近实际峰值容易 OOM，设得太高又降低装箱率。`50m` 表示千分之一核的 50 倍，即 0.05 核。

**QoS（服务质量）等级**由 requests/limits 自动推导：

| QoS 等级 | 条件 | 资源紧张时的驱逐顺序 |
| --- | --- | --- |
| **Guaranteed** | 所有容器都设置了 CPU 和内存的 requests 且等于 limits | 最后被驱逐 |
| **Burstable** | 至少一个容器设置了 requests 或 limits，但不满足 Guaranteed | 中间 |
| **BestEffort** | 所有容器都没有设置 requests 和 limits | 最先被驱逐 |

第七节示例设置 `cpu: 50m/200m`、`memory: 64Mi/128Mi`，属于 **Burstable**，适合教学和小型无状态服务。

**三种探针**：

| 探针 | 失败后发生什么 | 成功前 | 典型用法 |
| --- | --- | --- | --- |
| **readinessProbe** | Pod 标记未就绪，从 Service 后端摘除，不重启容器 | — | 判断应用能否接流量；启动慢、依赖初始化时特别有用 |
| **livenessProbe** | kubelet 重启容器 | — | 检测进程卡死；只检查自己进程是否还能工作，不要查数据库等外部依赖 |
| **startupProbe** | 容器启动失败达到阈值后重启容器 | 在它成功前，liveness 和 readiness 不执行 | 启动时间很长的应用，避免被 liveness 误杀 |

探针支持 `httpGet`、`tcpSocket`、`exec`（以及 `grpc`）。常用旋钮：`initialDelaySeconds`、`periodSeconds`、`timeoutSeconds`、`failureThreshold`、`successThreshold`。**不要把 liveness 探针做成“依赖检查”**：数据库抖动时，所有 Pod 的 liveness 一起失败，会被成批重启，反而放大故障。依赖不健康应该让 readiness 失败（暂时不接流量），而不是让容器去死。

**扩缩容三件套**：

| 组件 | 管什么 | 依据 | 备注 |
| --- | --- | --- | --- |
| **HPA**（HorizontalPodAutoscaler） | 增减 Pod 副本数 | CPU/内存利用率或自定义指标（需 metrics-server / 指标适配器） | 只能作用于有 scale 子资源的对象（Deployment、StatefulSet 等）；不会增加节点；扩容需要时间，不擅长秒级尖峰 |
| **VPA**（VerticalPodAutoscaler） | 调整 Pod 的 requests/limits | 历史资源使用 | 很多模式需要重建 Pod 才能生效；和 HPA 同时基于 CPU 调容易打架，通常不同时开 |
| **Cluster Autoscaler / Karpenter** | 增减节点 | 是否有 Pod 因资源不足无法调度、节点是否空闲 | 解决“Pod 有了但机器不够”的问题，和 HPA 是上下游关系 |

### 6.6 发布策略与中断保护

| 策略 | 怎么工作 | 优点 | 代价 | K8s 原生支持？ |
| --- | --- | --- | --- | --- |
| **RollingUpdate** | 逐步用新 Pod 替换旧 Pod | 资源省、无需额外工具、可回滚 | 新旧版本会同时在线；不兼容变更要小心 | Deployment 原生 |
| **Recreate** | 先删除全部旧 Pod，再创建新 Pod | 不会出现新旧混跑 | 有停机时间 | Deployment 原生（`strategy.type: Recreate`） |
| **Blue-Green（蓝绿）** | 新旧两套环境同时存在，验证后把流量整体切到新环境 | 切换和回滚快，验证充分 | 需要两倍资源，数据库等共享组件要兼容 | 需两个 Deployment + Service 标签切换或入口层控制 |
| **Canary（金丝雀）** | 先让一小部分流量进新版本，逐步扩大比例 | 风险最小，可结合指标自动判断 | 需要流量切分和观测能力 | 可用两个 Deployment 按副本比例 + Gateway API 权重、服务网格或 Argo Rollouts / Flagger |

**PodDisruptionBudget（PDB）** 用来限制**自愿中断**（比如 `kubectl drain` 维护节点、集群缩容）时同时被驱逐的 Pod 数量，常用 `minAvailable` 或 `maxUnavailable`。例如 4 个副本设 `minAvailable: 3`，drain 节点时最多只能驱逐 1 个。注意 PDB **不能阻止节点宕机、OOM 或直接 `kubectl delete pod`**；如果副本只有 1 个还设 `minAvailable: 1`，drain 会被永久卡住。

高可用的最后一块拼图是**分散**：用 `topologySpreadConstraints`（按节点或可用区打散）或 Pod 反亲和，让副本别全落在同一台机器或同一个可用区。单节点 kind 集群里副本数设 2 只是教学，不是高可用。

## 七、实战：部署一个完整可访问的 Web 应用

这一节给出一个从零到可访问、可扩缩、可更新、可回滚的完整流程。示例用非特权的 nginx 镜像提供静态页面，页面内容来自 ConfigMap，并在 Deployment 上配置了就绪/存活探针、资源 requests/limits、滚动更新策略和非 root 安全上下文。

### 7.1 准备集群

需要三样前提：**一个能用的 Kubernetes 集群**、**kubectl**、以及对应的 kubeconfig。本地学习推荐 kind（需要本机已安装 Docker 和 kind）；也可以用 minikube、k3s 或 Docker Desktop 自带的 Kubernetes。下面的命令以 kind 为例，已经有集群的读者可以跳过创建集群的部分。

```bash
# 确认 Docker 正在运行，并查看 kubectl 客户端版本
docker info >/dev/null && kubectl version --client
# 用 kind 创建一个名为 k8s-demo 的本地集群（首次会拉取节点镜像，可能较慢）
kind create cluster --name k8s-demo
# 确认当前上下文指向刚创建的集群
kubectl config current-context
# 查看节点，确认集群可用（单节点是正常的，kind 默认只有一个控制面节点）
kubectl get nodes
```

集群拉取镜像需要能访问 Docker Hub（或已配置镜像加速/私有仓库）。如果 `kubectl get nodes` 显示 NotReady，先检查 kind 集群的容器和 CNI 是否正常，不要急着往下走。示例里的 `nginxinc/nginx-unprivileged` 仅用于演示非 root 运行的静态页，生产请换成仍在维护的镜像版本并固定 digest。

### 7.2 完整清单 `hello-k8s.yaml`

把下面的内容保存为 `hello-k8s.yaml`。同一文件里用 `---` 分隔四个对象：Namespace、ConfigMap、Deployment、Service，每个非空行都配了注释，说明它为什么存在。所有命名空间级对象都显式写了 `namespace: k8s-demo`，因此不依赖你当前的 `kubectl` 默认命名空间。

```yaml
# 文档 1：Namespace，给整套示例圈出一块独立空间
apiVersion: v1                                      # 核心 API 组，固定为 v1
kind: Namespace                                     # 资源类型：命名空间
metadata:                                           # 元数据块开始
  name: k8s-demo                                    # 命名空间名字，后面的对象都放在这里
---                                                 # YAML 文档分隔符：下面开始文档 2
# 文档 2：ConfigMap，存一段静态 HTML，供容器挂载成网页文件
apiVersion: v1                                      # 核心 API 组
kind: ConfigMap                                     # 资源类型：ConfigMap
metadata:                                           # 元数据块开始
  name: web-html                                    # ConfigMap 名字，Deployment 会按这个名字引用
  namespace: k8s-demo                               # 放进上面创建的命名空间
data:                                               # 配置数据：键 → 值
  index.html: "<h1>Hello from Kubernetes!</h1><p>这个页面由 ConfigMap 挂载进容器。</p>"  # 键名是文件名，值是文件内容
---                                                 # YAML 文档分隔符：下面开始文档 3
# 文档 3：Deployment，声明“我要 2 个 web Pod，并支持滚动更新”
apiVersion: apps/v1                                 # Deployment 属于 apps API 组，版本 v1
kind: Deployment                                    # 资源类型：无状态应用部署
metadata:                                           # 元数据块开始
  name: web                                         # Deployment 名字
  namespace: k8s-demo                               # 放进命名空间
  labels:                                           # 给 Deployment 自己打的标签（方便查询和分类）
    app.kubernetes.io/name: web                     # 推荐标签名：应用名 = web
spec:                                               # 期望状态开始
  replicas: 2                                       # 希望始终有 2 个 Pod 副本
  revisionHistoryLimit: 3                           # 保留最近 3 个旧 ReplicaSet，便于回滚
  progressDeadlineSeconds: 300                      # 300 秒内没有进展就判定滚动更新失败
  strategy:                                         # 更新策略
    type: RollingUpdate                             # 滚动更新：先起新 Pod，再停旧 Pod
    rollingUpdate:                                  # 滚动更新的细粒度控制
      maxUnavailable: 0                             # 更新期间最多允许 0 个可用副本缺失
      maxSurge: 1                                   # 最多允许临时多出 1 个 Pod（总数可到 3）
  selector:                                         # 选择器：Deployment 认领哪些 Pod
    matchLabels:                                    # 按标签匹配
      app.kubernetes.io/name: web                   # 只认领带这个标签的 Pod
  template:                                         # Pod 模板：下面每改一次，就会触发一次滚动更新
    metadata:                                       # Pod 的元数据
      labels:                                       # Pod 的标签
        app.kubernetes.io/name: web                 # 必须匹配上面的 selector，否则 API 会拒绝
    spec:                                           # Pod 的期望状态开始
      automountServiceAccountToken: false           # 不自动挂载 ServiceAccount 令牌，最小权限
      securityContext:                              # Pod 级安全上下文
        runAsNonRoot: true                          # 强制要求容器以非 root 用户运行
        seccompProfile:                             # seccomp 系统调用过滤配置
          type: RuntimeDefault                      # 使用容器运行时默认的过滤白名单
      containers:                                   # 容器列表开始
        - name: web                                 # 容器名，在同级容器中必须唯一
          image: nginxinc/nginx-unprivileged:1.28-alpine  # 明确版本号，避免 latest 带来的不确定性
          imagePullPolicy: IfNotPresent             # 本地没有该镜像时才去拉取
          ports:                                    # 容器端口声明（仅作信息展示与命名引用）
            - name: http                            # 端口命名，Service 的 targetPort 可以按名字引用
              containerPort: 8080                   # 非特权 nginx 镜像默认监听 8080
              protocol: TCP                         # 传输层协议：TCP
          resources:                                # CPU / 内存的请求与上限
            requests:                               # requests：调度依据，也是“保底资源”
              cpu: 50m                              # 50m = 0.05 核
              memory: 64Mi                          # 64 MiB 内存
            limits:                                 # limits：运行时上限
              cpu: 200m                             # 最多使用 0.2 核，超出会被限流
              memory: 128Mi                         # 最多 128 MiB，超出会被 OOMKill
          readinessProbe:                           # 就绪探针：决定是否能接收 Service 流量
            httpGet:                                # 通过 HTTP GET 检查
              path: /                               # 请求根路径
              port: http                            # 端口引用上面命名的 http（8080）
            periodSeconds: 5                        # 每 5 秒检查一次
            failureThreshold: 3                     # 连续失败 3 次就标记为未就绪
          livenessProbe:                            # 存活探针：失败会重启容器
            httpGet:                                # 通过 HTTP GET 检查
              path: /                               # 请求根路径
              port: http                            # 端口引用 http（8080）
            periodSeconds: 10                       # 每 10 秒检查一次
            failureThreshold: 3                     # 连续失败 3 次就重启容器
          securityContext:                          # 容器级安全上下文
            allowPrivilegeEscalation: false         # 禁止通过 setuid 等方式提权
            capabilities:                           # Linux capabilities 配置
              drop: ["ALL"]                         # 丢弃全部能力，需要时再按最小集合添加
          volumeMounts:                             # 容器内挂载点列表
            - name: html                            # 引用下面定义的名为 html 的卷
              mountPath: /usr/share/nginx/html      # 覆盖 nginx 默认网页目录
              readOnly: true                        # 容器内只读挂载，防止进程篡改配置
      volumes:                                      # Pod 的卷定义列表
        - name: html                                # 卷名，与 volumeMounts 对应
          configMap:                                # 卷来源是 ConfigMap
            name: web-html                          # 引用文档 2 创建的 web-html
---                                                 # YAML 文档分隔符：下面开始文档 4
# 文档 4：Service，给 2 个 web Pod 一个稳定的虚拟 IP 和 DNS 名字
apiVersion: v1                                      # 核心 API 组
kind: Service                                       # 资源类型：服务
metadata:                                           # 元数据块开始
  name: web                                         # Service 名字，集群内 DNS 为 web.k8s-demo.svc.cluster.local
  namespace: k8s-demo                               # 放进命名空间
  labels:                                           # 给 Service 自己打的标签
    app.kubernetes.io/name: web                     # 应用名 = web
spec:                                               # 期望状态开始
  type: ClusterIP                                   # 仅集群内可访问的虚拟 IP（默认类型）
  selector:                                         # 选择器：哪些 Pod 算这个 Service 的后端
    app.kubernetes.io/name: web                     # 选中带这个标签且已就绪的 Pod
  ports:                                            # 端口映射列表
    - name: http                                    # 端口名
      protocol: TCP                                 # 传输层协议：TCP
      port: 80                                      # Service 对外暴露的端口
      targetPort: http                              # 转发到容器上名为 http 的端口（8080）
```

这份清单里有几处刻意为之的设计，值得对照前面的概念理解：

- **Deployment 的 `selector.matchLabels` 和 Pod 模板的 `labels` 必须一致**，这是 apiserver 强校验的；Service 的 `selector` 也按同一个标签找后端，三处标签保持一致，流量链路才通。
- **`containerPort` 和 Service 的 `targetPort` 用命名端口 `http` 关联**，以后改容器端口只需要改一处。
- **探针检查 `/` 而不是业务接口**，对静态页足够；换成真实应用时，readiness 应检查“能否正常处理请求”，liveness 只检查进程自身是否卡死。
- **`requests` 和 `limits` 都设了**，QoS 是 Burstable；不设限在共享集群里很容易影响别人或被驱逐。
- **非 root + 丢弃能力 + 禁止提权 + seccomp**，是最基本的容器安全基线；`automountServiceAccountToken: false` 则让这个不需要访问 API 的 Pod 少一份凭证。
- **ConfigMap 以卷的方式挂载到 nginx 默认网页目录**，没有用 `subPath`，所以后续修改 ConfigMap 时，kubelet 会把新内容同步进容器（有延迟）。

### 7.3 应用、观察与访问

```bash
# 应用清单：kubectl 会按 YAML 文档顺序创建 Namespace、ConfigMap、Deployment、Service
kubectl apply -f hello-k8s.yaml
# 给命名空间一个标签，方便用 -l 筛选（可选）
kubectl label namespace k8s-demo app.kubernetes.io/part-of=k8s-demo --overwrite
# 查看 Pod 是否 Running、是否 Ready、落在哪个节点、Pod IP 是多少（刚创建时可能还在 ContainerCreating）
kubectl -n k8s-demo get pods -o wide
# 等待 Deployment 的两个副本都可用，最多等 120 秒；这比 apply 成功更能说明部署完成
kubectl -n k8s-demo rollout status deployment/web --timeout=120s
# 两个副本就绪后再看 Service 和 EndpointSlice，此时应能看到两个后端地址和端口
kubectl -n k8s-demo get service,endpointslice -o wide
# 查看 Deployment 的详细状态与 Events（Events 会告诉你调度、拉镜像、探针是否正常）
kubectl -n k8s-demo describe deployment web
# 开启端口转发：本机 8080 → Service web 的 80（这个命令会阻塞，保持终端开着）
kubectl -n k8s-demo port-forward service/web 8080:80
```

保持 `port-forward` 所在的终端开着，另开一个终端：

```bash
# 访问本地 8080，应看到 ConfigMap 中的“Hello from Kubernetes!”页面
curl -sS http://127.0.0.1:8080/
# 只取 HTTP 状态码，正常应为 200
curl -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8080/
```

看到页面后按 `Ctrl+C` 结束 `port-forward`。再验证一次**集群内的 Service DNS 和转发**（`port-forward` 走的是 API 隧道，不验证 Service 规则）：

```bash
# 在集群内临时启动一个 curl Pod，通过 Service 的完整 DNS 名访问，--rm 表示结束后删除
# --command 让镜像的 curl 作为命令执行，避免把镜像自带入口点再重复一次
kubectl -n k8s-demo run curl-test --rm -i --restart=Never \
  --image=curlimages/curl:8.12.1 --command -- \
  curl -sS http://web.k8s-demo.svc.cluster.local/
# 再看 Pod 列表，应该只剩两个 web Pod（curl-test 已被自动删除）
kubectl -n k8s-demo get pods
```

如果这一步超时或解析失败，说明问题在 Service/DNS 链路而不是页面内容：先看 `kubectl -n k8s-demo get endpointslice` 是否有两个就绪后端，再检查 Service 的 selector、端口以及 CoreDNS 是否正常。

### 7.4 扩缩容、滚动更新、回滚与更新配置

```bash
# 1) 把副本数从 2 扩到 4：控制器会再创建 2 个 Pod
kubectl -n k8s-demo scale deployment/web --replicas=4
# 等待扩容完成，并查看新 Pod 落在哪台节点
kubectl -n k8s-demo rollout status deployment/web --timeout=120s
kubectl -n k8s-demo get pods -l app.kubernetes.io/name=web -o wide
# 2) 更新镜像到 1.29-alpine，触发滚动更新（当前 4 个副本，maxUnavailable=0、maxSurge=1，期间总数会临时到 5 个）
kubectl -n k8s-demo set image deployment/web web=nginxinc/nginx-unprivileged:1.29-alpine
# 观察滚动过程：可以另开终端反复执行这条命令，直到输出 successfully rolled out
kubectl -n k8s-demo rollout status deployment/web --timeout=180s
# 查看发布历史和 ReplicaSet（应该能看到新旧两个 RS，旧的副本数为 0）
kubectl -n k8s-demo rollout history deployment/web
kubectl -n k8s-demo get replicaset -l app.kubernetes.io/name=web
# 3) 回滚到上一个 revision：会生成一个新的 revision，而不是把历史回退
kubectl -n k8s-demo rollout undo deployment/web
kubectl -n k8s-demo rollout status deployment/web --timeout=180s
# 4) 只改 ConfigMap 里的页面内容：kubelet 稍后会把新文件同步进已运行的容器（有延迟）
kubectl -n k8s-demo patch configmap web-html --type merge -p '{"data":{"index.html":"<h1>ConfigMap 已更新</h1><p>等待 kubelet 同步挂载卷后刷新即可看到。</p>"}}'
# 如果不想等，或者配置是通过环境变量注入的，就主动触发一次滚动重启（也会生成新 revision）
kubectl -n k8s-demo rollout restart deployment/web
kubectl -n k8s-demo rollout status deployment/web --timeout=180s
# 5) 查看 Deployment 的 Events，确认扩缩容、滚动、回滚过程中有没有异常
kubectl -n k8s-demo describe deployment web
```

做滚动更新时，建议同时开三个终端观察，比只看最终结果直观得多：

```bash
# 终端 1：实时看 Pod 变化（旧 Pod Terminating、新 Pod ContainerCreating → Running）
kubectl -n k8s-demo get pods -l app.kubernetes.io/name=web -w
# 终端 2：观察 EndpointSlice 中后端 IP 的增减
kubectl -n k8s-demo get endpointslice -l kubernetes.io/service-name=web -w
# 终端 3：循环访问集群内 Service，观察更新期间是否出现 5xx 或连接失败
kubectl -n k8s-demo run curl-loop --rm -i --restart=Never --image=curlimages/curl:8.12.1 --command -- \
  sh -c 'while true; do curl -sS -o /dev/null -w "%{http_code} %{time_total}s\n" http://web.k8s-demo.svc.cluster.local/ || true; sleep 0.5; done'
```

第三个终端里的 `curl-loop` Pod 会一直运行，按 `Ctrl+C` 后如果它还在，执行 `kubectl -n k8s-demo delete pod curl-loop` 清理。这个观察方法很实用：如果滚动更新期间状态码一直是 200，说明探针、EndpointSlice 摘除和优雅终止配合得不错；如果出现连接拒绝或 5xx，就要回头检查 readinessProbe、`terminationGracePeriodSeconds` 和应用的 SIGTERM 处理。

### 7.5 清理

```bash
# 删除整个命名空间：里面的 Deployment、Service、ConfigMap、Pod 会被级联回收（异步，可能需要几秒）
kubectl delete namespace k8s-demo
# 如果这个集群是专门为练习用 kind 创建的，直接删掉整个集群
kind delete cluster --name k8s-demo
```

> 生产环境不要随手 `kubectl delete namespace`：它会删掉命名空间里几乎所有资源，而且默认不会删除 PV、外部负载均衡器和一些集群级对象，清理和计费要单独确认。

## 八、常见坑与排障速查

### 8.1 常见状态与原因

| 看到的症状 | 常见原因 | 先看什么 |
| --- | --- | --- |
| `Pending` | 没有节点满足调度条件（requests 太大、污点不匹配、亲和性/拓扑限制、PVC 没绑上） | `kubectl describe pod` 末尾的 Events，找 `FailedScheduling` 和具体原因 |
| `ContainerCreating` 停留很久 | 拉镜像慢、CNI 分配 IP 慢、挂卷慢 | `describe pod` 的 Events；节点上 CNI/CSI 插件 Pod 是否正常 |
| `ImagePullBackOff` / `ErrImagePull` | 镜像名或 tag 写错、私有仓库没配凭证、网络不通 | 事件里的具体错误；`imagePullSecrets`、镜像仓库可达性 |
| `CrashLoopBackOff` | 启动命令错、配置/环境变量缺失、权限不足、依赖连不上、liveness 探针把正常启动误杀 | `kubectl logs <pod> --previous`、`describe pod`、检查探针参数和退出码 |
| `OOMKilled`（退出码 137） | 内存使用超过 limits | `describe pod` 的 Last State；提高 memory limit 或修内存泄漏，同时检查 requests |
| `Running` 但 `READY 0/1` | readinessProbe 失败，或容器尚未通过就绪检查 | `describe pod` 里的 `Readiness probe failed`；手动 `exec` 进去访问探针路径 |
| `Completed` | 对 Job/CronJob 正常；带 `restartPolicy: Never` / `OnFailure` 的 Pod 成功退出后也会这样 | 如果这个 Pod 本该长期运行，说明主进程自己退出了，查日志和启动命令 |
| `Evicted` | 节点磁盘、内存、PID 压力大，kubelet 驱逐 Pod | `describe pod` 的 Message；`describe node` 的 Conditions 和资源分配 |
| `Terminating` 卡住 | 应用不响应 SIGTERM、宽限期很长、finalizer 未处理、卷卸载卡住 | `get pod -o yaml` 看 `finalizers`、`terminationGracePeriodSeconds`；看 Events 和 kubelet 日志 |
| `Unknown` | 节点失联，kubelet 长时间没有上报状态 | `kubectl get nodes`、`describe node`、检查节点网络和 kubelet |
| Service 访问超时/拒绝 | selector 不匹配、Pod 未 Ready、`targetPort` 写错、NetworkPolicy 拦截、DNS 问题 | `get service,endpointslice`、`describe service`、`get pods --show-labels` |
| `403 Forbidden` / `Unauthorized` | kubeconfig 过期、RBAC 没权限、ServiceAccount 权限不足 | 报错原文；`kubectl auth can-i`；`kubectl config current-context` |
| PVC 一直 `Pending` | 没有默认 StorageClass、没有匹配的 PV、`WaitForFirstConsumer` 等待 Pod 调度、容量/访问模式不满足 | `describe pvc` 的 Events；`kubectl get storageclass` |
| 滚动更新卡住 | 新 Pod 起不来或一直不 Ready；资源配额不够；`maxUnavailable` 太严导致没有余量 | `rollout status`、`describe deployment`、`get rs`、`get pods` |

### 8.2 排障顺序与常用命令

排障的基本顺序是：**先看对象状态 → 再看 Events → 再看日志 → 再进容器/网络验证 → 最后看节点和插件**。大部分问题在前两步的 Events 里就有答案。

```bash
# 把 <pod-name> 换成实际 Pod 名；-n 指定命名空间
# 1) 看 Pod 概览：状态、Ready、重启次数、所在节点、Pod IP
kubectl -n k8s-demo get pods -o wide
# 2) 看 Pod 的详细信息和 Events（调度失败、拉镜像失败、探针失败的原因都在这里）
kubectl -n k8s-demo describe pod <pod-name>
# 3) 看当前日志；CrashLoopBackOff 时用 --previous 看上一次崩溃的日志
kubectl -n k8s-demo logs <pod-name>
kubectl -n k8s-demo logs <pod-name> --previous
# 4) 进入容器排查 DNS/网络/文件（镜像里需要有 sh 或 bash）
kubectl -n k8s-demo exec -it <pod-name> -- sh
# 5) 检查 Service 后端：Endpoints/EndpointSlice 为空通常是标签不匹配或 Pod 未就绪
kubectl -n k8s-demo get endpointslice -l kubernetes.io/service-name=web -o wide
kubectl -n k8s-demo describe service web
# 6) 看 Deployment 的滚动状态、详情和历史
kubectl -n k8s-demo rollout status deployment/web
kubectl -n k8s-demo describe deployment web
kubectl -n k8s-demo rollout history deployment/web
# 7) 查看命名空间内最近的事件，按时间排序
kubectl -n k8s-demo get events --sort-by=.lastTimestamp
# 8) 节点层面：NotReady、磁盘/内存压力、污点、已分配资源
kubectl describe node <node-name>
# 9) 快速列出所有命名空间里非 Running / 非 Succeeded 的 Pod
kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded
```

在容器里排查 DNS 和 Service 时，可以先用 `cat /etc/resolv.conf` 看 nameserver 和 search 域，再 `nslookup web` 或 `getent hosts web.k8s-demo.svc.cluster.local`（取决于镜像里装了哪些工具）；如果镜像太精简，可以临时起一个带工具的 Pod 进行测试，或者用 `kubectl debug` 给问题 Pod 附加一个调试容器（需要集群支持 ephemeral containers）。

### 8.3 生产环境检查清单

**资源与可用性**

- 每个容器都设置 CPU/内存的 requests 和 limits；关键服务避免 BestEffort。
- 无状态服务副本数不少于 2，并用反亲和或拓扑分布跨节点/可用区；单实例有状态服务要接受它不抗节点故障。
- 配置 readiness/liveness/startup 探针；liveness 不检查外部依赖；慢启动应用配 startupProbe。
- 为有副本的服务配置 PDB，且别把 `minAvailable` 设成副本数本身导致 drain 卡死。
- 滚动更新参数按副本数和流量承受能力调整；理解 `maxUnavailable: 0` 需要额外资源余量。

**配置与发布**

- 镜像使用明确版本或 digest，不用 `latest`；来自可信仓库并做漏洞扫描。
- 配置外置到 ConfigMap/Secret，不写死在镜像里；环境变量变更要配合滚动重启。
- 发布走 GitOps/CI 流水线，不靠手工 `kubectl set image`；保留回滚路径并演练。
- 不在 Git 里明文存 Secret；使用集群静态加密、外部密钥管理或 Sealed Secrets / External Secrets。

**安全**

- 容器尽量非 root、丢弃能力、禁止提权、启用 seccomp；只读根文件系统能开则开。
- 不需要访问 API 的 Pod 设置 `automountServiceAccountToken: false`；需要时用最小权限 ServiceAccount。
- 用 RBAC 最小授权，不给人和应用 `cluster-admin`；定期审计权限。
- 用 NetworkPolicy 限制东西向流量，默认拒绝前先放行 DNS；确认 CNI 真正执行策略。
- 命名空间按环境/团队划分，配合 ResourceQuota、LimitRange 和 Pod Security Admission。

**可靠性与可观测性**

- 关键组件有日志、指标、链路追踪和告警；监控不只盯 Pod Running，还要盯业务指标、延迟、错误率和饱和度的黄金指标。
- 集群有 etcd 备份与恢复演练；有状态数据有独立备份和恢复方案，PVC 不等于备份。
- 升级前阅读版本说明（API 弃用、特性门禁、kube-proxy 模式变化），先在测试集群演练；控制面和工作节点分批升级。
- 定期演练节点 drain、可用区故障、滚动更新和回滚，确认 PDB、存储和流量入口真的按预期工作。

## 九、总结与学习路线

回到开头那座自动化工厂：**Kubernetes 不神奇，它只是把运维里反复要做的事——记状态、对账、选机器、补副本、做体检、摘流量、换版本——写成了无数个不知疲倦的控制循环。**

把整篇文章压缩成五句话：

1. **apiserver 是唯一入口，etcd 是唯一总账本**；其他组件都通过 apiserver 的 Watch/读写接口协作。
2. **你写 `spec`，系统补 `status`**；`kubectl apply` 返回只代表订单被收下。
3. **Deployment 管副本与版本，Service 给稳定入口，EndpointSlice 记录就绪后端，kube-proxy/eBPF 负责转发**，四者职责别混。
4. **Pod 是临时工，有状态数据要靠 PVC/StatefulSet，稳定身份要靠 Service/无头 Service**；不要依赖 Pod IP 和本地盘。
5. **自愈和滚动更新不是免费的**：需要正确的探针、requests/limits、优雅终止、副本分散和 PDB 一起配合。

**什么时候该用 Kubernetes**：服务数量多、发布频繁、需要多副本高可用和弹性伸缩、团队能承担平台复杂度，或者公司已经有成熟的 K8s 平台。**什么时候可以先不用**：单机小应用、生命周期很短的项目、团队里没人能维护集群和网络存储。先用简单的方案把业务跑起来，等痛点真实出现再迁移，是更划算的路线。

**学习路线建议**

| 阶段 | 学什么 | 怎么算学会了 |
| --- | --- | --- |
| 1. 容器基础 | 镜像、容器、端口、卷、Dockerfile、多阶段构建、镜像仓库 | 能自己把一个应用打成镜像并在一台机器上跑起来 |
| 2. 核心对象 | Pod、Deployment、Service、ConfigMap、Secret、Namespace | 能独立写出本文的 `hello-k8s.yaml` 并解释每个字段 |
| 3. 稳定性配置 | 探针、requests/limits、QoS、滚动更新、回滚、调度约束 | 能模拟探针失败、资源不足、滚动更新，并从 Events 找到原因 |
| 4. 网络与存储 | Service 类型、DNS、EndpointSlice、Ingress/Gateway API、NetworkPolicy、PV/PVC/StorageClass | 能画出一次请求从外部到 Pod 的完整路径，能排查 Service 不通 |
| 5. 安全与多租户 | RBAC、ServiceAccount、Pod Security、Secret 管理、ResourceQuota | 能给团队配出“只能管自己命名空间”的权限 |
| 6. 工程化 | Kustomize、Helm、GitOps（Argo CD/Flux）、CRD 与 Operator、可观测性 | 能把一套微服务用 GitOps 部署到测试和生产并监控 |

最后推荐一个练习路径：在本地用 kind 建集群，把第七节的示例跑通；然后故意把镜像改成不存在的 tag、把 readiness 路径改成 `/not-found`、把 Service selector 改错、把 memory limit 调到很小，分别观察 Pod 状态和 Events。**排障练出来的直觉，比背概念更接近 Kubernetes 的本质。**

## 附录：术语中英对照表

| 英文 | 中文/简称 | 一句话解释 |
| --- | --- | --- |
| Kubernetes / K8s | Kubernetes / K8s | 容器编排平台 |
| Control Plane | 控制面 | 管理集群的组件集合：apiserver、etcd、scheduler、controller-manager 等 |
| Worker Node | 工作节点 | 真正运行 Pod 的机器 |
| kube-apiserver | API 服务器 | 集群唯一 API 入口，负责认证、鉴权、准入、校验、读写 etcd |
| etcd | etcd | 强一致键值存储，保存集群全部状态 |
| kube-scheduler | 调度器 | 为未绑定 Pod 选择节点并写入绑定结果 |
| kube-controller-manager | 控制器管理器 | 运行 Deployment、ReplicaSet、Node 等控制器的进程 |
| cloud-controller-manager | 云控制器管理器 | 对接云厂商负载均衡、节点、路由等资源的控制器 |
| kubelet | 节点代理 | 节点上的“驻场班长”，让 Pod 在本节点变成现实 |
| kube-proxy | 服务代理 | 维护 Service 虚拟 IP 转发规则的节点组件 |
| CRI | 容器运行时接口 | kubelet 调用容器运行时的标准接口 |
| CNI | 容器网络接口 | 为 Pod 配置网络的标准接口及插件体系 |
| CSI | 容器存储接口 | 把存储系统接入 Kubernetes 的标准接口及插件体系 |
| Pod | Pod | 最小部署单元，一个或多个共享网络和卷的容器 |
| Deployment | 无状态部署 | 管理副本数、滚动更新和回滚的控制器 |
| ReplicaSet | 副本集 | 保证匹配标签的 Pod 数量等于期望值；通常由 Deployment 创建 |
| StatefulSet | 有状态副本集 | 提供稳定序号、稳定网络标识和独立存储的控制器 |
| DaemonSet | 守护进程集 | 在符合条件的每台节点上运行一个 Pod 的控制器 |
| Job / CronJob | 任务 / 定时任务 | 运行到完成的任务；按 cron 周期创建 Job |
| Service | 服务 | 为一组 Pod 提供稳定虚拟 IP/DNS 的抽象 |
| ClusterIP / NodePort / LoadBalancer | 集群 IP / 节点端口 / 负载均衡器 | Service 的三种主要类型；另有 ExternalName 和无头模式 |
| Headless Service | 无头服务 | `clusterIP: None`，DNS 直接返回 Pod IP，常用于 StatefulSet |
| EndpointSlice | 端点切片 | 保存 Service 后端地址和就绪状态的对象，替代已弃用的 Endpoints |
| Ingress | 入口 | 七层 HTTP/HTTPS 路由 API，需要 Ingress Controller 才能生效 |
| Ingress Controller | 入口控制器 | 实现 Ingress 规则的数据面组件 |
| Gateway API | 网关 API | 下一代入口 API：GatewayClass、Gateway、HTTPRoute 等 |
| CoreDNS | CoreDNS | 集群 DNS 插件，解析 Service 和 Pod 域名 |
| ConfigMap / Secret | 配置映射 / 密钥 | 存放普通配置 / 敏感信息的对象，可注入环境变量或挂载为文件 |
| Volume | 卷 | Pod 内可用的存储，生命周期可独立于容器或 Pod |
| PV / PVC | 持久卷 / 持久卷声明 | 集群级实际存储资源 / 命名空间级的存储申请 |
| StorageClass | 存储类 | 描述存储供应者与参数，支持动态创建 PV |
| Namespace | 命名空间 | 对象名字、RBAC、配额的作用域，不是网络隔离 |
| ServiceAccount | 服务账号 | Pod 访问 Kubernetes API 时使用的身份 |
| RBAC | 基于角色的访问控制 | 用 Role/ClusterRole 与 Binding 控制谁能对什么资源做什么 |
| NetworkPolicy | 网络策略 | 控制 Pod 间入站/出站流量的白名单规则，需 CNI 支持 |
| QoS Class | 服务质量等级 | Guaranteed / Burstable / BestEffort，影响资源紧张时的驱逐顺序 |
| readinessProbe / livenessProbe / startupProbe | 就绪 / 存活 / 启动探针 | kubelet 判断容器能否接流量、是否存活、是否启动完成的检查 |
| HPA / VPA | 水平 / 垂直 Pod 自动扩缩 | 自动增减副本数 / 自动调整 requests 与 limits |
| PDB | Pod 干扰预算 | 限制自愿中断时同时被驱逐的 Pod 数量 |
| CRD / Operator | 自定义资源定义 / Operator | 扩展 Kubernetes API，并用控制器管理自定义工作负载 |
| Helm / Kustomize | Helm / Kustomize | 打包和定制 Kubernetes 清单的两种常见工具 |
| GitOps | GitOps | 以 Git 仓库为期望状态来源，由控制器持续同步到集群 |
