# -*- coding: utf-8 -*-
"""市场情绪周期指数（0~100）。

把情绪统计页已有的 6 项原始指标各自用**固定刻度**线性映射到 0~100，
再按权重加权（缺失项剔除后按剩余权重归一）：

==========  ======  ==================================================
分项         权重    原始输入（越大越热的直接映，压力类反向）
==========  ======  ==================================================
涨停强度     20%     涨停家数
跌停压力     18%     跌停家数（反向）
封板意愿     14%     炸板率（反向：炸板率越高，封板意愿越差）
赚钱效应     18%     昨日涨停股今日收盘溢价率（%）
涨跌广度     18%     上涨家数 ÷ (上涨 + 下跌)（全市场，含平盘不计入分母）
连板高度     12%     最高连板数
==========  ======  ==================================================

刻度来自截至 2026-12-15 的近 250 个交易日实测分位数（见 README §2.16），
是一套**可解释的固定尺子**，不是 rolling percentile，也不做涨跌预测：
分数只描述「当日盘面情绪在历史刻度上的位置」。

设计约定
--------
- 分项得分 = ``np.interp`` 式分段线性（锚点外夹到 0/100），保留 1 位小数；
- 综合得分 = Σ(权重 × 分项得分) ÷ Σ(可用权重)；缺失项保留在 ``parts``
  里（``score=None``）并在 ``missing`` 中列出，不拿 50 分硬填；
- 涨跌家数合计为 0 / 炸板率无定义 / 昨日无涨停（或全部停牌）→ 对应分项缺失；
- 涨停 0 家、连板高度 0 是**有效的极冷读数**（记 0 分），不当缺失。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

CYCLE_VERSION = "v1"

# 锚点：((原始指标值, 对应得分), ...)，x 必须递增，两端之外夹到 0/100。
# 「只」「%」「板」均为人类可读单位；breadth 用百分数（0~100）。
CYCLE_FACTORS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "limit_up", "label": "涨停强度", "weight": 20,
        "anchors": ((20, 0), (35, 20), (50, 36), (65, 50), (85, 68),
                    (110, 86), (150, 100)),
        "unit": "只",
    },
    {
        "key": "limit_down", "label": "跌停压力", "weight": 18,
        "anchors": ((0, 100), (1, 95), (3, 88), (6, 78), (10, 68), (15, 55),
                    (22, 40), (35, 22), (55, 10), (80, 3), (120, 0)),
        "unit": "只",
    },
    {
        "key": "broken_rate", "label": "封板意愿", "weight": 14,
        "anchors": ((8, 100), (14, 90), (20, 75), (29, 58), (36, 42),
                    (43, 26), (50, 12), (60, 3), (70, 0)),
        "unit": "%",
    },
    {
        "key": "prem_close", "label": "赚钱效应", "weight": 18,
        "anchors": ((-3.5, 0), (-2, 18), (-1, 32), (0, 45), (1, 55), (2, 66),
                    (3.5, 82), (5, 94), (7, 100)),
        "unit": "%",
    },
    {
        "key": "breadth", "label": "涨跌广度", "weight": 18,
        "anchors": ((5, 0), (15, 8), (25, 22), (35, 36), (45, 50), (55, 64),
                    (65, 78), (80, 92), (95, 100)),
        "unit": "%",
    },
    {
        "key": "max_streak", "label": "连板高度", "weight": 12,
        "anchors": ((1, 0), (2, 15), (3, 32), (4, 45), (5, 55), (7, 74),
                    (9, 88), (12, 100)),
        "unit": "板",
    },
)

# 分数区间 → 周期阶段（上界不含；最后一段到 100）
CYCLE_PHASES: Tuple[Dict[str, Any], ...] = (
    {"name": "冰点", "upper": 20.0,
     "desc": "情绪冰点：亏钱效应极致，留意修复信号"},
    {"name": "退潮", "upper": 40.0,
     "desc": "情绪退潮：防御为主，等待冰点确认后的修复"},
    {"name": "分歧", "upper": 60.0,
     "desc": "多空分歧：结构性行情，聚焦主线"},
    {"name": "发酵", "upper": 80.0,
     "desc": "情绪发酵：赚钱效应回暖，可顺势跟随"},
    {"name": "高潮", "upper": 100.01,
     "desc": "情绪高潮：警惕一致后的分歧与退潮"},
)

CYCLE_NOTE = (
    "情绪周期指数为 6 项指标固定刻度的经验映射（0~100，越高越热），"
    "只描述当日情绪位置，不构成涨跌预测"
)


def _interp(x: float, anchors: Sequence[Tuple[float, float]]) -> float:
    """分段线性映射，锚点外夹到端点得分。"""
    if x <= anchors[0][0]:
        return float(anchors[0][1])
    if x >= anchors[-1][0]:
        return float(anchors[-1][1])
    for (x0, y0), (x1, y1) in zip(anchors, anchors[1:]):
        if x <= x1:
            if x1 == x0:
                return float(y1)
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return float(anchors[-1][1])


def _num(v: float) -> str:
    """锚点值转短文本：42.0 → 42 / -3.5 → -3.5。"""
    return f"{round(float(v), 2):g}"


def _rule_text(factor: Dict[str, Any]) -> str:
    unit = factor["unit"]
    return " · ".join(
        f"{_num(x)}{unit}→{_num(y)}" for x, y in factor["anchors"]
    )


def _phase_of(score: float) -> Tuple[int, Dict[str, Any]]:
    for i, p in enumerate(CYCLE_PHASES):
        if score < p["upper"]:
            return i, p
    return len(CYCLE_PHASES) - 1, CYCLE_PHASES[-1]


def cycle_direction(delta_1d: Optional[float]) -> Optional[str]:
    """单日变化 → 方向（±1 分以内视为持平）。"""
    if delta_1d is None:
        return None
    if delta_1d >= 1.0:
        return "升温"
    if delta_1d <= -1.0:
        return "降温"
    return "持平"


def cycle_index(
    *,
    limit_up: Optional[int],
    limit_down: Optional[int],
    broken_rate: Optional[float],
    prem_close: Optional[float],
    advance: Optional[int],
    decline: Optional[int],
    max_streak: Optional[int],
) -> Dict[str, Any]:
    """合成情绪周期指数。

    :param limit_up: 涨停家数（家）
    :param limit_down: 跌停家数（家）
    :param broken_rate: 炸板率（小数，0.4167 = 41.67%；None = 无定义）
    :param prem_close: 昨日涨停股今日收盘溢价率（%，None = 无昨涨停样本）
    :param advance: 上涨家数
    :param decline: 下跌家数
    :param max_streak: 最高连板数（无涨停记 0）
    :returns: ``score`` / ``phase`` / ``phase_index`` / ``phase_desc`` /
        ``parts`` / ``missing`` / ``weights_used`` / ``version`` / ``note``；
        ``delta_1d`` / ``delta_5d`` / ``direction`` 由调用方按趋势补齐（默认 None）。
    """
    # 原始单位（与 API metrics 一致）：炸板率小数、溢价率 %、广度小数
    adv = None if advance is None else int(advance)
    dec = None if decline is None else int(decline)
    breadth_raw: Optional[float] = None
    if adv is not None and dec is not None and (adv + dec) > 0:
        breadth_raw = adv / float(adv + dec)

    raw: Dict[str, Optional[float]] = {
        "limit_up": None if limit_up is None else int(limit_up),
        "limit_down": None if limit_down is None else int(limit_down),
        "broken_rate": None if broken_rate is None else float(broken_rate),
        "prem_close": None if prem_close is None else float(prem_close),
        "breadth": breadth_raw,
        "max_streak": None if max_streak is None else int(max_streak),
    }

    # 映射到「人类单位」（炸板率、广度 ×100；溢价率本身就是 %）
    mapped: Dict[str, Optional[float]] = {
        "limit_up": raw["limit_up"],
        "limit_down": raw["limit_down"],
        "broken_rate": (None if raw["broken_rate"] is None
                        else raw["broken_rate"] * 100.0),
        "prem_close": raw["prem_close"],
        "breadth": (None if breadth_raw is None else breadth_raw * 100.0),
        "max_streak": raw["max_streak"],
    }

    def _value_txt(key: str) -> str:
        v = raw[key]
        if v is None:
            return "—"
        if key == "limit_up":
            return f"涨停 {int(v)} 只"
        if key == "limit_down":
            return f"跌停 {int(v)} 只"
        if key == "broken_rate":
            return f"炸板率 {v * 100.0:.1f}%"
        if key == "prem_close":
            return f"昨涨停今收 {v:+.2f}%"
        if key == "breadth":
            return (f"涨占比 {breadth_raw * 100.0:.1f}%"
                    f"（涨 {adv} / 跌 {dec}）")
        if key == "max_streak":
            return f"最高 {int(v)} 板"
        return str(v)

    parts: List[Dict[str, Any]] = []
    missing: List[str] = []
    w_used = 0
    acc = 0.0
    for f in CYCLE_FACTORS:
        key = f["key"]
        m = mapped[key]
        if m is None:
            parts.append({
                "key": key, "label": f["label"], "weight": int(f["weight"]),
                "score": None, "weighted": None,
                "raw": None, "raw_txt": "—",
                "rule": _rule_text(f), "missing": True,
            })
            missing.append(f["label"])
            continue
        sc = round(_interp(float(m), f["anchors"]), 1)
        w = int(f["weight"])
        w_used += w
        acc += w * sc
        parts.append({
            "key": key, "label": f["label"], "weight": w,
            "score": sc, "weighted": round(w * sc, 1),
            "raw": raw[key], "raw_txt": _value_txt(key),
            "rule": _rule_text(f), "missing": False,
        })

    if w_used <= 0:
        return {
            "version": CYCLE_VERSION,
            "score": None, "phase": None, "phase_index": None,
            "phase_desc": None, "delta_1d": None, "delta_5d": None,
            "direction": None, "parts": parts, "missing": missing,
            "weights_used": 0, "note": CYCLE_NOTE,
        }

    score = round(acc / w_used, 1)
    p_idx, phase = _phase_of(score)
    return {
        "version": CYCLE_VERSION,
        "score": score,
        "phase": phase["name"],
        "phase_index": p_idx,
        "phase_desc": phase["desc"],
        "delta_1d": None,
        "delta_5d": None,
        "direction": None,
        "parts": parts,
        "missing": missing,
        "weights_used": w_used,
        "note": CYCLE_NOTE,
    }
