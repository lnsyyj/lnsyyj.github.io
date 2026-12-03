# -*- coding: utf-8 -*-
"""
国内大模型 API 成本估算器（2026-12-03 版价格）

用法:
    python llm_price_calc.py

口径:
    1. 单价一律为「元 / 百万 tokens」。
    2. 输入分「缓存命中」和「缓存未命中」两档，命中价通常只有未命中的 1/10~1/50。
    3. 峰谷价用 peak_multiplier 表示：闲时乘 1.0，高峰乘该倍数。
    4. 月账单 = 未命中输入 + 命中输入 + 输出 三部分相加。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    """一个模型的价格卡。字段顺序固定，避免调用时把输入输出写反。"""

    miss: float            # 缓存未命中的输入价
    hit: float             # 缓存命中的输入价
    out: float             # 输出价
    peak: float = 1.0      # 高峰时段倍数；1.0 表示该平台没有峰谷价


# 2026-12-03 各官网价格，元/百万 tokens
PRICES = {
    # DeepSeek:表内写闲时价，peak=2 表示高峰翻倍(等于说闲时就是半价)
    "DeepSeek-V4.1-Flash": Price(1.0, 0.02, 4.0, 2.0),
    "DeepSeek-V4-Pro": Price(4.5, 0.15, 13.5, 2.0),
    # 智谱
    "GLM-5.3 / 5.4": Price(8.0, 2.0, 28.0),
    "GLM-5.3-Flash": Price(0.8, 0.23, 2.8),
    # 月之暗面
    "Kimi K3": Price(20.0, 2.0, 100.0),
    "Kimi K3.1 Pro": Price(13.0, 1.3, 68.0),
    "Kimi K2.7-Code": Price(6.5, 1.3, 27.0),
    # 阿里云百炼（夜间 22:00-08:00 另有 4~5 折，见文章正文）
    "Qwen3.8-Max": Price(12.0, 1.5, 36.0),
    "Qwen3.8-Flash": Price(0.8, 0.1, 2.7),
    # 字节火山方舟
    "Doubao-Seed-2.1-pro": Price(6.0, 1.2, 30.0),
    "Doubao-Seed-2.1-turbo": Price(3.0, 0.6, 15.0),
    # MiniMax(只列官方公布了缓存命中价的型号)
    "MiniMax M3.1-Flash": Price(1.0, 0.1, 4.0),
    # 美团 LongCat
    "LongCat-2.5": Price(2.0, 0.04, 8.0),
}


def monthly_cost(p: Price, miss_m: float, hit_m: float, out_m: float, peak_share: float) -> float:
    """算一个月要花多少钱。

    miss_m / hit_m / out_m 的单位都是「百万 tokens」。
    peak_share 是落在高峰时段的调用占比（0~1），用来在闲时价和高峰价之间加权。
    """
    # 高峰部分的倍数：占比 p 时，平均倍数 = (1-p)*1 + p*peak
    multiplier = (1 - peak_share) + peak_share * p.peak
    # 三项分别乘单价再相加，最后统一乘峰谷倍数
    return (miss_m * p.miss + hit_m * p.hit + out_m * p.out) * multiplier


def main() -> None:
    # 假设的月用量：1 亿输入 + 1000 万输出，其中 80% 输入命中缓存
    miss_m, hit_m, out_m = 20.0, 80.0, 10.0
    total_m = miss_m + hit_m + out_m  # 1.1 亿 tokens = 110 个「百万」

    print(f"月用量:输入 {miss_m + hit_m:.0f}M(命中率 80%) + 输出 {out_m:.0f}M = {total_m:.0f}M tokens\n")
    print(f"{'模型':<24}{'闲时(元)':>11}{'高峰(元)':>11}{'闲时单价':>12}")
    print("-" * 60)

    rows = []
    for name, p in PRICES.items():
        # 0% 落峰 = 全部跑在闲时；100% 落峰 = 全部跑在高峰
        low = monthly_cost(p, miss_m, hit_m, out_m, 0.0)
        high = monthly_cost(p, miss_m, hit_m, out_m, 1.0)
        rows.append((low, name, high, low / total_m))

    for low, name, high, unit in sorted(rows):
        print(f"{name:<24}{low:>11.2f}{high:>11.2f}{unit:>10.2f}元/M")


if __name__ == "__main__":
    main()
