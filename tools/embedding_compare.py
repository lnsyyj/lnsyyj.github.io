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
