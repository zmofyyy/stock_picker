"""行情缓存、放量选股、K 线与追踪估值服务。"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .boards import BoardIndex
from .cycle import CYCLE_NOTE, cycle_direction, cycle_index
from .config import CACHE_DIR, Config
from .concepts import ConceptIndex
from .industry import IndustryIndex
from .limits import (
    factor_label,
    is_st_name,
    is_st_or_delisting,
    limit_factor,
    limit_masks,
    seal_shape,
)
from .names import NameIndex
from .shares import FloatShareIndex
from .divfactor import DivFactorIndex, build_factor_series, step_factor
from .tdx_formula import FORMULA_TYPES, TYPE_LABELS, TdxFormula, TdxFormulaError
from .watchblocks import WatchBlockIndex
from .tdx_reader import (
    BARS_COLUMNS,
    CACHE_DTYPES,
    DAY_DTYPE,
    TdxReader,
    board_of,
    is_a_share,
    normalize_code,
    split_code,
)

BARS_FILE = "bars.parquet"
META_FILE = "bars_meta.json"

#: 全部可选板块（顺序即界面展示顺序）
BOARD_ORDER = ("主板", "创业板", "科创板", "北交所")

#: 默认排除的板块：科创板（688/689）、创业板（300/301）、北交所
DEFAULT_EXCLUDED_BOARDS = ("科创板", "创业板", "北交所")

#: 「每只股票截至某日的 K 线根数」的记忆化上限。全历史下这是按需实时算的
#: （5605 次 searchsorted），结果只有 5605 个 int32，所以可以多留几份。
MAX_BARCOUNT_CACHE = 32

#: 连板判定的回溯窗口（交易日）。A 股历史上最长的连板记录在 30 板上下，
#: 留 60 根足以覆盖任何真实连板链；万一某只股票在窗口内从头到尾都涨停
#: （不可能发生，但要有下界），它的连板数会被截断并由 ``capped`` 标记出来。
STREAK_WINDOW = 60

#: 交易所取值
MARKET_ORDER = ("sh", "sz", "bj")


def as_multi(v) -> List[str]:
    """把 ``"sh,sz"`` / ``["sh","sz"]`` / ``"sh sz"`` / ``"主板、创业板"`` 统一成列表。

    专门拦「裸字符串被当成可迭代对象逐字符拆开」这个坑：``[b for b in "主板"]``
    会得到 ``['主', '板']``，然后静默匹配不到任何板块、返回空结果。
    """
    if v is None:
        return []
    if isinstance(v, str):
        s = v.replace("，", ",").replace("、", ",").replace(";", ",")
        return [t for t in s.replace(" ", ",").split(",") if t]
    return [str(t) for t in v]


def ymd_to_iso(v: int | str) -> str:
    s = str(int(v))
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else s


def iso_to_ymd(v: str) -> int:
    return int(str(v).replace("-", "").replace("/", ""))


def fmt_amount_yi(amount: float) -> float:
    """元 -> 亿元。"""
    return round(float(amount) / 1e8, 3)


def fmt_ts(ts: float) -> Optional[str]:
    """POSIX 时间戳 -> ``YYYY-MM-DD HH:MM:SS``（0 / 空值返回 None）。"""
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")


class MarketService:
    """把读取层、缓存、选股、估值串起来的服务对象。"""

    def __init__(
        self,
        config: Config,
        reader: TdxReader,
        names: NameIndex,
        industries: Optional[IndustryIndex] = None,
        concepts: Optional[ConceptIndex] = None,
    ) -> None:
        self.config = config
        self.reader = reader
        self.names = names
        self.cache_dir = CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.industries = industries or IndustryIndex(
            config.get("tdx_dir"), cache_file=CACHE_DIR.parent / "industries.json"
        )
        try:
            self.industries.load(force=False)
        except Exception:
            pass
        self.concepts = concepts or ConceptIndex(
            config.get("tdx_dir"), cache_file=CACHE_DIR.parent / "concepts.json"
        )
        try:
            self.concepts.load(force=False)
        except Exception:
            pass
        self.shares = FloatShareIndex(
            config.get("tdx_dir"), cache_file=CACHE_DIR.parent / "float_shares.json"
        )
        try:
            self.shares.load(force=False)
        except Exception:
            pass
        self.boards = BoardIndex(
            config.get("tdx_dir"), cache_file=CACHE_DIR.parent / "boards.json"
        )
        try:
            self.boards.load(force=False)
        except Exception:
            pass
        #: 用户自建的自选板块（T0002/blocknew），与 boards 完全独立：
        #: 前者是通达信自带分类，后者是用户手工维护、会随增删而变。
        self.watch_blocks = WatchBlockIndex(
            config.get("tdx_dir"), cache_file=CACHE_DIR.parent / "watch_blocks.json"
        )
        try:
            self.watch_blocks.load(force=False)
        except Exception:
            pass
        #: 除权除息事件表（gbbq 的 category=1）：给「偏离度」附图折算前复权用。
        #: 行情缓存里的 close/amount/volume 都是**不复权**原始值，要统一折算
        #: 才能跨除权日比较（详见 divfactor.py 与 _bias 的 docstring）。
        self.div_factors = DivFactorIndex(
            config.get("tdx_dir"), cache_file=CACHE_DIR.parent / "div_factors.json"
        )
        try:
            self.div_factors.load(force=False)
        except Exception:
            pass
        self._bars: Optional[pd.DataFrame] = None
        #: 板块指数日线尾部：``{指数代码: (文件 mtime, DataFrame)}`` —— 指数不在
        #: 主缓存里（那里只有 A 股正股），单独读且按 mtime 记忆化。
        self._index_cache: Dict[str, Any] = {}
        #: 全市场唯一交易日（升序 int32），随行情缓存失效
        self._all_dates: Optional[np.ndarray] = None
        #: 「每只股票截至某日的 K 线根数」按需算、按日期记忆化
        self._barcount_cache: "OrderedDict[int, np.ndarray]" = OrderedDict()
        #: 每只股票在长表里的起始行号（按 category 码索引）
        self._group_bounds_cache: Optional[np.ndarray] = None
        #: code -> 板块
        self._board_cache: Dict[str, str] = {}
        self._lock = threading.RLock()
        # 重建缓存可能同时来自「启动预加载」和用户手点「刷新数据」，串行化避免并发写 parquet
        self._refresh_lock = threading.Lock()
        #: 通达信量化公式引擎（tqcenter）。按需懒建 —— 它要求 TdxW.exe 正在运行，
        #: 所以不在启动时连接，只有真正点开「通达信策略」时才建。
        self._tdx_formula: Optional[TdxFormula] = None
        self._tdx_formula_key: Optional[tuple] = None

    # ------------------------------------------------------------------
    # 缓存
    # ------------------------------------------------------------------
    @property
    def bars_path(self) -> Path:
        return self.cache_dir / BARS_FILE

    @property
    def meta_path(self) -> Path:
        return self.cache_dir / META_FILE

    def meta(self) -> Dict[str, Any]:
        if self.meta_path.is_file():
            try:
                return json.loads(self.meta_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def has_cache(self) -> bool:
        return self.bars_path.is_file() and self.bars_path.stat().st_size > 0

    @staticmethod
    def _coerce_bars_dtypes(df: pd.DataFrame) -> pd.DataFrame:
        """把长表的列对齐到 :data:`CACHE_DTYPES`。

        新写出的缓存已经是目标 dtype（这一步几乎不做事）；但**旧缓存**（如
        ``cache_bars=260`` 时代落盘的）``code`` 是 object 字符串、价格是
        float64，直接读进来会让 ``df["code"].cat.codes`` 崩掉，所以统一兜一层。
        只对**不一致的列**做 astype，避免白复制一遍 1700 万行。
        """
        if len(df) == 0:
            return df
        for col, dt in CACHE_DTYPES.items():
            if col in df.columns and str(df[col].dtype) != dt:
                df[col] = df[col].astype(dt)
        if "code" in df.columns and not isinstance(df["code"].dtype, pd.CategoricalDtype):
            df["code"] = df["code"].astype("category")
        return df

    def bars(self) -> pd.DataFrame:
        """返回内存中的长表（``code`` + OHLCV + ``pct``），惰性加载。

        保证：``code`` 为 category、按 ``(code, date)`` 升序、dtype 见
        :data:`CACHE_DTYPES`。下面的切片类算法（``_group_bounds`` /
        ``_attach_volume_stats``）都依赖这三点。
        """
        with self._lock:
            if self._bars is None:
                if not self.has_cache():
                    self._bars = pd.DataFrame(
                        columns=[
                            "code", "date", "open", "high", "low", "close",
                            "volume", "amount", "pct",
                        ]
                    )
                else:
                    self._bars = self._coerce_bars_dtypes(
                        pd.read_parquet(self.bars_path)
                    )
            return self._bars

    def invalidate(self) -> None:
        with self._lock:
            self._bars = None
            self._all_dates = None
            self._barcount_cache.clear()
            self._group_bounds_cache = None
            self._index_cache.clear()

    def refresh(
        self, progress: Optional[Callable[[Dict[str, Any]], None]] = None
    ) -> Dict[str, Any]:
        """重新读取全市场日线并重建缓存。

        可能被「启动预加载」与手点「刷新数据」同时触发，这里串行化，
        避免两个线程同时写 ``bars.parquet``。
        """
        with self._refresh_lock:
            return self._refresh_impl(progress=progress)

    def _refresh_impl(
        self, progress: Optional[Callable[[Dict[str, Any]], None]] = None
    ) -> Dict[str, Any]:
        """真正读取并落盘的部分；外部一律走 :meth:`refresh`。"""
        started = time.perf_counter()
        codes = self.reader.list_codes(a_share_only=True)
        # 行业表 / 概念板块与行情缓存相互独立，但一起刷新可保证口径同步
        # （各表都有源文件 mtime+size 校验，不会重复解析）
        try:
            self.industries.load(force=False)
        except Exception:
            pass
        try:
            self.concepts.load(force=False)
        except Exception:
            pass

        def _cb(done: int, total: int, code: str) -> None:
            if progress:
                progress(
                    {
                        "phase": "read",
                        "done": done,
                        "total": total,
                        "current": code,
                        "message": f"读取 {code}（{done}/{total}）",
                    }
                )

        if progress:
            progress({"phase": "scan", "message": f"发现 {len(codes)} 只 A 股，开始读取…"})

        # cache_bars <= 0 表示不限制，读入 .day 的全部历史
        tail_cfg = int(self.config.get("cache_bars", 0) or 0)
        tail = tail_cfg if tail_cfg > 0 else None
        table, stats = self.reader.read_many_bars(codes, tail=tail, progress=_cb)
        if len(table) == 0:
            return {"ok": False, "reason": "未读取到任何数据", "codes": len(codes)}

        if progress:
            progress({"phase": "compute", "message": "计算涨跌幅并落盘…"})

        # read_many_bars 已保证 (code, date) 有序，但这点很关键（下面所有
        # 「按股票切片」的算法都依赖它），所以还是廉价地校验一遍，真乱序才排。
        codes_arr = table["code"].cat.codes.to_numpy()
        dates_arr = table["date"].to_numpy()
        sorted_ok = bool(
            (codes_arr[1:] >= codes_arr[:-1]).all()
            and not ((dates_arr[1:] < dates_arr[:-1]) & (codes_arr[1:] == codes_arr[:-1])).any()
        )
        if not sorted_ok:
            table = table.sort_values(["code", "date"]).reset_index(drop=True)
            codes_arr = table["code"].cat.codes.to_numpy()

        # pct 用 float64 算完再降精度，避免在 float32 上做除法后累计误差
        close64 = table["close"].astype("float64")
        prev = close64.groupby(codes_arr, sort=False).shift(1)
        table["pct"] = (close64 / prev - 1.0).astype("float32")
        del close64, prev

        tmp = self.bars_path.with_suffix(".parquet.tmp")
        table.to_parquet(tmp, index=False)
        tmp.replace(self.bars_path)

        counts = table.groupby("code", sort=False, observed=True).size()
        last_date = int(table["date"].max())
        first_date = int(table["date"].min())
        meta = {
            "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed": round(time.perf_counter() - started, 2),
            "codes_total": len(codes),
            "codes_loaded": int(table["code"].nunique()),
            "rows": int(len(table)),
            "bars_per_code": tail if tail else 0,          # 0 = 全历史
            "bars_per_code_avg": int(round(float(counts.mean()))),
            "bars_per_code_max": int(counts.max()),
            "first_date": ymd_to_iso(first_date),
            "file_mb": round(self.bars_path.stat().st_size / 1e6, 1),
            "last_date": ymd_to_iso(last_date),
            "last_date_int": last_date,
            "reader_mode": self.reader.mode,
            "read_by_mode": stats.by_mode,
            "failed": len(stats.failed),
            "failed_sample": stats.failed[:30],
        }
        self.meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.invalidate()
        if progress:
            progress({"phase": "done", "message": "缓存完成", **meta})
        return {"ok": True, **meta}

    # ------------------------------------------------------------------
    # 启动预加载（把本地已存在的数据全部载入）
    # ------------------------------------------------------------------
    def source_mtime(self) -> float:
        """本地 ``lday`` 目录下最新一个 ``.day`` 的 mtime。

        用 ``os.scandir`` 顺手取 ``DirEntry.stat()``，9741 个文件只遍历不额外 open，
        实测 30ms 量级 —— 比逐文件真读一遍便宜得多。
        """
        newest = 0.0
        for market in ("sh", "sz", "bj"):
            d = self.reader.daily_dir(market)
            if d is None or not d.is_dir():
                continue
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        if not entry.name.endswith(".day"):
                            continue
                        try:
                            m = entry.stat().st_mtime
                        except OSError:
                            continue
                        if m > newest:
                            newest = m
            except OSError:
                continue
        return newest

    def cache_freshness(self) -> Dict[str, Any]:
        """判断行情缓存相对本地通达信数据是否过期。"""
        out: Dict[str, Any] = {
            "exists": self.has_cache(),
            "stale": True,
            "reason": "",
            "cache_built_at": None,
            "cache_last_date": None,
            "cache_mtime": None,
            "source_mtime": None,
        }
        if not self.has_cache():
            out["reason"] = "缓存不存在（首次运行）"
            out["source_mtime"] = fmt_ts(self.source_mtime())
            return out
        meta = self.meta()
        out["cache_built_at"] = meta.get("built_at")
        out["cache_last_date"] = meta.get("last_date")

        # 缓存口径也要对：只比 mtime 的话，把 cache_bars 从 260 改成 0（全历史）
        # 后旧缓存依然「比源数据新」，永远不重建 —— 日期控件就还是只能选最近一年。
        want = int(self.config.get("cache_bars", 0) or 0)
        got = int(meta.get("bars_per_code", -1) or 0)
        if want != got:
            out["reason"] = (
                f"缓存历史深度与配置不一致（缓存 {got or '全历史'} 根 / "
                f"配置 {want or '全历史'} 根），需重建"
            )
            out["source_mtime"] = fmt_ts(self.source_mtime())
            return out

        try:
            cache_mtime = self.bars_path.stat().st_mtime
        except OSError:
            out["reason"] = "缓存不可读"
            return out
        src = self.source_mtime()
        out["cache_mtime"] = fmt_ts(cache_mtime)
        out["source_mtime"] = fmt_ts(src)
        # 容忍 1 秒文件系统时间戳粒度
        if src > cache_mtime + 1:
            out["reason"] = f"本地行情比缓存新（{fmt_ts(src)} > {fmt_ts(cache_mtime)}）"
            return out
        out["stale"] = False
        out["reason"] = "缓存已是最新"
        return out

    def preload(
        self,
        progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        refresh_if_stale: bool = True,
    ) -> Dict[str, Any]:
        """启动即预加载：把本地**已存在**的数据全部载入就绪。

        顺序：名称表 → 行业 → 概念 → 板块目录 → 流通股本 → 行情缓存（缺失/过期则
        重建）→ 交易日索引。每一步都记进 ``steps``，供前端显示与人查证。
        """
        started = time.perf_counter()
        steps: List[Dict[str, Any]] = []

        def _step(name: str, ok: bool = True, **extra: Any) -> Dict[str, Any]:
            item: Dict[str, Any] = {"step": name, "ok": bool(ok), **extra}
            steps.append(item)
            if progress:
                progress(
                    {
                        "phase": "preload",
                        "step": name,
                        "message": f"预加载 {name}…",
                        **extra,
                    }
                )
            return item

        def _try(name: str, fn: Callable[[], Any], summarize: Callable[[Any], Dict[str, Any]]):
            try:
                raw = fn()
                return _step(name, ok=True, **summarize(raw))
            except Exception as exc:  # 单项失败不该阻断整体启动
                return _step(name, ok=False, error=f"{type(exc).__name__}: {exc}")

        _try("名称表", lambda: self.names.load(force=False),
             lambda _: {"size": self.names.size})
        _try("行业分类", lambda: self.industries.load(force=False),
             lambda _: {"codes": self.industries.size, "l2": len(self.industries.l2_names())})
        _try("概念板块", lambda: self.concepts.load(force=False),
             lambda _: {"concepts": self.concepts.concept_count, "codes": self.concepts.size})
        _try("板块目录", lambda: self.boards.load(force=False),
             lambda _: {
                 "boards": self.boards.size,
                 "with_members": int((self.boards.meta or {}).get("boards_with_members") or 0),
             })
        _try("自选板块", lambda: self.watch_blocks.load(force=False),
             lambda _: {
                 "blocks": self.watch_blocks.size,
                 "with_members": int((self.watch_blocks.meta or {}).get("blocks_with_members") or 0),
             })
        _try("流通股本", lambda: self.shares.load(force=False),
             lambda _: {"codes": int((self.shares.info() or {}).get("size") or 0)})
        _try("复权因子", lambda: self.div_factors.load(force=False),
             lambda _: {
                 "codes": self.div_factors.size(),
                 "events": int((self.div_factors.meta or {}).get("events") or 0),
             })

        # 行情缓存：不存在或过期时重建（这一步最慢，8~10s）。
        # 整段拿住重建锁，并在锁内重新判一次新旧 —— 否则可能与手点「刷新数据」
        # 同时往同一个 .parquet.tmp 里写。
        with self._refresh_lock:
            fresh = self.cache_freshness()
            rebuilt = False
            rebuild_error = None
            if (not fresh["exists"]) or (refresh_if_stale and fresh["stale"]):
                try:
                    res = self._refresh_impl(progress=progress)
                    rebuilt = bool(res.get("ok"))
                    if not rebuilt:
                        rebuild_error = res.get("reason") or "重建失败"
                    _step(
                        "行情缓存",
                        ok=rebuilt,
                        rebuilt=rebuilt,
                        reason=fresh["reason"],
                        **({"error": rebuild_error} if rebuild_error else {}),
                        **{
                            k: res.get(k)
                            for k in ("codes_loaded", "rows", "last_date", "elapsed")
                            if res.get(k) is not None
                        },
                    )
                except Exception as exc:
                    rebuilt = False
                    rebuild_error = f"{type(exc).__name__}: {exc}"
                    _step("行情缓存", ok=False, rebuilt=False,
                          reason=fresh["reason"], error=rebuild_error)
            else:
                _step("行情缓存", ok=True, rebuilt=False, reason=fresh["reason"])

        df = self.bars()
        codes_loaded = int(df["code"].nunique()) if len(df) else 0
        _step("内存行情", ok=len(df) > 0, rows=int(len(df)), codes=codes_loaded,
              last_date=self.latest_date())

        # 均量/根数都不落列了（按需实时算），这里只把「交易日索引」预热好 ——
        # 选股与日期控件都要用，300ms 左右，开页就不用等。
        try:
            dates = self.all_dates()
            self._group_bounds()
            _step(
                "交易日索引",
                ok=len(dates) > 0,
                trade_dates=int(len(dates)),
                first_date=ymd_to_iso(int(dates[0])) if len(dates) else None,
                last_date=ymd_to_iso(int(dates[-1])) if len(dates) else None,
            )
        except Exception as exc:
            _step("交易日索引", ok=False, error=f"{type(exc).__name__}: {exc}")

        meta = self.meta()
        return {
            "ok": len(df) > 0,
            "elapsed": round(time.perf_counter() - started, 2),
            "rebuilt": rebuilt,
            "rebuild_error": rebuild_error,
            "cache_reason": fresh["reason"],
            "codes_loaded": codes_loaded,
            "rows": int(len(df)),
            "last_date": self.latest_date() or meta.get("last_date"),
            "indexes": {
                "names": self.names.size,
                "industries": self.industries.size,
                "concepts": self.concepts.concept_count,
                "boards": self.boards.size,
                "watch_blocks": self.watch_blocks.size,
                "float_shares": int((self.shares.info() or {}).get("size") or 0),
            },
            "steps": steps,
        }

    # ------------------------------------------------------------------
    # 统计辅助
    # ------------------------------------------------------------------
    def _group_bounds(self) -> np.ndarray:
        """每只股票在长表里的**起始行号**（按 category 码索引）。

        依赖 ``bars()`` 按 ``(code, date)`` 有序 —— 重建缓存时已校验过。
        """
        with self._lock:
            if self._group_bounds_cache is not None:
                return self._group_bounds_cache
            df = self.bars()
            codes = df["code"].cat.codes.to_numpy()
            n_cat = len(df["code"].cat.categories)
            out = np.full(n_cat, -1, dtype="int64")
            if len(codes):
                # 同一股票的行走在连续区间里（已按 code 有序），段首即切片起点
                starts = np.flatnonzero(np.r_[True, codes[1:] != codes[:-1]])
                out[codes[starts]] = starts
            self._group_bounds_cache = out
            return out

    def all_dates(self) -> np.ndarray:
        """全市场唯一交易日（升序 int32 数组），随行情缓存失效。"""
        with self._lock:
            if self._all_dates is None:
                df = self.bars()
                if len(df) == 0:
                    self._all_dates = np.empty(0, dtype="int32")
                else:
                    self._all_dates = np.unique(df["date"].to_numpy())
            return self._all_dates

    def _category_bar_counts(self, upto: int) -> np.ndarray:
        """每只股票**截至 ``upto``（含）**的 K 线根数，按 category 码索引。

        这就是原先 ``bar_total`` 想表达的东西，但**不落列**：全历史下
        ``bar_total`` 是 1700 万行的 int64（约 136MB），而这里只在 5605 个
        类别上算一次 searchsorted，结果仅 5605 个 int32（22KB）。
        """
        with self._lock:
            hit = self._barcount_cache.get(upto)
            if hit is not None:
                self._barcount_cache.move_to_end(upto)
                return hit
            df = self.bars()
            n_cat = len(df["code"].cat.categories)
            out = np.zeros(n_cat, dtype="int32")
            if len(df) != 0:
                codes = df["code"].cat.codes.to_numpy()
                dates = df["date"].to_numpy()
                starts = np.flatnonzero(np.r_[True, codes[1:] != codes[:-1]])
                ends = np.r_[starts[1:], len(codes)]
                out[codes[starts]] = [
                    int(np.searchsorted(dates[s:e], upto, "right"))
                    for s, e in zip(starts, ends)
                ]
            self._barcount_cache[upto] = out
            while len(self._barcount_cache) > MAX_BARCOUNT_CACHE:
                self._barcount_cache.popitem(last=False)
            return out

    def _rows_in_window(
        self, sel_dates: np.ndarray, cat_ok: np.ndarray
    ) -> np.ndarray:
        """挑出「日期落在 ``sel_dates`` 且类别通过 ``cat_ok``」的行号。

        这两步都在 numpy 层做行级布尔运算；``cat_ok`` 先在 5605 个类别上算好，
        再用 ``cat_ok[cat_codes]`` 展开成行级掩码 —— 避免对 1700 万行逐行
        调 :func:`split_code` / 查 dict。
        """
        df = self.bars()
        date_ok = np.isin(df["date"].to_numpy(), sel_dates)
        if not cat_ok.all():
            date_ok &= cat_ok[df["code"].cat.codes.to_numpy()]
        return np.flatnonzero(date_ok)

    def _attach_volume_stats(
        self, idx: np.ndarray, window: int
    ) -> pd.DataFrame:
        """取出 ``idx`` 这些行，并**只对这几行**补上 ``ma_vol`` / ``vol_ratio``。

        原先是对整张长表做 ``groupby().transform(rolling())``，全历史下要为
        1700 万行建两个新列（约 136MB）并跑一次全市场 rolling。其实选股只用得上
        目标日期那几行，所以改成：
        「该行在本股票切片内的序号 >= window」才有效，均量取它前面 window 根
        （跨股票不串行，故下界夹到本股票的起始行）。求和范围只有
        ``行数 × window``（约 5605×20 = 11 万个元素），代价可以忽略。

        ：param idx: 行号数组，需按股票分组连续（``bars()`` 已按 code 有序）
        """
        df = self.bars()
        window = int(window)
        sub = df.iloc[idx].copy()
        if len(idx) == 0:
            sub["ma_vol"] = np.empty(0, dtype="float64")
            sub["vol_ratio"] = np.empty(0, dtype="float64")
            return sub
        # 这一层只有最多「股票数 × 回看天数」行，把 code 还原成普通字符串，
        # 下游的 map / isin / itertuples 就都跟以前一样是 str，没有 categorical
        # 的各种边界情况（categorical 只用来省那 1700 万行的内存）。
        sub["code"] = sub["code"].astype(object)

        codes = df["code"].cat.codes.to_numpy()
        volume = df["volume"].to_numpy()          # uint32，「股」
        row_code = codes[idx]
        group_start = self._group_bounds()[row_code]

        ma_vol = np.full(len(idx), np.nan, dtype="float64")
        # idx 已按 code 升序 → 同一股票的行在 idx 里也是连续的，按段处理
        seg_start = np.flatnonzero(np.r_[True, row_code[1:] != row_code[:-1]])
        seg_end = np.r_[seg_start[1:], len(idx)]
        for s, e in zip(seg_start, seg_end):
            base = int(group_start[s])            # 本股票切片的起始行
            for t in range(int(s), int(e)):
                i = int(idx[t])
                if i - base >= window:            # 前面凑不齐 window 根 → 均量无效
                    lo = max(base, i - window)
                    ma_vol[t] = float(volume[lo:i].sum()) / window

        sub["ma_vol"] = ma_vol
        vol64 = sub["volume"].to_numpy(dtype="float64")
        with np.errstate(invalid="ignore", divide="ignore"):
            sub["vol_ratio"] = np.where(ma_vol > 0, vol64 / ma_vol, np.nan)
        return sub

    def board_map(self, codes: Sequence[str]) -> Dict[str, str]:
        """``代码 -> 板块``（带缓存；板块由代码前缀唯一决定，不会失效）。"""
        out: Dict[str, str] = {}
        missing: List[str] = []
        for c in codes:
            b = self._board_cache.get(c)
            if b is None:
                missing.append(c)
            else:
                out[c] = b
        if missing:
            for c in missing:
                b = board_of(c)
                self._board_cache[c] = b
                out[c] = b
        return out

    def latest_date(self) -> Optional[str]:
        meta = self.meta()
        if meta.get("last_date"):
            return str(meta["last_date"])
        df = self.bars()
        if len(df) == 0:
            return None
        return ymd_to_iso(int(df["date"].max()))

    def trade_dates(self, n: int = 0) -> List[str]:
        """本地数据覆盖的交易日（升序 ISO）。

        :param n: 只取最后 n 个；``<= 0`` 表示全部（全历史下约 8000 个）。
            前端「指定日期」控件的可选下界就取这里的第一个值，所以默认
            **返回全部**，否则日历会把更早的年份灰掉。
        """
        dates = self.all_dates()
        if n and n > 0:
            dates = dates[-n:]
        return [ymd_to_iso(int(d)) for d in dates]

    def resolve_industries(self, params: Dict[str, Any]) -> List[str]:
        """解析二级行业白名单（``params["industries"]``，可为字符串或列表）。"""
        raw = params.get("industries")
        if raw is None:
            return []
        if isinstance(raw, str):
            raw = [x for x in raw.replace("，", ",").split(",") if x.strip()]
        if not isinstance(raw, (list, tuple, set)):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    def resolve_concepts(self, params: Dict[str, Any]) -> List[str]:
        """解析概念白名单（``params["concepts"]``，可为逗号分隔字符串或列表）。"""
        raw = params.get("concepts")
        if raw is None:
            return []
        if isinstance(raw, str):
            raw = [x for x in raw.replace("，", ",").split(",") if x.strip()]
        if not isinstance(raw, (list, tuple, set)):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    def resolve_boards(self, params: Dict[str, Any], cfg: Dict[str, Any]) -> List[str]:
        """确定本次选股纳入的板块。

        优先级：``params["boards"]``（白名单）> ``params["exclude_boards"]``
        > 配置项 ``screen.exclude_boards``（默认剔除科创板 / 创业板）。
        """
        req = params.get("boards")
        if isinstance(req, list):
            # 显式传入白名单（含空列表）以调用方为准，不静默回退到默认值
            wanted = {str(b) for b in req}
            return [b for b in BOARD_ORDER if b in wanted]
        excl = params.get("exclude_boards")
        if excl is None:
            excl = cfg.get("exclude_boards", list(DEFAULT_EXCLUDED_BOARDS))
        excl_set = {str(b) for b in (excl or [])}
        return [b for b in BOARD_ORDER if b not in excl_set]

    # ------------------------------------------------------------------
    # 选股
    # ------------------------------------------------------------------
    def screen(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """放量选股：成交量 >= N 倍「前 M 日均量」。

        :param params: ``ma_window`` / ``volume_ratio`` / ``lookback_days`` /
            ``date`` / ``min_bars`` / ``max_results`` / ``min_amount`` /
            ``exclude_st`` / ``markets`` / ``boards`` / ``exclude_boards`` /
            ``industries``（二级行业白名单，字符串或列表）/
            ``concepts``（概念白名单，字符串或列表）/ ``concept_mode``
            （``any`` 命中任一即保留，``all`` 需全部命中）
        """
        cfg = self.config.section("screen")
        plan_cfg = self.config.section("plan")
        t_start = time.perf_counter()
        ma_window = int(params.get("ma_window") or cfg.get("ma_window", 20))
        ratio = float(params.get("volume_ratio") or cfg.get("volume_ratio", 2.0))
        lookback = int(params.get("lookback_days") or cfg.get("lookback_days", 1))
        min_bars = int(params.get("min_bars") or cfg.get("min_bars", 30))
        max_results = int(params.get("max_results") or cfg.get("max_results", 300))
        min_amount = float(params.get("min_amount") or cfg.get("min_amount", 0.0) or 0.0)
        # 流通市值上限（亿元）；0 / 空 = 不限
        raw_mcap = params.get("max_float_mcap")
        if raw_mcap is None:
            raw_mcap = cfg.get("max_float_mcap", 0.0)
        max_float_mcap = float(raw_mcap or 0.0)
        exclude_st = params.get("exclude_st")
        if exclude_st is None:
            exclude_st = cfg.get("exclude_st", True)
        markets = params.get("markets") or cfg.get("markets") or ["sh", "sz", "bj"]
        markets = [str(m).lower() for m in markets]
        boards = self.resolve_boards(params, cfg)
        industries = self.resolve_industries(params)
        concepts = self.resolve_concepts(params)
        concept_mode = str(params.get("concept_mode") or "any").lower()
        if concept_mode not in ("any", "all"):
            concept_mode = "any"
        target_date = params.get("date")
        sell_profit = float(params.get("sell_profit") or plan_cfg.get("sell_profit", 0.045))
        buy_discount = float(params.get("buy_discount") or plan_cfg.get("buy_discount", 0.0))
        #: ``codes`` = 外部（通达信公式引擎）给定的命中白名单。给了它就**不做量比
        #: 筛选** —— 策略本身就是条件，量比只作展示列；市值/ST/行业/概念/板块等
        #: 过滤照旧生效，于是「通达信策略」与「本地筛选」共用同一条展示管线。
        whitelist_codes = params.get("codes")
        formula_label = str(params.get("formula_name") or params.get("formula") or "")

        df = self.bars()
        if len(df) == 0:
            return {
                "ok": False,
                "reason": "本地行情缓存为空，请先点『刷新数据』",
                "rows": [],
                "matched": 0,
            }
        if not boards:
            return {
                "ok": False,
                "reason": "未勾选任何板块，请至少选择一个",
                "rows": [],
                "matched": 0,
            }

        # --- 1) 交易所 / 板块：在 5605 个类别上算掩码 -------------------
        cats = df["code"].cat.categories
        n_cat = len(cats)
        cat_ok = np.ones(n_cat, dtype=bool)
        if markets:
            mset = set(markets)
            cat_ok &= np.fromiter(
                (split_code(c)[1] in mset for c in cats), dtype=bool, count=n_cat
            )
        if len(boards) < len(BOARD_ORDER):
            bmap = self.board_map(list(cats))
            allowed = set(boards)
            cat_ok &= np.fromiter(
                (bmap.get(c) in allowed for c in cats), dtype=bool, count=n_cat
            )

        total_universe = int(df["code"].nunique())
        total_scanned = int(cat_ok.sum())

        # --- 2) 日期：以「全市场交易日」为锚 ---------------------------
        # 必须锚在全市场交易日上，否则长期停牌/退市股会拿自己的最后一根 K 线
        # 冒充当期信号（例如数据停在 2025-09-26 却出现在今日结果里）
        all_dates = self.all_dates()
        if target_date:
            d = iso_to_ymd(str(target_date))
            if not np.isin(d, all_dates):
                return {
                    "ok": False,
                    "reason": f"{ymd_to_iso(d)} 不是本地数据里的交易日"
                    f"（可选范围 {ymd_to_iso(int(all_dates[0]))} ~ "
                    f"{ymd_to_iso(int(all_dates[-1]))}）",
                    "rows": [],
                    "matched": 0,
                    "date_out_of_range": True,
                    "date_min": ymd_to_iso(int(all_dates[0])),
                    "date_max": ymd_to_iso(int(all_dates[-1])),
                }
            sel_dates = np.array([d], dtype="int32")
            window_desc = f"指定日期 {ymd_to_iso(d)}"
        else:
            sel_dates = all_dates[-max(1, lookback):].astype("int32", copy=False)
            latest = int(all_dates[-1])
            window_desc = (
                f"最新交易日 {ymd_to_iso(latest)}"
                if lookback <= 1
                else f"最近 {lookback} 个交易日（{ymd_to_iso(int(sel_dates[0]))} ~ {ymd_to_iso(latest)}）"
            )

        # --- 3) 行级取数 + 只对命中的这几行算均量 ----------------------
        idx = self._rows_in_window(sel_dates, cat_ok)
        if min_bars > 0 and len(idx):
            # 截至锚点日的 K 线根数（按需实时算，不落列）
            counts = self._category_bar_counts(int(sel_dates[-1]))
            idx = idx[counts[df["code"].cat.codes.to_numpy()[idx]] >= min_bars]
        work = self._attach_volume_stats(idx, ma_window)
        if min_amount > 0 and len(work):
            work = work[work["amount"] >= min_amount]

        if whitelist_codes is not None:
            wanted_codes = {str(c) for c in whitelist_codes}
            hit = work[work["code"].isin(wanted_codes)]
            if len(hit):
                hit = hit[hit["volume"] > 0]
        else:
            hit = work[work["vol_ratio"] >= ratio]
            hit = hit[hit["ma_vol"].notna() & (hit["volume"] > 0)]

        if not len(hit):
            # 空表继续走下面的过滤链会踩 pandas 的坑：对空 Series 取反后 dtype
            # 不是 bool，``hit[掩码]`` 会被当成**按标签选列**，返回一个无列的空表，
            # 之后 hit["code"] 就 KeyError。这里换成「带列的空表」。
            hit = work.iloc[0:0]

        if exclude_st and len(hit):
            names_map = {c: self.names.get(c) for c in hit["code"].unique()}
            hit = hit[
                ~hit["code"].map(lambda c: is_st_or_delisting(names_map.get(c) or ""))
            ]

        # 流通市值过滤（亿元）= 流通股本 × 当日收盘价 ÷ 1e8
        # 股本来自本地 gbbq（股本变迁），与行情同源、无需联网。
        # 放在行业 / 概念过滤之前，是为了让下面的「分布基数」已经含市值条件。
        mcap_missing = 0
        if max_float_mcap > 0 and len(hit):
            share_map = {c: self.shares.get(c) for c in hit["code"].unique()}
            float_shares = hit["code"].map(share_map).astype("float64")
            mcap = float_shares * hit["close"] / 1e8
            mcap_missing = int(mcap.isna().sum())
            keep_mask = mcap.notna() & (mcap < max_float_mcap)
            hit = hit[keep_mask]

        # 行业 / 概念分布卡的统计基数 = 除「行业、概念」筛选本身以外的全部条件命中集。
        # 若改用过滤后的集合统计，一点选行业，分布就只剩那一个行业、其余 chip 全部
        # 消失 —— 既没法学着切换，也看不出该行业在整体中的占比。基数与行业/概念
        # 筛选无关，所以同一轮筛选下分布卡恒定不变，点击只是收敛结果表。
        summary_codes = hit["code"].drop_duplicates().tolist()

        # 二级行业过滤（通达信研究行业）
        industry_missing = 0
        if industries and len(hit):
            wanted = set(industries)
            l2map = {c: self.industries.get_l2(c) for c in hit["code"].unique()}
            keep = hit["code"].map(l2map)
            industry_missing = int(keep.isna().sum())
            hit = hit[keep.isin(wanted)]

        # 概念过滤（通达信概念板块，本地 infoharbor_block.dat）
        concept_missing = 0
        if concepts and len(hit):
            uniq = hit["code"].unique().tolist()
            keep_codes = self.concepts.filter_codes(uniq, concepts, mode=concept_mode)
            concept_missing = sum(1 for c in uniq if not self.concepts.get(c))
            hit = hit[hit["code"].isin(keep_codes)]

        # 本地筛选按量比降序；公式选股没有量比语义，按涨幅降序更直观
        sort_col = "pct" if whitelist_codes is not None else "vol_ratio"
        hit = hit.sort_values(sort_col, ascending=False)

        # 每只股票只保留最近一次信号
        hit = hit.sort_values(["code", "date"]).drop_duplicates(subset=["code"], keep="last")
        hit = hit.sort_values(sort_col, ascending=False)
        total_hits = int(len(hit))
        # 行业 / 概念分布按「基数」统计：不受行业/概念筛选影响，也不是截取后的前 N 只
        industry_summary = self.industries.summary(summary_codes)
        concept_summary = self.concepts.summary(summary_codes)
        hit = hit.head(max_results)

        ind_cols: Dict[str, Dict[str, Optional[str]]] = {
            c: (self.industries.get(c) or {"l1": None, "l2": None, "l3": None})
            for c in hit["code"].unique()
        }
        concept_cols: Dict[str, List[str]] = {
            c: self.concepts.get(c, sort_by_size=True) for c in hit["code"].unique()
        }

        rows: List[Dict[str, Any]] = []
        for r in hit.itertuples(index=False):
            code = str(r.code)
            close = float(r.close)
            ind = ind_cols.get(code) or {"l1": None, "l2": None, "l3": None}
            row_concepts = concept_cols.get(code) or []
            float_shares = self.shares.get(code)
            float_mcap = self.shares.mcap_yi(code, close)
            rows.append(
                {
                    "code": code,
                    "symbol": code.split(".")[0],
                    "name": self.names.get(code),
                    "market": split_code(code)[1].upper(),
                    "board": board_of(code),
                    "industry_l1": ind["l1"],
                    "industry_l2": ind["l2"],
                    "industry_l3": ind["l3"],
                    "concepts": row_concepts,
                    "concept_n": len(row_concepts),
                    "signal_date": ymd_to_iso(int(r.date)),
                    "close": round(close, 3),
                    "open": round(float(r.open), 3),
                    "high": round(float(r.high), 3),
                    "low": round(float(r.low), 3),
                    "pct_change": None if pd.isna(r.pct) else round(float(r.pct), 5),
                    "volume": round(float(r.volume), 0),
                    "volume_hand": round(float(r.volume) / 100.0, 0),
                    "ma_volume": round(float(r.ma_vol), 0),
                    "vol_ratio": round(float(r.vol_ratio), 3),
                    "amount": round(float(r.amount), 0),
                    "amount_yi": fmt_amount_yi(r.amount),
                    "float_shares": None if float_shares is None else round(float_shares, 0),
                    "float_shares_yi": (
                        None if float_shares is None else round(float_shares / 1e8, 3)
                    ),
                    "float_mcap_yi": None if float_mcap is None else round(float_mcap, 2),
                    "total_mcap_yi": (
                        None
                        if not self.shares.totals.get(code)
                        else round(self.shares.totals[code] * close / 1e8, 2)
                    ),
                    "buy_price": round(close * (1.0 - buy_discount), 3),
                    "sell_price": round(close * (1.0 + sell_profit), 3),
                    "sell_profit": sell_profit,
                }
            )

        first_cond = (
            f"通达信公式：{formula_label or '（未命名）'} → 命中 {len(wanted_codes)} 只"
            if whitelist_codes is not None
            else f"成交量 ≥ {ratio:g} × 前 {ma_window} 日均量"
        )
        return {
            "ok": True,
            "conditions": [
                first_cond,
                window_desc,
                f"至少 {min_bars} 根 K 线",
                f"成交额 ≥ {fmt_amount_yi(min_amount)} 亿元" if min_amount > 0 else "不限成交额",
                "剔除 ST / 退市" if exclude_st else "包含 ST",
                f"板块：{'/'.join(boards)}"
                + (f"（已剔除 {'/'.join(b for b in BOARD_ORDER if b not in boards)}）"
                   if len(boards) < len(BOARD_ORDER) else ""),
                f"交易所：{'/'.join(m.upper() for m in markets)}",
                (
                    f"二级行业限定：{'/'.join(industries)}"
                    if industries
                    else "不限二级行业（通达信研究行业）"
                ),
                (
                    f"概念限定：{'/'.join(concepts)}"
                    f"（{'同时命中全部' if concept_mode == 'all' else '命中任一'}）"
                    if concepts
                    else f"不限概念（通达信概念板块，本地收录 {self.concepts.concept_count} 个）"
                ),
                (
                    f"流通市值 < {max_float_mcap:g} 亿元"
                    if max_float_mcap > 0
                    else "不限流通市值"
                ),
                f"卖出价 = 放量日收盘价 × (1 + {sell_profit:.1%})",
                "使用本地通达信日线（不复权）",
            ],
            "params": {
                "ma_window": ma_window,
                "volume_ratio": ratio,
                "lookback_days": lookback,
                "date": target_date,
                "buy_discount": buy_discount,
                "sell_profit": sell_profit,
                "boards": boards,
                "exclude_boards": [b for b in BOARD_ORDER if b not in boards],
                "markets": markets,
                "industries": industries,
                "concepts": concepts,
                "concept_mode": concept_mode,
                "max_float_mcap": max_float_mcap,
            },
            "industry_summary": industry_summary["groups"],
            "industry_mapped": industry_summary["mapped"],
            "industry_unmapped": industry_summary["unmapped"],
            "industry_unmapped_sample": industry_summary["unmapped_sample"],
            "industry_filtered_missing": industry_missing,
            # 分布卡（行业 / 概念）的统计基数：不受行业/概念筛选影响
            "summary_base": len(summary_codes),
            "concept_summary": concept_summary["groups"],
            "concept_mapped": concept_summary["mapped"],
            "concept_unmapped": concept_summary["unmapped"],
            "concept_unmapped_sample": concept_summary["unmapped_sample"],
            "concept_tags": concept_summary["tags"],
            "concept_avg": concept_summary["avg"],
            "concept_filtered_missing": concept_missing,
            "concept_total": self.concepts.concept_count,
            "mcap_filtered_missing": mcap_missing,
            "max_float_mcap": max_float_mcap,
            "total_scanned": total_scanned,
            "total_universe": total_universe,
            "matched": len(rows),
            "total_hits": total_hits,
            "truncated": total_hits > len(rows),
            "elapsed": round(float(self.meta().get("elapsed", 0.0)), 2),
            "screen_elapsed": round(time.perf_counter() - t_start, 3),
            "last_date": self.latest_date(),
            "rows": rows,
            "rows_count": len(rows),
        }

    # ------------------------------------------------------------------
    # 通达信策略（tqcenter 公式引擎）
    # ------------------------------------------------------------------
    def tdx_engine(self) -> TdxFormula:
        """按配置构建/复用公式引擎实例；``tdx_quant`` 配置变了就重建。"""
        cfg = self.config.section("tdx_quant")
        key = (
            str(self.config.get("tdx_dir") or ""),
            str(cfg.get("sdk_dir") or ""),
            str(cfg.get("dll_path") or ""),
            int(cfg.get("window") or cfg.get("count") or 500),
            int(cfg.get("dividend_type") if cfg.get("dividend_type") is not None else 1),
            int(cfg.get("max_window") or 500),
        )
        with self._lock:
            if self._tdx_formula is not None and self._tdx_formula_key == key:
                return self._tdx_formula
            if self._tdx_formula is not None:
                try:
                    self._tdx_formula.close()
                except Exception:
                    pass
            self._tdx_formula = TdxFormula(
                tdx_dir=key[0],
                sdk_dir=key[1],
                dll_path=key[2],
                window=key[3],
                dividend_type=key[4],
                max_window=key[5],
            )
            self._tdx_formula_key = key
            return self._tdx_formula

    def tdx_status(self) -> Dict[str, Any]:
        """公式引擎可用性（客户端没开时也能安全返回）。"""
        cfg = self.config.section("tdx_quant")
        enabled = bool(cfg.get("enabled", True))
        eng = self.tdx_engine()
        try:
            info = eng.available()
        except Exception as exc:  # 极端情况下连文件都不存在
            info = {"ok": False, "connected": False, "reason": str(exc),
                    "sdk_dir": str(eng.sdk_dir), "dll_path": str(eng.dll_path),
                    "sdk_present": False}
        info["enabled"] = enabled
        # 回看窗口要暴露给前端：可选「信号日」的范围就是这个窗口
        eng_cfg = self.tdx_engine()
        info["window"] = eng_cfg.window
        info["max_window"] = eng_cfg.max_window
        if not enabled:
            info["ok"] = False
            info["reason"] = "已在配置里关闭通达信公式引擎（tdx_quant.enabled = false）"
        else:
            info["ok"] = bool(info.get("ok"))
        return info

    def tdx_formulas(self, ftype: int = FORMULA_TYPES["xg"]) -> Dict[str, Any]:
        """列出通达信公式（默认条件选股），并带上每个公式的参数定义。

        ``formula_get_info`` 全量 109 个实测 0.43s，所以一次全给前端，
        省掉「选中后再拉参数」的一次往返。
        """
        ftype = int(ftype)
        cfg = self.config.section("tdx_quant")
        if not bool(cfg.get("enabled", True)):
            return {"ok": False, "reason": "通达信公式引擎已在配置里关闭",
                    "formulas": [], "count": 0, "engine": self.tdx_status()}
        eng = self.tdx_engine()
        try:
            items = eng.formulas(ftype)
            out: List[Dict[str, Any]] = []
            for it in items:
                d = eng.describe(it["code"], ftype)
                d["is_sys"] = bool(it.get("is_sys"))
                out.append(d)
        except TdxFormulaError as exc:
            return {"ok": False, "reason": str(exc), "formulas": [], "count": 0,
                    "engine": self.tdx_status()}
        except Exception as exc:
            return {"ok": False, "reason": f"读取公式列表失败：{exc}", "formulas": [],
                    "count": 0, "engine": self.tdx_status()}
        return {
            "ok": True,
            "type": ftype,
            "type_label": TYPE_LABELS.get(ftype, ""),
            "count": len(out),
            "formulas": out,
            "engine": self.tdx_status(),
        }

    def tdx_screen(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """通达信公式选股，再套用与「本地筛选」完全一致的过滤与展示管线。

        :param params: ``formula``（公式代码，必填）/ ``args``（公式参数，
            ``"5,10"`` 或 ``[5,10]``，留空 = 用公式自带默认值）/ ``signal_date``
            （目标信号日 ``2026-10-09`` 或 ``20261009``；留空 = 最新交易日）/
            ``window``（回看交易日数，默认取配置），其余键原样透传给
            :meth:`screen`（``boards`` / ``markets`` / ``exclude_st`` /
            ``min_amount`` / ``max_float_mcap`` / ``industries`` /
            ``concepts`` / ``max_results`` …）。

        ``date`` 以**公式实际取值的那个信号日**为准 —— 公式算的是截面，
        指定历史日期时是靠窗口内的点来定位（见 :meth:`TdxFormula.run_xg`），
        若拿它去匹配另一个交易日的历史行，语义就错了。
        """
        cfg = self.config.section("tdx_quant")
        formula = str(params.get("formula") or params.get("formula_code") or "").strip()
        if not formula:
            return {"ok": False, "reason": "未指定通达信公式", "rows": [], "matched": 0}
        if not bool(cfg.get("enabled", True)):
            return {"ok": False, "reason": "通达信公式引擎已在配置里关闭",
                    "rows": [], "matched": 0, "engine": self.tdx_status()}

        eng = self.tdx_engine()
        t_start = time.perf_counter()
        try:
            res = eng.run_xg(
                formula,
                params.get("args"),
                window=params.get("window") or None,
                signal_date=params.get("signal_date") or params.get("date") or "",
            )
        except TdxFormulaError as exc:
            return {"ok": False, "reason": str(exc), "rows": [], "matched": 0,
                    "engine": self.tdx_status()}
        except Exception as exc:
            return {"ok": False, "reason": f"公式执行失败：{exc}", "rows": [], "matched": 0,
                    "engine": self.tdx_status()}
        if not res.get("ok"):
            # 失败也要把窗口边界带出去 —— 前端据此把「信号日」控件的 min/max
            # 摆正，用户才知道能选到哪天（例如选了窗口外的早期日期时）。
            fail_engine = self.tdx_status()
            fail_engine.update({
                "formula": formula,
                "window": res.get("window"),
                "date_start": res.get("window_start") or "",
                "date_end": res.get("window_end") or "",
            })
            return {"ok": False, "reason": res.get("reason") or "公式执行失败",
                    "rows": [], "matched": 0, "engine": fail_engine}

        codes = [h["code"] for h in res["hits"]]
        # run_xg 已统一输出 ISO，别再二次转换
        formula_date = str(res.get("date") or "")
        engine = {
            "formula": res["formula"],
            "formula_name": res["formula_name"],
            "args": res["args"],
            "hits": res["total"],
            "scanned": res["scanned"],
            "date": formula_date,
            "elapsed": res["elapsed"],
            "window": res.get("window"),
            # 窗口覆盖的交易日区间 → 前端拿它当「信号日」控件的 min/max
            "date_start": res.get("window_start") or "",
            "date_end": res.get("window_end") or "",
            "date_requested": str(res.get("date_requested") or ""),
            "date_hits": res.get("date_hits") or {},
        }

        sp = dict(params)
        sp["codes"] = codes
        sp["formula"] = formula
        sp["formula_name"] = res["formula_name"]
        notice = str(res.get("date_adjusted") or "")
        if formula_date:
            sp["date"] = formula_date

        out = self.screen(sp)
        out["engine"] = engine
        out["tdx_notice"] = notice
        out["screen_elapsed"] = round(time.perf_counter() - t_start, 3)
        if not out.get("ok"):
            out["engine"] = engine
            if out.get("date_out_of_range"):
                out["reason"] = (
                    f"公式信号日 {formula_date} 不在本地行情缓存里"
                    f"（缓存范围 {out.get('date_min')} ~ {out.get('date_max')}）；"
                    "请点右上角『刷新数据』重建缓存后重试"
                )
        return out

    # ------------------------------------------------------------------
    # 连板梯队
    # ------------------------------------------------------------------
    def _streak_window(self, anchor: int, window: int) -> Dict[str, np.ndarray]:
        """每只股票「截至 ``anchor`` 日的最后 ``window`` 根」在长表里的行号。

        只需要「股票数 × 窗口」量级的行（5605 × 60 ≈ 34 万），所以全程在类别层
        完成，不碰 1700 万行的主表。

        ``rows`` 按「category 码升序 → 日期升序」排列，**同一只股票的行走在连续
        段里** —— 下面算「前一根收盘」和「连板数」都依赖这个性质，所以每段内
        最后一行 ``pos == seg_len - 1`` 就是「截至 anchor 该股的最新一根」。
        """
        df = self.bars()
        n_cat = len(df["code"].cat.categories)
        starts = self._group_bounds()
        counts = self._category_bar_counts(anchor)
        has = (starts >= 0) & (counts > 0)
        ends = np.where(has, starts + counts, 0)
        begin = np.maximum(starts, ends - window)

        cols = np.arange(window, dtype="int64")
        # (n_cat, window) 的绝对行号，**右对齐**（每段末尾落在同一列）
        off = ends[:, None] - window + cols[None, :]
        keep = has[:, None] & (off >= begin[:, None]) & (off < ends[:, None])
        rows = off[keep]
        seg_len = keep.sum(axis=1)
        cat = np.repeat(np.arange(n_cat, dtype="int64"), seg_len)
        seg_len_row = np.repeat(seg_len, seg_len)
        pos = np.arange(rows.size, dtype="int64") - np.repeat(
            np.cumsum(seg_len) - seg_len, seg_len
        )
        return {"rows": rows, "cat": cat, "pos": pos, "seg_len": seg_len_row,
                "starts": starts}

    def streaks(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """连板梯队：把指定交易日的涨停个股按连板高度分层。

        「连板数」= 从该交易日往回连续涨停的天数（首板 = 1）。涨停判定口径见
        :mod:`stock_picker.limits`（含各板块涨跌幅、上市首日剔除、已知边界）。

        **ST 5% 口径默认关闭**（``st_limit=False``）。理由是本机数据的实测结论：
        抽取 144 只名称含 ST 的主板个股，其中 142 只都存在「日内最高价 > 前收 × 1.05」
        的交易日（占比 8%~37%），``high/prev`` 的 p99.9 几乎全部落在 **1.10** —— 说明
        这批本地行情里主板 ST 股的涨跌幅限制**也是 10%**，套用 5% 会把涨幅 5%~10% 的
        普通交易日错判成涨停（``2026-06-01`` 一天就多出 40 只）。兄弟应用
        ``stock_watch/views/streaks.py`` 的口径也写明「ST 股按常规板近似」。
        ``st_limit=True`` 仍保留为开关，供数据确实带 5% 带宽的行情源使用。

        :param params: ``date``（锚点交易日，空 = 最新）/ ``min_streak``（梯队与
            明细只保留 N 板及以上，指标不受影响）/ ``markets`` / ``boards`` /
            ``st_limit``（是否按 ST 5% 判定，**默认关**）/ ``max_rows`` / ``window``
        """
        t_start = time.perf_counter()
        cfg = self.config.section("screen")
        window = max(10, int(params.get("window") or STREAK_WINDOW))
        min_streak = max(1, int(params.get("min_streak") or 1))
        max_rows = max(1, int(params.get("max_rows") or 500))
        st_limit = params.get("st_limit")
        st_limit = False if st_limit is None else bool(st_limit)
        markets = params.get("markets") or cfg.get("markets") or list(MARKET_ORDER)
        markets = [m.lower() for m in as_multi(markets)]
        unknown_m = [m for m in markets if m not in MARKET_ORDER]
        if unknown_m or not markets:
            return {"ok": False, "rows": [], "ladder": [],
                    "reason": f"交易所取值非法 {unknown_m or markets}"
                              f"（可选：{'/'.join(MARKET_ORDER)}）"}
        boards = params.get("boards")
        if boards is None:
            boards = list(BOARD_ORDER)   # 连板梯队默认看全部板块（涨停就是涨停）
        else:
            boards = as_multi(boards)
        if not boards:
            return {"ok": False, "reason": "未选择任何板块", "rows": [], "ladder": []}
        unknown_b = [b for b in boards if b not in BOARD_ORDER]
        if unknown_b:
            return {"ok": False, "rows": [], "ladder": [],
                    "reason": f"未知板块 {unknown_b}（可选：{'/'.join(BOARD_ORDER)}）"}

        df = self.bars()
        if len(df) == 0:
            return {"ok": False, "reason": "本地行情缓存为空，请先点『刷新数据』",
                    "rows": [], "ladder": []}
        all_dates = self.all_dates()
        if len(all_dates) == 0:
            return {"ok": False, "reason": "没有可用交易日", "rows": [], "ladder": []}

        date_min = ymd_to_iso(int(all_dates[0]))
        date_max = ymd_to_iso(int(all_dates[-1]))
        raw_date = params.get("date")
        if raw_date:
            d = iso_to_ymd(str(raw_date))
            if not np.isin(d, all_dates):
                return {
                    "ok": False, "rows": [], "ladder": [],
                    "reason": f"{ymd_to_iso(d)} 不是本地数据里的交易日"
                              f"（可选范围 {date_min} ~ {date_max}）",
                    "date_out_of_range": True, "date_min": date_min, "date_max": date_max,
                }
            anchor = int(d)
        else:
            anchor = int(all_dates[-1])

        at = int(np.searchsorted(all_dates, anchor))
        prev_date = int(all_dates[at - 1]) if at > 0 else None

        # --- 1) 交易所 / 板块掩码（在 5605 个类别上算，不逐行） -----------
        cats = df["code"].cat.categories
        n_cat = len(cats)
        cat_ok = np.ones(n_cat, dtype=bool)
        if markets:
            mset = set(markets)
            cat_ok &= np.fromiter(
                (split_code(c)[1] in mset for c in cats), dtype=bool, count=n_cat
            )
        if len(boards) < len(BOARD_ORDER):
            bmap = self.board_map(list(cats))
            allowed = set(boards)
            cat_ok &= np.fromiter(
                (bmap.get(c) in allowed for c in cats), dtype=bool, count=n_cat
            )

        # --- 2) 取窗口 + 涨停判定 ---------------------------------------
        win = self._streak_window(anchor, window)
        rows, cat, pos, seg_len = win["rows"], win["cat"], win["pos"], win["seg_len"]
        if rows.size == 0:
            return {"ok": False, "reason": "窗口内没有行情数据", "rows": [], "ladder": []}

        sub = df.iloc[rows]
        close = sub["close"].to_numpy(dtype="float64")
        open_ = sub["open"].to_numpy(dtype="float64")
        high = sub["high"].to_numpy(dtype="float64")
        low = sub["low"].to_numpy(dtype="float64")
        volume = sub["volume"].to_numpy(dtype="float64")
        amount = sub["amount"].to_numpy(dtype="float64")
        dates = sub["date"].to_numpy()

        # 基准收盘价 = 同一只股票窗口内的前一根收盘；段首没有前收（不判定）
        prev = np.full(rows.size, np.nan)
        if rows.size > 1:
            same_seg = cat[1:] == cat[:-1]
            prev[1:] = np.where(same_seg, close[:-1], np.nan)

        # 上市首日 = 该行就是这只股票在长表里的第一根（首日无涨跌幅限制）
        is_ipo = rows == win["starts"][cat]

        # 涨跌幅因子按类别算一次，再展开到行；名称用于识别主板 ST（5%）
        cat_names = [self.names.get(c) or "" for c in cats]
        factors = np.fromiter(
            (limit_factor(c, cat_names[i], st_limit) for i, c in enumerate(cats)),
            dtype="int64", count=n_cat,
        )
        factor_row = factors[cat]

        lu, tu, ld = limit_masks(close, high, low, prev, factor_row, is_ipo)
        seal = seal_shape(lu, open_, low, prev, factor_row)

        # --- 3) 连板数：全向量化，不逐股循环 ------------------------------
        # 「截至本行的连板数」= 本行位置 − 最近一个非涨停位置。段首也视为分界
        # （它前面还有不在窗口内的历史，本来就算不出完整连板数）。
        gp = np.arange(rows.size, dtype="int64")
        boundary = (~lu) | (pos == 0)
        marked = np.where(boundary, gp, -1)
        last_boundary = np.maximum.accumulate(marked)
        streak_all = np.where(boundary, 0, gp - last_boundary)

        seg_tail = pos == seg_len - 1
        in_pool = cat_ok[cat]
        # 窗口被连板链撑满时，连板数会被截断（现实中不会发生，标记出来以免误导）
        capped = seg_tail & lu & (streak_all >= seg_len - 1) & (seg_len >= window)

        on_anchor = seg_tail & (dates == anchor)
        hit = on_anchor & in_pool & (streak_all > 0)
        # 昨日涨停数：只按日期匹配即可 —— 停牌股在 prev_date 没有行，自动落选。
        # （不能用 seg_tail 判：段尾是 anchor 那天，prev_date 是它的前一行。）
        if prev_date is not None:
            prev_n = int(((dates == prev_date) & in_pool & (streak_all > 0)).sum())
        else:
            prev_n = 0

        idx_hit = np.flatnonzero(hit)
        code_arr = np.asarray(cats, dtype=object)[cat[idx_hit]]

        # --- 4) 组装明细 -------------------------------------------------
        uniq_codes = list(dict.fromkeys(code_arr.tolist()))
        ind_cols = {
            c: (self.industries.get(c) or {"l1": None, "l2": None, "l3": None})
            for c in uniq_codes
        }
        concept_cols = {c: self.concepts.get(c, sort_by_size=True) for c in uniq_codes}
        name_cols = {c: self.names.get(c) for c in uniq_codes}

        out: List[Dict[str, Any]] = []
        for k in idx_hit:
            k = int(k)
            code = str(cats[cat[k]])
            cl = float(close[k])
            pv = float(prev[k])
            pct = None if not np.isfinite(pv) or pv <= 0 else cl / pv - 1.0
            ind = ind_cols.get(code) or {"l1": None, "l2": None, "l3": None}
            cpts = concept_cols.get(code) or []
            fsh = self.shares.get(code)
            nm = name_cols.get(code) or ""
            mcap = self.shares.mcap_yi(code, cl)
            st = int(streak_all[k])
            out.append({
                "code": code,
                "symbol": code.split(".")[0],
                "name": nm or code.split(".")[0],
                "market": split_code(code)[1].upper(),
                "board": board_of(code),
                "streak": st,
                "streak_label": f"{st}连板" if st > 1 else "首板",
                "seal": str(seal[k]),
                "limit_factor": int(factor_row[k]),
                "limit_rate": factor_label(int(factor_row[k])),
                "is_st": is_st_name(nm),
                "is_delisting": "退" in nm,
                "date": ymd_to_iso(int(dates[k])),
                "close": round(cl, 2),
                "open": round(float(open_[k]), 2),
                "high": round(float(high[k]), 2),
                "low": round(float(low[k]), 2),
                "pct_change": None if pct is None else round(float(pct), 5),
                "amount": round(float(amount[k]), 0),
                "amount_yi": fmt_amount_yi(amount[k]),
                "volume_hand": round(float(volume[k]) / 100.0, 0),
                "float_shares_yi": None if fsh is None else round(fsh / 1e8, 3),
                "float_mcap_yi": None if mcap is None else round(float(mcap), 2),
                "industry_l1": ind["l1"],
                "industry_l2": ind["l2"],
                "industry_l3": ind["l3"],
                "concepts": cpts,
                "concept_n": len(cpts),
                "capped": bool(capped[k]),
            })
        # 连板高度降序 → 同高度按成交额降序（成交额大的更可能是主线）
        out.sort(key=lambda r: (-r["streak"], -(r["amount_yi"] or 0.0)))

        # --- 5) 指标 / 梯队 / 分布 ---------------------------------------
        groups: Dict[int, List[Dict[str, Any]]] = {}
        for r in out:
            groups.setdefault(r["streak"], []).append(r)
        hist = [
            {"streak": s, "n": len(v), "label": ("首板" if s == 1 else f"{s}连板"),
             "amount_yi": round(sum((x["amount_yi"] or 0.0) for x in v), 2)}
            for s, v in sorted(groups.items(), reverse=True)
        ]
        max_streak = max(groups) if groups else 0
        top = groups.get(max_streak, [])
        n_limit_up = len(out)
        promote_n = sum(len(v) for s, v in groups.items() if s >= 2)

        ind_sum = self.industries.summary(uniq_codes)
        cpt_sum = self.concepts.summary(uniq_codes)

        kept = [r for r in out if r["streak"] >= min_streak]
        ladder = [
            {
                "streak": h["streak"],
                "label": h["label"],
                "n": h["n"],
                "amount_yi": h["amount_yi"],
                "codes": [r["code"] for r in groups.get(h["streak"], [])],
            }
            for h in hist if h["streak"] >= min_streak
        ]

        conditions = [
            f"连板数 = 从 {ymd_to_iso(anchor)} 往回连续涨停的天数（首板 = 1）",
            "涨停价 = round(前收盘 × (1 ± 涨跌幅))，按「分」整数计算",
            "涨跌幅：主板 10% / 创业板·科创板 20% / 北交所 30%"
            + ("，主板 ST 5%" if st_limit else "（ST 按常规板近似，未启用 5% 口径）"),
            "基准价 = 前一根 K 线收盘（本地数据不复权）",
            f"板块：{'/'.join(boards)}",
            f"交易所：{'/'.join(m.upper() for m in markets)}",
            f"梯队与明细只保留 {min_streak} 板及以上" if min_streak > 1 else "显示全部连板高度",
        ]
        warnings: List[str] = []
        if capped.sum():
            warnings.append(
                f"有 {int(capped.sum())} 只股票在 {window} 根窗口内全为涨停，"
                "其连板数可能被窗口截断"
            )
        named = sum(1 for n in cat_names if n)
        if named < len(cat_names):
            ratio = named / max(1, len(cat_names))
            tip = (
                f"本地名称表覆盖 {named}/{len(cat_names)}（{ratio:.1%}）："
                "缺名称的标的会显示为代码"
            )
            if ratio < 0.8:
                tip += "；ST 股可能识别不出，涨跌幅口径会偏"
            warnings.append(tip)
        warnings.append(
            "除权日的前收用未复权收盘价，可能漏判当天涨停；创业/科创板上市前 5 日、"
            "北交所首日均无涨跌幅限制，本口径只剔除上市首日"
        )
        st_n = sum(1 for n in cat_names if is_st_name(n))
        if st_limit and st_n:
            warnings.append(
                f"已按 ST 5% 判定，涉及 {st_n} 只名称含 ST 的标的；本机行情实测这批标的的"
                "日内带宽多为 10%，若数据源并不含 5% 限制，会多算涨停 —— 建议关闭该开关"
            )
        elif st_n and not st_limit:
            warnings.append(
                f"{st_n} 只名称含 ST 的标的按常规板块（10%/20%/30%）判定涨跌停，"
                "与兄弟应用 stock_watch 的口径一致"
            )

        return {
            "ok": True,
            "date": ymd_to_iso(anchor),
            "anchor": anchor,
            "prev_date": ymd_to_iso(prev_date) if prev_date else None,
            "weekday": "一二三四五六日"[datetime.strptime(
                ymd_to_iso(anchor), "%Y-%m-%d").weekday()],
            "metrics": {
                "limit_up": n_limit_up,
                "touched_up": int((tu & on_anchor & in_pool).sum()),
                "limit_down": int((ld & on_anchor & in_pool).sum()),
                "first": len(groups.get(1, [])),
                "second": len(groups.get(2, [])),
                "high3": promote_n - len(groups.get(2, [])),
                "promote_n": promote_n,
                "max_streak": max_streak,
                "max_streak_name": top[0]["name"] if top else None,
                "max_streak_code": top[0]["code"] if top else None,
                "prev_limit_up": prev_n,
                "promotion": (round(promote_n / prev_n, 4) if prev_n else None),
                "one_word": sum(1 for r in out if r["seal"] == "一字板"),
                "st_count": sum(1 for r in out if r["is_st"]),
            },
            "hist": hist,
            "ladder": ladder,
            "rows": kept[:max_rows],
            "rows_count": len(kept),
            "truncated": len(kept) > max_rows,
            "min_streak": min_streak,
            "industry_summary": ind_sum["groups"],
            "industry_unmapped": ind_sum["unmapped"],
            "concept_summary": cpt_sum["groups"],
            "concept_unmapped": cpt_sum["unmapped"],
            "concept_avg": cpt_sum["avg"],
            "summary_base": len(uniq_codes),
            "conditions": conditions,
            "warnings": warnings,
            "date_min": date_min,
            "date_max": date_max,
            "window": window,
            "st_limit": st_limit,
            "boards": boards,
            "markets": markets,
            "elapsed": round(time.perf_counter() - t_start, 3),
        }

    # ------------------------------------------------------------------
    # 全市场「真实乖离度」区间统计
    # ------------------------------------------------------------------
    def bias_stats(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """全市场 N 日**真实乖离度**的横截面统计：区间分布 + 平均值。

        **「真实」= 前复权**。本项目缓存的 ``close`` / ``amount`` /
        ``volume`` 都是不复权原始值，直接用会把除权前后的两种价位尺度混在
        一起，跨除权日的「乖离度」会出现假跳空（详见 :meth:`_bias`）。
        这里用与 K 线抽屉「偏离度」附图**同一个公式**，保证页面与个股附图
        的数字对得上::

            F      := 前复权因子（锚点日 = 1，越早越小）
            MA_N   := Σ(amount) / Σ(volume / F)      # 成交额加权的复权均价
            bias   := (close - MA_N) / MA_N  × 100   # 标准乖离率（÷ 均线）
            bias_c := (close - MA_N) / close × 100   # 通达信自定义式（÷ 收盘）

        两种口径只差一个单调映射，都返回：``bias`` 作主口径（与通达信内置
        BIAS 指标一致），``bias_c`` 作对照（与本项目附图一一致）。

        **样本口径**：锚点日**必须有自己的 K 线**（停牌股不参与，否则它几周前
        的旧价会冒充当日横截面）；窗口内不足 N 根的新股也剔除，两者都计入
        ``universe`` 里单独报数。

        :param params: ``window``（默认 250，5~500）/ ``date``（锚点交易日，
            空 = 最新）/ ``markets`` / ``boards`` / ``exclude_st`` /
            ``max_rows``（明细行数上限，统计不受影响）/ ``sort``
        """
        t_start = time.perf_counter()
        cfg = self.config.section("screen")
        window = int(params.get("window") or 250)
        window = max(5, min(500, window))
        exclude_st = params.get("exclude_st")
        if exclude_st is None:
            exclude_st = cfg.get("exclude_st", True)
        max_rows = max(1, int(params.get("max_rows") or 800))

        markets = params.get("markets")
        markets = list(MARKET_ORDER) if markets is None else [
            m.lower() for m in as_multi(markets)
        ]
        unknown_m = [m for m in markets if m not in MARKET_ORDER]
        if unknown_m or not markets:
            return {"ok": False, "rows": [], "hist": [],
                    "reason": f"交易所取值非法 {unknown_m or markets}"
                              f"（可选：{'/'.join(MARKET_ORDER)}）"}
        # 统计「所有个股」→ 默认四个板块全要（不像选股那样默认剔除创业/科创/北交）
        boards = params.get("boards")
        boards = list(BOARD_ORDER) if boards is None else as_multi(boards)
        if not boards:
            return {"ok": False, "rows": [], "hist": [], "reason": "未选择任何板块"}
        unknown_b = [b for b in boards if b not in BOARD_ORDER]
        if unknown_b:
            return {"ok": False, "rows": [], "hist": [],
                    "reason": f"未知板块 {unknown_b}（可选：{'/'.join(BOARD_ORDER)}）"}

        df = self.bars()
        if len(df) == 0:
            return {"ok": False, "rows": [], "hist": [],
                    "reason": "本地行情缓存为空，请先点『刷新数据』"}
        all_dates = self.all_dates()
        if len(all_dates) == 0:
            return {"ok": False, "rows": [], "hist": [], "reason": "没有可用交易日"}

        date_min = ymd_to_iso(int(all_dates[0]))
        date_max = ymd_to_iso(int(all_dates[-1]))
        raw_date = params.get("date")
        if raw_date:
            d = iso_to_ymd(str(raw_date))
            if not np.isin(d, all_dates):
                return {
                    "ok": False, "rows": [], "hist": [],
                    "reason": f"{ymd_to_iso(d)} 不是本地数据里的交易日"
                              f"（可选范围 {date_min} ~ {date_max}）",
                    "date_out_of_range": True, "date_min": date_min, "date_max": date_max,
                }
            anchor = int(d)
        else:
            anchor = int(all_dates[-1])

        # --- 1) 交易所 / 板块 / ST 掩码（在类别层算，不逐行） -------------
        cats = df["code"].cat.categories
        n_cat = len(cats)
        cat_ok = np.ones(n_cat, dtype=bool)
        cat_ok &= np.fromiter(
            (is_a_share(c) for c in cats), dtype=bool, count=n_cat
        )
        if len(markets) < len(MARKET_ORDER):
            mset = set(markets)
            cat_ok &= np.fromiter(
                (split_code(c)[1] in mset for c in cats), dtype=bool, count=n_cat
            )
        if len(boards) < len(BOARD_ORDER):
            bmap = self.board_map(list(cats))
            allowed = set(boards)
            cat_ok &= np.fromiter(
                (bmap.get(c) in allowed for c in cats), dtype=bool, count=n_cat
            )
        cat_names = [self.names.get(c) or "" for c in cats]
        if exclude_st:
            cat_ok &= np.fromiter(
                (not is_st_or_delisting(n) for n in cat_names), dtype=bool, count=n_cat
            )

        # --- 2) 每只股票的「截至锚点日最后 N 根」 -------------------------
        win = self._streak_window(anchor, window)
        rows_, cat_arr = win["rows"], win["cat"]
        if rows_.size == 0:
            return {"ok": False, "rows": [], "hist": [], "reason": "窗口内没有行情数据"}
        # ⚠️ ``_streak_window`` 返回的 ``seg_len`` 是**按行重复**过的（供
        # ``pos == seg_len - 1`` 判定段尾），这里要的是**每段长度**，按类别重算。
        seg_len = np.bincount(cat_arr, minlength=n_cat).astype("int64")
        seg_starts = np.r_[0, np.cumsum(seg_len)[:-1]]
        seg_last = seg_starts + seg_len - 1

        sub_date = df["date"].to_numpy()[rows_]
        sub_close = df["close"].to_numpy()[rows_]
        sub_amt = df["amount"].to_numpy()[rows_].astype("float64")
        sub_vol = df["volume"].to_numpy()[rows_].astype("float64")

        # --- 3) 前复权因子：只对窗口内真有除权事件的股票做折算 -----------
        # 逐股调 build_factor_series 是纯 Python 循环（3777 只 ≈ 13s），这里改成
        # 「按事件向量化乘」：一个事件只影响它之前的那一段，成本 = 事件数（约 4k）
        # 次切片乘法。
        factor = np.ones(rows_.size, dtype="float64")
        div = getattr(self, "div_factors", None)
        adjusted = bool(div is not None and getattr(div, "events", None))
        n_factor_codes = 0
        if adjusted:
            for k in np.flatnonzero(seg_len):
                s = int(seg_starts[k])
                e = s + int(seg_len[k])
                evs = div.events_of(str(cats[k]))
                if not evs:
                    continue
                dseg = sub_date[s:e]
                cseg = sub_close[s:e]
                d_last = int(dseg[-1])
                touched = False
                for ev in evs:
                    ed = int(ev[0])
                    if ed > d_last:
                        continue          # 除权发生在锚点日之后 → 不回折
                    j = int(np.searchsorted(dseg, ed))
                    if j <= 0:
                        continue          # 窗口第一根当天除权，没有前收可算
                    nf = step_factor(ev[1], ev[2], ev[3], ev[4], float(cseg[j - 1]))
                    if nf is not None:
                        factor[s:s + j] *= nf
                        touched = True
                if touched:
                    n_factor_codes += 1

        # --- 4) 成交额加权复权均价（段内一次性求和） ---------------------
        with np.errstate(divide="ignore", invalid="ignore"):
            vol_adj = np.where(factor > 0, sub_vol / factor, np.nan)
            cum_a = np.r_[0.0, np.cumsum(sub_amt)]
            cum_v = np.r_[0.0, np.cumsum(vol_adj)]
            a_sum = cum_a[seg_starts + seg_len] - cum_a[seg_starts]
            v_sum = cum_v[seg_starts + seg_len] - cum_v[seg_starts]
            ma = a_sum / v_sum

        seg_close = sub_close[seg_last]
        seg_open_close = sub_close[seg_starts]        # 窗口第一根收盘
        with np.errstate(divide="ignore", invalid="ignore"):
            bias = np.where(ma > 0, (seg_close - ma) / ma * 100.0, np.nan)
            bias_c = np.where(seg_close > 0, (seg_close - ma) / seg_close * 100.0, np.nan)
            pct_window = np.where(
                seg_open_close > 0, (seg_close / seg_open_close - 1.0) * 100.0, np.nan
            )

        on_anchor = sub_date[seg_last] == anchor
        has_all = seg_len == window
        valid = cat_ok & on_anchor & has_all & np.isfinite(bias)
        pool = cat_ok
        n_pool = int(pool.sum())
        n_not_on_anchor = int((pool & (seg_len > 0) & ~on_anchor).sum())
        n_short = int((pool & on_anchor & ~has_all).sum())

        idx = np.flatnonzero(valid)
        vals = bias[idx]
        vals_c = bias_c[idx]
        amounts = sub_amt[seg_last][idx]
        if idx.size == 0:
            return {"ok": False, "rows": [], "hist": [],
                    "reason": f"{ymd_to_iso(anchor)} 没有满足条件的标的"
                              f"（窗口 {window} 根）"}

        # --- 5) 区间统计 + 平均值 ----------------------------------------
        hist = self._bias_hist(vals, amounts)
        hist_c = self._bias_hist(vals_c, amounts)
        metrics = self._bias_metrics(vals, amounts)
        metrics_c = self._bias_metrics(vals_c, amounts)

        board_rows: List[Dict[str, Any]] = []
        for b in BOARD_ORDER:
            if b not in boards:
                continue
            m = np.fromiter((board_of(str(cats[k])) == b for k in idx),
                            dtype=bool, count=idx.size)
            if not m.any():
                continue
            st = self._bias_metrics(vals[m], amounts[m])
            board_rows.append({
                "board": b,
                "n": st["n"],
                "mean": st["mean"],
                "median": st["median"],
                "pos_ratio": st["pos_ratio"],
                "amount_yi": round(float(amounts[m].sum()) / 1e8, 2),
            })

        # --- 6) 明细 ------------------------------------------------------
        mcap = np.array([self.shares.mcap_yi(str(cats[k]), float(seg_close[k]))
                         for k in idx], dtype="object")
        inds = {str(c): (self.industries.get(c) or {"l1": None, "l2": None, "l3": None})
                for c in {str(cats[k]) for k in idx}}
        order = np.argsort(-vals, kind="stable")      # 乖离度从高到低
        cap = order[:max_rows]
        out: List[Dict[str, Any]] = []
        for j in cap:
            k = int(idx[j])
            code = str(cats[k])
            ind = inds.get(code) or {"l1": None, "l2": None, "l3": None}
            nm = cat_names[k] or code.split(".")[0]
            out.append({
                "code": code,
                "symbol": code.split(".")[0],
                "name": nm,
                "market": split_code(code)[1].upper(),
                "board": board_of(code),
                "is_st": is_st_name(nm),
                "close": round(float(seg_close[k]), 2),
                "ma": round(float(ma[k]), 3),
                "bias": round(float(bias[k]), 3),
                "bias_close": round(float(bias_c[k]), 3),
                "pct_window": round(float(pct_window[k]), 2),
                "amount": round(float(sub_amt[seg_last][k]), 0),
                "amount_yi": fmt_amount_yi(sub_amt[seg_last][k]),
                "float_mcap_yi": mcap[j],
                "industry_l1": ind["l1"],
                "industry_l2": ind["l2"],
                "industry_l3": ind["l3"],
                "date": ymd_to_iso(anchor),
            })

        conditions = [
            f"样本：{ymd_to_iso(anchor)} 有 K 线、且窗口内满 {window} 根的 A 股正股，"
            f"共 {int(idx.size)} 只（全池 {n_pool}，锚点日停牌 {n_not_on_anchor}，"
            f"窗口不足 {n_short}）",
            f"乖离度 = (收盘 − MA{window}) / MA{window} × 100"
            "（主口径；另给 ÷收盘 的对照口径）",
            f"MA{window} = Σ成交额 / Σ(成交量 ÷ 复权因子)，成交额加权、前复权到锚点日",
            "因子来自通达信 gbbq 除权除息表；无除权事件的股票因子恒为 1",
            "停牌（锚点日无 K 线）与上市不足 "
            f"{window} 根的新股不入样本",
            f"板块：{'/'.join(boards)}",
            f"交易所：{'/'.join(m.upper() for m in markets)}",
            "剔除 ST/退市" if exclude_st else "含 ST/退市标的",
        ]
        warnings: List[str] = []
        if not adjusted:
            warnings.append("未找到除权除息数据（div_factors 为空）→ 本次退化为不复权直算，"
                            "跨除权日的乖离度会有假跳空")
        if n_not_on_anchor:
            warnings.append(f"{n_not_on_anchor} 只标的在 {ymd_to_iso(anchor)} 停牌/无行情，已剔除")
        if n_short:
            warnings.append(f"{n_short} 只标的窗口内不足 {window} 根 K 线（新股/长期停牌），已剔除")
        warnings.append("平均值为简单算术平均；成交额加权平均在大市值股上权重更高，两者并列给出")

        return {
            "ok": True,
            "date": ymd_to_iso(anchor),
            "anchor": anchor,
            "window": window,
            "adjusted": adjusted,
            "factor_codes": n_factor_codes,
            "universe": {
                "total": n_pool,
                "valid": int(idx.size),
                "not_on_anchor": n_not_on_anchor,
                "insufficient": n_short,
            },
            "metrics": metrics,
            "metrics_close": metrics_c,
            "hist": hist,
            "hist_close": hist_c,
            "board_summary": board_rows,
            "rows": out,
            "rows_count": int(idx.size),
            "truncated": int(idx.size) > max_rows,
            "conditions": conditions,
            "warnings": warnings,
            "date_min": date_min,
            "date_max": date_max,
            "boards": boards,
            "markets": markets,
            "exclude_st": bool(exclude_st),
            "elapsed": round(time.perf_counter() - t_start, 3),
        }

    #: 乖离度区间边界（%）。中间 5 个点步长 5，两端放宽到 10 —— 熊市里质量
    #: 集中在负值区，区间越远越没必要细分。
    BIAS_EDGES = (None, -50, -40, -30, -25, -20, -15, -10, -5, 0,
                  5, 10, 15, 20, 25, 30, 40, 50, None)

    @classmethod
    def _bias_hist(cls, vals: np.ndarray, amounts: np.ndarray) -> List[Dict[str, Any]]:
        """按 :data:`BIAS_EDGES` 分桶（左闭右开，首尾开口）。"""
        out: List[Dict[str, Any]] = []
        n = int(vals.size)
        for i in range(len(cls.BIAS_EDGES) - 1):
            lo, hi = cls.BIAS_EDGES[i], cls.BIAS_EDGES[i + 1]
            if lo is None:
                mask = vals < hi
                label = f"< {hi:d}%"
            elif hi is None:
                mask = vals >= lo
                label = f"≥ {lo:d}%"
            else:
                mask = (vals >= lo) & (vals < hi)
                label = f"{lo:d}% ~ {hi:d}%"
            cnt = int(mask.sum())
            out.append({
                "lo": lo,
                "hi": hi,
                "label": label,
                "n": cnt,
                "ratio": round(cnt / n, 4) if n else 0.0,
                "amount_yi": round(float(amounts[mask].sum()) / 1e8, 2) if cnt else 0.0,
            })
        return out

    @staticmethod
    def _bias_metrics(vals: np.ndarray, amounts: np.ndarray) -> Dict[str, Any]:
        """均值 / 中位数 / 分位 / 正负占比 / 成交额加权均值。"""
        n = int(vals.size)
        if n == 0:
            return {"n": 0}
        p = np.percentile(vals, [10, 25, 75, 90])
        total_amt = float(amounts.sum())
        weighted = float((vals * amounts).sum() / total_amt) if total_amt > 0 else None
        return {
            "n": n,
            "mean": round(float(vals.mean()), 3),
            "median": round(float(np.median(vals)), 3),
            "weighted_mean": None if weighted is None else round(weighted, 3),
            "std": round(float(vals.std(ddof=1)), 3) if n > 1 else 0.0,
            "min": round(float(vals.min()), 3),
            "max": round(float(vals.max()), 3),
            "p10": round(float(p[0]), 3),
            "p25": round(float(p[1]), 3),
            "p75": round(float(p[2]), 3),
            "p90": round(float(p[3]), 3),
            "pos_ratio": round(float((vals > 0).mean()), 4),
            "neg_ratio": round(float((vals < 0).mean()), 4),
            "over20_ratio": round(float((vals > 20).mean()), 4),
            "under20_ratio": round(float((vals < -20).mean()), 4),
        }

    # ------------------------------------------------------------------
    # 市场情绪统计（涨停 / 跌停 / 炸板 / 昨涨停今溢价 / 最高板与板块）
    # ------------------------------------------------------------------
    @staticmethod
    def _prem_stats(
        ro: np.ndarray,
        rc: np.ndarray,
        lu: np.ndarray,
        ld: np.ndarray,
        idx: np.ndarray,
    ) -> Dict[str, Any]:
        """「昨日涨停股今日表现」的一小组统计（``idx`` 为今日有行情的 cohort 行号）。"""
        if idx.size == 0:
            return {
                "n": 0, "prem_open": None, "prem_close": None,
                "prem_open_median": None, "prem_close_median": None,
                "high_open_ratio": None, "red_ratio": None,
                "promote_n": 0, "limit_down": 0, "big_loss": 0, "big_loss_ratio": None,
            }
        o = ro[idx]
        c = rc[idx]
        o = o[np.isfinite(o)]
        c = c[np.isfinite(c)]
        return {
            "n": int(idx.size),
            "prem_open": round(float(o.mean()), 3) if o.size else None,
            "prem_close": round(float(c.mean()), 3) if c.size else None,
            "prem_open_median": round(float(np.median(o)), 3) if o.size else None,
            "prem_close_median": round(float(np.median(c)), 3) if c.size else None,
            "high_open_ratio": round(float((o > 0).mean()), 4) if o.size else None,
            "red_ratio": round(float((c > 0).mean()), 4) if c.size else None,
            "promote_n": int(lu[idx].sum()),
            "limit_down": int(ld[idx].sum()),
            "big_loss": int((c <= -5.0).sum()) if c.size else 0,
            "big_loss_ratio": round(float((c <= -5.0).mean()), 4) if c.size else None,
        }

    def sentiment(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """市场情绪复盘：涨停 / 跌停家数、炸板率、昨涨停今日溢价率、最高板与板块分布。

        涨跌停判定、封板形态、连板数与 :meth:`streaks` **同一套口径**
        （``limits.limit_masks`` / ``seal_shape`` + 同一套向量化连板算法），
        所以本页的「涨停家数 / 最高板」与连板梯队页天然对得上。

        除当日横截面外，还把「前一交易日涨停股在统计日的表现」与「最近 ``days``
        个交易日的情绪趋势」一起算出来，并给走势折线图附一份 ``cycle_history``
        （最近 ``cycle_days`` 个交易日的周期分与当日原始指标）。

        全部指标只依赖「每只股票截至锚点日的最后 ``win_len`` 根 K 线」这一块窗口 ——
        其中 ``win_len = max(60, days+59, cycle_days+59)``：多留 59 根是为了让
        走势 / 趋势**最早那天**的连板数也能完整回溯 60 根（与 :meth:`streaks` 的
        默认 ``window=60`` 同口径），而不是在窗口起点被截断。与全历史逐日重算等价。

        **溢价率口径**（单位 %）::

            开盘溢价 = (今开 − 昨收) / 昨收 × 100
            收盘溢价 = (今收 − 昨收) / 昨收 × 100     # 含今日继续涨停的

        基准「昨收」= 该股在**前一交易日**的未复权收盘价（与涨停判定同一基准）。
        ``昨涨停`` = 前一交易日涨停的股票（按当日实际交易日匹配，停牌股不算）。
        今日停牌的昨涨停股不进溢价率均值 / 晋级只数，但仍计入「昨日涨停家数」与
        晋级率分母（``prem_missing`` 单独报数）。

        :param params: ``date``（统计交易日，空 = 最新）/ ``days``（趋势天数 5~60）/
            ``cycle_days``（周期走势图回看交易日数 20~250，默认 120）/
            ``boards`` / ``markets`` / ``exclude_st``（默认 False）/ ``st_limit``
            （ST 按 5% 判定，默认 False，理由同 :meth:`streaks`）
        """
        t_start = time.perf_counter()
        days = max(5, min(60, int(params.get("days") or 20)))
        cycle_days = max(20, min(250, int(params.get("cycle_days") or 120)))
        st_limit = bool(params.get("st_limit") or False)
        exclude_st = bool(params.get("exclude_st") or False)

        markets = params.get("markets")
        markets = list(MARKET_ORDER) if markets is None else [
            m.lower() for m in as_multi(markets)
        ]
        unknown_m = [m for m in markets if m not in MARKET_ORDER]
        if unknown_m or not markets:
            return {"ok": False, "rows": [], "trend": [],
                    "reason": f"交易所取值非法 {unknown_m or markets}"
                              f"（可选：{'/'.join(MARKET_ORDER)}）"}
        boards = params.get("boards")
        boards = list(BOARD_ORDER) if boards is None else as_multi(boards)
        if not boards:
            return {"ok": False, "rows": [], "trend": [], "reason": "未选择任何板块"}
        unknown_b = [b for b in boards if b not in BOARD_ORDER]
        if unknown_b:
            return {"ok": False, "rows": [], "trend": [],
                    "reason": f"未知板块 {unknown_b}（可选：{'/'.join(BOARD_ORDER)}）"}

        df = self.bars()
        if len(df) == 0:
            return {"ok": False, "rows": [], "trend": [],
                    "reason": "本地行情缓存为空，请先点『刷新数据』"}
        all_dates = self.all_dates()
        if len(all_dates) == 0:
            return {"ok": False, "rows": [], "trend": [], "reason": "没有可用交易日"}

        date_min = ymd_to_iso(int(all_dates[0]))
        date_max = ymd_to_iso(int(all_dates[-1]))
        raw_date = params.get("date")
        if raw_date:
            d = iso_to_ymd(str(raw_date))
            if not np.isin(d, all_dates):
                return {
                    "ok": False, "rows": [], "trend": [],
                    "reason": f"{ymd_to_iso(d)} 不是本地数据里的交易日"
                              f"（可选范围 {date_min} ~ {date_max}）",
                    "date_out_of_range": True, "date_min": date_min, "date_max": date_max,
                }
            anchor = int(d)
        else:
            anchor = int(all_dates[-1])
        at = int(np.searchsorted(all_dates, anchor))
        prev_date = int(all_dates[at - 1]) if at > 0 else None

        # --- 1) 类别层过滤（交易所 / 板块 / ST） --------------------------
        # +59：最早那天的连板数也要能完整回溯 60 根（别在窗口起点被截断）
        win_len = max(STREAK_WINDOW, days + STREAK_WINDOW - 1,
                      cycle_days + STREAK_WINDOW - 1)
        win = self._streak_window(anchor, win_len)
        rows_, cat_arr, pos = win["rows"], win["cat"], win["pos"]
        seg_len_row = win["seg_len"]
        if rows_.size == 0:
            return {"ok": False, "rows": [], "trend": [], "reason": "窗口内没有行情数据"}

        cats = df["code"].cat.categories
        n_cat = len(cats)
        cat_names = [self.names.get(c) or "" for c in cats]
        cat_ok = np.ones(n_cat, dtype=bool)
        cat_ok &= np.fromiter(
            (is_a_share(c) for c in cats), dtype=bool, count=n_cat
        )
        if len(markets) < len(MARKET_ORDER):
            mset = set(markets)
            cat_ok &= np.fromiter(
                (split_code(c)[1] in mset for c in cats), dtype=bool, count=n_cat
            )
        if len(boards) < len(BOARD_ORDER):
            bmap = self.board_map(list(cats))
            allowed = set(boards)
            cat_ok &= np.fromiter(
                (bmap.get(c) in allowed for c in cats), dtype=bool, count=n_cat
            )
        if exclude_st:
            cat_ok &= np.fromiter(
                (not is_st_or_delisting(n) for n in cat_names), dtype=bool, count=n_cat
            )

        # --- 2) 取窗口、算涨跌停 / 封板形态 / 连板数 -----------------------
        sub = df.iloc[rows_]
        date_raw = sub["date"].to_numpy()
        close = sub["close"].to_numpy(dtype="float64")
        open_ = sub["open"].to_numpy(dtype="float64")
        high = sub["high"].to_numpy(dtype="float64")
        low = sub["low"].to_numpy(dtype="float64")
        amount = sub["amount"].to_numpy(dtype="float64")
        volume = sub["volume"].to_numpy(dtype="float64")
        di = np.searchsorted(all_dates, date_raw).astype("int64")
        n = rows_.size

        prev = np.full(n, np.nan)
        if n > 1:
            prev[1:] = np.where(pos[1:] > 0, close[:-1], np.nan)
        is_ipo = rows_ == win["starts"][cat_arr]
        factors = np.fromiter(
            (limit_factor(c, cat_names[i], st_limit) for i, c in enumerate(cats)),
            dtype="int64", count=n_cat,
        )
        factor_row = factors[cat_arr]
        lu, tu, ld = limit_masks(close, high, low, prev, factor_row, is_ipo)
        seal = seal_shape(lu, open_, low, prev, factor_row)

        gp = np.arange(n, dtype="int64")
        boundary = (~lu) | (pos == 0)
        streak_all = np.where(
            boundary, 0, gp - np.maximum.accumulate(np.where(boundary, gp, -1))
        )
        cat_in = cat_ok[cat_arr]
        capped = ((pos == seg_len_row - 1) & lu
                  & (streak_all >= seg_len_row - 1) & (seg_len_row >= win_len))

        # 价格统一换成「分」整数再比大小 / 算收益率：缓存是 float32，
        # 直接用浮点比值会让「今开 == 昨收」这种平开被 1e-7 的噪声判成高开。
        def _cents(x: np.ndarray) -> np.ndarray:
            a = np.nan_to_num(np.asarray(x, dtype="float64"),
                              nan=0.0, posinf=0.0, neginf=0.0)
            return np.rint(a * 100.0).astype("int64")

        close_c = _cents(close)
        open_c = _cents(open_)
        prev_ok = np.isfinite(prev) & (prev > 0)
        prev_c = _cents(np.where(prev_ok, prev, 0.0))

        # --- 3) 逐日聚合 ---------------------------------------------------
        # base 区间 = 趋势区间（近 days 日）与周期走势区间（近 cycle_days 日）的并：
        # trend 只给最后 days 天，cycle_history 给最后 cycle_days 天（走势折线图用）。
        # 窗口长度同步取 max(60, days+2, cycle_days+2)：走势最早那天的「昨日涨停」
        # 以及它自己的前收都还在这只股票的窗口里（与全历史逐日重算等价）。
        trend_start = max(0, at - days + 1)
        hist_start = max(0, at - cycle_days + 1)
        base_start = min(trend_start, hist_start)
        n_base = at - base_start + 1
        trend_di = np.arange(trend_start, at + 1)
        n_days = int(trend_di.size)
        trend_off = trend_start - base_start     # trend 第 1 天在 base 里的下标
        in_base = cat_in & (di >= base_start) & (di <= at)

        def _cnt(mask: np.ndarray) -> np.ndarray:
            return np.bincount(
                di[mask] - base_start, minlength=n_base
            ).astype("int64")

        lu_d = _cnt(lu & in_base)
        tu_d = _cnt(tu & in_base)
        ld_d = _cnt(ld & in_base)
        ow_d = _cnt((seal == "一字板") & lu & in_base)
        adv_d = _cnt(in_base & prev_ok & (close_c > prev_c))
        dec_d = _cnt(in_base & prev_ok & (close_c < prev_c))
        flat_d = _cnt(in_base & prev_ok & (close_c == prev_c))
        ms_d = np.zeros(n_base, dtype="int64")
        m_lu = in_base & lu
        if m_lu.any():
            np.maximum.at(ms_d, di[m_lu] - base_start, streak_all[m_lu])

        # 「昨日涨停」的行间连接：同一只股票相邻两行、且日期正好差 1 个交易日。
        # 停牌股的前一行不是昨天 → 不算「昨日涨停」（否则会拿几天前的涨停冒充）。
        is_prev_day = np.zeros(n, dtype=bool)
        if n > 1:
            is_prev_day[1:] = (pos[1:] > 0) & (di[1:] == di[:-1] + 1)
        yday_lu = np.zeros(n, dtype=bool)
        if n > 1:
            yday_lu[1:] = is_prev_day[1:] & lu[:-1]
        yday_streak = np.zeros(n, dtype="int64")
        if n > 1:
            yday_streak[1:] = np.where(is_prev_day[1:], streak_all[:-1], 0)
        base_c = np.zeros(n, dtype="int64")
        if n > 1:
            base_c[1:] = np.where(is_prev_day[1:], close_c[:-1], 0)

        # 溢价率（%），只在「昨日涨停 & 今日有行情 & 价格有效」的行上非 NaN
        ro = np.full(n, np.nan)
        rc = np.full(n, np.nan)
        m_ret = cat_in & yday_lu & (base_c > 0)
        m_ro = m_ret & (open_c > 0)
        m_rc = m_ret & (close_c > 0)
        ro[m_ro] = (open_c[m_ro] / base_c[m_ro] - 1.0) * 100.0
        rc[m_rc] = (close_c[m_rc] / base_c[m_rc] - 1.0) * 100.0

        cohort = cat_in & yday_lu & (di >= base_start)
        coh_idx = np.flatnonzero(cohort)
        coh_day = (di[coh_idx] - base_start) if coh_idx.size else np.empty(0, "int64")

        # 每个 base 日的「昨日涨停家数 / 昨日跌停家数」（= 前一个交易日的涨停/跌停数）
        prev_lu_d = np.zeros(n_base, dtype="int64")
        prev_ld_d = np.zeros(n_base, dtype="int64")
        if base_start > 0:
            ps = base_start - 1
            m_prev = cat_in & (di >= ps) & (di <= at - 1)
            prev_lu_d = np.bincount(
                di[m_prev & lu] - ps, minlength=n_base
            )[:n_base].astype("int64")
            prev_ld_d = np.bincount(
                di[m_prev & ld] - ps, minlength=n_base
            )[:n_base].astype("int64")

        trend: List[Dict[str, Any]] = []
        cycle_history: List[Dict[str, Any]] = []
        for bi in range(n_base):
            sel = coh_idx[coh_day == bi]
            ps_i = self._prem_stats(ro, rc, lu, ld, sel)
            denom = int(lu_d[bi] + tu_d[bi])
            prev_lu_i = int(prev_lu_d[bi])
            item = {
                "date": ymd_to_iso(int(all_dates[base_start + bi])),
                "limit_up": int(lu_d[bi]),
                "touched_up": int(tu_d[bi]),
                "limit_down": int(ld_d[bi]),
                "one_word": int(ow_d[bi]),
                "broken_rate": round(float(tu_d[bi]) / denom, 4) if denom else None,
                "seal_rate": round(float(lu_d[bi]) / denom, 4) if denom else None,
                "prev_limit_up": prev_lu_i,
                "prem_n": ps_i["n"],
                "prem_open": ps_i["prem_open"],
                "prem_close": ps_i["prem_close"],
                "promotion": (round(ps_i["promote_n"] / prev_lu_i, 4)
                              if prev_lu_i else None),
                "advance": int(adv_d[bi]),
                "decline": int(dec_d[bi]),
                "flat": int(flat_d[bi]),
                "max_streak": int(ms_d[bi]),
            }
            # 情绪周期（逐日）：与当日指标同一套口径
            cy_i = cycle_index(
                limit_up=item["limit_up"], limit_down=item["limit_down"],
                broken_rate=item["broken_rate"], prem_close=item["prem_close"],
                advance=item["advance"], decline=item["decline"],
                max_streak=item["max_streak"],
            )
            ch = {
                "date": item["date"],
                "score": cy_i["score"],
                "phase": cy_i["phase"],
                "phase_index": cy_i["phase_index"],
                "delta_1d": None,
                # 折线图悬停用的当日原始指标（与 score 同一套口径）
                "limit_up": item["limit_up"],
                "limit_down": item["limit_down"],
                "touched_up": item["touched_up"],
                "broken_rate": item["broken_rate"],
                "prem_close": item["prem_close"],
                "promotion": item["promotion"],
                "advance": item["advance"],
                "decline": item["decline"],
                "max_streak": item["max_streak"],
            }
            if cycle_history and ch["score"] is not None:
                prev_sc = cycle_history[-1]["score"]
                if prev_sc is not None:
                    ch["delta_1d"] = round(ch["score"] - prev_sc, 1)
            cycle_history.append(ch)
            if bi >= trend_off:
                # trend 只带周期摘要（分数/阶段），明细留在 cycle_history
                item["cycle"] = {
                    "score": cy_i["score"],
                    "phase": cy_i["phase"],
                    "phase_index": cy_i["phase_index"],
                }
                trend.append(item)

        # --- 4) 统计日（锚点）的昨涨停今日表现 -----------------------------
        today_i = n_base - 1
        sel_all = coh_idx[coh_day == today_i]
        sel_first = sel_all[yday_streak[sel_all] == 1]
        sel_multi = sel_all[yday_streak[sel_all] >= 2]
        ps_all = self._prem_stats(ro, rc, lu, ld, sel_all)
        ps_first = self._prem_stats(ro, rc, lu, ld, sel_first)
        ps_multi = self._prem_stats(ro, rc, lu, ld, sel_multi)
        prev_lu = int(prev_lu_d[today_i])

        prev_lu_mask = np.zeros(n, dtype=bool)
        if at > 0:
            prev_lu_mask = cat_in & lu & (di == at - 1)
        prev_first_n = int((prev_lu_mask & (streak_all == 1)).sum())
        prev_multi_n = int((prev_lu_mask & (streak_all >= 2)).sum())

        # --- 5) 统计日样本、涨停明细与板块分布 -----------------------------
        on_anchor = cat_in & (di == at)
        n_pool = int(cat_ok.sum())
        n_on_anchor = int(on_anchor.sum())
        lu_idx = np.flatnonzero(lu & cat_in & (di == at))
        if lu_idx.size:
            order = lu_idx[np.lexsort((-amount[lu_idx], -streak_all[lu_idx]))]
        else:
            order = lu_idx

        def _row_of(k: int) -> Dict[str, Any]:
            k = int(k)
            code = str(cats[cat_arr[k]])
            nm = cat_names[cat_arr[k]]
            ind = self.industries.get(code) or {"l1": None, "l2": None, "l3": None}
            cpts = self.concepts.get(code) or []
            fsh = self.shares.get(code)
            cl = float(close[k])
            mcap = self.shares.mcap_yi(code, cl)
            st = int(streak_all[k])
            pct = None
            if prev_ok[k] and prev_c[k] > 0:
                pct = float(close_c[k]) / float(prev_c[k]) - 1.0
            return {
                "code": code,
                "symbol": code.split(".")[0],
                "name": nm or code.split(".")[0],
                "market": split_code(code)[1].upper(),
                "board": board_of(code),
                "streak": st,
                "streak_label": f"{st}连板" if st > 1 else "首板",
                "seal": str(seal[k]),
                "limit_factor": int(factor_row[k]),
                "limit_rate": factor_label(int(factor_row[k])),
                "is_st": is_st_name(nm),
                "is_delisting": "退" in nm,
                "date": ymd_to_iso(int(date_raw[k])),
                "close": round(cl, 2),
                "open": round(float(open_[k]), 2),
                "high": round(float(high[k]), 2),
                "low": round(float(low[k]), 2),
                "pct_change": None if pct is None else round(pct, 5),
                "amount": round(float(amount[k]), 0),
                "amount_yi": fmt_amount_yi(amount[k]),
                "volume_hand": round(float(volume[k]) / 100.0, 0),
                "float_shares_yi": None if fsh is None else round(fsh / 1e8, 3),
                "float_mcap_yi": None if mcap is None else round(float(mcap), 2),
                "industry_l1": ind["l1"],
                "industry_l2": ind["l2"],
                "industry_l3": ind["l3"],
                "concepts": cpts,
                "concept_n": len(cpts),
                "capped": bool(capped[k]),
            }

        rows = [_row_of(int(k)) for k in order]
        n_lu = len(rows)

        ind_groups: Dict[str, Dict[str, Any]] = {}
        cpt_groups: Dict[str, Dict[str, Any]] = {}
        bd_groups: Dict[str, Dict[str, Any]] = {}
        ind_unmapped = 0
        cpt_unmapped = 0
        for k in order:
            k = int(k)
            code = str(cats[cat_arr[k]])
            amt = float(amount[k])
            ind = self.industries.get(code) or {}
            l2 = ind.get("l2")
            if l2:
                g = ind_groups.setdefault(
                    l2, {"l2": l2, "n": 0, "multi": 0, "amount": 0.0}
                )
                g["n"] += 1
                g["amount"] += amt
                if streak_all[k] >= 2:
                    g["multi"] += 1
            else:
                ind_unmapped += 1
            cpts = self.concepts.get(code) or []
            if not cpts:
                cpt_unmapped += 1
            for c in cpts:
                g = cpt_groups.setdefault(c, {"concept": c, "n": 0, "amount": 0.0})
                g["n"] += 1
                g["amount"] += amt
            b = board_of(code)
            g = bd_groups.setdefault(b, {"board": b, "n": 0, "amount": 0.0})
            g["n"] += 1
            g["amount"] += amt

        industry_summary = sorted(
            ({
                "l2": g["l2"], "n": g["n"], "multi": g["multi"],
                "ratio": round(g["n"] / n_lu, 4) if n_lu else 0.0,
                "amount_yi": round(g["amount"] / 1e8, 2),
            } for g in ind_groups.values()),
            key=lambda x: (-x["n"], -x["amount_yi"], x["l2"]),
        )
        concept_summary = sorted(
            ({
                "concept": g["concept"], "n": g["n"],
                "ratio": round(g["n"] / n_lu, 4) if n_lu else 0.0,
                "amount_yi": round(g["amount"] / 1e8, 2),
            } for g in cpt_groups.values()),
            key=lambda x: (-x["n"], -x["amount_yi"], x["concept"]),
        )
        board_summary = []
        for b in BOARD_ORDER:
            g = bd_groups.get(b)
            if not g:
                continue
            board_summary.append({
                "board": b,
                "n": g["n"],
                "ratio": round(g["n"] / n_lu, 4) if n_lu else 0.0,
                "amount_yi": round(g["amount"] / 1e8, 2),
            })

        # --- 6) 昨日涨停股今日表现明细 -------------------------------------
        yday_idx = np.flatnonzero(prev_lu_mask)
        yrows: List[Dict[str, Any]] = []
        for k in yday_idx:
            k = int(k)
            code = str(cats[cat_arr[k]])
            nm = cat_names[cat_arr[k]]
            ind = self.industries.get(code) or {"l1": None, "l2": None, "l3": None}
            st = int(streak_all[k])
            has_today = (k + 1 < n) and bool(is_prev_day[k + 1])
            base = float(close_c[k]) / 100.0 if close_c[k] > 0 else float(close[k])
            item: Dict[str, Any] = {
                "code": code,
                "symbol": code.split(".")[0],
                "name": nm or code.split(".")[0],
                "is_st": is_st_name(nm),
                "board": board_of(code),
                "industry_l1": ind["l1"],
                "industry_l2": ind["l2"],
                "industry_l3": ind["l3"],
                "yday_streak": st,
                "yday_streak_label": f"{st}连板" if st > 1 else "首板",
                "yday_seal": str(seal[k]),
                "yday_close": round(base, 2),
                "yday_amount_yi": fmt_amount_yi(amount[k]),
                "date": ymd_to_iso(anchor),
                "suspended": not has_today,
                "today_open": None,
                "today_close": None,
                "open_prem": None,
                "close_prem": None,
                "today_limit_up": False,
                "today_limit_down": False,
                "today_touched": False,
                "today_seal": "",
                "today_state": "停牌",
                "amount_yi": None,
                "float_mcap_yi": None,
                "concepts": self.concepts.get(code) or [],
            }
            if has_today:
                j = k + 1
                op = float(ro[j]) if np.isfinite(ro[j]) else None
                cp = float(rc[j]) if np.isfinite(rc[j]) else None
                mcap = self.shares.mcap_yi(code, float(close[j]))
                if lu[j]:
                    state_txt, seal_txt = "涨停", str(seal[j])
                elif ld[j]:
                    state_txt, seal_txt = "跌停", ""
                elif tu[j]:
                    state_txt, seal_txt = "炸板", ""
                elif cp is None:
                    state_txt, seal_txt = "—", ""
                elif cp > 0:
                    state_txt, seal_txt = "红盘", ""
                elif cp < 0:
                    state_txt, seal_txt = "绿盘", ""
                else:
                    state_txt, seal_txt = "平盘", ""
                item.update({
                    "today_open": round(float(open_[j]), 2),
                    "today_close": round(float(close[j]), 2),
                    "open_prem": None if op is None else round(op, 3),
                    "close_prem": None if cp is None else round(cp, 3),
                    "today_limit_up": bool(lu[j]),
                    "today_limit_down": bool(ld[j]),
                    "today_touched": bool(tu[j]),
                    "today_seal": seal_txt,
                    "today_state": state_txt,
                    "amount_yi": fmt_amount_yi(amount[j]),
                    "float_mcap_yi": None if mcap is None else round(float(mcap), 2),
                })
            yrows.append(item)
        # 默认按今日收盘溢价降序（停牌 / 无溢价的沉底）
        yrows.sort(key=lambda r: (r["close_prem"] is None, -(r["close_prem"] or 0.0)))

        # --- 7) 指标汇总 / 文案 --------------------------------------------
        denom = n_lu + int(tu_d[today_i])
        max_streak = int(streak_all[order[0]]) if n_lu else 0
        max_streak_count = (
            int((streak_all[order] == max_streak).sum()) if n_lu else 0
        )
        promo_n = int(ps_all["promote_n"])
        promotion = round(promo_n / prev_lu, 4) if prev_lu else None
        metrics = {
            "limit_up": n_lu,
            "touched_up": int(tu_d[today_i]),
            "limit_down": int(ld_d[today_i]),
            "one_word": int(ow_d[today_i]),
            "broken_rate": round(float(tu_d[today_i]) / denom, 4) if denom else None,
            "seal_rate": round(float(n_lu) / denom, 4) if denom else None,
            "advance": int(adv_d[today_i]),
            "decline": int(dec_d[today_i]),
            "flat": int(flat_d[today_i]),
            "max_streak": max_streak,
            "max_streak_count": max_streak_count,
            "max_streak_name": rows[0]["name"] if rows else None,
            "max_streak_code": rows[0]["code"] if rows else None,
            "prev_limit_up": prev_lu,
            "prev_limit_down": int(prev_ld_d[today_i]),
            "promote_n": promo_n,
            "promotion": promotion,
            # 昨涨停今日表现（全部 = 昨首板 + 昨连板）
            "prem_n": ps_all["n"],
            "prem_missing": prev_lu - ps_all["n"],
            "prem_open": ps_all["prem_open"],
            "prem_close": ps_all["prem_close"],
            "prem_open_median": ps_all["prem_open_median"],
            "prem_close_median": ps_all["prem_close_median"],
            "high_open_ratio": ps_all["high_open_ratio"],
            "red_ratio": ps_all["red_ratio"],
            "prem_limit_down": ps_all["limit_down"],
            "prem_big_loss": ps_all["big_loss"],
            "prem_big_loss_ratio": ps_all["big_loss_ratio"],
        }
        prem_groups = [
            {"key": "all", "label": "昨日涨停合计", "prev_n": prev_lu,
             "promotion": promotion, **ps_all},
            {"key": "first", "label": "昨日首板", "prev_n": prev_first_n,
             "promotion": (round(ps_first["promote_n"] / prev_first_n, 4)
                           if prev_first_n else None), **ps_first},
            {"key": "multi", "label": "昨日连板", "prev_n": prev_multi_n,
             "promotion": (round(ps_multi["promote_n"] / prev_multi_n, 4)
                           if prev_multi_n else None), **ps_multi},
        ]

        # --- 7.1) 情绪周期指数（0~100）：6 项分项固定刻度加权 + 单日/5日变化 --
        cycle = cycle_index(
            limit_up=metrics["limit_up"], limit_down=metrics["limit_down"],
            broken_rate=metrics["broken_rate"], prem_close=metrics["prem_close"],
            advance=metrics["advance"], decline=metrics["decline"],
            max_streak=metrics["max_streak"],
        )
        # 单日 / 5 日变化取周期走势序列（cycle_history，不受趋势图 days 影响）
        if cycle["score"] is not None and len(cycle_history) >= 2:
            prev_sc = cycle_history[-2]["score"]
            if prev_sc is not None:
                cycle["delta_1d"] = round(cycle["score"] - prev_sc, 1)
        if cycle["score"] is not None and len(cycle_history) >= 6:
            base_sc = cycle_history[-6]["score"]
            if base_sc is not None:
                cycle["delta_5d"] = round(cycle["score"] - base_sc, 1)
        cycle["direction"] = cycle_direction(cycle["delta_1d"])
        metrics["cycle_score"] = cycle["score"]
        metrics["cycle_phase"] = cycle["phase"]

        weekday_txt = "一二三四五六日"[datetime.strptime(
            ymd_to_iso(anchor), "%Y-%m-%d").weekday()]
        conditions = [
            f"统计日 {ymd_to_iso(anchor)}（周{weekday_txt}）· 基数日（昨收）"
            f"{ymd_to_iso(prev_date) if prev_date else '无'} · 板块 {'/'.join(boards)}"
            f" · {'剔除 ST/退市' if exclude_st else '含 ST/退市标的'}",
            f"样本：A 股正股 {n_on_anchor} 只（全池 {n_pool}，统计日停牌/无行情 "
            f"{n_pool - n_on_anchor}）· 交易所 {'/'.join(m.upper() for m in markets)}",
            "涨停 = 收盘 ≥ 涨停价（按分整数四舍五入：主板 10% / 创业板·科创板 20% / "
            "北交所 30%" + ("，主板 ST 5%" if st_limit else "，ST 按常规板近似") + "）",
            "炸板 = 盘中最高触及涨停价但收盘未封住；炸板率 = 炸板 ÷ (涨停 + 炸板)，"
            "封板率 = 1 − 炸板率",
            "昨涨停今日溢价率 = 前一交易日涨停股今日相对昨收的涨跌幅"
            "（开盘用今开、收盘用今收，含继续涨停的）；"
            "晋级率 = 今日继续涨停只数 ÷ 昨日涨停只数",
            f"最高板 / 连板数 = 截至统计日连续涨停天数（首板 = 1，回溯 {STREAK_WINDOW} 根）"
            f" · 情绪趋势 = 最近 {n_days} 个交易日（含统计日）"
            f" · 周期走势图 = 最近 {n_base} 个交易日（含统计日）",
            "情绪周期指数（0~100）= 涨停强度 20% + 跌停压力 18% + 封板意愿 14%"
            "（炸板率反向）+ 赚钱效应 18%（昨涨停今收溢价）+ 涨跌广度 18%"
            "（上涨 ÷ 涨跌家数）+ 连板高度 12%；各分项按固定刻度线性映射后加权，"
            "缺失项剔除后按剩余权重归一；走势图曲线逐日按同一公式重算",
        ]
        warnings: List[str] = []
        if int(capped.sum()):
            warnings.append(
                f"有 {int(capped.sum())} 只股票在 {win_len} 根窗口内全为涨停，"
                "其连板数可能被窗口截断"
            )
        if metrics["prem_missing"] > 0:
            warnings.append(
                f"{metrics['prem_missing']} 只昨日涨停股今日停牌/无行情，"
                "未计入溢价率均值与晋级只数（仍计入昨日涨停家数）"
            )
        warnings.append(CYCLE_NOTE)
        warnings.append(
            "溢价率基准为未复权昨收：若昨日涨停股今日除权除息，开盘/收盘溢价会失真"
        )
        warnings.append(
            "已知边界同连板梯队：除权日可能漏判涨停；创业/科创上市前 5 日、"
            "北交所首日、停牌复牌无涨跌幅限制日可能误判（本口径只剔除上市首日）"
        )
        st_n = sum(1 for n_ in cat_names if is_st_name(n_))
        if st_limit and st_n:
            warnings.append(
                f"已按 ST 5% 判定，涉及 {st_n} 只名称含 ST 的标的；本机行情实测"
                "这批标的的日内带宽多为 10%，若数据源并不含 5% 限制，会多算涨停 —— "
                "建议关闭该开关"
            )
        elif st_n and not st_limit:
            warnings.append(
                f"{st_n} 只名称含 ST 的标的按常规板块（10%/20%/30%）判定涨跌停"
            )

        return {
            "ok": True,
            "date": ymd_to_iso(anchor),
            "anchor": anchor,
            "prev_date": ymd_to_iso(prev_date) if prev_date else None,
            "weekday": "一二三四五六日"[datetime.strptime(
                ymd_to_iso(anchor), "%Y-%m-%d").weekday()],
            "days": n_days,
            "cycle_days": n_base,
            "window": win_len,
            "universe": {
                "pool": n_pool,
                "on_anchor": n_on_anchor,
                "not_on_anchor": n_pool - n_on_anchor,
            },
            "metrics": metrics,
            "cycle": cycle,
            "cycle_history": cycle_history,
            "prem_groups": prem_groups,
            "highest": rows[0] if rows else None,
            "industry_summary": industry_summary,
            "industry_unmapped": ind_unmapped,
            "concept_summary": concept_summary,
            "concept_unmapped": cpt_unmapped,
            "board_summary": board_summary,
            "trend": trend,
            "rows": rows,
            "rows_count": n_lu,
            "yesterday_rows": yrows,
            "yesterday_count": len(yrows),
            "yesterday_missing": sum(1 for r in yrows if r["suspended"]),
            "conditions": conditions,
            "warnings": warnings,
            "date_min": date_min,
            "date_max": date_max,
            "boards": boards,
            "markets": markets,
            "exclude_st": exclude_st,
            "st_limit": st_limit,
            "elapsed": round(time.perf_counter() - t_start, 3),
        }

    # ------------------------------------------------------------------
    # 二级行业 × 概念 交集
    # ------------------------------------------------------------------
    def intersect(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """求「二级行业板块 ∩ 概念板块」的交集个股。

        与 :meth:`screen` 的区别：这里只做**板块归属的集合运算**，不涉及均量
        窗口，所以取数只用得上锚点日那一行；全部代价是 5605 行的字典查询，
        实测 ~0.05s。

        集合定义（都限定在「锚点日有行情、且通过轻量过滤」的候选集内）::

            A = 二级行业 ∈ industries 的标的（industries 为空 = 全集）
            B = 概念命中 concepts 的标的（concepts 为空 = 全集；mode = any/all）
            结果 = A ∩ B

        行业侧**只有并集**：一只标的的二级行业是单值，选两个行业求交恒为空，
        所以不做 ``all``；概念侧是列表，故 ``any`` / ``all`` 都有意义。

        :param params: ``date``（锚点交易日，空 = 最新）/ ``industries``
            （二级行业名，列表或逗号串）/ ``concepts`` / ``concept_mode``
            （``any`` 并集 / ``all`` 交集）/ ``boards`` / ``markets`` /
            ``exclude_st`` / ``min_amount``（元）/ ``max_float_mcap``（亿元）/
            ``max_rows`` / ``sort``（默认按成交额降序）
        """
        t_start = time.perf_counter()
        cfg = self.config.section("screen")
        industries = self.resolve_industries(params)
        concepts = self.resolve_concepts(params)
        concept_mode = str(params.get("concept_mode") or "any").lower()
        if concept_mode not in ("any", "all"):
            concept_mode = "any"
        boards = self.resolve_boards(params, cfg)
        # 与 boards 一致：**显式传了** markets（哪怕空列表）就以调用方为准，
        # 不能用 `or` 兜底 —— 那会让「取消全部交易所勾选」静默变成「全市场」，
        # 界面上看着条件收紧、结果反而变多。
        markets = params.get("markets")
        if markets is None:
            markets = cfg.get("markets") or list(MARKET_ORDER)
        markets = [str(m).lower() for m in markets]
        exclude_st = params.get("exclude_st")
        if exclude_st is None:
            exclude_st = cfg.get("exclude_st", True)
        min_amount = float(params.get("min_amount") or 0.0)
        # 交集页面默认**不限**流通市值（选股那边的 150 亿默认值在这里没有依据）
        raw_mcap = params.get("max_float_mcap")
        max_float_mcap = float(raw_mcap or 0.0)
        max_rows = max(1, int(params.get("max_rows") or 1000))
        sort_key = str(params.get("sort") or "amount").lower()

        # 打错一个行业名 / 概念名 → 结果恒为空且不报错，是最难自查的一种失败，
        # 所以在入口处就挡掉，并把本地实际存在的名称回给前端。
        if industries:
            known = set(self.industries.l2_names())
            unknown = [x for x in industries if x not in known]
            if unknown:
                return {
                    "ok": False,
                    "reason": f"未知二级行业：{'、'.join(unknown[:5])}"
                    + (f" 等 {len(unknown)} 个" if len(unknown) > 5 else ""),
                    "unknown": unknown,
                    "rows": [],
                }
        if concepts:
            known_c = set(self.concepts.names())
            unknown_c = [x for x in concepts if x not in known_c]
            if unknown_c:
                return {
                    "ok": False,
                    "reason": f"未知概念：{'、'.join(unknown_c[:5])}"
                    + (f" 等 {len(unknown_c)} 个" if len(unknown_c) > 5 else ""),
                    "unknown": unknown_c,
                    "rows": [],
                }
        if not industries and not concepts:
            return {
                "ok": False,
                "reason": "请至少选择一个二级行业或一个概念，否则求不出交集",
                "rows": [],
            }
        if not boards:
            return {"ok": False, "reason": "未勾选任何板块，请至少选择一个", "rows": []}
        if not markets:
            return {"ok": False, "reason": "未勾选任何交易所，请至少选择一个", "rows": []}

        df = self.bars()
        if len(df) == 0:
            return {
                "ok": False,
                "reason": "本地行情缓存为空，请先点『刷新数据』",
                "rows": [],
            }
        all_dates = self.all_dates()
        date_min = ymd_to_iso(int(all_dates[0]))
        date_max = ymd_to_iso(int(all_dates[-1]))
        target_date = params.get("date")
        if target_date:
            d = iso_to_ymd(str(target_date))
            if not np.isin(d, all_dates):
                return {
                    "ok": False,
                    "reason": f"{ymd_to_iso(d)} 不是本地数据里的交易日"
                    f"（可选范围 {date_min} ~ {date_max}）",
                    "rows": [],
                    "date_out_of_range": True,
                    "date_min": date_min,
                    "date_max": date_max,
                }
            anchor = int(d)
        else:
            anchor = int(all_dates[-1])
        anchor_iso = ymd_to_iso(anchor)

        # --- 候选集：锚点日有行情 + 交易所 / 板块 / 轻量过滤 ---------------
        cats = df["code"].cat.categories
        n_cat = len(cats)
        cat_ok = np.ones(n_cat, dtype=bool)
        mset = set(markets)
        cat_ok &= np.fromiter(
            (split_code(c)[1] in mset for c in cats), dtype=bool, count=n_cat
        )
        if len(boards) < len(BOARD_ORDER):
            bmap = self.board_map(list(cats))
            allowed = set(boards)
            cat_ok &= np.fromiter(
                (bmap.get(c) in allowed for c in cats), dtype=bool, count=n_cat
            )
        total_universe = int(df["code"].nunique())

        idx = self._rows_in_window(np.array([anchor], dtype="int32"), cat_ok)
        # 先 copy 再改列：后面还要做几轮布尔过滤，链式赋值会退化成
        # copy-of-slice 并抛 SettingWithCopyWarning（而且不一定真的写进去）
        work = df.iloc[idx].copy()
        # 这里只有最多 5605 行，把 code 还原成普通字符串，避免 categorical 的
        # 边界情况（整表 1700 万行才需要 category 省内存）
        work["code"] = work["code"].astype(object)
        if min_amount > 0 and len(work):
            work = work[work["amount"] >= min_amount]
        if exclude_st and len(work):
            nm = {c: self.names.get(c) for c in work["code"].unique()}
            work = work[
                ~work["code"].map(lambda c: is_st_or_delisting(nm.get(c) or ""))
            ]
        mcap_missing = 0
        if max_float_mcap > 0 and len(work):
            smap = {c: self.shares.get(c) for c in work["code"].unique()}
            fs = work["code"].map(smap).astype("float64")
            mcap = fs * work["close"] / 1e8
            mcap_missing = int(mcap.isna().sum())
            work = work[mcap.notna() & (mcap < max_float_mcap)]

        base_codes = work["code"].tolist()
        base_set = set(base_codes)

        # --- 集合 A（二级行业）与集合 B（概念） ---------------------------
        l2_of: Dict[str, Optional[str]] = {
            c: self.industries.get_l2(c) for c in base_codes
        }
        cpts_of: Dict[str, List[str]] = {
            c: self.concepts.get(c, sort_by_size=True) for c in base_codes
        }
        industry_missing = sum(1 for c in base_codes if not l2_of.get(c))
        concept_missing = sum(1 for c in base_codes if not cpts_of.get(c))

        if industries:
            want_ind = set(industries)
            set_a = {c for c in base_codes if l2_of.get(c) in want_ind}
            a_label = f"二级行业（任一命中）：{'、'.join(industries)}"
        else:
            set_a = set(base_set)
            a_label = "不限二级行业（全集）"
        if concepts:
            set_b = self.concepts.filter_codes(base_codes, concepts, mode=concept_mode)
            b_label = (
                f"概念（{'同时命中全部' if concept_mode == 'all' else '命中任一'}）："
                + "、".join(concepts)
            )
        else:
            set_b = set(base_set)
            b_label = "不限概念（全集）"

        inter = set_a & set_b
        only_a = set_a - set_b
        only_b = set_b - set_a

        # --- 明细 ---------------------------------------------------------
        want_cpt = set(concepts)
        rows: List[Dict[str, Any]] = []
        src = work[work["code"].isin(inter)]
        for r in src.itertuples(index=False):
            code = str(r.code)
            close = float(r.close)
            ind = self.industries.get(code) or {"l1": None, "l2": None, "l3": None}
            full_cpts = cpts_of.get(code) or []
            hit_cpts = [c for c in full_cpts if c in want_cpt]
            float_shares = self.shares.get(code)
            float_mcap = self.shares.mcap_yi(code, close)
            rows.append(
                {
                    "code": code,
                    "symbol": code.split(".")[0],
                    "name": self.names.get(code),
                    "market": split_code(code)[1].upper(),
                    "board": board_of(code),
                    "industry_l1": ind["l1"],
                    "industry_l2": ind["l2"],
                    "industry_l3": ind["l3"],
                    # 只带前 12 个（按成员数降序）—— 最多的一只票有 49 个概念，
                    # 1000 行全量返回会把响应体撑到几 MB，而前端也只展示前几个。
                    "concepts": full_cpts[:12],
                    "concept_n": len(full_cpts),
                    "hit_concepts": hit_cpts,
                    "hit_n": len(hit_cpts),
                    "is_st": is_st_name(self.names.get(code) or ""),
                    "trade_date": anchor_iso,
                    "close": round(close, 3),
                    "open": round(float(r.open), 3),
                    "high": round(float(r.high), 3),
                    "low": round(float(r.low), 3),
                    "pct_change": None if pd.isna(r.pct) else round(float(r.pct), 5),
                    "amount": round(float(r.amount), 0),
                    "amount_yi": fmt_amount_yi(r.amount),
                    "volume_hand": round(float(r.volume) / 100.0, 0),
                    "float_shares": (
                        None if float_shares is None else round(float(float_shares), 0)
                    ),
                    "float_shares_yi": (
                        None if float_shares is None else round(float_shares / 1e8, 3)
                    ),
                    "float_mcap_yi": (
                        None if float_mcap is None else round(float_mcap, 2)
                    ),
                }
            )
        sorters = {
            "amount": lambda x: (-(x["amount_yi"] or 0.0), x["code"]),
            "mcap": lambda x: (-(x["float_mcap_yi"] or 0.0), x["code"]),
            "pct": lambda x: (-(x["pct_change"] or 0.0), x["code"]),
            "close": lambda x: (-(x["close"] or 0.0), x["code"]),
            "concept_n": lambda x: (-x["concept_n"], x["code"]),
            "industry": lambda x: (x["industry_l2"] or "", x["code"]),
            "code": lambda x: x["code"],
            "name": lambda x: (x["name"] or "", x["code"]),
        }
        rows.sort(key=sorters.get(sort_key, sorters["amount"]))
        total = len(rows)
        rows = rows[:max_rows]

        # --- 交集为空时的「怎么调」建议 ------------------------------------
        # 空结果本身没法自查，于是把两侧各自最常见的标签回给前端：
        # 「A 里最热的概念」点一下就能进 B，「B 里最热的行业」点一下就能进 A。
        suggest: Dict[str, Any] = {}
        if not inter and base_codes:
            cnt_c: Counter = Counter()
            for c in set_a:
                cnt_c.update(cpts_of.get(c) or [])
            cnt_i: Counter = Counter()
            for c in set_b:
                l2 = l2_of.get(c)
                if l2:
                    cnt_i[l2] += 1
            suggest = {
                "concepts_in_industry": [
                    {"concept": k, "n": v} for k, v in cnt_c.most_common(15)
                ],
                "industries_in_concept": [
                    {"l2": k, "n": v} for k, v in cnt_i.most_common(15)
                ],
            }

        # --- 交集内部的两张分布（按交集统计，用于看结构） ------------------
        cnt_ind: Counter = Counter()
        cnt_cpt: Counter = Counter()
        for c in inter:
            l2 = l2_of.get(c)
            if l2:
                cnt_ind[l2] += 1
            cnt_cpt.update(cpts_of.get(c) or [])
        industry_summary = [
            {"l2": k, "n": v} for k, v in cnt_ind.most_common()
        ]
        concept_summary = [
            {"concept": k, "n": v} for k, v in cnt_cpt.most_common(40)
        ]

        conditions = [
            f"锚点交易日 {anchor_iso}",
            f"候选范围：{len(base_codes)} 只（当日有行情且通过条件；全市场 {total_universe} 只）",
            a_label,
            b_label,
            f"板块：{'/'.join(boards)}",
            f"交易所：{'/'.join(m.upper() for m in markets)}",
            "剔除 ST / 退市" if exclude_st else "包含 ST",
            f"成交额 ≥ {fmt_amount_yi(min_amount)} 亿元" if min_amount > 0 else "不限成交额",
            (
                f"流通市值 < {max_float_mcap:g} 亿元"
                if max_float_mcap > 0
                else "不限流通市值"
            ),
            "板块归属为本地文件当前成分（非历史快照）· 使用本地通达信日线（不复权）",
        ]
        warnings: List[str] = []
        if concept_missing:
            ratio = concept_missing / max(1, len(base_codes))
            warnings.append(
                f"{concept_missing} 只（{ratio:.1%}）在本地板块文件里没有概念归属，"
                "它们不会出现在概念集合 B 中"
            )
        if industry_missing:
            warnings.append(
                f"{industry_missing} 只在本地行业表里没有二级行业归属，"
                "选择任何行业时都不会命中它们"
            )
        if target_date:
            warnings.append(
                "概念 / 行业是本地文件的**当前**成份，回溯历史日期时并不等于"
                "当时的板块成分（是「用今天的板块看历史行情」）"
            )
        if warnings:
            warnings.append("工具只做数据统计，不构成任何投资建议")

        return {
            "ok": True,
            "anchor": anchor_iso,
            "anchor_raw": anchor,
            "date_query": target_date,
            "date_min": date_min,
            "date_max": date_max,
            "industries": industries,
            "industry_label": a_label,
            "concepts": concepts,
            "concept_mode": concept_mode,
            "concept_label": b_label,
            "boards": boards,
            "markets": markets,
            "exclude_st": exclude_st,
            "min_amount": min_amount,
            "max_float_mcap": max_float_mcap,
            "candidates": len(base_codes),
            "total_universe": total_universe,
            "set_a": len(set_a),
            "set_b": len(set_b),
            "intersect": len(inter),
            "only_a": len(only_a),
            "only_b": len(only_b),
            "union": len(set_a | set_b),
            "ratio_a": round(len(inter) / len(set_a), 4) if set_a else 0.0,
            "ratio_b": round(len(inter) / len(set_b), 4) if set_b else 0.0,
            "industry_missing": industry_missing,
            "concept_missing": concept_missing,
            "mcap_filtered_missing": mcap_missing,
            "concept_total": self.concepts.concept_count,
            "industry_summary": industry_summary,
            "concept_summary": concept_summary,
            "suggest": suggest,
            "conditions": conditions,
            "warnings": warnings,
            "sort": sort_key,
            "total": total,
            "truncated": total > len(rows),
            "rows": rows,
            "rows_count": len(rows),
            "elapsed": round(time.perf_counter() - t_start, 3),
        }

    # ------------------------------------------------------------------
    # 自选板块（T0002/blocknew，用户手工维护）
    # ------------------------------------------------------------------
    def watch_block_catalog(self, refresh: bool = True) -> Dict[str, Any]:
        """自选板块清单：给下拉框用的 ``{key, name, n, ...}``。

        ``key`` 是 ``.blk`` 文件名去掉后缀（ASCII，前端当引用传回），
        ``name`` 是通达信里显示的 GBK 中文名。两者都带上 —— 有的板块用户
        没改名，显示名就是文件名本身（``60-11-14`` / ``MACD_1-23``）。

        ``refresh=True``（默认）时先重算源文件指纹：用户在通达信里新建 /
        改名 / 删掉自选板块、或往板块里加减股票之后，**页面再调一次本接口
        就能看到最新清单，不必重启服务**。指纹只是 ``os.stat`` 那 20 来个
        文件（实测 0.34ms），随请求做没有负担；没变化时不会重新解析。
        """
        if refresh:
            try:
                self.watch_blocks.refresh()
            except Exception:
                pass          # 刷新失败就用现有索引，不能让清单接口整个挂掉
        blocks = self.watch_blocks.catalog()
        meta = self.watch_blocks.meta or {}
        return {
            "ok": True,
            "blocks": blocks,
            "total": len(blocks),
            "with_members": sum(1 for b in blocks if b["has_members"]),
            "member_codes": int(meta.get("member_codes") or 0),
            "source": meta.get("source"),
            "dir": meta.get("dir"),
            "verify": meta.get("verify") or {},
            "built_at": meta.get("built_at"),
        }

    def watch_block_panel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """自选板块看盘：选中板块的成员股 + 二级行业 / 概念映射。

        输出三块，对应界面上「下拉框 + 两个分布卡 + 明细表」::

            industry_summary  二级行业分布（``industries.summary()``，chip 可点过滤）
            concept_summary   概念分布（``concepts.summary()``）
            rows              成员股明细（代码 / 名称 / 二级行业 / 概念数 / 涨幅）

        分布基数口径（与选股页一致，是个容易被改坏的不变量）：
        ``summary_base`` 是**在应用行业 / 概念过滤之前**的成员集，两个分布卡
        永远按它统计 —— 否则点掉一个行业之后，其余 chip 会连带消失，
        用户就没法「换一个看」。所以先取快照再过滤。

        :param params: ``block``（板块文件名或显示名，必填）/ ``date``（锚点
            交易日，空 = 最新）/ ``industries`` / ``concepts`` +
            ``concept_mode``（``any`` 并集 / ``all`` 交集）/ ``exclude_st`` /
            ``min_amount``（元）/ ``max_rows`` / ``sort``（默认按成交额降序）
        """
        t_start = time.perf_counter()
        if self.watch_blocks.size == 0:
            return {
                "ok": False,
                "reason": "未找到通达信自选板块目录 T0002/blocknew",
                "rows": [],
            }
        ref = str(params.get("block") or params.get("key") or "").strip()
        if not ref:
            return {"ok": False, "reason": "缺少参数 block（自选板块）", "rows": []}
        info = self.watch_blocks.resolve(ref)
        if info is None:
            return {
                "ok": False,
                "reason": f"未知自选板块 {ref}",
                "blocks": self.watch_blocks.catalog(),
                "rows": [],
            }

        codes = self.watch_blocks.members_of(info["key"])
        block_info = dict(info)

        cfg = self.config.section("screen")
        industries = self.resolve_industries(params)
        concepts = self.resolve_concepts(params)
        concept_mode = str(params.get("concept_mode") or "any").lower()
        if concept_mode not in ("any", "all"):
            concept_mode = "any"
        exclude_st = params.get("exclude_st")
        if exclude_st is None:
            exclude_st = True
        min_amount = float(params.get("min_amount") or 0.0)
        max_rows = max(1, int(params.get("max_rows") or 800))
        sort_key = str(params.get("sort") or "amount").lower()

        # 名称打错 → 恒空且不报错，是最难自查的失败，入口就挡掉。
        if industries:
            known = set(self.industries.l2_names())
            unknown = [x for x in industries if x not in known]
            if unknown:
                return {
                    "ok": False,
                    "reason": f"未知二级行业：{'、'.join(unknown[:5])}",
                    "unknown": unknown,
                    "rows": [],
                }
        if concepts:
            known_c = set(self.concepts.names())
            unknown_c = [x for x in concepts if x not in known_c]
            if unknown_c:
                return {
                    "ok": False,
                    "reason": f"未知概念：{'、'.join(unknown_c[:5])}",
                    "unknown": unknown_c,
                    "rows": [],
                }

        df = self.bars()
        if len(df) == 0:
            return {
                "ok": False,
                "reason": "本地行情缓存为空，请先点『刷新数据』",
                "rows": [],
            }
        anchor, err = self._anchor(params)
        if err is not None:
            return {**err, "rows": []}
        assert anchor is not None
        anchor_iso = ymd_to_iso(anchor)

        base = {
            "ok": True,
            "block": block_info,
            "date": anchor_iso,
            "n_total": len(codes),
            "industries": industries,
            "concepts": concepts,
            "concept_mode": concept_mode,
            "exclude_st": exclude_st,
            "min_amount": min_amount,
            "rows": [],
        }
        if not codes:
            base["reason"] = "该自选板块没有成分股（文件为空）"
            return base

        # --- 候选集：该板块成员 ∩ 锚点日有行情 ---------------------------
        want = set(codes)
        cats = df["code"].cat.categories
        cat_ok = np.fromiter((c in want for c in cats), dtype=bool, count=len(cats))
        idx = self._rows_in_window(np.array([anchor], dtype="int32"), cat_ok)
        # 先 copy 再改列：后面还有几轮布尔过滤，链式赋值会退化成 copy-of-slice
        work = df.iloc[idx].copy()
        work["code"] = work["code"].astype(object)
        if min_amount > 0 and len(work):
            work = work[work["amount"] >= min_amount]
        if exclude_st and len(work):
            nm = {c: self.names.get(c) for c in work["code"].unique()}
            work = work[~work["code"].map(lambda c: is_st_or_delisting(nm.get(c) or ""))]

        quoted_codes = work["code"].tolist()
        n_quoted = len(quoted_codes)
        n_suspended = max(0, len(codes) - n_quoted)

        # --- 分布基数：**过滤前**取快照 --------------------------------
        # 这是选股页踩过的坑（见 MEMORY §6）：基数一旦跟着筛选链走，
        # 点掉一个行业之后其余 chip 会一起消失。先快照，再过滤。
        summary_base = list(dict.fromkeys(quoted_codes))
        industry_summary = self.industries.summary(summary_base)
        concept_summary = self.concepts.summary(summary_base)

        # --- 应用行业 / 概念过滤 ----------------------------------------
        l2_of: Dict[str, Optional[str]] = {
            c: self.industries.get_l2(c) for c in summary_base
        }
        keep = list(summary_base)
        if industries:
            want_ind = set(industries)
            keep = [c for c in keep if l2_of.get(c) in want_ind]
        if concepts:
            matched = self.concepts.filter_codes(keep, concepts, mode=concept_mode)
            keep = [c for c in keep if c in matched]
        keep_set = set(keep)

        # --- 明细 -------------------------------------------------------
        cpts_of: Dict[str, List[str]] = {
            c: self.concepts.get(c, sort_by_size=True) for c in summary_base
        }
        # 涨跌停判定要按「锚点日的前收 × 该股自己的涨跌幅限制」算整数分，
        # 与连板梯队 / 板块成分股同一套口径（limits.py）。
        lim = self._anchor_limits(anchor)
        want_cpt = set(concepts)
        rows: List[Dict[str, Any]] = []
        src = work[work["code"].isin(keep_set)]
        for r in src.itertuples(index=False):
            code = str(r.code)
            close = float(r.close)
            ind = self.industries.get(code) or {"l1": None, "l2": None, "l3": None}
            full_cpts = cpts_of.get(code) or []
            float_mcap = self.shares.mcap_yi(code, close)
            limv = lim.get(code, 0)
            rows.append(
                {
                    "code": code,
                    "symbol": split_code(code)[0],
                    "name": self.names.get(code),
                    "market": split_code(code)[1].upper(),
                    "board": board_of(code),
                    "industry_l1": ind["l1"],
                    "industry_l2": ind["l2"],
                    "industry_l3": ind["l3"],
                    # 只带前 12 个（按成员数降序）—— 最多的一只有 49 个概念，
                    # 几百行全量返回会把响应体撑到几 MB，前端也只展示前几个。
                    "concepts": full_cpts[:12],
                    "concept_n": len(full_cpts),
                    "hit_concepts": [c for c in full_cpts if c in want_cpt],
                    "is_st": is_st_name(self.names.get(code) or ""),
                    "limit": "涨停" if limv == 1 else ("跌停" if limv == -1 else ""),
                    "trade_date": anchor_iso,
                    "close": round(close, 3),
                    "pct_change": None if pd.isna(r.pct) else round(float(r.pct), 5),
                    "amount": round(float(r.amount), 0),
                    "amount_yi": fmt_amount_yi(r.amount),
                    "volume_hand": round(float(r.volume) / 100.0, 0),
                    "float_mcap_yi": (
                        None if float_mcap is None else round(float(float_mcap), 2)
                    ),
                }
            )
        sorters = {
            "amount": lambda x: (-(x["amount_yi"] or 0.0), x["code"]),
            "mcap": lambda x: (-(x["float_mcap_yi"] or 0.0), x["code"]),
            "pct": lambda x: (-(x["pct_change"] or 0.0), x["code"]),
            "close": lambda x: (-(x["close"] or 0.0), x["code"]),
            "concept_n": lambda x: (-x["concept_n"], x["code"]),
            "industry": lambda x: (x["industry_l2"] or "", x["code"]),
            "code": lambda x: x["code"],
            "name": lambda x: (x["name"] or "", x["code"]),
        }
        rows.sort(key=sorters.get(sort_key, sorters["amount"]))
        total = len(rows)
        rows = rows[:max_rows]

        conditions = [
            f"自选板块：{block_info['name']}（{block_info['file']}，{len(codes)} 只）",
            f"锚点交易日 {anchor_iso}",
            f"当日有行情 {n_quoted} 只"
            + (f"，停牌 / 未上市 {n_suspended} 只" if n_suspended else ""),
            f"二级行业：{'、'.join(industries)}" if industries else "不限二级行业",
            (
                f"概念（{'同时命中全部' if concept_mode == 'all' else '命中任一'}）："
                + "、".join(concepts)
            )
            if concepts
            else "不限概念",
            "剔除 ST / 退市" if exclude_st else "包含 ST",
            f"成交额 ≥ {fmt_amount_yi(min_amount)} 亿元" if min_amount > 0 else "不限成交额",
            "板块成分取自本地 blocknew 文件（用户手工维护，随增删而变）"
            "· 使用本地通达信日线（不复权）",
        ]
        warnings: List[str] = []
        if not industry_summary["groups"]:
            warnings.append(
                f"该板块 {len(summary_base)} 只成员在本地行业表里都没有二级行业归属"
            )
        if concept_summary["unmapped"]:
            warnings.append(
                f"{concept_summary['unmapped']} 只成员在本地板块文件里没有概念归属"
            )
        if warnings:
            warnings.append("工具只做数据统计，不构成任何投资建议")

        base.update(
            {
                "candidates": n_quoted,
                "n_suspended": n_suspended,
                "summary_base": len(summary_base),
                "matched": len(keep),
                "industry_summary": industry_summary,
                "concept_summary": concept_summary,
                "industry_missing": industry_summary["unmapped"],
                "concept_missing": concept_summary["unmapped"],
                "concept_total": self.concepts.concept_count,
                "sort": sort_key,
                "total": total,
                "truncated": total > len(rows),
                "rows_count": len(rows),
                "conditions": conditions,
                "warnings": warnings,
                "elapsed": round(time.perf_counter() - t_start, 3),
                "rows": rows,
            }
        )
        return base

    # ------------------------------------------------------------------
    # K 线
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 板块看盘（行业 / 地区 / 概念 / 风格）
    # ------------------------------------------------------------------
    def _index_dir(self) -> Optional[Path]:
        """板块指数日线目录（``vipdoc/sh/lday``）。"""
        vipdoc = self.reader.vipdoc
        if vipdoc is None:
            return None
        d = vipdoc / "sh" / "lday"
        return d if d.is_dir() else None

    def _index_bars(self, index_code: str, tail: int = 25) -> Optional[pd.DataFrame]:
        """读板块指数日线（只取尾部 ``tail`` 根），按文件 mtime 记忆化。

        板块指数（``880xxx``）**不在主行情缓存里** —— 那里只装 A 股正股
        （``is_a_share`` 的规则排除指数）。指数文件很大（约 3600 根 / 116KB），
        而看盘只用到尾部几十根，所以这里 **seek 到文件尾部只读需要的字节**：
        604 个板块齐扫约 20ms，整读一遍要 0.9s。

        缓存记的是 ``(mtime, 已读根数, df)`` —— **必须带「已读根数」**：
        板块列表只要 22 根（算 20 日均量），而 K 线图要 200+ 根，只按 mtime
        命中就会把 22 根的那份交给 200 根的请求（K 线图会只剩一小截）。
        """
        d = self._index_dir()
        if d is None:
            return None
        path = d / f"sh{index_code}.day"
        if not path.is_file():
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        n = max(1, int(tail))
        hit = self._index_cache.get(index_code)
        if hit is not None and hit[0] == st.st_mtime and hit[1] >= n:
            return hit[2]
        take = min(st.st_size, n * DAY_DTYPE.itemsize)
        if take <= 0:
            return None
        with path.open("rb") as fh:
            fh.seek(st.st_size - take)
            raw = fh.read(take)
        cnt = len(raw) // DAY_DTYPE.itemsize
        if cnt == 0:
            return None
        arr = np.frombuffer(raw[: cnt * DAY_DTYPE.itemsize], dtype=DAY_DTYPE)
        df = pd.DataFrame(
            {
                "date": arr["date"].astype("int64"),
                "open": arr["open"].astype("float64") / 100.0,
                "high": arr["high"].astype("float64") / 100.0,
                "low": arr["low"].astype("float64") / 100.0,
                "close": arr["close"].astype("float64") / 100.0,
                "volume": arr["volume"].astype("float64"),
                "amount": arr["amount"].astype("float64"),
            }
        )
        df = df.drop_duplicates(subset=["date"], keep="last").sort_values("date")
        df = df.reset_index(drop=True)
        # 涨跌幅按**前一根收盘**算（与主行情缓存同口径：``.day`` 自带的第 8 个
        # 字段早已失效，见 limits.py）。窗口第一根没有前收盘 → NaN，
        # 调用方（K 线图）总会多读 70 根，展示区间内的 pct 都是有效的。
        df["pct"] = df["close"].pct_change()
        # 文件本身比请求的还短 → 已经读到文件开头，之后任何 tail 都够用
        covered = n if cnt >= n else 10**9
        with self._lock:
            self._index_cache[index_code] = (st.st_mtime, covered, df)
        return df

    def _anchor(
        self, params: Dict[str, Any]
    ) -> tuple[Optional[int], Optional[Dict[str, Any]]]:
        """解析锚点交易日（``params["date"]``，空 = 最新）。

        与选股 / 连板一样**锚在全市场交易日上**，否则停牌板块会拿自己的最后一根
        冒充当日行情。
        """
        all_dates = self.all_dates()
        if len(all_dates) == 0:
            return None, {"ok": False, "reason": "本地行情缓存为空，请先点『刷新数据』"}
        raw = params.get("date")
        if raw:
            d = iso_to_ymd(str(raw))
            if not np.isin(d, all_dates):
                return None, {
                    "ok": False,
                    "rows": [],
                    "reason": f"{ymd_to_iso(d)} 不是本地数据里的交易日"
                    f"（可选范围 {ymd_to_iso(int(all_dates[0]))} ~ "
                    f"{ymd_to_iso(int(all_dates[-1]))}）",
                    "date_out_of_range": True,
                    "date_min": ymd_to_iso(int(all_dates[0])),
                    "date_max": ymd_to_iso(int(all_dates[-1])),
                }
            return int(d), None
        return int(all_dates[-1]), None

    def _anchor_snapshot(self, anchor: int) -> pd.DataFrame:
        """锚点日全市场一行（``code`` 还原成字符串 + OHLCV + ``pct``）。"""
        df = self.bars()
        idx = np.flatnonzero(df["date"].to_numpy() == anchor)
        sub = df.iloc[idx].copy()
        sub["code"] = sub["code"].astype(object)
        return sub

    def _anchor_limits(
        self, anchor: int, st_limit: bool = False
    ) -> Dict[str, int]:
        """锚点日各股票的涨跌停判定，``{代码: 1 涨停 / -1 跌停}``（其余不出现）。

        口径完全复用连板梯队的 :mod:`stock_picker.limits`：基准价取**前一根
        收盘**、上市首日不判定、ST 5% 默认关闭（本机行情实测主板 ST 也是 10%）。
        这里只要锚点日一天，所以窗口取 2 根就够（够取到「前一根收盘」）。
        """
        win = self._streak_window(anchor, 2)
        rows, cat, pos, seg_len = win["rows"], win["cat"], win["pos"], win["seg_len"]
        if rows.size == 0:
            return {}
        df = self.bars()
        sub = df.iloc[rows]
        close = sub["close"].to_numpy(dtype="float64")
        open_ = sub["open"].to_numpy(dtype="float64")
        high = sub["high"].to_numpy(dtype="float64")
        low = sub["low"].to_numpy(dtype="float64")
        dates = sub["date"].to_numpy()
        prev = np.full(rows.size, np.nan)
        if rows.size > 1:
            same = cat[1:] == cat[:-1]
            prev[1:] = np.where(same, close[:-1], np.nan)
        is_ipo = rows == win["starts"][cat]
        cats = df["code"].cat.categories
        cat_names = [self.names.get(c) or "" for c in cats]
        factors = np.fromiter(
            (limit_factor(c, cat_names[i], st_limit) for i, c in enumerate(cats)),
            dtype="int64",
            count=len(cats),
        )
        lu, _tu, ld = limit_masks(close, high, low, prev, factors[cat], is_ipo)
        tail = (pos == seg_len - 1) & (dates == anchor)
        code_of_row = np.asarray(cats, dtype=object)[cat]
        out: Dict[str, int] = {}
        for i in np.flatnonzero(tail):
            i = int(i)
            if lu[i]:
                out[str(code_of_row[i])] = 1
            elif ld[i]:
                out[str(code_of_row[i])] = -1
        return out

    def _board_aggregate(
        self, anchor: int, index_codes: Sequence[str]
    ) -> tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
        """把锚点日行情按板块成分聚合（涨跌家数 / 涨停数 / 成交额 / 换手）。

        一只股票属于多个板块（实测平均 8.5 个概念），所以先把
        ``(板块, 股票)`` 展平成对，再与当日行情内联接 —— 一次 ``groupby``
        就能出全部板块的统计，不做逐板块循环。

        :return: ``(每板块统计, 全市场口径)``。第二个元素里的涨跌停数是**去重**
            的（全市场当日涨停多少只），可以直接和连板梯队对上；板块级的
            ``n_limit_up`` 是「该板块内有几只涨停」，跨板块相加会重复计同一只股。
        """
        pairs: List[tuple] = []
        for ic in index_codes:
            for c in self.boards.members_of(ic):
                pairs.append((ic, c))
        if not pairs:
            return {}, {}
        pair_df = pd.DataFrame(pairs, columns=["board", "code"])
        snap = self._anchor_snapshot(anchor)[
            ["code", "close", "pct", "volume", "amount"]
        ]
        m = pair_df.merge(snap, on="code", how="inner")
        whole = {
            "quoted_all": int(len(snap)),
            "limit_up_all": 0,
            "limit_down_all": 0,
        }
        if len(m) == 0:
            return {}, whole

        lim = self._anchor_limits(anchor)
        whole["limit_up_all"] = sum(1 for v in lim.values() if v == 1)
        whole["limit_down_all"] = sum(1 for v in lim.values() if v == -1)
        m["lim"] = m["code"].map(lim).fillna(0).astype("int8")
        m["is_up"] = m["pct"] > 0
        m["is_down"] = m["pct"] < 0
        m["is_flat"] = m["pct"] == 0
        m["is_lu"] = m["lim"] == 1
        m["is_ld"] = m["lim"] == -1
        share_map = {c: self.shares.get(c) for c in m["code"].unique()}
        m["fs"] = m["code"].map(share_map).astype("float64")

        g = m.groupby("board", sort=False)
        agg = g.agg(
            n_members=("code", "size"),
            n_up=("is_up", "sum"),
            n_down=("is_down", "sum"),
            n_flat=("is_flat", "sum"),
            n_limit_up=("is_lu", "sum"),
            n_limit_down=("is_ld", "sum"),
            avg_pct=("pct", "mean"),
            amount=("amount", "sum"),
            volume=("volume", "sum"),
            float_shares=("fs", "sum"),
        )
        out: Dict[str, Dict[str, Any]] = {}
        for board, r in agg.iterrows():
            fs = float(r["float_shares"])
            vol = float(r["volume"])
            avg = r["avg_pct"]
            out[str(board)] = {
                "n_members": int(r["n_members"]),
                "n_up": int(r["n_up"]),
                "n_down": int(r["n_down"]),
                "n_flat": int(r["n_flat"]),
                "n_limit_up": int(r["n_limit_up"]),
                "n_limit_down": int(r["n_limit_down"]),
                "avg_pct": None if pd.isna(avg) else round(float(avg), 5),
                "amount_yi": fmt_amount_yi(float(r["amount"])),
                "turnover": round(vol / fs, 5) if fs > 0 else None,
            }
        return out, whole

    def _index_quote(
        self, index_code: str, anchor: int, ma_window: int = 20
    ) -> Dict[str, Any]:
        """板块指数在锚点日的行情（涨幅 / 成交额 / 量比）。"""
        bars = self._index_bars(index_code, tail=max(2, ma_window + 2))
        if bars is None or len(bars) == 0:
            return {}
        sub = bars[bars["date"] <= anchor]
        if len(sub) == 0:
            return {}
        last = sub.iloc[-1]
        if int(last["date"]) != anchor:
            # 该板块指数在锚点日没有数据（停牌 / 新板块），不当成 0 涨幅
            return {"stale_date": ymd_to_iso(int(last["date"]))}
        prev = float(sub["close"].iloc[-2]) if len(sub) >= 2 else None
        close = float(last["close"])
        vols = sub["volume"].to_numpy(dtype="float64")
        ma_vol = float(vols[-ma_window - 1 : -1].mean()) if len(vols) > ma_window else None
        vol = float(last["volume"])
        return {
            "close": round(close, 3),
            "prev_close": None if prev is None else round(prev, 3),
            "pct": None if not prev else round(close / prev - 1.0, 5),
            "open": round(float(last["open"]), 3),
            "high": round(float(last["high"]), 3),
            "low": round(float(last["low"]), 3),
            "volume": vol,
            "amount_yi": fmt_amount_yi(float(last["amount"])),
            "vol_ratio": (
                round(vol / ma_vol, 3) if ma_vol and ma_vol > 0 else None
            ),
        }

    #: 板块列表的可排序字段（键即前端 ``sort`` 参数）
    BOARD_SORT_KEYS = (
        "order", "code", "name", "pct", "close", "amount_yi",
        "vol_ratio", "turnover", "n_up", "n_down", "n_limit_up", "avg_pct",
    )

    @staticmethod
    def _sorted_rows(
        rows: List[Dict[str, Any]],
        key: str,
        desc: bool,
        getter: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> List[Dict[str, Any]]:
        """按 ``key`` 排序，**缺值的永远沉底**（不随 asc / desc 翻转）。

        不能直接 ``rows.sort(key=..., reverse=True)``：那会把「缺值」这个哨兵
        一起反转，于是没有当日行情的板块在降序时反而排到最前面（实测踩过）。
        先分成「有值 / 缺值」两层，各自再排。

        :param getter: 取排序值的函数；默认取 ``r[key]``（成分股表的键与字段名
            不同名，例如 ``code`` 取的是 ``symbol``）。
        """
        get = getter or (lambda r: r.get(key))
        present: List[Dict[str, Any]] = []
        absent: List[Dict[str, Any]] = []
        for r in rows:
            (absent if get(r) is None else present).append(r)
        present.sort(key=get, reverse=desc)
        return present + absent

    def board_panel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """板块看盘：全部板块在锚点日的指标列表。

        指标由两部分拼成：**板块指数自己的行情**（涨幅 / 成交额 / 量比，读
        ``sh880xxx.day``）与**成分股聚合**（涨跌家数 / 涨停跌停数 / 平均涨幅 /
        换手率）。地区板块本地没有成分文件，只有前半部分。

        :param params: ``date``（锚点交易日）/ ``category``（行业/地区/概念/风格，
            空 = 全部）/ ``sort`` + ``order``（排序）/ ``keyword``（名称或代码）/
            ``limit`` / ``with_members_only``
        """
        t_start = time.perf_counter()
        if self.boards.size == 0:
            return {"ok": False, "reason": "未找到板块指数表 tdxzs.cfg", "rows": []}
        anchor, err = self._anchor(params)
        if err is not None:
            return {**err, "rows": []}
        assert anchor is not None

        category = str(params.get("category") or "").strip()
        if category in ("", "全部", "all"):
            category = ""
        known = {c["value"] for c in self.boards.categories()}
        if category and category not in known:
            return {
                "ok": False,
                "rows": [],
                "reason": f"未知板块类别 {category}（可选：行业 / 地区 / 概念 / 风格）",
            }

        items = self.boards.catalog(category)
        index_codes = [c["index_code"] for c in items]
        agg, whole = self._board_aggregate(anchor, index_codes)

        rows: List[Dict[str, Any]] = []
        stale = 0
        for it in items:
            ic = it["index_code"]
            q = self._index_quote(ic, anchor)
            if not q:
                stale += 1
            elif q.get("stale_date"):
                stale += 1
            a = agg.get(ic) or {}
            rows.append(
                {
                    "index_code": ic,
                    "name": it["name"],
                    "show_name": it["show_name"],
                    "category": it["category"],
                    "order": it["order"],
                    "has_members": it["has_members"],
                    "n_members": it["n"] or None,
                    "n_quoted": a.get("n_members"),
                    "close": q.get("close"),
                    "pct": q.get("pct"),
                    "amount_yi": q.get("amount_yi"),
                    "vol_ratio": q.get("vol_ratio"),
                    "stale_date": q.get("stale_date"),
                    "n_up": a.get("n_up"),
                    "n_down": a.get("n_down"),
                    "n_flat": a.get("n_flat"),
                    "n_limit_up": a.get("n_limit_up"),
                    "n_limit_down": a.get("n_limit_down"),
                    "avg_pct": a.get("avg_pct"),
                    "turnover": a.get("turnover"),
                }
            )

        keyword = str(params.get("keyword") or "").strip().upper()
        if keyword:
            rows = [
                r
                for r in rows
                if keyword in str(r["name"]).upper()
                or keyword in str(r["index_code"])
            ]
        if params.get("with_members_only"):
            rows = [r for r in rows if r["has_members"]]

        key = str(params.get("sort") or "pct")
        if key not in self.BOARD_SORT_KEYS:
            key = "pct"
        order = str(params.get("order") or "desc")
        if key in ("order", "code", "name"):
            order = "asc"          # 这三列按升序看更自然（cfg 顺序 / 代码 / 名称）
        rows = self._sorted_rows(rows, key, order == "desc")
        # 汇总要在 limit 截断**之前**算，否则「604 个板块里几个在涨」会被
        # 首屏那几十行带偏
        summary = {
            "boards_up": sum(1 for r in rows if (r["pct"] or 0) > 0),
            "boards_down": sum(1 for r in rows if (r["pct"] or 0) < 0),
            "boards_flat": sum(1 for r in rows if r["pct"] is not None and not r["pct"]),
            "boards_no_quote": sum(1 for r in rows if r["pct"] is None),
            # 全市场口径（去重），可与连板梯队直接对照；不是板块级 n_limit_up 的求和
            "stocks_quoted": whole.get("quoted_all", 0),
            "limit_up_stocks": whole.get("limit_up_all", 0),
            "limit_down_stocks": whole.get("limit_down_all", 0),
        }
        total = len(rows)
        limit = int(params.get("limit") or 0)
        if limit > 0:
            rows = rows[:limit]

        return {
            "ok": True,
            "date": ymd_to_iso(anchor),
            "category": category or "全部",
            "total": total,
            "count": len(rows),
            "sort": key,
            "order": order,
            "stale": stale,
            "categories": self.boards.categories(),
            "summary": summary,
            "elapsed": round(time.perf_counter() - t_start, 3),
            "rows": rows,
        }

    def board_members(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """板块成分股明细（点选板块后右侧列表）。

        只统计**锚点日有行情**的成分股（停牌股不进列表，与行情软件一致）；
        ``n_total`` 给的是静态成分数，两者之差就是当日停牌 / 未上市的数量。
        """
        t_start = time.perf_counter()
        index_code = str(params.get("board") or params.get("index_code") or "").strip()
        if not index_code:
            return {"ok": False, "reason": "缺少板块参数 board（板块指数代码）", "rows": []}
        info = self.boards.get(index_code)
        if info is None:
            return {"ok": False, "reason": f"未知板块 {index_code}", "rows": []}
        anchor, err = self._anchor(params)
        if err is not None:
            return {**err, "rows": []}
        assert anchor is not None

        codes = self.boards.members_of(index_code)
        base = {
            "ok": True,
            "board": info,
            "date": ymd_to_iso(anchor),
            "n_total": len(codes),
            "rows": [],
        }
        if not codes:
            base["reason"] = "本地没有该板块的成分股数据，只有指数行情"
            return base

        df = self.bars()
        if len(df) == 0:
            return {"ok": False, "reason": "本地行情缓存为空，请先点『刷新数据』", "rows": []}

        want = set(codes)
        cats = df["code"].cat.categories
        cat_ok = np.fromiter(
            (c in want for c in cats), dtype=bool, count=len(cats)
        )
        idx = self._rows_in_window(np.array([anchor], dtype="int32"), cat_ok)
        ma_window = int(params.get("ma_window") or 20)
        work = self._attach_volume_stats(idx, ma_window)
        if len(work) == 0:
            base["reason"] = f"{ymd_to_iso(anchor)} 该板块没有成分股行情"
            return base

        lim = self._anchor_limits(anchor)
        names_map = {c: self.names.get(c) or "" for c in work["code"].unique()}
        ind_map = {c: self.industries.get_l2(c) for c in work["code"].unique()}
        share_map = {c: self.shares.get(c) for c in work["code"].unique()}
        concept_n = {c: len(self.concepts.get(c)) for c in work["code"].unique()}

        out: List[Dict[str, Any]] = []
        for r in work.itertuples(index=False):
            code = str(r.code)
            close = float(r.close)
            fs = share_map.get(code)
            limv = lim.get(code, 0)
            out.append(
                {
                    "code": code,
                    "symbol": split_code(code)[0],
                    "name": names_map.get(code),
                    "board": board_of(code),
                    "industry_l2": ind_map.get(code),
                    "close": round(close, 3),
                    "pct": None if pd.isna(r.pct) else round(float(r.pct), 5),
                    "amount_yi": fmt_amount_yi(float(r.amount)),
                    "volume_hand": round(float(r.volume) / 100.0, 0),
                    "vol_ratio": None if pd.isna(r.vol_ratio) else round(float(r.vol_ratio), 3),
                    "ma_volume": round(float(r.ma_vol) / 100.0, 0) if pd.notna(r.ma_vol) else None,
                    "turnover": (
                        round(float(r.volume) / float(fs), 5) if fs else None
                    ),
                    "float_mcap_yi": (
                        round(float(fs) * close / 1e8, 2) if fs else None
                    ),
                    "concept_n": concept_n.get(code, 0),
                    "limit": "涨停" if limv == 1 else ("跌停" if limv == -1 else ""),
                }
            )

        key = str(params.get("sort") or "pct")
        cols = {
            "code": lambda r: r["symbol"],
            "name": lambda r: r["name"] or "",
            "pct": lambda r: r["pct"],
            "close": lambda r: r["close"],
            "amount_yi": lambda r: r["amount_yi"],
            "vol_ratio": lambda r: r["vol_ratio"],
            "turnover": lambda r: r["turnover"],
            "float_mcap_yi": lambda r: r["float_mcap_yi"],
            "industry_l2": lambda r: r["industry_l2"] or "",
            "concept_n": lambda r: r["concept_n"],
        }
        if key not in cols:
            key = "pct"
        getter = cols[key]
        order = str(params.get("order") or "desc")
        text_key = key in ("code", "name", "industry_l2")
        # 文本列一律升序（「涨停」排在「跌停」前面这种默认），数字列按请求方向
        out = self._sorted_rows(out, key, order == "desc" and not text_key, getter)
        total = len(out)
        limit = int(params.get("limit") or 0)
        if limit > 0:
            out = out[:limit]

        base.update(
            {
                "n_quoted": total,
                "n_limit_up": sum(1 for r in out if r["limit"] == "涨停"),
                "n_limit_down": sum(1 for r in out if r["limit"] == "跌停"),
                "n_suspended": max(0, len(codes) - total),
                "count": len(out),
                "sort": key,
                "order": order,
                "elapsed": round(time.perf_counter() - t_start, 3),
                "rows": out,
            }
        )
        return base

    def index_kline(self, index_code: str, bars: int = 160) -> Dict[str, Any]:
        """板块指数 K 线（含均线、均量、MACD）。"""
        ic = str(index_code).strip()
        info = self.boards.get(ic)
        if info is None:
            return {"ok": False, "reason": f"未知板块 {ic}", "code": ic}
        n = max(30, int(bars))
        full = self._index_bars(ic, tail=n + 70)
        if full is None or len(full) == 0:
            return {"ok": False, "reason": f"本地没有板块指数 {ic} 的日线数据", "code": ic}
        payload = self._kline_payload(full, n, self._default_ma_window())
        payload.update(
            {
                "code": ic,
                "name": info["name"],
                "category": info["category"],
                "is_index": True,
                "n_members": info["n"],
            }
        )
        return payload

    def _default_ma_window(self) -> int:
        return int(self.config.section("screen").get("ma_window", 20) or 20)

    def _kline_payload(
        self, full: pd.DataFrame, bars: int, ma_window: int
    ) -> Dict[str, Any]:
        """把一段按日期升序的日线整理成前端 K 线图要用的载荷。

        个股与板块指数共用（两个图除了数据来源不同，形态要求完全一致：
        主图 + 成交量 + MACD）。
        """
        sub = full.tail(max(30, int(bars)))
        closes = full["close"].astype("float64")
        volumes = full["volume"].astype("float64")
        mas: Dict[str, List[Optional[float]]] = {}
        for w in (5, 10, 20, 60):
            if len(full) >= w:
                mas[f"ma{w}"] = [
                    None if pd.isna(v) else round(float(v), 3)
                    for v in closes.rolling(w, min_periods=w).mean()
                ][-len(sub):]
            else:
                mas[f"ma{w}"] = [None] * len(sub)
        ma_vol_series = volumes.shift(1).rolling(
            int(ma_window), min_periods=int(ma_window)
        ).mean()
        vol_ratio_series = volumes / ma_vol_series

        dates = [ymd_to_iso(int(d)) for d in sub["date"]]
        ohlc = [
            [round(float(o), 3), round(float(c), 3), round(float(l), 3), round(float(h), 3)]
            for o, c, l, h in zip(sub["open"], sub["close"], sub["low"], sub["high"])
        ]
        vols = [round(float(v) / 100.0, 0) for v in sub["volume"]]  # 手
        ratios = [
            None if pd.isna(v) else round(float(v), 2)
            for v in vol_ratio_series.tail(len(sub))
        ]
        ma_volume = [
            None if pd.isna(v) else round(float(v) / 100.0, 0)
            for v in ma_vol_series.tail(len(sub))
        ]
        pct = [None if pd.isna(v) else round(float(v), 5) for v in sub["pct"]] if "pct" in sub else [None] * len(sub)

        signals = [
            {"date": d, "index": i, "vol_ratio": r}
            for i, (d, r) in enumerate(zip(dates, ratios))
            if r is not None and r >= 2.0
        ]
        # 偏离度附图要用前复权因子把 close/amount/volume 统一折算
        # （行情缓存三列都是不复权；因子在跨除权日时才起作用）。
        factor = self._div_factor_series(sub)
        bias = self._bias(full, factor=factor, tail=len(sub))
        bias_ma = self._bias_ma(full, factor=factor, tail=len(sub))
        return {
            "ok": True,
            "bars": len(sub),
            "dates": dates,
            "ohlc": ohlc,
            "volume": vols,
            "volume_ma": ma_volume,
            "vol_ratio": ratios,
            "pct": pct,
            "ma": mas,
            "macd": self._macd(closes, tail=len(sub)),
            "bias": bias,
            "bias_ma": bias_ma,
            "signals": signals,
            "latest": {
                "date": dates[-1] if dates else None,
                "close": round(float(sub["close"].iloc[-1]), 3),
            },
        }

    def _div_factor_series(self, sub: pd.DataFrame) -> Optional[List[float]]:
        """给一段**按日期升序**的日线，算出与它等长的**前复权因子**。

        ``sub`` 必须是**不复权**的日线（本项目缓存即如此）。返回 ``None``
        表示没有除权数据可用 —— 此时 :meth:`_bias` 会退化为「不复权直算」。
        """
        idx = getattr(self, "div_factors", None)
        if idx is None or not getattr(idx, "events", None):
            return None
        code = sub["code"].iloc[0] if "code" in sub else None
        if code is None:
            return None
        events = idx.events_of(str(code))
        if not events:
            # 该票没有任何除权事件 → 原始价即前复权价，因子恒为 1
            return [1.0] * len(sub)
        dates = [int(d) for d in sub["date"]]
        closes = [float(c) for c in sub["close"]]
        return build_factor_series(dates, closes, events)

    @staticmethod
    def _bias(full: pd.DataFrame, factor: Optional[List[float]] = None,
              tail: int = 0, window: int = 250) -> Dict[str, List[Optional[float]]]:
        """成交额加权成本均线的「偏离度」附图（对应通达信公式）。

        通达信原式::

            FQ    := DIVFACTOR(1) / CONST(DIVFACTOR(1));
            MA250 := SUM(AMOUNT*FQ, N6) / SUM(VOL, N6) / 100;
            T     := ((CLOSE - MA250) / CLOSE) * 100;
            M5    := EMA(T, 3);
            M20   := EMA(T, 20);

        **为什么必须用复权因子**：本项目缓存的 ``close`` / ``amount`` /
        ``volume`` **三者都是不复权原始值**（实测 ``000002.SZ`` 2003-05-23
        10 送 10 时 ``close`` 从 13.81 腰斩到 6.79、``amount`` 却连续不跳；
        另经全市场 20 万条抽样 ``close / (amount/volume)`` 中位数 1.0001）。
        若直接用原始值算 250 日加权均价，跨除权日会把两种「价位尺度」平均在
        一起 —— 除权前的价格是除权后的若干倍，算出来的 ``MA250`` 和 ``T``
        在除权日会**假跳空**。故先用前复权因子把三列统一折算到最新口径，
        再算指标（这正是原式乘 ``FQ`` 的用意）。

        **量纲**：通达信的 ``VOL`` 以「手」计、``AMOUNT`` 以「元」计，所以
        ``AMOUNT/VOL/100`` 才得到「元/股」。本项目缓存 ``volume`` 存的是
        **股**，故 ``amount/volume`` 已是「元/股」，**不再除 100**。

        ``MA250`` 用 ``rolling(window).sum()`` 是**末尾对齐的滑动窗口**：第 i 根
        只用到 ``[i-window+1, i]``，不引入未来函数；窗口不足时给 ``None``。

        ``factor`` 是与 ``full`` 等长的前复权因子（1.0 = 最新交易日）；
        传 ``None`` 时退化为「不复权直算」（口径不严谨，仅作降级兜底）。
        """
        n = len(full)
        empty = {"ma250": [None] * tail, "t": [None] * tail,
                 "m5": [None] * tail, "m20": [None] * tail,
                 "window": int(window), "adjusted": factor is not None}
        if n == 0 or "amount" not in full or "volume" not in full:
            return empty
        amt = full["amount"].astype("float64")
        vol = full["volume"].astype("float64")
        closes = full["close"].astype("float64")

        if factor is not None and len(factor) == n:
            f = pd.Series(factor, index=full.index, dtype="float64")
            # 前复权：价格乘因子；成交额不变（钱是钱）；股数除以因子
            #   P_adj = P_raw * F          -> 用 F 折算价格
            #   AMOUNT_adj = AMOUNT        -> 成交额与复权无关
            #   VOL_adj = VOL / F          -> 使 AMOUNT_adj/VOL_adj = P_adj
            # 这样 (AMOUNT_adj)/(VOL_adj) 与前复权价同尺度，
            # 且 SUM(AMOUNT)/SUM(VOL/F) 仍是「成交额加权的复权均价」。
            closes = closes * f
            vol = vol / f.replace(0.0, pd.NA).astype("float64")

        amt_sum = amt.rolling(int(window), min_periods=int(window)).sum()
        vol_sum = vol.rolling(int(window), min_periods=int(window)).sum()
        ma250 = amt_sum / vol_sum                    # 元/股（复权后）
        ma250 = ma250.replace([np.inf, -np.inf], np.nan)
        t = ((closes - ma250) / closes) * 100.0
        m5 = t.ewm(span=3, adjust=False).mean()
        m20 = t.ewm(span=20, adjust=False).mean()

        def pick(s: pd.Series) -> List[Optional[float]]:
            s = s.tail(int(tail)) if tail else s
            return [None if pd.isna(v) else round(float(v), 4) for v in s]

        return {
            "ma250": pick(ma250),
            "t": pick(t),
            "m5": pick(m5),
            "m20": pick(m20),
            "window": int(window),
            "adjusted": factor is not None,
        }

    @staticmethod
    def _bias_ma(full: pd.DataFrame, factor: Optional[List[float]] = None,
                 tail: int = 0) -> Dict[str, Any]:
        """「量能均线乖离」附图（对应通达信公式，见 README §2.4.2）。

        通达信原式（``N1=5 / N2=10 / N3=20 / N4=60``）::

            FQ    := DIVFACTOR(1) / CONST(DIVFACTOR(1));
            MA5   := SUM(AMOUNT*FQ, N1) / SUM(VOL, N1) / 100;
            MA10  := SUM(AMOUNT*FQ, N2) / SUM(VOL, N2) / 100;
            MA20  := SUM(AMOUNT*FQ, N3) / SUM(VOL, N3) / 100;
            MA60  := SUM(AMOUNT*FQ, N4) / SUM(VOL, N4) / 100;
            MAXVS := MAX(MAX(MA5,MA10),MA20);
            MINVS := MIN(MIN(MA5,MA10),MA20);
            TMP   := IF(MA60>=MAXVS, MINVS, MAXVS);   -- 原式算出后未被引用
            T     := ((MA20-REF(MA20,1)) >= 0);
            GLD   := (MAXVS-MINVS)/MINVS*100;
            GLXS  : IF(T, GLD, -GLD), COLORSTICK;
            GL20  := (CLOSE-MA20)/CLOSE*100;
            SMOOTHGL20 : MA(GL20,3);
            5 / 0 / -5 三条虚线

        含义：``MA5/10/20`` 是不同周期的**成交额加权均价**（VWAP），
        ``GLXS`` 是它们的极差（相对最小值的百分比，即「量能均线乖离率」）——
        短周期均价在长周期上方取正、下方取负，是一个**由 ``MA20`` 斜率定号
        的柱状图**；``GL20`` 是收盘价相对 ``MA20`` 的偏离百分比，``SMOOTHGL20``
        是它的 3 日简单移动平均。

        **复权因子不可省**（同 :meth:`_bias`）：缓存三列都是不复权原始值，
        跨除权日直接算 ``SUM(amount)/SUM(volume)`` 会让 ``MA5/10/20/60`` 与
        ``gl20`` 在除权日假跳空。

        **量纲**：通达信 ``VOL`` 以「手」计、``AMOUNT`` 以「元」计，
        故 ``/100`` 才得「元/股」；本项目 ``volume`` 存**股**，
        ``amount/volume`` **已是元/股，不再除 100**（同 :meth:`_bias`）。

        窗口**不设** ``min_periods``：长历史票前 4 根 ``MA5`` 仍可算，
        ``glxs`` 只在 ``MA5/10/20`` 三者都有效时才给值（否则 ``None``），
        这样既不丢早期数据、也不会画出错线。
        """
        n = len(full)
        blank = {"glxs": [None] * tail, "gl20": [None] * tail,
                 "smooth": [None] * tail, "ma20": [None] * tail,
                 "adjusted": factor is not None}
        if n == 0 or "amount" not in full or "volume" not in full:
            return blank
        amt = full["amount"].astype("float64")
        vol = full["volume"].astype("float64")
        closes = full["close"].astype("float64")

        if factor is not None and len(factor) == n:
            f = pd.Series(factor, index=full.index, dtype="float64")
            closes = closes * f
            vol = vol / f.replace(0.0, pd.NA).astype("float64")

        def vwap(w: int) -> pd.Series:
            return (amt.rolling(int(w)).sum()
                    / vol.rolling(int(w)).sum()).replace([np.inf, -np.inf], np.nan)

        ma5, ma10, ma20, ma60 = vwap(5), vwap(10), vwap(20), vwap(60)
        maxvs = pd.concat([ma5, ma10, ma20], axis=1).max(axis=1)
        minvs = pd.concat([ma5, ma10, ma20], axis=1).min(axis=1)
        span = maxvs - minvs
        # 三者中任一无效 -> glxs 无效（避免用「只有 3 个点的均值」冒充）
        valid = ma5.notna() & ma10.notna() & ma20.notna() & (minvs.abs() > 1e-12)
        sign = (ma20 - ma20.shift(1)) >= 0
        glxs = span / minvs.replace(0.0, np.nan) * 100.0
        glxs = glxs.where(sign, -glxs).where(valid)

        gl20 = ((closes - ma20) / closes) * 100.0
        smooth = gl20.rolling(3).mean()   # MA(GL20,3)，SMA 不是 EMA

        def pick(s: pd.Series) -> List[Optional[float]]:
            s = s.tail(int(tail)) if tail else s
            return [None if pd.isna(v) else round(float(v), 4) for v in s]

        return {
            "glxs": pick(glxs),
            "gl20": pick(gl20),
            "smooth": pick(smooth),
            "ma20": pick(ma20),
            "adjusted": factor is not None,
            "ma60_above": pick(ma60.where(ma60 >= maxvs)),
        }

    @staticmethod
    def _macd(
        closes: pd.Series,
        fast: int = 12,
        slow: int = 26,
        signal: int = 9,
        tail: int = 0,
    ) -> Dict[str, List[Optional[float]]]:
        """MACD(12, 26, 9)，与通达信 / 同花顺默认口径一致。

        ``dif = EMA12 − EMA26``、``dea = EMA9(dif)``、柱 = ``2 × (dif − dea)``
        （通达信的柱状图是两倍，不是常见的 1 倍）；取 ``tail`` 根与 K 线对齐。
        """
        c = pd.Series(closes).astype("float64").reset_index(drop=True)
        if len(c) == 0:
            return {"dif": [], "dea": [], "macd": []}
        ema_fast = c.ewm(span=fast, adjust=False).mean()
        ema_slow = c.ewm(span=slow, adjust=False).mean()
        dif = ema_fast - ema_slow
        dea = dif.ewm(span=signal, adjust=False).mean()
        bar = (dif - dea) * 2.0
        pick = (lambda s: s.tail(int(tail))) if tail else (lambda s: s)
        r4 = lambda s: [None if pd.isna(v) else round(float(v), 4) for v in pick(s)]
        return {"dif": r4(dif), "dea": r4(dea), "macd": r4(bar)}

    def kline(self, code: str, bars: int = 160, ma_window: int = 20) -> Dict[str, Any]:
        """返回单只股票的 K 线（含均线、均量、放量标记与 MACD）。

        载荷的组装与板块指数共用 :meth:`_kline_payload`，两者的图形结构因此
        完全一致（主图 + 成交量 + MACD），前端一套渲染即可。
        """
        std = normalize_code(code)
        df = self.bars()
        if len(df) == 0:
            return {"ok": False, "reason": "行情缓存为空，请先刷新数据", "code": std}
        full = df[df["code"] == std].sort_values("date")
        if len(full) == 0:
            return {"ok": False, "reason": f"本地无 {std} 的日线数据", "code": std}
        # 买卖价标记由前端叠加（抽屉里有输入框，见 app.js::loadKline）
        payload = self._kline_payload(full, bars, ma_window)
        payload.update({"code": std, "name": self.names.get(std)})
        return payload

    # ------------------------------------------------------------------
    # 追踪估值
    # ------------------------------------------------------------------
    def valuate(self, items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """给追踪条目补充：最新价、是否触达买入价、是否达标卖出价、浮动盈亏。"""
        df = self.bars()
        out: List[Dict[str, Any]] = []
        if len(df) == 0:
            for it in items:
                out.append(
                    {
                        **self._with_concepts(it),
                        "valuation": {"available": False, "reason": "无行情缓存"},
                    }
                )
            return out

        for it in items:
            code = str(it.get("code") or "")
            base = self._with_concepts(it)
            info: Dict[str, Any] = {"available": False}
            try:
                std = normalize_code(code)
                sub = df[(df["code"] == std)].sort_values("date")
                if len(sub) == 0:
                    info["reason"] = "本地无该标的日线"
                    out.append({**base, "name": it.get("name") or "", "valuation": info})
                    continue
                sig = it.get("signal_date")
                if sig:
                    sub = sub[sub["date"] >= iso_to_ymd(str(sig))]
                if len(sub) == 0:
                    info["reason"] = "信号日之后无行情"
                    out.append({**base, "valuation": info})
                    continue

                latest = sub.iloc[-1]
                buy = it.get("buy_price")
                sell = it.get("sell_price")
                entry = it.get("entry_price") if it.get("entry_price") else buy
                lowest = float(sub["low"].min())
                highest = float(sub["high"].max())
                close_now = float(latest["close"])

                info = {
                    "available": True,
                    "latest_date": ymd_to_iso(int(latest["date"])),
                    "latest_close": round(close_now, 3),
                    "bars_since": int(len(sub)),
                    "low_since": round(lowest, 3),
                    "high_since": round(highest, 3),
                    "touched_buy": bool(buy is not None and lowest <= float(buy)),
                    "hit_target": bool(sell is not None and highest >= float(sell)),
                    "reach_buy_pct": (
                        round((float(buy) - close_now) / close_now, 5) if buy else None
                    ),
                }
                if entry:
                    info["ret_pct"] = round(close_now / float(entry) - 1.0, 5)
                    info["ret_amount"] = round(
                        (close_now - float(entry)) * float(it.get("qty") or 0), 2
                    )
                if sell:
                    info["to_target_pct"] = round(float(sell) / close_now - 1.0, 5)
                ind = self.industries.get(std) or {"l1": None, "l2": None, "l3": None}
                out.append(
                    {
                        **base,
                        "name": it.get("name") or self.names.get(std),
                        "industry_l1": ind["l1"],
                        "industry_l2": ind["l2"],
                        "industry_l3": ind["l3"],
                        "valuation": info,
                    }
                )
            except Exception as exc:  # pragma: no cover
                info["reason"] = f"估值失败：{exc}"
                out.append({**base, "valuation": info})
        return out

    def _with_concepts(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """给计划 / 追踪条目附上概念标签（与行情无关，故不参与异常分支）。"""
        codes = self.concepts.get(str(item.get("code") or ""), sort_by_size=True)
        return {**item, "concepts": codes, "concept_n": len(codes)}

    # ------------------------------------------------------------------
    # 行业
    # ------------------------------------------------------------------
    def industries_info(self, force: bool = False) -> Dict[str, Any]:
        """行业分类元数据与树（供前端下拉、分布展示）。"""
        if force or self.industries.size == 0:
            meta = self.industries.load(force=force)
        else:
            meta = self.industries.meta
        return {
            "ok": True,
            "size": self.industries.size,
            "l1_count": len(self.industries.tree()),
            "l2_count": len(self.industries.l2_names()),
            "tree": self.industries.tree(),
            "l2_names": self.industries.l2_names(),
            # 每个二级行业的静态成员数（选择器用来标量级）
            "l2_counts": self.industries.l2_counts(),
            "meta": meta,
        }

    # ------------------------------------------------------------------
    # 概念
    # ------------------------------------------------------------------
    def concepts_info(self, force: bool = False) -> Dict[str, Any]:
        """概念分类元数据与目录（供前端下拉、分布展示）。"""
        universe = None
        if force or self.concepts.concept_count == 0:
            if force:
                # 显式重建时顺带算一次 A 股覆盖率，作为自证数据
                try:
                    universe = self.reader.list_codes(a_share_only=True)
                except Exception:
                    universe = None
            try:
                meta = self.concepts.load(force=force, universe=universe)
            except Exception as exc:
                return {
                    "ok": False,
                    "reason": str(exc),
                    "size": 0,
                    "count": 0,
                    "items": [],
                    "names": [],
                    "names_by_size": [],
                    "meta": {},
                }
        else:
            meta = self.concepts.meta
        return {
            "ok": True,
            "size": self.concepts.size,
            "count": self.concepts.concept_count,
            "items": self.concepts.catalog(),
            "names": self.concepts.names(),
            "names_by_size": self.concepts.names(sort_by="size"),
            "meta": meta,
        }

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def status(self) -> Dict[str, Any]:
        meta = self.meta()
        counts = self.reader.counts()
        codes = self.reader.list_codes(a_share_only=True)
        a_share_by_market: Dict[str, int] = {}
        for c in codes:
            m = split_code(c)[1]
            a_share_by_market[m] = a_share_by_market.get(m, 0) + 1
        return {
            "ok": True,
            "tdx_dir": str(self.reader.tdx_dir) if self.reader.tdx_dir else "",
            "vipdoc": str(self.reader.vipdoc) if self.reader.vipdoc else "",
            "ready": self.reader.is_ready(),
            "reader_mode": self.reader.mode,
            "pytdx_available": self.reader.mode != "none",
            "file_counts": counts,
            "file_total": sum(counts.values()),
            "a_share_counts": a_share_by_market,
            "a_share_total": len(codes),
            "names": {"size": self.names.size, **self.names.meta},
            "industries": {
                "size": self.industries.size,
                "l1": len(self.industries.tree()),
                "l2": len(self.industries.l2_names()),
                **{k: v for k, v in self.industries.meta.items()
                   if k in ("source", "parse_version", "codes_total", "codes_mapped",
                            "market_field_mismatch")},
            },
            "concepts": {
                "size": self.concepts.size,
                "count": self.concepts.concept_count,
                "assignments": self.concepts.meta.get("assignments"),
                "avg": self.concepts.meta.get("avg_concepts_per_stock"),
                **{k: v for k, v in self.concepts.meta.items()
                   if k in ("source", "parse_version", "coverage", "concepts_nonempty")},
            },
            "float_shares": self.shares.info(),
            "cache": {
                "exists": self.has_cache(),
                "path": str(self.bars_path),
                **(meta or {}),
            },
            "latest_date": self.latest_date(),
        }
