"""KrExchange：Kraken Futures 下单路径，鸭子类型对齐 app/hl/exchange.HlExchange。

调用面（executor.py / mr.py / main.py 实际用到的成员，逐一对应）：
available / init_error / testnet / _cloid / mid / slippage_limit / place_order /
cancel / cancel_all / cancel_all_orders / update_leverage / schedule_cancel /
_open_orders_checked + 模块级 make_cloid / parse_order_response / STATUS_*。

下单语义（2026-11-08 docs + 公开端点探针，TODO(sandbox) 真 payload 核对）：
- IOC 限价：orderType=ioc + limitPrice（executor 已用 slippage_limit 封顶滑点）。
- 触发单（止损）：orderType=stp + stopPrice + triggerSignal=mark + reduceOnly=true
  （触发后市价成交）。
- sendorder 成功形状：{"result":"success","sendStatus":{"orderId":..,"orderEvents":[...]}}；
  事件 orderEventStatus ∈ PLACED/OPEN/FILLED/CANCELLED/REJECT…
- Kraken flex 永续只有 cross：update_leverage 是 no-op（见包 docstring）。
"""
from __future__ import annotations

import hashlib
import math
import logging
from typing import Any, Optional, Tuple

from app import symbol_registry as registry
from app.hl.exchange import (STATUS_DRY, STATUS_ERROR, STATUS_FILLED,  # noqa: F401
                             STATUS_RESTING, _clean_alert_text, _exc_text)
from .auth import KrAuthError
from .client import KrApiError, KrEndpoints

logger = logging.getLogger(__name__)

# Kraken flex 永续无逐仓/无杠杆设置：这里只给「杠杆安全上限」闸门用
# （executor 拿 maxLeverage 判断 plan.leverage 是否越界）。实际保证金是全仓口径。
DEFAULT_MAX_LEVERAGE = {"BTC": 100, "ETH": 100, "SOL": 100, "QQQ": 20}

_IOC_ORDER = "ioc"
_STOP_ORDER = "stp"

#: 「结果未知」：请求已发出，但无法判定交易所是否受理/成交（transport 异常、
#: HTTP 5xx/408/425/429、回包不可解析、「说成交但没有 EXECUTION 明细」）。
#: `ok` 仍为 False；`status` 单独一个取值 —— 见 `_unknown()`。
STATUS_UNKNOWN = "unknown"
STATUS_PARTIAL = "partially_filled"


def make_cloid(symbol: str, bar_ms: int, purpose: str) -> str:
    """确定性 cliOrdId（0x + 32 hex，34 字符 ≤ Kraken 64 上限）。

    与 HL 侧 **同源推导**（同 `cma:` 前缀、同输入）——同一 (symbol, bar_ms,
    purpose) 在两个场所得到同一个 cloid，DB 记账/幂等键跨场馆不歧义。
    """
    h = hashlib.sha256(f"cma:{symbol}:{bar_ms}:{purpose}".encode()).hexdigest()[:32]
    return "0x" + h


def _coerce_cloid(cloid):
    """Kraken 直接收字符串；这里只做格式守门（非法宁可拒单）。

    OpenAPI: cliOrdId maxLength=100，字符集不收空格/换行；下划线、点、冒号
    （`0x…` / `entry_1` / `btc:4h` 这类常见构造）要放行。1.0 的 {1,64} +
    仅字母数字/- 会把合法 cliOrdId 拒成 ValueError（PR-12 残留）。
    """
    if cloid is None:
        return None
    import re
    txt = str(cloid).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", txt):
        raise ValueError(f"cliOrdId 格式非法（≤100 位字母数字/_ . : -）：{txt[:14]}…")
    return txt


def _ok(status: str, oid=None, avg_px=None, filled_sz=None, raw=None,
        not_executed: bool = False) -> dict:
    return {"ok": True, "status": status, "oid": oid, "avg_px": avg_px,
            "filled_sz": filled_sz, "raw": raw, "error": "",
            "not_executed": bool(not_executed)}


def _err(msg: str, raw: Any = None, status: str = STATUS_ERROR) -> dict:
    return {"ok": False, "status": status, "oid": None, "avg_px": None,
            "filled_sz": None, "raw": raw, "error": msg, "not_executed": False}


def _unknown(msg: str, raw: Any = None) -> dict:
    """「结果未知」回执：请求**已经发出**，但无法判定交易所是否受理/成交。

    为什么用一个独立的 status 而不是新增键：``parse_order_response`` 的**键集合**是
    跨组契约（`tests/test_kr_exchange.py::test_contract_keys_unchanged` 逐键断言，
    消费侧也按这些键取值）。订单状态本来就住在 ``status`` 里，加一个 ``unknown``
    取值不改形状，而且 ``ok`` 仍是 False —— 老的「非 ok 即失败」消费方行为不变。

    消费契约（executor）：见到 `status=unknown` **禁止**盲重发平仓/按旧量挂止损，
    必须先刷新可信持仓/挂单/成交（2026-11-13 复审 A2）。
    """
    return _err(msg, raw, status=STATUS_UNKNOWN)


def _http_ambiguous(status: int) -> bool:
    """这个 HTTP 状态能否断言「交易所没受理这张单」。

    4xx（400/401/403/404/422…）是交易所明确拒绝：没下单、没成交。
    其余（0 = 没有状态；408/425/429；5xx）都可能在服务端**已经处理过**——
    网关超时/限流/服务端错误都可能在写操作落库之后才返回。
    """
    try:
        st = int(status or 0)
    except (TypeError, ValueError):
        return True
    if st <= 0:
        return True
    if st in (408, 425, 429):
        return True
    return st >= 500


def _f(v, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if x == x else default
    except (TypeError, ValueError):
        return default


def parse_order_response(resp: dict, requested_sz: Optional[float] = None) -> dict:
    """把 sendorder 响应归一化成 _ok/_err dict（状态机见下，跨组契约 2026-11-08）。

    真实形状（Kraken Derivatives v3 OpenAPI，2026-11-08 核对）::

        {"result":"success","sendStatus":{
            "status":"placed|partiallyFilled|filled|cancelled|iocWouldNotExecute|…",
            "order_id":"<uuid>","receivedTime":"2026-11-08T08:27:31.8Z",
            "orderEvents":[{"type":"PLACE","order":{"orderId":"<uuid>"}} |
                           {"type":"PLACE","orderTrigger":{"uid":"<uuid>"}} |
                           {"type":"EXECUTION","price":..,"amount":..} |
                           {"type":"REJECT","reason":"IOC_WOULD_NOT_EXECUTE"} |
                           {"type":"CANCEL",…}]}}

    状态机（**只认交易所明说的，不猜**）：
    - 有 EXECUTION 明细 → FILLED（量价按明细加权，partiallyFilled 同理）。
    - placed / untouched / edited → RESTING，可在场，not_executed=False。
    - cancelled / iocWouldNotExecute → RESTING 且 not_executed=True：这张单
      **没成交、也已不在场**（B 组消费该标记，不能当成挂单去撤）。
    - status 缺失/空串、filled 但无明细、partiallyFilled 无明细 → ok=False：
      成交价/量不可信时**绝不编造**（fail-closed）。
    - 其余（invalidSize / insufficientAvailableFunds / selfFill…）→ ok=False。

    对抗审查 P0：旧实现读 `sendStatus.orderId` 与 `orderEventStatus=="FILLED"` +
    `filledQty/filledPricePrice` —— 全都不是真实字段，于是**每一张单**（含止损）
    都返回「RESTING + oid=None」：成交不认、oid 丢失、止损无法撤/无法对账。

    oid 兜底（P1-4）：止损单（orderType=stp）的 PLACE 事件是 PlaceTriggerEvent，
    uuid 在 `orderTrigger.uid`，**不在** `order` 里；REJECT/CANCEL 事件则可能带
    顶层 `uid`。sendStatus 顶层缺 order_id 时必须从事件里捞，否则止损单纯粹因为
    「oid 为空」撤不掉 → 留在交易所裸奔。
    """
    if not isinstance(resp, dict):
        # 200 但回包不是 JSON/dict（网关错误页、被截断的响应）：单子可能已经受理。
        return _unknown(f"响应不是 dict：{str(resp)[:200]}", resp)
    send = resp.get("sendStatus")
    if not isinstance(send, dict):
        return _unknown(f"响应缺 sendStatus：{str(resp)[:200]}", resp)
    status_raw = send.get("status")
    status = str(status_raw or "").strip().lower()
    if not status:
        # 没状态就无从判定「成交 / 在场 / 没成交」——宁可当失败让调用方停手，
        # 也不能回一个 RESTING 让执行器去撤一张不存在的单。
        return _unknown(f"响应缺 sendStatus.status（无法判定订单状态）：{str(resp)[:200]}", resp)
    events = send.get("orderEvents") or []
    oid = send.get("order_id") or send.get("orderId")
    if not oid and isinstance(events, list):
        for e in events:
            if not isinstance(e, dict):
                continue
            order = e.get("order") if isinstance(e.get("order"), dict) else {}
            trig = e.get("orderTrigger") if isinstance(e.get("orderTrigger"), dict) else {}
            cand = (order.get("orderId") or order.get("order_id")
                    or trig.get("uid") or e.get("uid")
                    or e.get("order_id") or e.get("orderId"))
            if cand:
                oid = cand
                break
    if oid is not None:
        # 跨组契约：oid 一律字符串（Kraken 是 uuid；即便上游真给了数字也不 int()）
        oid = str(oid)
    fills = []
    rejects = []
    for e in events:
        if not isinstance(e, dict):
            continue
        typ = str(e.get("type") or e.get("orderEventStatus") or "").upper()
        if typ in ("EXECUTION", "FILL", "FILLED"):
            q = _f(e.get("amount") if e.get("amount") is not None else e.get("filledQty"))
            p = _f(e.get("price") if e.get("price") is not None else e.get("filledPricePrice"))
            if q <= 0 or p <= 0 or not math.isfinite(q) or not math.isfinite(p):
                return _unknown("EXECUTION 缺失或非法成交量/价格", resp)
            fills.append((q, p))
        elif typ in ("REJECT", "CANCEL", "CANCELLED"):
            rejects.append(str(e.get("reason") or typ))
    if fills or status in ("filled", "partiallyfilled"):
        if fills:
            qty = sum(q for q, _ in fills)
            avg = sum(q * p for q, p in fills) / qty
            cancelled = any(str(e.get("type") or "").upper() in ("CANCEL", "CANCELLED")
                            for e in events if isinstance(e, dict))
            partial_status = status == "partiallyfilled" or cancelled
            if requested_sz is not None:
                try:
                    requested = float(requested_sz)
                except (TypeError, ValueError):
                    return _unknown("请求数量非法，无法判断成交是否完整", resp)
                if not math.isfinite(requested) or requested <= 0:
                    return _unknown("请求数量非法，无法判断成交是否完整", resp)
                tol = max(requested * 1e-9, 1e-12)
                if qty > requested + tol:
                    return _unknown("EXECUTION 总量超过请求数量", resp)
                partial_status = partial_status or qty < requested - tol
            return _ok(STATUS_PARTIAL if partial_status else STATUS_FILLED,
                       oid=oid, avg_px=avg, filled_sz=qty, raw=resp)
        return _unknown(f"订单状态 {status_raw} 但无可用 EXECUTION 明细（成交价/量不可信）", resp)
    if status in ("placed", "untouched", "edited"):
        return _ok(STATUS_RESTING, oid=oid, raw=resp)
    if status == "cancelled" or "wouldnotexecute" in status:
        return _ok(STATUS_RESTING, oid=oid, raw=resp, not_executed=True)
    return _err("订单被拒：" + ("; ".join(rejects) or str(status_raw or "unknown")), resp)


def _fmt_num(x: float) -> str:
    """下单参数的数字字符串化：避开 repr 的科学计数法（1e-05 这类 Kraken 会拒）。"""
    s = repr(float(x))
    return format(float(x), "f") if ("e" in s or "E" in s) else s


class KrExchange:
    """写路径包装。`endpoints` 参数只为测试注入；生产自建 KrClient。"""

    def __init__(self, api_key: str = "", secret_b64: str = "", base_url: str = "",
                 dry_run: bool = True, timeout: float = 15.0, max_slippage_pct: float = 0.003,
                 info: Any = None, endpoints: Any = None):
        self.api_key = (api_key or "").strip()
        self.secret_b64 = (secret_b64 or "").strip()
        self.base_url = (base_url or "").rstrip("/")
        self.dry_run = bool(dry_run)
        self.timeout = timeout
        self.max_slippage_pct = max_slippage_pct
        self.info = info                                    # KrInfo 注入（mid/all_mids 用）
        self._endpoints = endpoints
        self._init_error = ""

    @property
    def testnet(self) -> bool:
        return "demo-futures" in (self.base_url or "")

    @property
    def available(self) -> bool:
        return self.dry_run or bool(self.api_key and self.secret_b64)

    @property
    def init_error(self) -> str:
        return self._init_error

    def _ensure(self) -> bool:
        if self.dry_run:
            return True
        if self._endpoints is not None:
            return True
        if not self.api_key or not self.secret_b64:
            self._init_error = "缺少 Kraken api_key / secret_b64"
            return False
        try:
            from .auth import KrClient, DEFAULT_BASE
            self._endpoints = KrEndpoints(KrClient(
                api_key=self.api_key, secret_b64=self.secret_b64,
                base_url=self.base_url or DEFAULT_BASE, timeout=self.timeout))
            return True
        except Exception as e:                               # noqa: BLE001
            self._init_error = _exc_text(f"初始化 Kraken client 失败：{e}")
            logger.error("[kr-exchange] %s", self._init_error)
            return False

    @property
    def endpoints(self):
        self._ensure()
        return self._endpoints

    # ------------------------------------------------------------ 行情辅助
    def _symbol(self, coin: str) -> str:
        sym = registry.kr_symbol(coin)
        if not sym:
            raise KrAuthError(f"未知 Kraken 合约：{coin}")
        return sym

    def mid(self, coin: str) -> float:
        if self.info is not None:
            return float(self.info.all_mids().get(coin, 0.0) or 0.0)
        return 0.0

    def slippage_limit(self, coin: str, is_buy: bool, mid: Optional[float] = None) -> float:
        px = mid if mid else self.mid(coin)
        if px <= 0:
            raise KrAuthError(f"{coin} 取不到 mid")
        k = (1 + self.max_slippage_pct) if is_buy else (1 - self.max_slippage_pct)
        return px * k

    def _cloid(self, symbol: str, bar_ms: int, purpose: str):
        return make_cloid(symbol, bar_ms, purpose)

    def _round_sz(self, coin: str, sz: float) -> float:
        """数量取整到 venue 的 contractValueTradePrecision（sz_decimals）。

        逐笔成交相加是浮点求和：0.03 + 2.92 = 2.9499999999999997，原样发给 Kraken 会被
        `invalidSize` 拒单（2027-01-01 SOL 开仓两腿成交后挂止损 / 兜底平仓实测全拒）。
        info 没有 specs（桩/离线测试）时原样返回，保持既有行为。
        """
        specs_fn = getattr(self.info, "specs", None) if self.info is not None else None
        if not callable(specs_fn):
            return sz
        dec = (specs_fn([coin]).get(coin) or {}).get("sz_decimals")
        if dec is None:
            return sz
        return round(sz, int(dec))

    # ------------------------------------------------------------ 写操作
    def place_order(self, coin: str, is_buy: bool, sz: float, limit_px: float,
                    reduce_only: bool = False, tif: str = "Ioc",
                    trigger_px: Optional[float] = None, cloid=None) -> dict:
        """IOC 限价 / 或 mark 触发的止损单。返回 _ok/_err dict（同 HL 契约）。"""
        try:
            _sz, _px = float(sz), float(limit_px)
        except (TypeError, ValueError):
            return _err(f"sz/limit_px 非数字：{sz!r}/{limit_px!r}")
        if _sz <= 0:
            return _err(f"sz 必须为正：sz={sz}")
        if trigger_px is not None:
            # 止损单：limit_px 不参与（HL 侧惯例传 0），校验触发价
            if float(trigger_px) <= 0:
                return _err(f"trigger_px 必须为正：{trigger_px}")
        elif _px <= 0:
            return _err(f"limit_px 必须为正：limit_px={limit_px}")
        try:
            cli = _coerce_cloid(cloid)
        except ValueError as e:
            return _err(str(e))
        try:
            symbol = self._symbol(coin)
        except Exception as e:                               # noqa: BLE001
            return _err(f"coin→symbol 失败：{_exc_text(e)}")
        # 价格必须压到 venue 自己的 tick（对抗审查 P0：HL 的「5 位有效数字」规则
        # 对 PF_XBTUSD tick=1 会给出 75798.3 这类非法价 → invalidPrice 全拒）
        rp = getattr(self.info, "round_price", None) if self.info is not None else None
        if callable(rp):
            try:
                if trigger_px is not None:
                    trigger_px = float(rp(coin, float(trigger_px)))
                else:
                    _px = float(rp(coin, _px))
            except Exception as e:                           # noqa: BLE001
                return _err(f"价格取整失败（fail-closed）：{_exc_text(e)}")
        # 面值断言：本系统按「币数量」下单，只有 contractSize=1 时才成立。
        # 当前 4 个标的（XBT/ETH/SOL/QQQX）实测都是 1；将来若引入非 1 面值合约，
        # 必须在这里做 张数=币数/面值 换算，否则会按面值倍数超量下单。
        cs = getattr(self.info, "contract_size", None)
        if callable(cs):
            try:
                v = float(cs(coin))
            except Exception:                                # noqa: BLE001
                return _err(f"{coin} 取不到 contractSize（fail-closed）")
            if abs(v - 1.0) > 1e-12:
                return _err(f"{coin} contractSize={v:g} ≠ 1，本版本不支持（拒单）")
        # 数量取整到 venue 精度（sz_decimals）：浮点尾数（2.9499999999999997）会被
        # Kraken 以 invalidSize 拒单，止损与兜底平仓都会失败 → 裸仓。
        try:
            _sz = self._round_sz(coin, _sz)
        except Exception as e:                               # noqa: BLE001
            return _err(f"{coin} 数量取整失败（fail-closed）：{_exc_text(e)}")
        if _sz <= 0:
            return _err(f"{coin} 数量按精度取整后为 0：sz={sz}")
        params: dict[str, Any] = {"symbol": symbol, "side": "buy" if is_buy else "sell",
                                  "size": _fmt_num(_sz)}
        # 跨组契约：reduceOnly=false **不传这个键**（缺省即非只减仓）；true 传字符串
        # "true"（form-urlencode）。传 "false" 字符串在 Kraken 侧是字符串真值，
        # 语义有歧义，干脆不传。
        if reduce_only:
            params["reduceOnly"] = "true"
        if trigger_px is not None:
            params.update({"orderType": _STOP_ORDER, "stopPrice": _fmt_num(trigger_px),
                           "triggerSignal": "mark"})
        else:
            params.update({"orderType": _IOC_ORDER, "limitPrice": _fmt_num(_px)})
        if cli:
            params["cliOrdId"] = cli
        if self.dry_run:
            return _ok(STATUS_DRY, raw={"coin": coin, "is_buy": is_buy, "sz": sz,
                                        "limit_px": limit_px, "reduce_only": reduce_only,
                                        "params": params})
        if not self._ensure() or self.endpoints is None:
            return _err(self._init_error)
        try:
            resp = self.endpoints.sendorder(params)
        except KrApiError as e:
            # 交易所**明确拒绝**（4xx / result=error）：没下单、没成交，可以安全重试/补救。
            # 但 5xx / 408 / 429 是在写操作之后才失败的，单子可能已经受理 → 结果未知。
            msg = f"下单被拒：{_exc_text(e)}"
            if _http_ambiguous(getattr(e, "status", 0)):
                return _unknown(msg, e.raw)
            return _err(msg, e.raw)
        except Exception as e:                               # noqa: BLE001
            # 超时/连接重置/回包解析失败：请求**已经发出**，交易所可能已经受理并成交，
            # 只是响应没回来。这里不能声称「没下单」——执行器据此决定是否重发，
            # 判错就是「真实已成交 + 又发一张 reduce-only」(2026-11-13 复审 A2)。
            return _unknown(f"下单异常：{_exc_text(e)}")
        out = parse_order_response(resp, requested_sz=_sz)
        out["request"] = {"coin": coin, "symbol": symbol, "is_buy": is_buy, "sz": sz,
                          "limit_px": limit_px, "reduce_only": reduce_only,
                          "trigger_px": trigger_px, "cliOrdId": cli}
        return out

    def cancel(self, coin: str, oid) -> dict:
        """撤单。判定**只看 cancelStatus.status**（官方三值枚举），不猜错误文本。

        - filled      → 已全部成交，撤不到，但也算「单已不在场」
        - cancelled   → 撤成功
        - notFound    → 已撤/本就不存在（幂等，调用方重试安全）
        - 其它/缺失   → 失败（不猜，交给调用方下一轮对账）
        """
        if self.dry_run:
            return _ok(STATUS_DRY, oid=oid)
        if not self._ensure() or self.endpoints is None:
            return _err(self._init_error)
        if not oid:
            return _err("cancel 缺 orderId")
        try:
            resp = self.endpoints.cancelorder(oid)
        except KrApiError as e:
            return _err(f"撤单失败：{_exc_text(e)}", e.raw)
        except Exception as e:                               # noqa: BLE001
            return _err(f"撤单异常：{_exc_text(e)}")
        st = ""
        if isinstance(resp, dict):
            cs = resp.get("cancelStatus")
            if isinstance(cs, dict):
                st = str(cs.get("status") or "").strip().lower()
        if st == "filled":
            return _ok(STATUS_FILLED, oid=oid, raw=resp)
        if st in ("cancelled", "notfound"):
            return _ok(STATUS_RESTING, oid=oid, raw=resp)
        return _err(f"撤单状态不可识别（status={st or '缺失'}）：{str(resp)[:200]}", resp)

    def cancel_all(self, coin: str) -> dict:
        """撤该合约全部挂单：用 Kraken 的 per-symbol cancelallorders（原子，少一轮竞态）。"""
        if self.dry_run:
            return _ok(STATUS_DRY)
        if not self._ensure() or self.endpoints is None:
            return _err(self._init_error)
        try:
            sym = self._symbol(coin)
            self.endpoints.cancelallorders(sym)
            return _ok(STATUS_RESTING)
        except Exception as e:                               # noqa: BLE001
            return _err(f"cancel_all 异常：{_exc_text(e)}")

    def cancel_all_orders(self) -> dict:
        if self.dry_run:
            return _ok(STATUS_DRY)
        if not self._ensure() or self.endpoints is None:
            return _err(self._init_error)
        try:
            self.endpoints.cancelallorders()
            return _ok(STATUS_RESTING)
        except Exception as e:                               # noqa: BLE001
            return _err(f"cancel_all_orders 异常：{_exc_text(e)}")

    def update_leverage(self, coin: str, leverage: int, cross: bool = False) -> dict:
        """Kraken flex 永续无逐仓/杠杆设置 → no-op ok（语义差见包 docstring）。"""
        return _ok(STATUS_RESTING, raw={"coin": coin, "leverage": leverage,
                                        "cross": cross, "noop": "kraken-flex-cross-only"})

    def schedule_cancel(self, time_ms: Optional[int] = None, minutes: int = 30) -> dict:
        """死手开关在 Kraken 版同样默认关闭（用户拍板），no-op。"""
        return _ok(STATUS_RESTING, raw={"noop": "schedule-cancel-disabled"})

    def _open_orders_checked(self) -> Tuple[list, bool]:
        """(orders, trusted)：([], False) 表示「读不到/不可信」，调用方必须停手。

        有 info（KrInfo）时复用它的 HL 形状映射（coin/oid/is_trigger…），保证消费方
        字段口径一致；**没有 info 时直接判不可信**——原始 /openorders 字段
        （order_id/unfilledSize…）与消费方约定的归一形状不同，拿它当归一结果
        会被对账读成「挂单为空」，那是 fail-open 的另一种写法。
        """
        if self.info is None:
            logger.warning("[kr-exchange] 未注入 KrInfo：挂单列表不可信（返回 untrusted）")
            return [], False
        try:
            return self.info.open_orders_checked("")
        except Exception as e:                               # noqa: BLE001
            logger.warning("[kr-exchange] openorders 读取失败：%s", _exc_text(e))
            return [], False
