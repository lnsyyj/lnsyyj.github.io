---
layout: post
title: Grafana 二进制部署并交给 systemd 托管：从解压目录到开机自启的完整实战
description: 在 Linux 服务器上用官方二进制包部署 Grafana 13.4.0，并编写 grafana.service 交给 systemd 管理：确认可执行文件、准备数据目录、编写 unit、启动验证、日常运维、排障与回滚，每步都有可复制命令和逐行解释。
date: 2026-12-16 00:00:00 +0800
categories: [技术, 监控]
tags: [Grafana, systemd, Linux, 二进制部署, 监控, 运维]
---

Grafana 的安装方式主要有三种：用 `dnf`/`yum` 装官方 RPM 包、用 Docker 跑容器、或者下载官方二进制压缩包解压后直接运行。前两种都自带现成的服务管理方式，第三种**只给你一堆文件**——程序不会自己开机自启，也不会在崩溃后自动重启。

这篇文章讲第三种：把官方二进制包解压到 `/root/yujiang/grafana/grafana-13.4.0`，再写一份 `/etc/systemd/system/grafana.service`，交给 systemd 托管，实现**开机自启、崩溃自动拉起、统一查看日志、一条命令启停**。

文中命令以 root 身份执行为例；如果你用普通用户登录，需要在命令前加 `sudo`（带重定向 `>` 和 heredoc 的命令要用 `sudo tee` 或 `sudo bash -c` 执行）。示例版本为 **Grafana 13.4.0**，如果你的版本号或安装路径不同，把文中对应的路径整体替换掉即可。

> 本文核对日期：2026 年 12 月 16 日。文中默认安装目录为 `/root/yujiang/grafana/grafana-13.4.0`，监听端口为 Grafana 默认的 `3000`。

## 〇、一句话、一张全景图、几个术语

**一句话**：二进制部署就是把 Grafana 的“整套家当”解压到固定目录，再写一份 systemd 的“服务说明书”，让系统管家负责把它拉起来、看住它、记好它的日志。

打个比方：

- **二进制包** = 买回家的一整套电器，插上电就能用，但不会自己接电闸；
- **systemd** = 全天候值班的物业管家：每天开机自动合闸（开机自启）、电器跳闸了自动重新合上（崩溃重启）、还统一登记运行记录（日志）。

```mermaid
flowchart LR
    subgraph CLIENT[访问端]
        BROWSER["浏览器<br/>http://服务器IP:3000"]
    end

    subgraph HOST[Linux 服务器]
        subgraph SD[systemd 服务管家]
            UNIT["grafana.service<br/>开机自启 / 崩溃拉起 / 收集日志"]
        end

        subgraph HOME["安装目录 /root/yujiang/grafana/grafana-13.4.0"]
            BIN["bin/grafana server<br/>前台主进程（监听 TCP 3000）"]
            CONF["conf/<br/>defaults.ini + custom.ini"]
            DATA["data/grafana.db<br/>仪表盘 / 用户 / 数据源"]
            LOG["data/log/grafana.log"]
            PLUG["data/plugins/<br/>第三方插件"]
        end
    end

    subgraph DS[被监控的数据源]
        PROM["Prometheus / VictoriaMetrics<br/>等时序数据库"]
    end

    UNIT -->|"按 ExecStart 启动并持续监护"| BIN
    BIN -->|"启动时读取配置"| CONF
    BIN -->|"读写仪表盘和用户数据"| DATA
    BIN -->|"写运行日志"| LOG
    BIN -->|"启动时加载插件"| PLUG
    BROWSER -->|"HTTP 请求 :3000"| BIN
    BIN -->|"查询指标"| PROM
    PROM -.->|"返回指标数据"| BIN
```

这张图分三层看：

1. **最上面是 systemd**：只认 `/etc/systemd/system/grafana.service` 这一份 unit 文件，按照里面的 `ExecStart` 启动进程，进程异常退出就按 `Restart` 策略重新拉起。
2. **中间是 Grafana 进程和它的安装目录**：进程启动时读 `conf/` 下的配置，运行时读写 `data/grafana.db`，写日志到 `data/log/`，加载 `data/plugins/`，并监听 `3000` 端口。
3. **右边是浏览器和被监控的数据源**：浏览器访问 3000 端口打开仪表盘；Grafana 再去查询 Prometheus 等数据源，把指标画成图。

几个词先用白话过一遍，后面不再重复解释：

| 术语 | 白话解释 |
| --- | --- |
| 二进制部署 | 官方把编译好的程序和网页资源打包成 `tar.gz`，解压就能运行，不经过包管理器 |
| systemd | Linux 的 1 号进程，负责开机启动和看管所有后台服务，像“总管家” |
| unit 文件 | 写给 systemd 的“服务说明书”：怎么启动、用哪个用户、挂了怎么办、何时自启 |
| `systemctl` | 和 systemd 打交道的命令行工具：启动、停止、开机自启、查状态 |
| `daemon-reload` | 告诉 systemd “unit 文件改了，重新读一遍” |
| `Type=simple` | 告诉 systemd：这条启动命令会一直停在前台运行，不要以为它退出了 |
| `GF_PATHS_*` | Grafana 认的环境变量，用来指定数据、日志、插件目录 |
| 健康检查接口 | `/api/health`，返回 `database` 为 `ok` 说明服务和数据库都正常 |
| `journalctl` | 查看 systemd 收集的服务日志的命令 |

**本文路线**

| 章节 | 回答的问题 |
| --- | --- |
| 一 | 为什么选“二进制 + systemd”？和 yum、Docker 有什么区别？ |
| 二 | 部署前准备：下载解压、确认可执行文件、建数据目录 |
| 三 | 配置写到哪？`defaults.ini` 和 `custom.ini` 是什么关系？ |
| 四 | `grafana.service` 怎么写？每一行是什么意思？ |
| 五 | 怎么加载、启动，让 systemd 真正接管？启动时序是怎样的？ |
| 六 | 怎么验证端口、健康接口、日志和浏览器访问？ |
| 七 | 日常怎么启停、看日志、备份、升级？ |
| 八 | 起不来、端口被占、外网打不开时怎么查？ |
| 九 | 生产环境还要注意哪些安全事项？ |
| 十 | 怎么回滚和卸载？ |

## 一、为什么用“二进制 + systemd”

### 1.1 三种安装方式对比

| 方式 | 优点 | 缺点 | 适合场景 |
| --- | --- | --- | --- |
| 官方 RPM / YUM 源 | 自动创建用户、配置和服务，升级方便 | 版本跟随仓库，配置位置分散在 `/etc`、`/var` | 常规服务器、不想自己管服务 |
| Docker 容器 | 环境隔离、迁移方便、版本切换简单 | 需要 Docker 环境，挂载和网络要额外配置 | 已有容器平台、快速试验 |
| 二进制包 + systemd | 版本和目录完全自己控制，单文件部署，离线也能装 | 服务文件、目录、升级都要自己维护 | 指定版本、内网离线、需要自定义目录 |

二进制包最大的好处是**干净、可控**：Grafana 是 Go 写的，官方压缩包里已经包含编译好的可执行文件和前端静态资源，不需要额外安装运行时；所有文件都在一个目录里，备份、迁移、卸载都看得见摸得着。

代价就是：**没有现成的服务脚本**。你得自己告诉系统怎么启动它。

### 1.2 没有 systemd 会怎样

如果直接在终端里手敲 `./bin/grafana server --homepath=...`，会遇到一堆问题：

- SSH 一断开，终端收到挂断信号，进程可能跟着退出；
- 服务器重启后，Grafana 不会自己起来；
- 进程半夜崩溃了，没人把它拉起来；
- 启动命令又长又带环境变量，每次都要翻笔记；
- 日志散在终端里，关掉窗口就找不到了。

交给 systemd 之后，这些问题变成一份 unit 文件里的几行配置：开机自启、异常重启、日志进 journal、启停只需要 `systemctl start/stop/restart grafana`。

### 1.3 本文的目标目录

| 路径 | 作用 |
| --- | --- |
| `/root/yujiang/grafana/grafana-13.4.0` | 安装根目录（`GRAFANA_HOME`，下文的 `--homepath` 指向它） |
| `.../bin/grafana` | 新版统一入口，子命令 `server` 启动服务 |
| `.../bin/grafana-server` | 老版本的服务主程序（如果存在，可作兼容备选） |
| `.../conf/defaults.ini` | 官方默认配置，**不要改**，升级会被覆盖 |
| `.../conf/custom.ini` | 自定义配置，只写需要覆盖默认值的项 |
| `.../data` | 数据目录，`GF_PATHS_DATA` 指向它 |
| `.../data/grafana.db` | 默认的 SQLite 数据库，存仪表盘、用户、数据源等 |
| `.../data/log` | 日志目录，`GF_PATHS_LOGS` 指向它 |
| `.../data/plugins` | 插件目录，`GF_PATHS_PLUGINS` 指向它 |
| `/etc/systemd/system/grafana.service` | systemd 的 unit 文件 |
| `3000/tcp` | Grafana 默认的 Web 监听端口 |

## 二、部署前准备：下载、解压、认目录

### 2.1 下载并解压（已经上传解压过可跳过）

如果服务器上还没有二进制包，可以按下面命令下载并解压。注意区分 CPU 架构：普通 x86_64 服务器用 `amd64`，ARM 服务器把文件名里的 `amd64` 换成 `arm64`。

```bash
# 创建存放安装包的父目录，-p 表示已存在不报错、缺少父目录自动创建
mkdir -p /root/yujiang/grafana
# 下载 Grafana 13.4.0 的 Linux amd64 官方二进制包；-f 遇 4xx/5xx 报错，-L 跟随重定向，-o 指定保存文件名
curl -fL -o /root/yujiang/grafana/grafana-13.4.0.linux-amd64.tar.gz https://dl.grafana.com/oss/release/grafana-13.4.0.linux-amd64.tar.gz
# 解压到 /root/yujiang/grafana：-z 解 gzip，-x 解包，-v 显示过程，-f 指定压缩包，-C 指定目标目录
tar -zxvf /root/yujiang/grafana/grafana-13.4.0.linux-amd64.tar.gz -C /root/yujiang/grafana
# 查看解压结果，确认顶层目录到底叫 grafana-13.4.0 还是带了平台后缀的一层子目录
ls -l /root/yujiang/grafana
```

如果下载地址有变化，以 [Grafana 下载页](https://grafana.com/grafana/download) 显示的地址为准。解压后如果多了一层类似 `grafana-13.4.0.linux-amd64/` 的子目录，**后面所有路径都要换成那个真实子目录的绝对路径**。

### 2.2 确认可执行文件路径（操作 1）

先别急着写 unit，第一步是确认主程序到底叫什么、放在哪里：

```bash
# 查看安装目录顶层内容，确认有没有多包一层版本子目录
ls -l /root/yujiang/grafana/grafana-13.4.0
# 查看 bin 目录，确认主程序是 grafana 还是老版本的 grafana-server
ls -l /root/yujiang/grafana/grafana-13.4.0/bin
# 查看版本：新版优先用 grafana server --version，失败时回退到老版 grafana-server -v
/root/yujiang/grafana/grafana-13.4.0/bin/grafana server --version 2>/dev/null || /root/yujiang/grafana/grafana-13.4.0/bin/grafana-server -v
```

根据 `bin` 目录里看到的内容，决定 unit 里的 `ExecStart` 怎么写：

| `bin` 目录里看到的内容 | 说明 | `ExecStart` 写法 |
| --- | --- | --- |
| 有 `grafana` | 新版统一入口，`server` 是子命令 | `/root/yujiang/grafana/grafana-13.4.0/bin/grafana server --homepath=/root/yujiang/grafana/grafana-13.4.0` |
| 只有 `grafana-server` | 老版本独立服务程序 | `/root/yujiang/grafana/grafana-13.4.0/bin/grafana-server --homepath=/root/yujiang/grafana/grafana-13.4.0` |
| 顶层还多了一层子目录 | 解压时多包了一层 | 先把安装目录改成真实子目录的绝对路径，再按前两行选择 |

**为什么这里必须写绝对路径？** 因为 systemd 的 `ExecStart` 不是交给 shell 去执行的，不支持相对路径靠 `PATH` 查找，也不支持 `~`、通配符、管道、`&&` 这些 shell 语法。写完整的绝对路径最稳妥。

### 2.3 准备数据、日志、插件目录（操作 2）

Grafana 官方二进制包默认会把数据放在 `$GRAFANA_HOME/data`，但提前建好日志和插件目录更稳妥，也能避免首次启动时因为目录不存在或权限不对而报错：

```bash
# 创建日志目录；-p 表示目录已存在时不报错，缺少的父目录会自动创建
mkdir -p /root/yujiang/grafana/grafana-13.4.0/data/log
# 创建插件目录；后续在线安装或离线拷贝的插件都放这里
mkdir -p /root/yujiang/grafana/grafana-13.4.0/data/plugins
# 查看这三个目录是否都已存在、属主是否正确
ls -ld /root/yujiang/grafana/grafana-13.4.0/data /root/yujiang/grafana/grafana-13.4.0/data/log /root/yujiang/grafana/grafana-13.4.0/data/plugins
```

`mkdir -p` 是“幂等”的——重复执行不会报错，所以这几行可以放心反复跑。

## 三、配置放在哪：defaults.ini 与 custom.ini（操作 3）

Grafana 的配置采用“默认配置 + 自定义覆盖”的方式：

- `conf/defaults.ini`：官方默认值都在这里，**不要直接修改**，升级新版本时这个文件会被覆盖；
- `conf/custom.ini`：你自己新建的覆盖文件，只写想改的项，比如端口、域名、`root_url`；
- unit 里的 `ExecStart` 没有传 `--config`，所以 Grafana 会自动读取 `--homepath` 下的 `conf/defaults.ini`，再叠加 `conf/custom.ini`；
- 配置优先级从高到低是：**命令行参数 > `GF_*` 环境变量 > `custom.ini` > `defaults.ini`**。

下面这段命令会创建（或覆盖）`custom.ini` 并检查端口是否被占用，可以独立执行：

```bash
# 确保配置目录存在；官方包自带 conf，这里只是兜底，让命令不依赖前面的步骤
mkdir -p /root/yujiang/grafana/grafana-13.4.0/conf
# 写入自定义配置；'EOF' 加了单引号，表示内容原样写入、不展开变量，重复执行会覆盖整个 custom.ini
cat > /root/yujiang/grafana/grafana-13.4.0/conf/custom.ini <<'EOF'
[server]
; 监听端口，默认 3000；如果改了这里，防火墙和浏览器访问地址也要同步改
http_port = 3000
; 生成绝对链接时使用的域名，本机测试保持 localhost 即可
domain = localhost
; 浏览器访问 Grafana 的根地址；用服务器 IP 或域名访问、或放在反向代理后面时要改成实际地址
root_url = http://localhost:3000/
EOF
# 打印写入后的内容，确认没有漏行或写错路径
cat /root/yujiang/grafana/grafana-13.4.0/conf/custom.ini
# 检查 3000 端口有没有被占用；没有输出就说明空闲
ss -lntp | grep 3000 || echo "3000 端口空闲"
# 检查有没有手动启动过的 Grafana 进程；没有输出就说明干净
ps -ef | grep -i grafana | grep -v grep || echo "没有旧的 Grafana 进程"
```

几个配置项的含义：

| 配置项 | 作用 | 什么时候要改 |
| --- | --- | --- |
| `[server]` | 服务端配置段 | 端口、域名、访问地址都写在这里 |
| `http_port` | Web 监听端口，默认 `3000` | 3000 被占用，或想换成别的端口 |
| `domain` | 生成绝对链接时使用的域名 | 用域名访问时改成实际域名 |
| `root_url` | 浏览器访问 Grafana 的根地址 | 用服务器 IP、域名访问，或经过 Nginx 等反向代理时改成实际地址（如 `http://192.168.1.10:3000/` 或 `https://grafana.example.com/`） |

> **提示**：如果通过 `http://服务器IP:3000` 访问，而 `root_url` 仍保持 `localhost`，大多数页面能打开，但部分跳转和分享链接可能指向 `localhost`。正式使用前把 `root_url` 改成实际访问地址，改完记得重启服务。

## 四、编写 systemd unit 文件（操作 4）

### 4.1 写入完整 unit 文件

下面这段命令**自带建目录步骤**，可以单独复制执行。它会生成 `/etc/systemd/system/grafana.service`：

```bash
# 先确保数据、日志、插件目录存在；重复执行安全，unit 里的 GF_PATHS_* 就指向这些目录
mkdir -p /root/yujiang/grafana/grafana-13.4.0/data/log
mkdir -p /root/yujiang/grafana/grafana-13.4.0/data/plugins
# 写入 systemd unit 文件；'EOF' 加单引号表示内容原样写入，不展开 $ 变量
cat > /etc/systemd/system/grafana.service <<'EOF'
[Unit]
Description=Grafana Server
Documentation=https://grafana.com/docs/grafana/latest/
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
Group=root
WorkingDirectory=/root/yujiang/grafana/grafana-13.4.0

Environment=GF_PATHS_DATA=/root/yujiang/grafana/grafana-13.4.0/data
Environment=GF_PATHS_LOGS=/root/yujiang/grafana/grafana-13.4.0/data/log
Environment=GF_PATHS_PLUGINS=/root/yujiang/grafana/grafana-13.4.0/data/plugins

ExecStart=/root/yujiang/grafana/grafana-13.4.0/bin/grafana server --homepath=/root/yujiang/grafana/grafana-13.4.0

Restart=on-failure
RestartSec=5
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
# 查看写入后的 unit 文件，确认路径完整、内容没有被截断
cat /etc/systemd/system/grafana.service
```

如果你的 `bin` 目录里只有老版本 `grafana-server`，把上面 unit 里的 `ExecStart` 这一行换成下面这行（其余不变）：

```ini
; 仅当 bin 目录里没有 grafana、只有 grafana-server 时，用这一行替换 unit 中的 ExecStart
ExecStart=/root/yujiang/grafana/grafana-13.4.0/bin/grafana-server --homepath=/root/yujiang/grafana/grafana-13.4.0
```

> systemd 允许在 `ExecStart` 行末用反斜杠 `\` 换行写参数，效果和写成一行一样；本文为了少一个换行坑，直接写成一行。无论哪种写法，重启加载前都要重新 `daemon-reload`。

### 4.2 逐行读懂 unit 文件

| 行 / 指令 | 含义 |
| --- | --- |
| `[Unit]` | 服务元信息与启动顺序配置段 |
| `Description=Grafana Server` | 服务描述，`systemctl status` 里会显示 |
| `Documentation=...` | 文档地址，方便 `systemctl status` 里查看参考链接 |
| `After=network-online.target` | 等网络就绪后再启动 Grafana，避免开机时网络还没起来 |
| `Wants=network-online.target` | 希望系统拉起网络就绪目标；即使它没起来也不会阻止 Grafana 启动 |
| `[Service]` | 服务运行方式配置段 |
| `Type=simple` | 启动命令直接在前台运行，systemd 执行 `ExecStart` 后就认为服务已启动 |
| `User=root` / `Group=root` | 以 root 身份运行（因为安装目录在 `/root` 下） |
| `WorkingDirectory=...` | 设置进程的当前工作目录为安装根目录 |
| `Environment=GF_PATHS_DATA=...` | 把数据目录固定到 `data/`，等价于配置里的 `[paths] data` |
| `Environment=GF_PATHS_LOGS=...` | 把日志目录固定到 `data/log/`，等价于 `[paths] logs` |
| `Environment=GF_PATHS_PLUGINS=...` | 把插件目录固定到 `data/plugins/`，等价于 `[paths] plugins` |
| `ExecStart=...` | 真正的启动命令：`bin/grafana server --homepath=...`；`--homepath` 告诉 Grafana 去哪找 `conf/`、`public/` 等资源 |
| `Restart=on-failure` | 进程异常退出（非 0 退出码、被信号杀死、超时等）时自动重启；手动 `systemctl stop` 不会触发 |
| `RestartSec=5` | 每次重启前等 5 秒，避免疯狂重启刷屏 |
| `LimitNOFILE=65536` | 把进程可打开的文件描述符上限调到 65536，避免数据源多、连接多时出现 “too many open files” |
| `[Install]` | 安装信息配置段，决定 `enable` 时挂到哪个启动目标下 |
| `WantedBy=multi-user.target` | 挂在多用户启动目标上，`enable` 会在该目标下创建指向本 unit 的符号链接，实现开机自启 |

**几个容易踩的点：**

- **不要自己加 `&` 放到后台，也不要用 `nohup`**：`Type=simple` 要求主进程一直停在前台，由 systemd 来托管；自己转到后台，systemd 会以为服务已经退出。
- **不改 `defaults.ini`**：升级新版本时默认配置文件会被整体替换，自定义内容写进 `custom.ini` 才不会丢。
- **三个 `GF_PATHS_*` 的作用**：把数据、日志、插件都固定在安装目录内，避免默认值落到意想不到的位置，备份和迁移时只需要看一个目录。

### 4.3 为什么是 `Type=simple`，不是 `forking` 或 `notify`

| `Type` 取值 | 含义 | 适合 Grafana 吗 |
| --- | --- | --- |
| `simple` | 启动命令本身是前台常驻进程，systemd 启动它后立即认为服务已启动 | **适合**：新版本 `grafana server` 就是前台常驻进程 |
| `forking` | 程序自己 fork 一个子进程到后台，父进程退出，systemd 等待父进程退出 | 不适合：Grafana 默认不会自己转到后台 |
| `notify` | 程序通过 `sd_notify` 主动通知 systemd 自己准备好了 | 不适合：Grafana 默认不实现这套通知协议，systemd 会一直等到超时 |
| `oneshot` | 运行一次就退出，适合做初始化任务 | 不适合：这是长期运行的服务 |

所以这里用 `Type=simple` 是标准做法，不要额外改成 `Type=notify` 或加后台运行参数。

## 五、加载并启动：让 systemd 接管（操作 5）

unit 文件写到 `/etc/systemd/system/` 下之后，systemd 并不会立刻知道它变了，需要先重新加载，再启用和启动：

```bash
# 让 systemd 重新扫描 unit 文件；新建或修改 unit 后都必须执行这一步
systemctl daemon-reload
# 设为开机自启并立即启动；等价于 systemctl enable grafana 加 systemctl start grafana
systemctl enable --now grafana
# 查看服务状态；--no-pager 表示不分页，直接把完整状态打印出来
systemctl status grafana --no-pager
```

正常情况下，`enable --now` 会输出创建符号链接的信息，例如：

```text
Created symlink /etc/systemd/system/multi-user.target.wants/grafana.service -> /etc/systemd/system/grafana.service.
```

`systemctl status grafana --no-pager` 里重点看这几行（PID、时间会随环境不同）：

```text
Loaded: loaded (/etc/systemd/system/grafana.service; enabled; ...)
Active: active (running) since ...
Main PID: 12345 (grafana)
```

- `enabled` 表示**开机自启已经生效**；
- `active (running)` 表示**现在正在运行**；
- `Main PID` 就是 Grafana 主进程的进程号。

### 5.1 启动过程时序图

```mermaid
sequenceDiagram
    autonumber
    actor Admin as 运维人员
    participant SD as systemd
    participant G as grafana server
    participant DIR as 安装目录
    participant B as 浏览器

    Admin->>SD: systemctl enable --now grafana
    SD->>SD: 读取 /etc/systemd/system/grafana.service
    SD->>G: 在 WorkingDirectory 下执行 ExecStart<br/>并注入 GF_PATHS_* 环境变量
    G->>DIR: 读取 conf/defaults.ini 与 conf/custom.ini
    G->>DIR: 打开 data/grafana.db，写入 data/log/grafana.log
    G->>G: 加载 public 前端资源与 data/plugins 插件
    G-->>SD: 进程常驻前台，systemd 标记 active (running)
    Admin->>G: curl http://localhost:3000/api/health
    G-->>Admin: HTTP 200，database 为 ok
    B->>G: GET http://服务器IP:3000
    G-->>B: 返回登录页（首次 admin / admin）

    alt 进程异常退出（崩溃或非 0 退出码）
        G-->>SD: 进程退出，systemd 捕获退出状态
        SD->>G: 等待 RestartSec=5 秒后重新执行 ExecStart
    else 运维主动停止
        Admin->>SD: systemctl stop grafana
        SD->>G: 发送 SIGTERM 让进程正常退出
        Note over SD,G: 主动停止不会触发 Restart
    end
```

这张时序图有两个关键点：

1. **`Type=simple` 下，systemd 执行完 `ExecStart` 就会认为服务已经 `active`**，它不会等 Grafana 真正把 3000 端口监听出来。所以“`active (running)`”不等于“页面一定能打开”，后面还必须用健康检查接口和端口检查来确认。
2. **只有异常退出才会自动重启**。Grafana 自己正常停止，或者你执行 `systemctl stop grafana`，systemd 都不会再把它拉起来。

## 六、验证：端口、健康接口、日志（操作 6）

服务起来之后，按“进程状态 → 端口 → 接口 → 日志”的顺序验证：

```bash
# 服务是否处于 active 状态；正常会输出 active
systemctl is-active grafana
# 查看 3000 端口监听情况；正常应看到 grafana 进程在监听
ss -lntp | grep 3000
# 健康检查只看 HTTP 状态码；正常返回 200
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:3000/api/health
# 健康检查看返回内容；关键看 database 是否为 ok
curl -s http://localhost:3000/api/health
# 查看 systemd 收集的服务日志最近 80 行；启动报错、崩溃原因都在这里
journalctl -u grafana -n 80 --no-pager
# 查看 Grafana 自己的日志文件最近 50 行（如果启用了文件日志；实时跟踪可把 -n 50 换成 -f）
tail -n 50 /root/yujiang/grafana/grafana-13.4.0/data/log/grafana.log
```

期望看到的结果：

```text
active
LISTEN 0 4096 *:3000 *:* users:(("grafana",pid=12345,fd=7))
200
{"database":"ok","version":"13.4.0","commit":"...","enterpriseCommit":""}
```

说明：

- `systemctl is-active grafana` 输出 `active` 才算正常；输出 `activating`、`failed`、`inactive` 都要去看日志。
- `ss -lntp | grep 3000` 应能看到 `grafana` 进程；如果看到的是别的程序，说明端口冲突，见第八节。
- `curl ... /api/health` 返回 `200`，并且 JSON 里 `database` 为 `ok`，就表示 **Grafana 进程正常，数据库也能正常读写**。返回内容的具体字段可能随版本略有差异，核心是 `database` 这一项。
- 日志有两条通道：一条是 **systemd 的 journal**（进程标准输出/标准错误，用 `journalctl -u grafana` 看），另一条是 **Grafana 的文件日志**（`data/log/grafana.log`）。如果文件日志不存在，以 `journalctl` 为准即可；Grafana 的标准输出默认会被 systemd 收进 journal。
- 健康检查接口只在本机验证了“服务和数据库正常”，**不代表外网一定访问得到**，还需要检查防火墙和安全组。

### 6.1 浏览器访问与首次登录

验证通过后，在浏览器打开：

```text
http://服务器IP:3000
```

首次登录使用默认管理员账号：

```text
用户名：admin
密码：admin
```

登录后 Grafana 会强制要求修改密码，按提示设置一个强密码即可。`admin` 是内置超级管理员，生产环境不要继续用默认密码，也不要多人共用。

### 6.2 防火墙与安全组

如果本机 `curl http://localhost:3000/api/health` 正常，但浏览器打不开，按下面顺序检查：

```bash
# 查看本机 firewalld 是否正在运行；输出 active 才需要执行下面三条放行命令
systemctl is-active firewalld || true
# 永久放行 3000/tcp 端口（--permanent 写入配置，重启后仍然有效）
firewall-cmd --permanent --add-port=3000/tcp
# 重新加载防火墙规则，让刚加的端口立即生效
firewall-cmd --reload
# 查看当前已放行的端口，确认 3000/tcp 在列表里
firewall-cmd --list-ports
```

如果 `firewalld` 没有运行，上面三条 `firewall-cmd` 可以跳过，重点检查云服务器控制台的**安全组**是否放行了 `3000/tcp`。

> **安全提醒**：不建议把 3000 端口直接对公网开放。更稳妥的做法是只允许内网或办公网访问，或者用 SSH 隧道临时访问：
>
> ```bash
> # 在本地电脑执行：把服务器的 127.0.0.1:3000 映射到本地 13000 端口，避免公网暴露 3000
> ssh -N -L 13000:127.0.0.1:3000 root@服务器IP
> ```
>
> 执行后在本机浏览器访问 `http://localhost:13000` 即可。长期对外提供服务建议用 Nginx/Caddy 反向代理加 HTTPS，并把 `custom.ini` 里的 `root_url` 改成实际的 HTTPS 域名。

## 七、日常运维：启停、日志、备份、升级（操作 7）

### 7.1 常用命令

| 操作 | 命令 | 什么时候用 |
| --- | --- | --- |
| 启动 | `systemctl start grafana` | 服务已停止，想启动它 |
| 停止 | `systemctl stop grafana` | 升级、迁移、维护前停止服务 |
| 重启 | `systemctl restart grafana` | 改了 `custom.ini`、插件或更换版本后 |
| 查看状态 | `systemctl status grafana --no-pager` | 看是否运行、最近日志、主进程 PID |
| 设为开机自启 | `systemctl enable grafana` | 还没开启自启时 |
| 取消开机自启 | `systemctl disable grafana` | 不想让它随系统启动 |
| 实时日志 | `journalctl -u grafana -f` | 一边操作一边观察日志 |
| 最近日志 | `journalctl -u grafana -n 100 --no-pager` | 排查刚才发生了什么错误 |
| 修改 unit 后 | `systemctl daemon-reload && systemctl restart grafana` | 改了 `grafana.service` 之后 |
| 清除失败计数 | `systemctl reset-failed grafana` | 启动失败次数太多被 systemd 暂时拒绝启动时 |
| 查看 unit 内容 | `systemctl cat grafana` | 确认 systemd 实际读到的 unit 内容 |

几个容易混的点：

- **`stop` 和 `disable` 不一样**：`stop` 是现在停掉，重启机器后如果还 `enabled` 仍会自启；`disable` 是取消开机自启，不会立刻停止正在运行的进程。两者一起用：`systemctl disable --now grafana`。
- **改配置只能重启**：unit 里没有配置 `ExecReload`，`systemctl reload grafana` 不可用；改完 `custom.ini` 用 `systemctl restart grafana` 让新配置生效。
- **改完 unit 必须先 `daemon-reload`**：只 `restart` 不会重新读取 unit 文件，systemd 用的还是旧内容。

### 7.2 备份数据与配置

仪表盘、用户、数据源默认都在 `data/grafana.db` 这个 SQLite 文件里，连同 `custom.ini` 和 unit 文件一起备份最省心。为了让 SQLite 文件在拷贝时保持一致，建议先停服务再打包：

```bash
# 停止 Grafana，保证 SQLite 数据库文件在打包时是一致的
systemctl stop grafana
# 把数据目录、自定义配置和 unit 文件打包到 /root，文件名带当前日期和时间
tar -czf /root/grafana-backup-$(date +%F-%H%M).tar.gz /root/yujiang/grafana/grafana-13.4.0/data /root/yujiang/grafana/grafana-13.4.0/conf/custom.ini /etc/systemd/system/grafana.service
# 备份完成后重新启动服务
systemctl start grafana
# 确认服务已恢复运行
systemctl is-active grafana
```

### 7.3 升级时要注意什么

因为 unit 里的路径写死了版本号目录 `grafana-13.4.0`，升级到新版本（比如 `13.5.0`）时，**不能只解压新包就完事**，unit 里的 `WorkingDirectory`、三条 `GF_PATHS_*`、`ExecStart` 和 `--homepath` 都要同步改成新目录，否则 `systemctl restart` 启动的还是旧版本。

建议按这个顺序升级：

1. 先看目标版本的更新说明，确认没有破坏性变更；
2. 按 7.2 备份 `data/`、`conf/custom.ini` 和 unit 文件；
3. 下载并解压新版本到同级的新目录；
4. 把旧目录的 `conf/custom.ini` 和 `data/` 迁移到新目录（或迁移到独立的数据目录）；
5. 修改 `/etc/systemd/system/grafana.service` 中所有指向旧版本目录的路径；
6. 执行 `systemctl daemon-reload`，再执行 `systemctl restart grafana`；
7. 按第六节重新验证端口、`/api/health` 和页面。

> **更省心的做法**：如果一开始就规划好，可以把 `data/` 放到安装目录之外（例如 `/var/lib/grafana` 或 `/opt/grafana/data`），`GF_PATHS_*` 指向这个独立目录。这样升级时只替换程序目录、改 unit 中的程序路径，数据完全不用搬。本文为了和操作记录保持一致，把数据放在安装目录内。

## 八、排障速查（操作 8）

遇到问题先跑“万能三连”，大部分错误都能定位：

```bash
# 1. 看服务状态：是 active、failed，还是 activating (auto-restart)
systemctl status grafana --no-pager
# 2. 看 systemd 日志最近 100 行，重点找 Error、failed、permission denied、address already in use
journalctl -u grafana -n 100 --no-pager
# 3. 看 3000 端口到底被谁占用，确认监听进程是 grafana 还是别的程序
ss -lntp | grep 3000
```

常见问题对照：

| 现象 | 常见原因 | 处理办法 |
| --- | --- | --- |
| 启动失败、状态 `failed` | 路径写错、配置语法错误、端口被占、权限不足 | 看 `journalctl -u grafana -n 200 --no-pager` 的报错关键字 |
| 一直 `activating (auto-restart)` | 进程启动后马上退出，被 systemd 反复拉起 | 先看日志修根因；修好后执行 `systemctl reset-failed grafana` 再启动 |
| `status=203/EXEC` | `ExecStart` 路径不存在或文件没有执行权限 | 用 `ls -l` 确认 `bin/grafana` 路径，老版本改用 `bin/grafana-server` |
| 日志出现 `address already in use` | 3000 端口被别的进程占用，或之前手动启动的 Grafana 还没停 | 按下面的方法找到并结束占用进程，再重启服务 |
| 改了 `custom.ini` 不生效 | 写到了 `defaults.ini`、文件路径不对、或没重启 | 确认是 `conf/custom.ini`，然后 `systemctl restart grafana` |
| 本机 `curl` 正常但外网打不开 | 安全组或防火墙没放行，或只监听了 `127.0.0.1` | 检查安全组、`firewall-cmd --list-ports`、`http_addr` 配置 |
| 插件安装失败 | 服务器不能访问外网，或插件目录权限不对 | 配置网络/代理，或离线把插件放到 `data/plugins` 后重启 |
| 改完 unit 没变化 | 没有执行 `daemon-reload` | `systemctl daemon-reload && systemctl restart grafana` |
| `start request repeated too quickly` | 启动失败次数太多，systemd 暂时拒绝再拉起 | 修好根因后执行 `systemctl reset-failed grafana`，再 `systemctl start grafana` |

### 8.1 端口被占用怎么处理

用下面这段命令找到占用 3000 的进程并结束它，再重启 Grafana：

```bash
# 找出监听 3000 端口的进程 PID，赋给变量 PID；没有输出说明端口本来就空闲
PID=$(ss -lntpH 'sport = :3000' | grep -oP 'pid=\K[0-9]+' | head -n 1)
# 打印拿到的 PID，确认不是空值
echo "占用 3000 的 PID: ${PID:-无}"
# 先查看这个 PID 对应的是什么进程，确认不是关键业务后再继续
ps -fp "$PID"
# 确认无误后结束旧进程；如果 PID 为空，这行会报错，说明端口本来就没被占用
kill "$PID"
# 重新启动 Grafana 服务
systemctl restart grafana
```

如果是之前手动启动的 `grafana server`，也可以直接 `pkill -f 'grafana server'`，但执行前务必确认机器上没有其他重要的 Grafana 进程。

### 8.2 外网打不开但本机访问正常的排查思路

1. **先确认本机接口正常**：`curl -s http://localhost:3000/api/health` 返回 `database: ok`。
2. **确认监听地址不是只绑了本机**：`ss -lntp | grep 3000` 如果看到的是 `127.0.0.1:3000`，说明只监听了本地回环。在 `custom.ini` 的 `[server]` 段加 `http_addr = 0.0.0.0`，重启服务。
3. **确认本机防火墙**：`firewall-cmd --list-ports` 看有没有 `3000/tcp`；没有就按 6.2 放行。
4. **确认云安全组**：到云厂商控制台检查实例的安全组入方向规则，放行来源为你的 IP 的 `3000/tcp`（不要图省事放行 `0.0.0.0/0`）。
5. **最后再查反向代理或域名解析**：如果前面挂了 Nginx，检查代理是否转发到了 `127.0.0.1:3000`、WebSocket 有没有正确转发、`root_url` 是否设成了外网访问地址。

### 8.3 看不到 `data/log/grafana.log` 怎么办

不是所有配置下 Grafana 都会写文件日志；如果 `tail` 提示文件不存在，先用 `journalctl -u grafana -n 100 --no-pager` 看 systemd 收集的标准输出日志，这已经足够排查大部分启动问题。需要文件日志时，再在 `custom.ini` 中按官方文档配置 `[log]` 段落并重启。

## 九、安全与生产化建议

文章里的配置为了和操作记录一致，用了 `User=root`，并且把目录放在 `/root` 下。跑通之后，如果准备长期使用，建议再往前做几步：

1. **改掉默认密码**：首次登录后立即修改 `admin` 密码，给不同使用者创建独立账号，按需分配权限；不要多人共用 `admin`。
2. **不要把 3000 直接暴露到公网**：优先走内网/VPN/SSH 隧道；需要公网访问时用 Nginx 或 Caddy 反向代理并配置 HTTPS，同时把 `custom.ini` 的 `root_url` 改成 `https://你的域名/`。
3. **使用专用运行用户**：把安装目录移到 `/opt/grafana/grafana-13.4.0` 这类普通目录，新建一个不能登录的系统用户（如 `grafana`），对整个目录执行 `chown -R grafana:grafana`，再把 unit 里的 `User`、`Group` 改成 `grafana`。**注意**：`/root` 目录默认权限是 `700`，非 root 用户无法进入，所以不改目录位置的话，改成专用用户会直接启动失败。
4. **只改 `custom.ini`**：保留 `defaults.ini` 原样，升级时只需要带走 `custom.ini` 和数据目录。
5. **定期备份**：`data/grafana.db`（或整个 `data/`）、`conf/custom.ini`、`/etc/systemd/system/grafana.service` 三样一起备份。
6. **升级前看更新说明并备份**：特别是跨大版本升级时，先确认 dashboard 和数据源配置是否兼容。
7. **关注资源**：`LimitNOFILE=65536` 解决文件描述符上限问题，但如果数据源和面板非常多，仍要观察内存、CPU 和磁盘占用；日志持续增长时注意磁盘空间。
8. **高可用不是单机的事**：默认的 SQLite 数据库适合单机部署；如果要多实例高可用，需要改用 MySQL/PostgreSQL 并配置共享会话等，这超出了本文范围。

## 十、回滚与卸载

如果不再需要这个 systemd 服务，或者想回滚到手动启动的方式，按下面步骤清理即可：

```bash
# 停止服务并取消开机自启
systemctl disable --now grafana
# 删除 unit 文件
rm -f /etc/systemd/system/grafana.service
# 让 systemd 重新加载，彻底移除这个服务
systemctl daemon-reload
# 确认服务已不存在，正常会提示 Unit grafana.service could not be found
systemctl status grafana --no-pager
```

执行完后，Grafana 就不会再随系统启动，但安装目录和里面的数据还在。以后想手动启动时，可以临时在前台运行：

```bash
# 进入安装目录；这一步不是必须的，但方便对照路径
cd /root/yujiang/grafana/grafana-13.4.0
# 带同样的三个环境变量手动前台启动；按 Ctrl+C 停止，仅用于临时排障
GF_PATHS_DATA=/root/yujiang/grafana/grafana-13.4.0/data GF_PATHS_LOGS=/root/yujiang/grafana/grafana-13.4.0/data/log GF_PATHS_PLUGINS=/root/yujiang/grafana/grafana-13.4.0/data/plugins ./bin/grafana server --homepath=/root/yujiang/grafana/grafana-13.4.0
```

如果要**彻底删除**安装目录，先备份数据，再删除：

```bash
# 可选：先把数据目录和自定义配置打包备份到 /root，文件名带日期时间
tar -czf /root/grafana-data-backup-$(date +%F-%H%M).tar.gz -C /root/yujiang/grafana/grafana-13.4.0 data conf/custom.ini
# 危险操作：确认备份可用后再执行，会永久删除程序、仪表盘、用户、数据源和插件
rm -rf /root/yujiang/grafana/grafana-13.4.0
```

**再次提醒**：`rm -rf` 会永久删除 `/root/yujiang/grafana/grafana-13.4.0` 下的所有内容，包括 `data/grafana.db` 里的仪表盘、用户和数据源配置，执行前务必确认备份成功。

## 十一、总结：一页速查

| 步骤 | 核心命令 | 成功标志 |
| --- | --- | --- |
| 确认程序路径 | `ls -l /root/yujiang/grafana/grafana-13.4.0/bin` | 看到 `grafana`（新版）或 `grafana-server`（老版） |
| 建数据日志插件目录 | `mkdir -p .../data/log .../data/plugins` | 目录存在 |
| 写 unit 文件 | `cat > /etc/systemd/system/grafana.service <<'EOF' ... EOF` | 文件内容完整 |
| 加载并启动 | `systemctl daemon-reload && systemctl enable --now grafana` | `active (running)` 且 `enabled` |
| 验证接口 | `curl -s http://localhost:3000/api/health` | HTTP 200，`database` 为 `ok` |
| 浏览器访问 | 打开 `http://服务器IP:3000` | 出现登录页，首次 `admin / admin` 并改密 |

最后记住四句话：

1. **二进制包负责“有程序”，systemd 负责“一直活着并且开机就起”**；
2. **`custom.ini` 写自定义配置，`defaults.ini` 不要动**；
3. **改了 unit 一定 `daemon-reload`，改了配置一定 `restart`**；
4. **`active` 不等于页面能打开，要看 `/api/health`、端口和防火墙三层都通**。

## 官方文档

- [Grafana 官方下载页](https://grafana.com/grafana/download)
- [Grafana 安装说明（二进制包 / tar.gz）](https://grafana.com/docs/grafana/latest/setup-grafana/installation/tarball/)
- [Grafana 配置参考（defaults.ini、custom.ini、GF_* 环境变量）](https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/)
- [Grafana 启动、重启与停止（systemd）](https://grafana.com/docs/grafana/latest/setup-grafana/start-restart-grafana/)
- [systemd.service 手册（Type、Restart、ExecStart 等）](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)

*命令和配置依据 Grafana 官方文档及实际部署操作记录整理，版本与路径核对日期：2026 年 12 月 16 日。不同版本的默认值可能略有差异，具体以你所用版本的 `conf/defaults.ini` 和官方文档为准。*
