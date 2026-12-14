"""管理面板：单一入口 ``/admin?k=<ADMIN_TOKEN>&tab=<tab>``。

三个 Tab（链接切换，服务端渲染，**无 CDN / 无框架 / 无外部资源**，手机弱网可开；
页面**零 JS**）：

- ``overview`` 总览 —— 直接复用 :func:`app.hl.views._render_body`（不重写仓位/盈亏曲线区块）；
  只放「当下」信息，不再挂任何运维/写操作卡
- ``records``  记录 —— 资金流水 / hl_orders / hl_fills / signals / alert_logs / hl_events
  （「信号」2026-10-18 从总览迁入，复用 hl/views._signals_html；P4 删了页顶锚点导航
  行与六个区块容器的 id —— 手机上用不到，跳转靠滚动）
- ``settings`` 设置 —— 「API 有效期」状态卡（地址/到期日/剩余/状态 + 到期前自动清仓开关状态）
  与「管理」卡（面板唯一写入口，见下）。2026-11-10（P1-3）从总览页尾整体搬来，
  两卡内容/字段/form action 一字未改，只是换了页面

2026-10-30 面板精简（feat/panel-slim）：**只移除「可变性」，不改变任何生效行为值**。
参数页与开关页整体删除（连同它们的 POST 端点）——改参数/开关不再有任何面板写路径，
要么容器内 sqlite 直改（docs/HL_RUNBOOK.md），要么改代码走 PR。仍然是写操作的只剩
「管理」卡里的三个：拉闸/解除（kill）、更新 API（续期）、清除手工兜底有效期。
配置**读取**（Config.apply_db / configuration 表）一行不动：DB 里现有的模式、私钥、
全部参数与开关值照旧生效。

兼容（见 docs/ADMIN_MERGE_PLAN.md 第 2 节「保留」）：
- ``/hl``、``/admin/rules`` 两个旧 GET → 302 到总览；``/admin/logs`` → 记录页
  （书签/已发消息里的链接不断；被删的 POST 端点一律 404，不设兼容层）
- ``/api/hl/*`` 四个 JSON 接口完全不动；``/c/{pid}`` 人工确认页与签名链接机制已在
  2026-10-30 PR B 随人工确认/补录流一并退役（执行器自动开仓后它再无入口），
  真实成交一律在本面板「记录」页按 ``hl_fills`` 核对

面板只读交易逻辑：不改 ``app/strategy.py``、``app/hl/executor.py``、``app/hl/exchange.py``。
所有依赖走 :class:`AdminDeps` 注入，便于单测用假实现。
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from app import auth as authn
from app import engine, posfields
from app.db import DB
from app.hl import dd as hl_dd
from app.hl import funding as hl_funding
from app.hl.pnl import QUOTE_FEE_TOKENS   # M3：费用未折算/老数据缺手续费的判据同源
from app.hl.views import (DASH_CSS, DEFAULT_ROWS, ROW_CHOICES, ROWS_COOKIE, _fill_bs,
                        _ST_TXT, _agent_badge_html, _disp, _disp_text, _fee_quoted,
                        _fmt_sz, _health_badge_html, _kv, _positions_badge_html,
                        _render_body, normalize_span,
                        _signals_html, normalize_rows, status_payload)
from app.ui_theme import (ICON_LINKS, THEME_COOKIE, DEFAULT_THEME, H1_BLOCK, PRODUCT_NAME,
                          normalize_theme, theme_attr,
                          theme_switch_html)

logger = logging.getLogger(__name__)

_AUTH_HINT = "需要 ADMIN_TOKEN：?k= 参数，或 Authorization: Bearer 请求头"

# 面板 HTML 一律不含 ADMIN_TOKEN 真值（P1-C 收口）：链接 / 隐藏域 / Location 都不带 k，
# 凭据只在 HttpOnly 的 ``cma_admin`` Cookie 里。第一跳由 ``_session_cookie`` 种下。

# 提醒日志（alert_logs.kind）→ 中文。以前直接显示英文原文（heartbeat_local /
# exec_alert_fills），和「执行器事件」那张表的中文列不一致、看不懂（用户 2026-10-15 反馈）。
_ALERT_KIND_TXT = {
    "entry": "开仓提醒",
    "exit": "离场提醒",
    "data_error": "数据源异常",
    "data_error_pending": "数据源异常（观察中）",
    "heartbeat": "心跳（推送）",
    "heartbeat_local": "心跳（静默）",
    "weekly": "周报（推送）",
    "weekly_local": "周报（静默）",
    "exec_alert": "执行器告警",
    "exec_alert_fills": "执行器成交回报",
    "tick_error": "处理异常告警",
    "agent_expiry_near": "API 有效期提醒",
    "agent_expiry_urgent": "API 有效期紧急",
    "agent_expiry_expired": "API 已失效",
    "agent_expiry_cleanup_ok": "API 到期清仓成功",
    "agent_expiry_cleanup_fail": "API 到期清仓失败",
    "agent_expiry_cleanup_off": "API 到期未自动清仓",
    "agent_renew": "API 已更新",
    # 旧 kind（历史行）：保留映射，历史记录照样显示中文
    "agent_expiry_alert": "API 有效期提醒（旧）",
    "agent_expiry_cleanup": "API 到期自动清仓（旧）",
}

# 记录页「主页」要隐藏的例行行（P1 降噪，用户要求：主页只看真实提醒/异常）。
# 心跳两类（每小时推送 + 本地静默）会淹没真实提醒；子页 /admin/list/alerts 不过滤
# （全部可看），所以这里只影响 render_records 的取数切片，不碰 DB 层。
_ALERT_NOISE_KINDS = ("heartbeat", "heartbeat_local")

# MR 腿的 alert_logs.kind 带事件键（`mr_fill_entry:<trade_id>`、
# `mr_action_required:<kind>:<signal_date>`）：按前缀给中文名，别把原始 kind 甩给用户。
_ALERT_KIND_PREFIX_TXT = (
    ("mr_fill_entry", "MR 入场成交"),
    ("mr_fill_exit", "MR 离场成交"),
    ("mr_action_required", "MR 需人工核对"),
    ("mr_alert", "MR 告警"),
    # 带 `:suppressed` 后缀的成交回报（用户关掉推送）也归到对应中文名
    ("exec_alert_fills", "执行器成交回报"),
)


def _alert_kind_text(kind) -> str:
    """alert_logs.kind → 中文（精确映射优先，其次事件键前缀，都没有就原样）。"""
    k = str(kind or "")
    if k in _ALERT_KIND_TXT:
        return _ALERT_KIND_TXT[k]
    for prefix, label in _ALERT_KIND_PREFIX_TXT:
        if k.startswith(prefix):
            return label
    return k


#: 「用户关掉推送」的提醒用 kind 后缀标记（见 app.hl.mr.SUPPRESSED_SUFFIX）。
_ALERT_SUPPRESSED_SUFFIX = ":suppressed"


def _alert_state(kind, sent_ok: bool) -> str:
    """提醒状态列：故意不推 ≠ 已送达。"""
    if str(kind or "").endswith(_ALERT_SUPPRESSED_SUFFIX):
        return "未推送（已关闭）"
    return "已送达" if sent_ok else "失败"


# 执行器事件里同样属例行行的：心跳；「对账一致」是每小时一次的正常回执（reconcile
# kind 下其余消息都是异常/升级/观察期，必须照常显示），只按消息原文精确匹配。
_RECONCILE_OK_MSG = "对账一致"

# 回填标记：2026-10-15 之前执行器推送不落 alert_logs，历史推送由 hl_events 回填，
# message 一律以此前缀开头（面板据此提示口径，也便于一键回滚）。
BACKFILL_PREFIX = "[回填] "


def rows_switch_html(tab: str, current: int, k: str = "") -> str:
    """页脚「每页行数」切换行（零 JS，纯链接；与主题切换同一套做法）。"""
    cur = normalize_rows(current)
    links = []
    for n in ROW_CHOICES:
        cls = "btn" if n == cur else "btn gray"
        href = _with_k(f"/admin/rows?n={n}&tab={_esc(tab)}", k)
        links.append(f"<a class='{cls}' href='{href}'>{n}</a>")
    return ("<div class='foot'><span class='muted'>每页行数：</span>" + " ".join(links)
            + "<span class='muted'>&nbsp;（历史类长表；不影响图表）</span></div>")


# 2026-10-30（feat/panel-slim）：参数/开关两页连同它们的 POST 端点整体删除 —— 面板不再
# 提供改参数、改开关、切模式、重置峰值的入口（改这些走 DB 直改）。
# 2026-11-10（P1-3）：三个仅存的写操作（拉闸 / MR 开关 / 更新 API）连同「API 有效期」状态卡
# 从总览页尾搬到二级页 tab=settings（「设置」），总览只留当下行情与仓位。
TABS: Tuple[Tuple[str, str], ...] = (
    ("overview", "总览"),
    ("records", "记录"),
    ("settings", "设置"),
)
_TAB_KEYS = tuple(k for k, _ in TABS)
_MODE_TXT = {"off": "只通知", "dry": "影子", "live": "实盘"}
_MODE_CLS = {"off": "muted", "dry": "warn", "live": "live"}   # 与 views 同口径
_PURPOSE_TXT = {"entry": "开仓", "stop": "止损", "exit": "平仓"}
_ORDER_ST_TXT = {"intent": "待发", "planned": "计划", "sent": "已发", "resting": "挂单",
                 "filled": "成交", "cancelled": "撤单", "failed": "失败", "skipped": "跳过"}
_EV_TXT = {"decision": "决策", "order": "下单", "reconcile": "对账", "kill": "熔断",
           "error": "错误", "heartbeat": "心跳", "dd": "回撤"}

# ---------------------------------------------------------------- 依赖注入
@dataclass
class AdminDeps:
    """管理面板依赖。全部走可替换函数，便于测试注入假实现。

    db            app.db.DB（或等价替身）
    config_fn     返回 app.config.Config（已 apply_db，口径 DB > env > 默认）
    hl_deps       app.hl.views.DashboardDeps（overview Tab 与状态条的数据源）
    mode_fn       当前执行模式 off / dry / live
    address_fn    HL 钱包地址（live 校验用，可为空串）
    private_key_fn HL 私钥（只判断非空，**绝不**在这里读取/回显明文）
    token_fn      返回 ADMIN_TOKEN
    mids_fn       可选：返回 {币种: 现价}（影响预览用，失败时回落 hl_deps.info.all_mids）
    price_fallback 价格全拿不到时的兜底值（0 = 预览降级成「无法取价」，不报错）
    """

    db: Any
    config_fn: Callable[[], Any]
    hl_deps: Any
    mode_fn: Callable[[], str]
    token_fn: Callable[[], str]
    address_fn: Callable[[], str] = lambda: ""
    private_key_fn: Callable[[], str] = lambda: ""
    set_config: Optional[Callable[[str, Any], None]] = None
    get_config: Optional[Callable[[], Dict[str, str]]] = None
    hl_set_kill: Optional[Callable[[bool, str], None]] = None
    hl_log_event: Optional[Callable[..., None]] = None
    mids_fn: Optional[Callable[[], Dict[str, float]]] = None
    price_fallback: float = 0.0
    # ---- API 钱包到期卡片 + 「更新 API」表单（app.hl.agent） ----
    # agent_state_fn 只读 DB 里的 hl_agent_state 缓存（面板渲染**零网络调用**）
    agent_state_fn: Optional[Callable[[], Dict[str, Any]]] = None
    # renew_fn(api_key, api_secret) -> (ok, 人话文案)。Kraken 版（PR-4）：
    # 校验/写库（kr_api_key + kr_api_secret）/失效只读客户端缓存都在 main._kr_renew。
    renew_fn: Optional[Callable[..., Any]] = None
    cleanup_enabled_fn: Optional[Callable[[], bool]] = None
    # 「为什么没开仓」（PR-5 /why）：可注入的行数据源，便于测试固定输出（不触网）。
    # 缺省时总览会走 app.why.build_rows（现取 4h K 线、只读）。
    why_rows_fn: Optional[Callable[[], Any]] = None
    #: MR 腿运行态（`main._MR_STATUS` 的快照）；开关本身读 DB `mr_enabled`。
    mr_fn: Optional[Callable[[], Any]] = None

    def __post_init__(self) -> None:
        if self.set_config is None:
            self.set_config = getattr(self.db, "set_config", None)
        if self.get_config is None:
            self.get_config = getattr(self.db, "get_config", None)
        if self.hl_set_kill is None:
            self.hl_set_kill = getattr(self.db, "hl_set_kill", None)
        if self.hl_log_event is None:
            self.hl_log_event = getattr(self.db, "hl_log_event", None)

    # ---- 便捷封装（缺方法 / 抛异常都不让面板炸掉） ----
    def put(self, key: str, value: Any) -> Optional[str]:
        """写配置；失败返回错误文案（调用方带回页面显示），成功返回 None。"""
        if self.set_config is None:
            return "DB 不可用（set_config 缺失）"
        try:
            self.set_config(key, value)
            return None
        except Exception as e:                                    # noqa: BLE001
            logger.error("[admin] 写配置 %s 失败：%s", key, e)
            return f"{key}: {type(e).__name__}: {e}"

    def get_all(self) -> Dict[str, Any]:
        if self.get_config is None:
            return {}
        try:
            return dict(self.get_config() or {})
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] 读配置失败：%s", e)
            return {}

    def kill_on(self) -> bool:
        try:
            return bool(self.db.hl_kill())
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] hl_kill 失败：%s", e)
            return False

    def log_event(self, kind: str, message: str) -> None:
        if self.hl_log_event is None:
            return
        try:
            self.hl_log_event(kind, message)
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] 记事件失败：%s", e)


# ---------------------------------------------------------------- 小工具
def _esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(f) or math.isinf(f):
        return default
    return f


def _opt_num(v: Any) -> Optional[float]:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _fmt(v: Any, dp: int = 2) -> str:
    f = _opt_num(v)
    return "—" if f is None else f"{f:,.{dp}f}"


def _num_small(v: Any, dp: int = 2, dp_small: int = 4) -> str:
    """数值单元格：|x|<0.01 的非零值用 dp_small 位小数（2026-11-07）。

    2 位小数会把 -0.0004 这类小额平仓盈亏显示成 ±0.00 —— 看起来像零，
    实际不是零；其余（含 0）保持 dp 位。
    4 位仍会圆成 0.0000 的量级（如 -0.00003）再退两档到 6 位 —— 否则「治好了 ±0.00，
    又冒出 ±0.0000」，同一个坑换个位数（2026-11-08 审核 P3）。"""
    f = _opt_num(v)
    if f is None:
        return "—"
    if f != 0 and abs(f) < 0.01:
        txt = f"{f:.{dp_small}f}"
        return txt if _opt_num(txt) else f"{f:.{dp_small + 2}f}"
    return f"{f:,.{dp}f}"


def _signed_small(v: Any) -> str:
    """资金流水金额：带符号 + 千分位；小额同一套「4 位→6 位」退档规则。

    与 `_num_small` 只差正号（流水表要能一眼看出收/付），退档理由相同。"""
    f = _opt_num(v)
    if f is None:
        return "—"
    if f != 0 and abs(f) < 0.01:
        txt = f"{f:+.4f}"
        return txt if _opt_num(txt) else f"{f:+.6f}"
    return f"{f:+,.2f}"


def _ts(v: Any) -> str:
    """时间 → 北京时间（口径同 app.engine：秒/毫秒都认，>1e12 视为毫秒）。"""
    f = _opt_num(v)
    if f is None:
        return "—"
    s = f / 1000.0 if f > 1e12 else f
    try:
        return dt.datetime.fromtimestamp(s, engine.DISPLAY_TZ).strftime("%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "—"


def _rowd(r: Any) -> Dict[str, Any]:
    try:
        return dict(r)
    except Exception:                                             # noqa: BLE001
        return {}


def _rows(deps: "AdminDeps", name: str, limit: int = 50) -> List[Dict[str, Any]]:
    """取一张表的最近 N 行；方法缺失 / 抛异常都返回空表（面板必须撑住坏数据）。"""
    try:
        fn = getattr(deps.db, name, None)
    except Exception:                                             # noqa: BLE001
        return []
    if not callable(fn):
        return []
    try:
        out = fn(limit) or []
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] %s 读取失败：%s", name, e)
        # 读取失败要能被看出来（以前显示成「暂无记录」，运维分不清是空还是坏）
        return [{"_error": f"读取失败：{type(e).__name__}"}]
    return [_rowd(r) for r in out]


def _badge(dot_cls: str, label: str, value: str, title: str = "",
           extra_cls: str = "") -> str:
    """状态条徽章。extra_cls：分层后的 badge-status（核心）/ badge-small（辅助）。"""
    t = f" title='{_esc(title)}'" if title else ""
    extra = f" {extra_cls}" if extra_cls else ""
    return (f"<span class='badge{extra}'{t}><span class='{dot_cls}'>&#9679;</span> "
            f"{label} <b>{value}</b></span>")


def _msg_cell(msg: str) -> str:
    """Show a compact preview and preserve the full text for touch users."""
    if len(msg) <= 40 and '\n' not in msg:
        return f"<span title='{_esc(msg)}'>{_esc(msg)}</span>"
    shown = msg.splitlines()[0][:40] + "…"
    return (f"<details class=\"msgdetails\"><summary>{_esc(shown)}</summary>"
            f"<div class=\"fullmsg\">{_esc(msg)}</div></details>")


def _record_cards(html: str) -> str:
    """Label cells using the renderer's own static headers, including optional columns."""
    heads = re.findall(r'<th(?: [^>]*)?>([^<]+)</th>', html)
    if not heads:
        return html

    def label_row(match):
        row = match.group()
        if 'colspan=' in row or row.count('<td') != len(heads):
            return row
        labels = iter(heads)
        return re.sub(r'<td(?=[ >])', lambda _: f'<td data-label="{_esc(next(labels))}"', row)

    return re.sub(r'<tr[^>]*>.*?</tr>', label_row, html, flags=re.S).replace(
        "<div class='tscroll'>", "<div class='tscroll history'>")


def _table(thead: str, rows_html: str, empty: str, empty_cols: int) -> str:
    if rows_html:
        return _record_cards(f"<div class='tscroll'><div class='tablewrap'><table><thead><tr>{thead}</tr></thead>"
                             f"<tbody>{rows_html}</tbody></table></div></div>")
    return (f"<div class='tscroll'><div class='tablewrap'><table><thead><tr>{thead}</tr></thead>"
            f"<tbody><tr><td colspan='{empty_cols}' class='muted'>{_esc(empty)}</td></tr>"
            f"</tbody></table></div></div>")


def _call(fn: Optional[Callable], default: Any = None) -> Any:
    if fn is None:
        return default
    try:
        r = fn()
        return default if r is None else r
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] 依赖调用失败：%s", e)
        return default


# ---------------------------------------------------------------- 数据组装
def get_payload(deps: AdminDeps) -> dict:
    """overview Tab 与顶部状态条共用一份 payload（status_payload 本身已保证不抛异常）。"""
    try:
        p = status_payload(deps.hl_deps)
        p = p if isinstance(p, dict) else {}
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] status_payload 失败：%s", e)
        p = {}
    # API 有效期（P3 R3）：status_payload 里已按 hl_agent_state DB 缓存填了 agent；
    # AdminDeps 注入的 agent_state_fn 是同一份缓存（render_agent_card 也读它）——
    # 可注入时用它覆盖，保证状态条徽章与「API 有效期」details 永远是同一个数。
    if deps.agent_state_fn is not None:
        try:
            st = deps.agent_state_fn()
            if isinstance(st, dict):
                p["agent"] = st
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] 读 agent_state 失败（徽章按 status_payload 兜底）：%s", e)
    # 阶段 B：「这份数据多旧」只认 status_payload 从**实际用到的数据**里带出来的
    # `panel_snapshot_age_s`（快照路径才有这个键）。
    #
    # 旧版读 `info.age_s()`（= 库里最新一行多旧）：快照过期/写操作后回落实时读取时，
    # 渲染用的是**实时值**，徽章却仍写「数据 16 分钟前」—— 年龄与来源说了两件事，
    # 判断方向会反（第七轮 #6）。`age_s()` 本身保留「最新快照年龄」的原语义
    # （`panel_store` 的测试按这个口径钉着），面板不再拿它当「本次数据年龄」。
    age = _opt_num(p.get("panel_snapshot_age_s"))
    if age is not None and age >= 0:
        p["panel_age_s"] = age
    else:
        p.pop("panel_age_s", None)
    return p


def _manual_kill(deps: Any, on: bool, reason: str = "") -> None:
    """面板按下的 kill 一律标注 origin='manual' —— 人工 kill **永不**被自动解除。

    为什么要显式传：`db.hl_set_kill` 的 origin 默认值虽然是 manual，但那是给「新增
    调用点忘了传」兜底的保守默认；面板这条路径是**明确的**人工动作，把意图写进参数里
    比依赖默认值可靠（将来默认值变了也不会把人工 kill 变成可自解的）。

    兼容注入的替身：`deps.hl_set_kill` 是老签名的两参数可调用对象时不带 origin
    （测试/脚本里的 lambda），退化成旧调用 —— 但绝不因为参数不匹配就把动作丢掉。
    """
    fn = deps.hl_set_kill
    if fn is None:
        return
    try:
        fn(on, reason, origin="manual")
    except TypeError:
        fn(on, reason)


def _kill_origin(deps: Any) -> str:
    """当前 kill 的来源（manual/reconcile/dd/daily_loss/size/expiry/auto）。读不到 → 空串。"""
    try:
        return str(deps.db.hl_kill_origin() or "").strip()
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] 读 kill 来源失败（按未知来源处理）：%s", e)
        return ""


def _reset_dd_peak(deps: Any, now: Optional[float] = None) -> tuple:
    """把回撤基线（peak_index）重置为**当前 index**；返回 (ok, 人话)。

    【v2·高2】这是两个**独立**动作，不要合并：
      - 「解除 DD 熔断」：必须顺带重置基线（否则下一轮 DD 仍是 31% → 立刻又熔断，
        「人工解」形同虚设）。触发点在 `/admin/switch/kill`（on=0 且 origin=='dd'），
        且必须在**同一个请求**里完成 —— 分两次点，中间那一轮 tick 会抢先置 kill。
      - 「重置回撤基线」按钮：只重置峰值，**不**解除 kill。自动重置等于绕过熔断，
        所以这条路必须人显式点。
    """
    try:
        st = hl_dd.load_state(deps.db)
    except Exception as e:                                        # noqa: BLE001
        return False, f"读回撤状态失败：{type(e).__name__}: {e}"
    if st is None:
        return False, "还没有回撤锚点（执行器还没算过一轮），无需重置"
    try:
        new = hl_dd.reset_peak(deps.db, now=now)
    except Exception as e:                                        # noqa: BLE001
        return False, f"重置回撤基线失败：{type(e).__name__}: {e}"
    if new is None:
        return False, "当前回撤指数不可用（权益可能已亏光），基线未重置 —— 请人工核对交易所"
    return True, (f"回撤基线已重置：当前指数 {new['index']:.2f}，"
                  f"回撤从 0% 重新计量")


def _on_flag(value: Any) -> Optional[bool]:
    """``on`` 字段解析（与 main 同一份实现：``authn.parse_on_flag``）。"""
    return authn.parse_on_flag(value)


def _realized_dd_refusal(deps: Any) -> str:
    """解除「已实现亏损熔断」前的复核：返回拒绝文案（空串 = 允许解除）。

    口径与执行器同源（30 天窗口、−20% 熔断线，见 ``views.realized_dd_clear_block``）；
    权益用「面板快照 → 配置基数」两级（面板渲染/写路径都零网络）。**不重置窗口**：
    重置等于改风控口径，面板不提供。
    """
    from app.hl import views as views_mod
    cfg = None
    try:
        cfg = _call(deps.config_fn) if deps.config_fn is not None else None
    except Exception:                                             # noqa: BLE001
        cfg = None
    db = getattr(deps, "db", None)
    if db is None:
        return ""
    try:
        eq, _src = views_mod.equity_hint(db, cfg)
        detail = views_mod.realized_dd_clear_block(db, cfg, eq)
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] 已实现亏损熔断复核失败（不拦解除）：%s", e)
        return ""
    if detail and detail.get("over"):
        return views_mod.realized_dd_refusal_text(detail)
    return ""


def _invalidate(deps: Any) -> None:
    """写操作后让面板读数缓存立刻失效（快照/10s TTL 都绕过一次）。

    ``deps.hl_set_kill`` / ``set_config`` 在 main 里已经被 ``_panel_write`` 包过；
    这条是给「不经过那两个钩子」的写（renew / fallback clear）与 admin_ui 内部
    直接调 db 的路径兜底 —— 自己点出来的写，页面必须立刻反映。
    """
    try:
        info = getattr(getattr(deps, "hl_deps", None), "info", None)
        fn = getattr(info, "invalidate", None)
        if callable(fn):
            fn()
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] 失效面板缓存失败（忽略）：%s", e)


# ---------------------------------------------------------------- 记录 Tab
def _flows_unsupported(deps: Any) -> bool:
    """该交易所有没有出入金 / 资金费流水端点（Kraken 期货没有）。

    判据与 views 层同一处：`deps.hl_deps.info.flows_supported is False`。
    为 True 时记录页的记账类行（出入金、资金费汇总）整类不渲染 —— 库里可能还留着
    迁移前 HL 的旧行，不按 venue 能力拦就会把旧数据当现行账目显示。
    """
    info = getattr(getattr(deps, "hl_deps", None), "info", None)
    return getattr(info, "flows_supported", True) is False


# 账本里「依赖流水端点」的 kind：全部出入金类 + 资金费。成交类（fill/fill_open/
# fill_close）来自 hl_fills，与流水无关，照常显示。
_LEDGER_FLOW_KINDS = frozenset({
    "funding", "deposit", "send_in", "sub_in", "vault_in",
    "withdraw", "send_out", "sub_out", "vault_out", "other",
})


def _ledger_trade_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """只留成交行（Kraken：没有流水端点时的账本口径）。"""
    return [r for r in rows if str(r.get("kind") or "") not in _LEDGER_FLOW_KINDS]


def _all_link(slug: str, token: str) -> str:
    """记录页各块的「全部 ›」入口（feat/list-subpages）：跳到该表的独立子页。

    零 JS 的普通链接；只有「凭据得靠 URL 带」时才拼 k（Cookie/Bearer 会话不拼）。
    """
    return (f"<a class='alllink' href='{_with_k(f'/admin/list/{slug}', token)}' "
            f"title='查看该表全部记录（可筛选、可导出 CSV）'>全部 ›</a>")


def _ledger_row_html(r: Dict[str, Any], bal: Optional[float],
                     with_bal: bool = True) -> str:
    """资金流水一行（主记录页与 /admin/list/ledger 子页共用同一份渲染，口径不二份）。

    ``with_bal=False``：该 venue 没有出入金流水（Kraken）时余额列整列不渲染 ——
    余额是「自 0 起累计全部流水」，缺了流入流出就不是账户余额，留着这一列等于编数。
    """
    amt = _opt_num(r.get("amount_usd"))
    amt_cls = "pos" if (amt or 0) > 0 else ("neg" if (amt or 0) < 0 else "")
    kind = hl_funding.kind_text(r.get("kind"))
    pid = r.get("position_id")
    link = f"#{int(pid)}" if pid is not None else "—"
    # 备注：coin/数量/hash 前 10 位；口径例外如实标注（不许静默）。
    # M3：fee_missing 按成因分两种文案 —— fee_token 非计价币（如 ARB）时
    # _fee_quote 按设计返回 None，不是「老数据」，得说明真相。
    notes: List[str] = []
    if r.get("coin"):
        notes.append(str(r["coin"]))
    if r.get("fee_missing"):
        fee_tok = str(r.get("fee_token") or "").strip().upper()
        if fee_tok and fee_tok not in QUOTE_FEE_TOKENS:
            notes.append(f"费用未折算（非计价币 {_esc(fee_tok)}）")
        else:
            notes.append("老数据缺手续费")
    if pid is None:
        notes.append("无持仓期资金费" if r.get("kind") == "funding" else "未归属")
    ref = str(r.get("ref") or "")
    tail = ref[-14:] if ref.startswith("fund:") else ref[:10]
    # 币名去重（P1 词面修复）：fund 组合键 ref 形如 "t(ms)|BTC|+0.009152"，截尾后
    # 备注会渲染成 "BTC · |BTC|+0.009152" —— 币名已在备注开头，把尾部的 "|币名"
    # 段剥掉，只留数量。hash 类 ref 不含 "|币名|"，原样保留。
    _coin_txt = str(r.get("coin") or "").strip()
    if tail and _coin_txt:
        if tail.startswith(f"|{_coin_txt}|"):
            tail = tail[len(_coin_txt) + 2:]
        elif tail.startswith(f"{_coin_txt}|"):
            tail = tail[len(_coin_txt) + 1:]
        elif f"|{_coin_txt}|" in tail:
            # 截尾落在组合键中段（带了一截时间戳）时同样剥掉前段，只留数量。
            tail = tail.split(f"|{_coin_txt}|", 1)[1]
    if tail and tail != "fund:":
        notes.append(_esc(tail))
    # 金额：|x|<0.01 的非零流水（如 +0.0008 的资金费）用 2 位小数会显示成 ±0.00，
    # 看起来像没发生 —— 这类小额改显 4 位小数（更小的量级自动退到 6 位，见 _signed_small）。
    amt_txt = _signed_small(amt)
    bal_cell = (f"<td class='num'>{_fmt(bal)}</td>" if with_bal else "")
    return (f"<tr><td class='num'>{_ts(r.get('ts'))}</td>"
            f"<td>{_esc(kind)}</td>"
            f"<td class='num {amt_cls}'>{amt_txt}</td>"
            f"{bal_cell}"
            f"<td class='num'>{_esc(link)}</td>"
            f"<td>{' · '.join(notes) or '—'}</td></tr>")


def _merged_funding_row_html(r: Dict[str, Any], bal: Optional[float]) -> str:
    """资金流水「同日合并」行：金额 = 全天合计，余额口径不变（该日最后一条后的累计）。

    逐条明细不在本页展示 —— 「全部 ›」子页（/admin/list/ledger）保留逐条原样。
    """
    amt = _opt_num(r.get("amount_usd"))
    amt_cls = "pos" if (amt or 0) > 0 else ("neg" if (amt or 0) < 0 else "")
    # 与 _ledger_row_html 同一条小额规则（4 位，更小退 6 位）—— 全天合计也可能很小。
    amt_txt = _signed_small(amt)
    note = f"全天 {int(r.get('_cnt') or 0)} 条合并 · 明细见「全部」子页"
    return (f"<tr><td class='num'>{_ts(r.get('ts'))}</td>"
            f"<td>资金费汇总</td>"
            f"<td class='num {amt_cls}'>{amt_txt}</td>"
            f"<td class='num'>{_fmt(bal)}</td>"
            f"<td class='num'>—</td>"
            f"<td>{_esc(note)}</td></tr>")


def _funding_day(ts: Optional[float]) -> str:
    """资金费同日合并的日键：**必须带年份**。

    `%m-%d` 会把 2026-11-07 与 2027-11-07 判成同一天（合并行金额变成两年的合计）——
    账本是无窗口全量读取，跨年后必然踩到（2026-11-08 审核 P3）。"""
    return dt.datetime.fromtimestamp(float(ts), engine.DISPLAY_TZ).strftime("%Y-%m-%d")


def _merge_funding_daily(rows: List[Dict[str, Any]],
                         balances: List[Optional[float]],
                         ) -> List[Tuple[Dict[str, Any], Optional[float]]]:
    """同一天的资金费合并成一行（记录页展示层，治「每小时 1–2 条小额资金费刷屏」）。

    - 仅当该日资金费 ≥2 条才合并（单条原样透传，不为合并而合并）；
    - 合并行放在该日**最后一条**资金费的位置：rows 正序、合并行 ts 取该日最晚一条，
      时间列仍单调不减；非资金费行（成交/出入金）原样透传；
    - 金额 = 该日合计；余额 = 该日最后一条事件后的累计余额（口径与逐条时一致）；
    - 纯展示：DB 原值、Σ全部流水、/admin/list/ledger 子页的逐条明细都不动。
    """
    last_idx: Dict[str, int] = {}
    sums: Dict[str, float] = {}
    cnt: Dict[str, int] = {}
    for i, r in enumerate(rows):
        if r.get("kind") != "funding":
            continue
        ts = _opt_num(r.get("ts"))
        if ts is None:
            continue
        day = _funding_day(ts)
        last_idx[day] = i
        sums[day] = sums.get(day, 0.0) + (_opt_num(r.get("amount_usd")) or 0.0)
        cnt[day] = cnt.get(day, 0) + 1
    out: List[Tuple[Dict[str, Any], Optional[float]]] = []
    for i, (r, bal) in enumerate(zip(rows, balances)):
        if r.get("kind") == "funding":
            ts = _opt_num(r.get("ts"))
            day = (_funding_day(ts) if ts is not None else "")
            if cnt.get(day, 0) < 2:
                out.append((r, bal))
                continue
            if last_idx.get(day) != i:
                continue                      # 同日更晚的那条接管展示
            out.append(({"_merged_day": day, "ts": r.get("ts"),
                         "amount_usd": sums.get(day, 0.0), "_cnt": cnt[day]}, bal))
            continue
        out.append((r, bal))
    return out


def _funds_ledger_html(deps: AdminDeps, n: int) -> str:
    """「资金流水」区块（feat/funds-ledger）：记录页最前面的总资金流水表。

    三源 union 自 v_ledger 视图（不复制数据）；排序**最新在前**（与记录页其它表
    一致），但「事件后余额」必须先对全量正序算 running balance 再切片 ——
    用当前页现算余额会把页首之前的历史漏掉（spec 明令禁止，见 funding.running_balances）。
    行数与底部 10/20/50 选择器联动（同一个 rows cookie，本区块不单设行数入口）。
    """
    try:
        rows = [_rowd(r) for r in (deps.db.hl_ledger_rows() or [])]
        snap = deps.db.hl_latest_snapshot()
        total = _num(deps.db.hl_ledger_sum())
    except Exception as e:                                            # noqa: BLE001
        logger.warning("[admin] 资金流水读取失败：%s", e)
        return ("<h2>资金流水</h2><div class='card'>"
                "<div class='sec'>资金流水</div>"
                f"<div class='hint bad'>读取失败：{_esc(type(e).__name__)}"
                "（v_ledger 视图异常，请查日志）</div></div>")
    # Kraken 期货没有出入金 / 资金费流水端点：这两类行整类不渲染（库里可能还留着
    # 迁移前 HL 的旧行）；余额列与「Σ流水 vs 权益」对账行同样是流水口径 → 一并去掉。
    # 只剩成交行；成交也没有 → 本块整个不渲染（不留一个恒空/误导的卡片）。
    if _flows_unsupported(deps):
        rows = _ledger_trade_rows(rows)
        if not rows:
            return ""
        page = list(rows[-n:] if n else [])
        page.reverse()                  # 最新在前
        rows_html = "".join(_ledger_row_html(r, None, with_bal=False) for r in page)
        return (f"<h2>资金流水</h2>"
                f"<div class='card'><div class='sec'>成交流水（最近 {n} 条 · 最新在前）"
                f"{_all_link('ledger', _token_of(deps))}</div>"
                "<div class='hint'>本交易所只提供成交流水：余额列与其余记账类目没有数据源，"
                "不在面板列出</div>"
                + _table("<th>时间</th><th>类型</th><th class='num'>金额</th>"
                         "<th class='num'>关联单</th><th>备注</th>",
                         rows_html, "暂无成交流水", 5)
                + "<div class='legend'>成交行金额 = 平仓盈亏 − 手续费 · "
                  "关联单 #N = 归集到的仓位</div>"
                "</div>")
    # 对账行：Σ全部流水 vs 最新快照权益，残差如实显示（不凑平）。
    snap_d = dict(snap) if snap is not None else None
    equity = _num(snap_d.get("equity")) if snap_d else 0.0
    residual = equity - total
    # 全量正序 running balance（期初 0），再切「最新 n 条」显示。
    # 同日资金费先合并成一行（展示层）：每小时 1–2 条小额资金费会把成交/出入金
    # 挤出首屏（2026-11-07 用户确认），明细在「全部 ›」子页逐条保留。
    balances = hl_funding.running_balances(rows)
    merged = _merge_funding_daily(rows, balances)
    page = list(merged[-n:] if n else [])
    page.reverse()                      # 最新在前

    rows_html = ""
    for r, bal in page:
        rows_html += (_merged_funding_row_html(r, bal) if "_merged_day" in r
                      else _ledger_row_html(r, bal))

    equity_txt = "暂无快照" if not snap else f"{_fmt(equity)} U"
    head = (f"Σ全部流水 = {_fmt(total)} U ｜ 当前账户权益（最新快照）= {equity_txt} ｜ "
            f"残差 = 权益 − Σ流水 = {_fmt(residual)} U（未实现盈亏 + 口径零头）")
    return (f"<h2>资金流水</h2>"
            f"<div class='card'><div class='sec'>资金流水（最近 {n} 条 · 最新在前）"
            f"{_all_link('ledger', _token_of(deps))}</div>"
            f"<div class='hint'>{_esc(head)}</div>"
            + _table("<th>时间</th><th>类型</th><th class='num'>金额</th>"
                     "<th class='num'>余额</th><th class='num'>关联单</th><th>备注</th>",
                     rows_html, "暂无流水（等首次同步，或执行器未配置 API key）", 6)
            + "<div class='legend'>余额 = 自账户 0 起累计（全量正序累加后再取当前页）· "
              "成交行金额 = 平仓盈亏 − 手续费 · 资金费正 = 收入 · 关联单 #N = 归集到的仓位 · "
              "同日多条资金费合并为一行（金额=全天合计），逐条明细见「全部」子页</div>"
            "</div>")


def render_records(deps: AdminDeps, rows_n: int = DEFAULT_ROWS,
                   signals: Optional[List[Dict[str, Any]]] = None) -> str:
    """记录页六块：资金流水 → 下单记录 → 成交 → 信号 → 提醒日志 → 执行器事件。

    ``signals`` 来自 ``payload["signals"]``（hl/views.status_payload 构造）；缺省
    None 时按空表渲染「暂无信号」（直接调 render_records 的老调用点不会炸）。
    信号块与总览原来是同一份渲染代码 —— 这里直接复用 ``views._signals_html``。

    P4：P3 R6 的页顶锚点导航行与六个区块容器的 ``id='cma-…'`` 整体删除（用户拍板
    「手机上多余」）—— 页面顶部直接是「资金流水」卡，跳转靠滚动，无消费者不留死 id。
    """
    n = normalize_rows(rows_n)
    o: List[str] = []
    # ---- 资金流水（feat/funds-ledger）----
    # 位置铁律：必须在记录页**任何既有区块之前**（本函数原来第一块是 <h2>记录</h2>，
    # 资金流水的 <h2> 排在它前面，测试按 h2 顺序断言位置）。
    o.append(_funds_ledger_html(deps, n))
    o.append("<h2>记录</h2>")
    o.append(f"<div class='hint'>时间均为{engine.TZ_LABEL}；每块最多 {n} 行"
             f"（页脚「每页行数」可切 10/20/50）。</div>")

    # ---- 下单记录 ----
    # 标题不写内部表名（hl_orders）：这是给人看的记录页，表名属于排障细节，
    # 出现在标题里只会让用户以为要去看数据库（审核 C3）。
    o.append(f"<div class='card'><div class='sec'>下单记录（最近 {n} 条）"
             f"{_all_link('orders', _token_of(deps))}</div>")
    rows = ""
    _orders_rows = _rows(deps, "hl_recent_orders", n)
    if _orders_rows and _orders_rows[0].get("_error"):
        rows += f"<tr><td colspan='8' class='bad'>{_esc(_orders_rows[0]['_error'])}</td></tr>"
        _orders_rows = []
    for r in _orders_rows:
        st = str(r.get("status") or "—")
        st_cls = "neg" if st == "failed" else ("warn" if st in ("intent", "sent") else "")
        err = str(r.get("error") or "")[:60]
        rows += (f"<tr><td class='num'>{_ts(r.get('updated_at') or r.get('created_at'))}</td>"
                 f"<td>{_esc(_coin(r.get('coin'), r.get('symbol')))}</td>"
                 f"<td>{_esc(_PURPOSE_TXT.get(str(r.get('purpose')), r.get('purpose') or '—'))}</td>"
                 f"<td><span class='{st_cls}'>{_esc(_ORDER_ST_TXT.get(st, st))}</span></td>"
                 f"<td class='num'>{_fmt(r['filled_sz'] if r.get('filled_sz') is not None else r.get('sz'), 4)}</td>"
                 f"<td class='num'>{_fmt(r['avg_px'] if r.get('avg_px') is not None else r.get('px'))}</td>"
                 f"<td><span class='muted'>{_esc(err or '—')}</span></td></tr>")
    o.append(_table("<th>时间</th><th>标的</th><th>用途</th><th>状态</th>"
                    "<th class='num'>数量</th><th class='num'>均价</th><th>错误</th>",
                    rows, "暂无下单记录", 7))
    o.append("</div>")

    # ---- 成交 ----
    o.append(f"<div class='card'><div class='sec'>成交（最近 {n} 条）"
             f"{_all_link('fills', _token_of(deps))}</div>")
    rows = ""
    for r in _rows(deps, "hl_recent_fills", n):
        cp = _opt_num(r.get("closed_pnl"))
        cp_cls = "pos" if (cp or 0) > 0 else ("neg" if (cp or 0) < 0 else "")
        d = str(r.get("dir") or "")
        bs = _fill_bs(d)
        # 手续费走 views._fee_quoted（fee_quote 优先、NULL 回退 fee）：与总览的
        # 「净手续费」和净利计算同口径，否则同一笔成交在两处显示不同的数字。
        fee_txt = _fmt(_fee_quoted({"fee": r.get("fee"), "fee_quote": r.get("fee_quote")}), 4)
        rows += (f"<tr><td class='num'>{_ts(r.get('ts') or r.get('created_at'))}</td>"
                 f"<td>{_esc(r.get('coin') or _coin('', r.get('symbol')))}</td>"
                 f"<td>{bs}</td>"
                 f"<td class='num'>{_fmt(r.get('sz'), 4)}</td>"
                 f"<td class='num'>{_fmt(r.get('px'))}</td>"
                 f"<td class='num'>{fee_txt}</td>"
                 f"<td class='num {cp_cls}'>{_num_small(cp)}</td>"
                 f"<td>{'是' if r.get('reduce_only') else '—'}</td></tr>")
    o.append(_table("<th>时间</th><th>币种</th><th>买卖</th><th class='num'>数量</th>"
                    "<th class='num'>价格</th><th class='num'>手续费</th>"
                    "<th class='num'>平仓盈亏</th><th>减仓</th>",   # 列名「减仓」= 这笔是不是平仓性质
                    rows, "暂无成交记录", 8))
    o.append("</div>")

    # ---- 信号 ----（2026-10-18 从总览迁入；顺序与总览原顺序一致：成交之后）
    # 用 _signals_html 渲染（自带 <h2>信号</h2> + 表格，与总览那一块逐字相同），
    # 外面只套 card 边框、不再加 sec 标题 —— 否则「信号」会出现两次。
    # 切片用 n：以前总览整表渲染，仓位历史一长页面就无限变长（顺手按每页行数收口）。
    o.append("<div class='card'>" + _record_cards(_signals_html(list(signals or [])[:n]))
             + f"<div class='foot'><span class='muted'>信号 / 仓位历史（含已平仓）：</span>"
               f"{_all_link('positions', _token_of(deps))}</div></div>")

    # ---- 提醒日志 ----
    # P1 降噪：先过滤后取数（铁律 8——标题行数必须等于实际渲染行数）。心跳类占比高，
    # 直接取 n 条再滤会「最近 20 条渲染 3 行」。P2 把池扩到 max(n*6, 2000)：
    # 例行行 24 条/小时滚 120 条只盖约 5 小时，真实事件（decision/告警/下单）几乎
    # 永远在池外、主页恒空态；SQLite 本地读 2000 行开销可忽略。
    _alert_pool = _rows(deps, "recent_alerts", max(n * 6, 2000))
    _alert_raw_n = len(_alert_pool)
    _alert_rows = [r for r in _alert_pool
                   if str(r.get("kind") or "") not in _ALERT_NOISE_KINDS][:n]
    _shown_n = len(_alert_rows)
    _alert_title = (f"提醒日志（最近 {_shown_n} 条）" if _shown_n
                    else "提醒日志")
    o.append(f"<div class='card'><div class='sec'>{_alert_title}"
             f"{_all_link('alerts', _token_of(deps))}</div>")
    # 口径落可见文字：主页滤掉了什么、去哪看全部，必须写出来而不是让人猜少了行。
    # （措辞避开「全部 ›」字面 —— 那是 _all_link 的专属词，测试按出现次数数链接。）
    o.append("<div class='hint'>主页已隐藏心跳类例行行（推送/静默）；"
             "全部记录（含心跳）见「全部」子页。</div>")
    _backfilled = sum(1 for r in _alert_rows
                      if str(r.get("message") or "").startswith(BACKFILL_PREFIX))
    if _backfilled:
        o.append(f"<div class='hint'>2026-10-15 之前执行器推送不落库（当时版本限制），"
                 f"下表含 {_backfilled} 条按执行器事件回填的历史记录，"
                 f"标记为「[回填]」。</div>")
    rows = ""
    for r in _alert_rows:
        ok = bool(r.get("sent_successfully"))
        msg = str(r.get("message") or "")
        _kind = str(r.get("kind") or "—")
        rows += (f"<tr><td class='num'>{_ts(r.get('created_at'))}</td>"
                 f"<td>{_esc(_alert_kind_text(_kind))}</td>"
                 # 标的列与消息正文都走交易所侧显示名（记录页不得出现内部合约名，2026-11-07）；
                 # DB 原值不动，只在渲染层换。
                 f"<td>{_esc(_disp(r.get('symbol')) or _coin('', r.get('symbol')) or '—')}</td>"
                 f"<td><span class='{'muted' if _kind.endswith(_ALERT_SUPPRESSED_SUFFIX) else ('pos' if ok else 'neg')}'>"
                 f"{_esc(_alert_state(_kind, ok))}</span></td>"
                 f"<td>{_msg_cell(_disp_text(msg))}</td></tr>")
    # 空表文案区分「真没有」和「被滤光了」：不让人误以为系统没在跑。
    _alert_empty = ("暂无提醒日志" if _alert_raw_n == 0
                    else "该时间窗内只有心跳类例行记录")
    o.append(_table("<th>时间</th><th>类型</th><th>标的</th><th>状态</th><th>内容</th>",
                    rows, _alert_empty, 5))
    o.append("</div>")

    # ---- 执行器事件 ----
    # P1 降噪：主页隐藏「心跳」与「对账一致」两类例行行（对账异常/升级照常显示）；
    # 子页不过滤。同样是先过滤后取数（铁律 8）。P2 池扩到 max(n*6, 2000)，
    # 与提醒日志同一修法（hl_events 例行行 24 条/小时，120 只盖约 5 小时；
    # 30 天 prune 后量级约 1.7 万行，2000 取的是最近约 3.5 天）。
    _event_pool = _rows(deps, "hl_recent_events", max(n * 6, 2000))
    _event_raw_n = len(_event_pool)
    _event_rows = [r for r in _event_pool
                   if not (str(r.get("kind") or "") == "heartbeat"
                           or (str(r.get("kind") or "") == "reconcile"
                               and str(r.get("message") or "").strip() == _RECONCILE_OK_MSG))][:n]
    _shown_n = len(_event_rows)
    _event_title = (f"执行器事件（最近 {_shown_n} 条）" if _shown_n
                    else "执行器事件")
    o.append(f"<div class='card'><div class='sec'>{_event_title}"
             f"{_all_link('events', _token_of(deps))}</div>")
    o.append("<div class='hint'>主页已隐藏「心跳」与「对账一致」例行行；"
             "异常 / 决策 / 下单照常显示，全部事件见「全部」子页。</div>")
    rows = ""
    urgent = {'error', 'kill', 'dd'}
    if any(r.get('kind') in urgent for r in _event_rows):
        o.append("<div class='hint'>本页异常优先，同类按时间倒序</div>")
        _event_rows.sort(key=lambda row: row.get('kind') not in urgent)
    for r in _event_rows:
        kind = str(r.get("kind") or "—")
        msg = str(r.get("message") or "")
        rows += (f"<tr><td class='num'>{_ts(r.get('created_at'))}</td>"
                 f"<td>{_esc(_EV_TXT.get(kind, kind))}</td>"
                 f"<td>{_esc(_disp(r.get('symbol')) or _coin('', r.get('symbol')) or '—')}</td>"
                 f"<td>{_msg_cell(_disp_text(msg))}</td></tr>")
    # 空表文案区分「真没有」和「被滤光了」。
    _event_empty = ("暂无执行器事件" if _event_raw_n == 0
                    else "该时间窗内只有心跳 / 对账一致例行行")
    o.append(_table("<th>时间</th><th>类型</th><th>标的</th><th>内容</th>",
                    rows, _event_empty, 4))
    o.append("</div>")
    return "".join(o)


def _coin(coin: Any, symbol: Any) -> str:
    """优先显示交易所侧币种名（BTC），否则从内部合约名（XBT_USD / BTC_USDT）截出来。"""
    c = str(coin or "").strip()
    if c:
        return c
    s = str(symbol or "").strip()
    return s.split("_")[0] if s else "—"


# ---------------------------------------------------------------- 列表子页
# 六个独立子页（/admin/list/<slug>）的展示配置：表名、标题、筛选字段。
# 筛选字段的白名单与时间列在 app.db.DB.LIST_SUBPAGES（SQL 只认那边）；
# 这里只管「页面上长什么样」。label_map：值 → 中文（下拉选项按 DB 去重值生成，
# 用映射出文案，映射没有的值如实显示原值 —— 不编词）；"number" = 数字输入框。
_LIST_SUBPAGE_CFG: Dict[str, Dict[str, Any]] = {
    "orders": {"title": "下单记录", "filters": (("coin", "标的", None),
                                                ("purpose", "用途", _PURPOSE_TXT))},
    "fills": {"title": "成交", "filters": (("coin", "币种", None),
                                           ("dir", "买卖", None))},
    "ledger": {"title": "资金流水", "filters": (("kind", "类型", hl_funding.KIND_TXT),
                                                ("coin", "币种", None),
                                                ("position_id", "关联单 #", "number"))},
    "events": {"title": "执行器事件", "filters": (("kind", "类型", _EV_TXT),)},
    "alerts": {"title": "提醒日志", "filters": (("kind", "类型", _ALERT_KIND_TXT),)},
    "positions": {"title": "信号 / 仓位历史", "filters": (("symbol", "标的", _disp),
                                                          ("status", "状态", _ST_TXT))},
}


def _csv_ts(v: Any) -> str:
    """CSV 的时间列：北京时间全格式（页面上是短格式，导出要能当日期用）。"""
    f = _opt_num(v)
    if f is None:
        return ""
    s = f / 1000.0 if f > 1e12 else f
    try:
        return dt.datetime.fromtimestamp(s, engine.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


# CSV 列规格：slug → [(表头, 取值函数)]。值一律导出 DB 原值（枚举不翻中文）——
# 导出是给人做表格/对账用的，原值可筛选、可核对；只有时间列按 spec 翻成北京时间。
def _csv_num(v: Any) -> Any:
    return "" if v is None else v


# CSV 公式注入防护（OWASP CSV Injection 惯例）：电子表格会把以 = + - @ 开头的
# 单元格当公式执行。只对「不是数字的文本」加前缀（数值列/负数原样不动）。
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _csv_safe(v: Any) -> Any:
    s = str(v)
    if s[:1] in _CSV_FORMULA_PREFIXES:
        try:
            float(s)
        except ValueError:
            return "'" + s
    return v


_CSV_COLS: Dict[str, List[Tuple[str, Callable[[Any], Any]]]] = {
    "orders": [("id", lambda r: r.get("id")), ("时间", lambda r: _csv_ts(r.get("created_at"))),
               ("标的", lambda r: r.get("coin") or ""), ("用途", lambda r: r.get("purpose") or ""),
               ("状态", lambda r: r.get("status") or ""), ("数量", lambda r: _csv_num(r.get("sz"))),
               ("价格", lambda r: _csv_num(r.get("px"))),
               ("已成交", lambda r: _csv_num(r.get("filled_sz"))),
               ("成交均价", lambda r: _csv_num(r.get("avg_px"))),
               ("错误", lambda r: r.get("error") or "")],
    "fills": [("id", lambda r: r.get("id")), ("成交时间", lambda r: _csv_ts(r.get("ts"))),
              ("币种", lambda r: r.get("coin") or ""), ("方向", lambda r: r.get("dir") or ""),
              ("数量", lambda r: _csv_num(r.get("sz"))), ("价格", lambda r: _csv_num(r.get("px"))),
              ("手续费U", lambda r: _csv_num(_fee_quoted(r))),
              ("平仓盈亏U", lambda r: _csv_num(r.get("closed_pnl"))),
              ("减仓", lambda r: 1 if r.get("reduce_only") else 0)],
    "ledger": [("时间", lambda r: _csv_ts(r.get("ts"))), ("类型", lambda r: r.get("kind") or ""),
               ("币种", lambda r: r.get("coin") or ""), ("金额U", lambda r: _csv_num(r.get("amount_usd"))),
               ("余额U", lambda r: _csv_num(r.get("_bal"))),
               ("关联单", lambda r: _csv_num(r.get("position_id"))),
               ("来源", lambda r: r.get("src") or ""), ("引用", lambda r: r.get("ref") or "")],
    "events": [("id", lambda r: r.get("id")), ("时间", lambda r: _csv_ts(r.get("created_at"))),
               ("类型", lambda r: r.get("kind") or ""), ("标的", lambda r: r.get("symbol") or ""),
               ("内容", lambda r: r.get("message") or "")],
    "alerts": [("id", lambda r: r.get("id")), ("时间", lambda r: _csv_ts(r.get("created_at"))),
               ("类型", lambda r: r.get("kind") or ""), ("标的", lambda r: r.get("symbol") or ""),
               ("送达", lambda r: 1 if r.get("sent_successfully") else 0),
               ("内容", lambda r: r.get("message") or "")],
    "positions": [("id", lambda r: r.get("id")), ("标的", lambda r: r.get("symbol") or ""),
                  ("状态", lambda r: r.get("status") or ""),
                  ("方向", lambda r: "多" if int(_num(r.get("side"), 1)) >= 0 else "空"),
                  ("入场", lambda r: _csv_num(posfields.entry_px(r))),
                  ("止损", lambda r: _csv_num(posfields.stop_px(r))),
                  ("数量", lambda r: _csv_num(posfields.qty(r))),
                  ("信号bar", lambda r: _csv_ts(r.get("signal_bar_ms")))],
}


def _date_bounds(date_from: str, date_to: str, unit: str) -> Tuple[Optional[float], Optional[float]]:
    """「YYYY-MM-DD」→ 时间列同单位的 epoch 边界（北京时间口径，含端点）。

    from = 当天 00:00:00.000，to = 当天 23:59:59.999（含当天的最后一秒）。
    手敲的坏日期按「无该边界」处理（fail-soft）：老书签带着垃圾参数不该 500，
    也不该悄悄把整表都放进来之外的语义 —— 只是这条边界不生效。
    """
    tz = engine.DISPLAY_TZ
    out: List[Optional[float]] = []
    for raw, end in ((date_from, False), (date_to, True)):
        if not str(raw or "").strip():
            out.append(None)
            continue
        try:
            d = dt.datetime.strptime(str(raw).strip(), "%Y-%m-%d").date()
        except ValueError:
            out.append(None)
            continue
        if end:
            t = dt.datetime(d.year, d.month, d.day, 23, 59, 59, 999000, tzinfo=tz).timestamp()
        else:
            t = dt.datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()
        out.append(t * 1000.0 if unit == "ms" else t)
    return out[0], out[1]


def _subpage_parse(deps: AdminDeps, slug: str, params: Any) -> Dict[str, Any]:
    """把查询参数解析成子页取数输入（字段白名单外的键一律忽略）。

    返回 {filters(db用), raw(回显/拼链接用), tf/tt(时间列单位边界), qs(翻页/导出链接携带的筛选串)}。
    """
    spec = DB.LIST_SUBPAGES[slug]
    cfg = _LIST_SUBPAGE_CFG[slug]
    raw: Dict[str, str] = {}
    filters: Dict[str, Any] = {}
    for key, _label, kind in cfg["filters"]:
        v = str(params.get(key, "") or "").strip()
        if not v:
            continue
        raw[key] = v
        if kind == "number":
            # 关联单 # 是整数：敲坏的非数字按「没筛」处理（与坏日期同一口径）
            try:
                filters[key] = int(v)
            except ValueError:
                raw.pop(key)
        elif callable(kind):
            # 展示名 ↔ 内部键（2026-11-07）：下拉 option 的 value 用交易所显示名
            # （页面 HTML 不得出现内部合约名），取数前映射回内部键；
            # 旧链接 / 手输内部键也照认（映射不到就原样透传，行为同以前），
            # 且回显统一改写成显示名，下拉的选中态才对得上。
            rev: Dict[str, str] = {}
            fwd: Dict[str, str] = {}
            try:
                for o in (deps.db.list_subpage_options(slug, key) or []):
                    d = str(kind(o))
                    rev.setdefault(d, str(o))
                    fwd.setdefault(str(o), d)
            except Exception:                                         # noqa: BLE001
                rev, fwd = {}, {}
            filters[key] = rev.get(v, v)
            raw[key] = fwd.get(filters[key], v)
        else:
            filters[key] = v
    tf, tt = _date_bounds(params.get("df", ""), params.get("dt", ""), spec["time_unit"])
    if tf is not None:
        raw["df"] = str(params.get("df", "")).strip()
    if tt is not None:
        raw["dt"] = str(params.get("dt", "")).strip()
    qs = "&".join(f"{k}={quote(v, safe='')}" for k, v in raw.items())
    return {"filters": filters, "raw": raw, "tf": tf, "tt": tt, "qs": qs}


def _subpage_url(slug: str, k: str, qs: str, cursor: str = "") -> str:
    """拼子页链接：k（只在需要时）+ 筛选串（翻页链接必须把筛选条件原样带上，spec 定案 3）。"""
    parts = [p for p in (qs, cursor) if p]
    url = f"/admin/list/{slug}"
    if parts:
        url += "?" + "&".join(parts)
    return _with_k(url, k)


def _subpage_rows_html(slug: str, rows: List[Dict[str, Any]],
                       balances: Optional[List[float]] = None,
                       with_bal: bool = True) -> str:
    """子页表体：行渲染与主记录页同口径（资金流水直接复用 _ledger_row_html）。"""
    out = ""
    if slug == "ledger":
        for r, bal in zip(rows, balances or []):
            out += _ledger_row_html(r, bal, with_bal=with_bal)
        return out
    if slug == "orders":
        for r in rows:
            st = str(r.get("status") or "—")
            st_cls = "neg" if st == "failed" else ("warn" if st in ("intent", "sent") else "")
            err = str(r.get("error") or "")[:60]
            out += (f"<tr><td class='num'>{_ts(r.get('updated_at') or r.get('created_at'))}</td>"
                    f"<td>{_esc(_coin(r.get('coin'), r.get('symbol')))}</td>"
                    f"<td>{_esc(_PURPOSE_TXT.get(str(r.get('purpose')), r.get('purpose') or '—'))}</td>"
                    f"<td><span class='{st_cls}'>{_esc(_ORDER_ST_TXT.get(st, st))}</span></td>"
                    f"<td class='num'>{_fmt(r['filled_sz'] if r.get('filled_sz') is not None else r.get('sz'), 4)}</td>"
                    f"<td class='num'>{_fmt(r['avg_px'] if r.get('avg_px') is not None else r.get('px'))}</td>"
                    f"<td><span class='muted'>{_esc(err or '—')}</span></td></tr>")
        return out
    if slug == "fills":
        for r in rows:
            cp = _opt_num(r.get("closed_pnl"))
            cp_cls = "pos" if (cp or 0) > 0 else ("neg" if (cp or 0) < 0 else "")
            bs = _fill_bs(r.get("dir"))
            fee_txt = _fmt(_fee_quoted({"fee": r.get("fee"), "fee_quote": r.get("fee_quote")}), 4)
            out += (f"<tr><td class='num'>{_ts(r.get('ts') or r.get('created_at'))}</td>"
                    f"<td>{_esc(r.get('coin') or _coin('', r.get('symbol')))}</td>"
                    f"<td>{bs}</td>"
                    f"<td class='num'>{_fmt(r.get('sz'), 4)}</td>"
                    f"<td class='num'>{_fmt(r.get('px'))}</td>"
                    f"<td class='num'>{fee_txt}</td>"
                    f"<td class='num {cp_cls}'>{_num_small(cp)}</td>"
                    f"<td>{'是' if r.get('reduce_only') else '—'}</td></tr>")
        return out
    if slug == "alerts":
        for r in rows:
            ok = bool(r.get("sent_successfully"))
            _kind = str(r.get("kind") or "—")
            out += (f"<tr><td class='num'>{_ts(r.get('created_at'))}</td>"
                    f"<td>{_esc(_alert_kind_text(_kind))}</td>"
                    f"<td>{_esc(_disp(r.get('symbol')) or _coin('', r.get('symbol')) or '—')}</td>"
                    f"<td><span class='{'muted' if _kind.endswith(_ALERT_SUPPRESSED_SUFFIX) else ('pos' if ok else 'neg')}'>"
                    f"{_esc(_alert_state(_kind, ok))}</span></td>"
                    f"<td>{_msg_cell(_disp_text(str(r.get('message') or '')))}</td></tr>")
        return out
    if slug == "events":
        for r in rows:
            kind = str(r.get("kind") or "—")
            out += (f"<tr><td class='num'>{_ts(r.get('created_at'))}</td>"
                    f"<td>{_esc(_EV_TXT.get(kind, kind))}</td>"
                    f"<td>{_esc(_disp(r.get('symbol')) or _coin('', r.get('symbol')) or '—')}</td>"
                    f"<td>{_msg_cell(_disp_text(str(r.get('message') or '')))}</td></tr>")
        return out
    if slug == "positions":
        for r in rows:
            st = str(r.get("status") or "—")
            st_cls = "pos" if st == "open" else ("warn" if st == "pending" else "")
            try:
                side_i = int(r.get("side"))
            except (TypeError, ValueError):
                side_i = 1
            out += (f"<tr><td>{_esc(_disp(r.get('symbol')) or _coin('', r.get('symbol')) or '—')}</td>"
                    f"<td><span class='{st_cls}'>{_esc(_ST_TXT.get(st, st))}</span></td>"
                    f"<td>{'多' if side_i >= 0 else '空'}</td>"
                    f"<td class='num'>{_fmt(posfields.entry_px(r))}</td>"
                    f"<td class='num'>{_fmt(posfields.stop_px(r))}</td>"
                    f"<td class='num'>{_fmt_sz(posfields.qty(r))}</td>"
                    f"<td class='num'>{_ts(r.get('signal_bar_ms'))}</td></tr>")
        return out
    return ""


_SUBPAGE_HEADS: Dict[str, str] = {
    "orders": "<th>时间</th><th>标的</th><th>用途</th><th>状态</th>"
              "<th class='num'>数量</th><th class='num'>均价</th><th>错误</th>",
    "fills": "<th>时间</th><th>币种</th><th>买卖</th><th class='num'>数量</th>"
             "<th class='num'>价格</th><th class='num'>手续费</th>"
             "<th class='num'>平仓盈亏</th><th>减仓</th>",
    "ledger": "<th>时间</th><th>类型</th><th class='num'>金额</th>"
              "<th class='num'>余额</th><th class='num'>关联单</th><th>备注</th>",
    "events": "<th>时间</th><th>类型</th><th>标的</th><th>内容</th>",
    "alerts": "<th>时间</th><th>类型</th><th>标的</th><th>状态</th><th>内容</th>",
    "positions": "<th>标的</th><th>状态</th><th>方向</th><th class='num'>入场</th>"
                 "<th class='num'>止损</th><th class='num'>数量</th><th>信号 bar</th>",
}

_SUBPAGE_EMPTIES: Dict[str, str] = {
    "orders": "暂无下单记录", "fills": "暂无成交记录", "ledger": "暂无流水",
    "events": "暂无执行器事件", "alerts": "暂无提醒日志", "positions": "暂无信号",
}

# 无出入金流水端点的 venue（Kraken）：账本页只剩成交，余额列整列不渲染。
_LEDGER_HEAD_NO_BAL = ("<th>时间</th><th>类型</th><th class='num'>金额</th>"
                       "<th class='num'>关联单</th><th>备注</th>")


def _ledger_cursor(r: Dict[str, Any]) -> str:
    """资金流水的游标：排序键 (ts, ref) 序列化成「ts|ref」。

    不用 OFFSET（会漂移）也不能用行号（新流水追加在正序尾部会把老页行号顶走）；
    (ts, ref) 是 hl_ledger_rows 的排序键本身，新流水只会出现在键更大的一侧，
    老页永远稳定。ref 不含「|」（flow:N / fill:N / fund:…）。
    """
    return f"{_opt_num(r.get('ts')) or 0.0}|{r.get('ref') or ''}"


def render_list_subpage(deps: AdminDeps, slug: str, rows_n: int, params: Any) -> str:
    """列表子页正文：游标分页 + 筛选器 + CSV 导出入口（零 JS，纯 GET 链接/表单）。"""
    cfg = _LIST_SUBPAGE_CFG[slug]
    n = normalize_rows(rows_n)
    parsed = _subpage_parse(deps, slug, params)
    f, tf, tt, qs = parsed["filters"], parsed["tf"], parsed["tt"], parsed["qs"]
    token = _token_of(deps)
    before_s = str(params.get("before", "") or "").strip()
    after_s = str(params.get("after", "") or "").strip()

    head_html = (f"<h2>{_esc(cfg['title'])}</h2>"
                 f"<div class='hint'><a href='{_with_k('/admin?tab=records', token)}'>"
                 "‹ 返回记录页</a></div>")

    # ---- 取数（fail-soft：DB 层坏掉时显示错误行，页面不 500） ----
    err_html = ""
    # Kraken 期货没有出入金 / 资金费流水端点 → 子页也只列成交（与主记录页同一口径）。
    no_flows = _flows_unsupported(deps) and slug == "ledger"
    try:
        if slug == "ledger":
            all_rows = [_rowd(r) for r in
                        (deps.db.list_subpage_rows("ledger", filters=f, time_from=tf, time_to=tt)
                         or [])]
            if no_flows:
                all_rows = _ledger_trade_rows(all_rows)
            # 余额列：全量正序预计算后再切片（复用 PR #53 口径，页间连续）。
            balances = hl_funding.running_balances(all_rows)
            z = len(all_rows)
        else:
            before_i = int(before_s) if before_s.isdigit() else None
            after_i = int(after_s) if after_s.isdigit() else None
            page_rows = [_rowd(r) for r in
                         (deps.db.list_subpage_rows(slug, limit=n, before=before_i,
                                                    after=after_i, filters=f,
                                                    time_from=tf, time_to=tt) or [])]
            z = int(deps.db.list_subpage_count(slug, filters=f, time_from=tf, time_to=tt))
    except Exception as e:                                            # noqa: BLE001
        logger.warning("[admin] 列表子页 %s 读取失败：%s", slug, e)
        err_html = (f"<div class='card'><div class='hint bad'>读取失败："
                    f"{_esc(type(e).__name__)}（请查日志）</div></div>")
        page_rows, all_rows, balances = [], [], []

    nav_links: List[str] = []
    # 翻页链接要带上当前每页行数（显式 n= 优先于 cookie，与主记录页同口径）：
    # 否则带着 ?n=10 进来的人点「下一页」会掉回 cookie 的默认行数。
    nav_qs = (qs + "&" if qs else "") + f"n={n}"
    x = y = 0
    if err_html:
        count_txt = ""
    elif slug == "ledger":
        keys = [(_opt_num(r.get("ts")) or 0.0, str(r.get("ref") or "")) for r in all_rows]
        if before_s or after_s:
            bound: Optional[Tuple[float, str]] = None
            try:
                b_ts, b_ref = (before_s or after_s).split("|", 1)
                bound = (float(b_ts), b_ref)
            except (TypeError, ValueError):
                bound = None
            if bound is None:                       # 坏游标 → 回到最新一页（fail-soft）
                sel = list(range(max(0, z - n), z))
            elif before_s:
                sel = [i for i, kk in enumerate(keys) if kk < bound][-n:] if n else []
            else:
                sel = [i for i, kk in enumerate(keys) if kk > bound][:n] if n else []
        else:
            sel = list(range(max(0, z - n), z))
        disp = [(all_rows[i], balances[i]) for i in sel]
        disp.reverse()                              # 最新在前（与主记录页同序）
        x = (z - sel[-1]) if sel else 0             # 最新序号 = 共 Z − 正序下标（1 基）
        y = (z - sel[0]) if sel else 0
        if sel and (z - sel[0]) > 1:                # 还有更新的 → 上一页
            cur_q = quote(_ledger_cursor(all_rows[sel[-1]]), safe="")
            nav_links.append(f"<a class='btn gray' "
                             f"href='{_subpage_url(slug, token, nav_qs, 'after=' + cur_q)}'>"
                             "‹ 上一页（更新）</a>")
        if sel and sel[0] > 0:                      # 还有更旧的 → 下一页
            cur_q = quote(_ledger_cursor(all_rows[sel[0]]), safe="")
            nav_links.append(f"<a class='btn' "
                             f"href='{_subpage_url(slug, token, nav_qs, 'before=' + cur_q)}'>"
                             "下一页（更旧）›</a>")
        page_rows = [r for r, _b in disp]
        rows_html = _subpage_rows_html(slug, [r for r, _b in disp], [b for _r, b in disp],
                                       with_bal=not no_flows)
    else:
        rows_html = _subpage_rows_html(slug, page_rows)
        if page_rows:
            # 序号 = 同筛选下 count(id >= 该行 id)：页眉数字与行内容同源，不靠数行数。
            x = int(deps.db.list_subpage_count(slug, filters=f, time_from=tf, time_to=tt,
                                               id_gte=page_rows[0].get("id")))
            y = int(deps.db.list_subpage_count(slug, filters=f, time_from=tf, time_to=tt,
                                               id_gte=page_rows[-1].get("id")))
            if y < z:
                older_id = page_rows[-1].get("id")
                nav_links.append(f"<a class='btn' href='{_subpage_url(slug, token, nav_qs, f'before={older_id}')}'>"
                                 "下一页（更旧）›</a>")
            if x > 1:
                newer_id = page_rows[0].get("id")
                nav_links.append(f"<a class='btn gray' href='{_subpage_url(slug, token, nav_qs, f'after={newer_id}')}'>"
                                 "‹ 上一页（更新）</a>")
    if (before_s or after_s) and not err_html:
        nav_links.append(f"<a class='btn gray' href='{_subpage_url(slug, token, nav_qs)}'>回到最新</a>")
    count_txt = (f"第 {x}–{y} 条 / 共 {z} 条（每页 {n} 行）"
                 if not err_html and (z or not (before_s or after_s)) else "")

    # ---- 筛选器（GET 表单，零 JS：提交即重载） ----
    # 隐藏 n 与翻页链接口径一致：提交筛选不掉回 cookie 行数。
    form: List[str] = [f"<form method='get' action='/admin/list/{slug}' class='inline'>"
                       f"{_hidden_k(token)}"
                       f"<input type='hidden' name='n' value='{int(n)}'>"]
    for key, label, kind in cfg["filters"]:
        cur = parsed["raw"].get(key, "")
        if kind == "number":
            form.append(f"<label class='chk'>{_esc(label)} "
                        f"<input type='text' inputmode='numeric' name='{_esc(key)}' "
                        f"value='{_esc(cur)}' placeholder='全部' style='width:88px'></label>")
            continue
        try:
            opts = list(deps.db.list_subpage_options(slug, key) or [])
        except Exception:                                             # noqa: BLE001
            opts = []
        if no_flows and key == "kind":
            # 无流水端点时不给「入金 / 出金 / 资金费」这些筛选项 —— 选中只会得到空表。
            opts = [o for o in opts if str(o) not in _LEDGER_FLOW_KINDS]

        def _opt_pair(v: str) -> Tuple[str, str]:
            """(option value, 显示文案)。callable kind（symbol 展示名映射）：
            value 与文案都用显示名 —— 页面 HTML 不出现内部合约名，取数侧再映射回去。"""
            if callable(kind):
                d = str(kind(v))
                return d, d
            return v, (kind.get(v, v) if isinstance(kind, dict) else v)

        # 当前筛选值不在去重列表（如刚删的行）也要回显；callable kind 时按显示名比。
        if cur and cur not in [_opt_pair(o)[0] for o in opts]:
            opts.append(cur)
        items = "".join(
            f"<option value='{_esc(val)}'{' selected' if val == cur else ''}>"
            f"{_esc(lbl)}</option>"
            for v in opts for val, lbl in (_opt_pair(v),))
        form.append(f"<label class='chk'>{_esc(label)} <select name='{_esc(key)}'>"
                    f"<option value=''>全部</option>{items}</select></label>")
    form.append(f"<label class='chk'>从 <input type='date' name='df' value='{_esc(parsed['raw'].get('df', ''))}'></label>")
    form.append(f"<label class='chk'>到 <input type='date' name='dt' value='{_esc(parsed['raw'].get('dt', ''))}'></label>")
    form.append("<button type='submit'>筛选</button></form>"
                f"<a class='btn gray' href='{_subpage_url(slug, token, '')}'>重置</a>")

    # ---- 每页行数切换（同一个 cma_rows cookie；切完回本子页并带原筛选参数） ----
    back = quote(f"/admin/list/{slug}" + (f"?{qs}" if qs else ""), safe="")
    row_links = " ".join(
        f"<a class='{'btn' if m == n else 'btn gray'}' "
        f"href='{_with_k(f'/admin/list/rows?n={m}&back={back}', token)}'>{m}</a>"
        for m in ROW_CHOICES)

    # ---- 导出 CSV（同筛选条件下全量流式，不分页） ----
    export_qs = ("&" + qs) if qs else ""
    export_link = (f"<a class='btn' href='{_with_k(f'/admin/export?table={slug}', token)}"
                   f"{export_qs}'>导出 CSV</a>")

    # 资金流水筛选态的余额口径必须写在**可见文字**里（spec 定案 5）：筛选后的余额
    # 是「期初 0 + 筛选后全集」累计，不是账户余额，不注明会被误读。
    ledger_note = ""
    if slug == "ledger":
        if no_flows:
            ledger_note = ("<div class='hint'>本交易所只提供成交流水：本页只列成交，"
                           "余额列与其余记账类目没有数据源（已移除）。</div>")
        elif parsed["filters"] or tf is not None or tt is not None:
            ledger_note = ("<div class='hint'>⚠️ 已筛选：<b>余额按当前筛选范围累计</b>"
                           "（期初 0 起算），不是账户余额；清空筛选后恢复全量口径。</div>")

    thead = _LEDGER_HEAD_NO_BAL if no_flows else _SUBPAGE_HEADS[slug]
    body = (head_html
            + f"<div class='card'><div class='sec'>"
              f"{_esc(cfg['title'])}（{_esc(count_txt)}）{export_link}</div>"
            + ledger_note
            + "<div class='foot'>" + "".join(form) + "</div>"
            + _table(thead, rows_html, _SUBPAGE_EMPTIES[slug], thead.count("<th>"))
            + (f"<div class='foot'>{(' '.join(nav_links))}</div>" if nav_links else "")
            + f"<div class='foot'><span class='muted'>每页行数：</span>{row_links}</div>"
            + "</div>")
    if slug == "ledger" and not no_flows:
        body += ("<div class='legend'>余额 = 自期初 0 起累计（全量正序累加后再切当前页）· "
                 "成交行金额 = 平仓盈亏 − 手续费 · 资金费正 = 收入</div>")
    elif slug == "ledger":
        body += ("<div class='legend'>成交行金额 = 平仓盈亏 − 手续费 · "
                 "关联单 #N = 归集到的仓位</div>")
    return body


def _subpage_page(token: str, slug: str, body_html: str, theme: str = DEFAULT_THEME,
                  rows_n: int = DEFAULT_ROWS) -> HTMLResponse:
    """子页外壳：与主面板同一套 head/CSS（不引新依赖），记录 Tab 高亮。"""
    label = _LIST_SUBPAGE_CFG[slug]["title"]
    attr = theme_attr(theme)
    attr_html = f" data-theme='{attr}'" if attr else ""
    from app.hl.views import THEME_CSS
    return HTMLResponse(
        f"<!doctype html><html lang='zh-CN'{attr_html}><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"{ICON_LINKS}"
        f"<title>{PRODUCT_NAME} · {label}</title>{THEME_CSS}{DASH_CSS}{ADMIN_CSS}</head>"
        f"<body><div class='wrap'>{H1_BLOCK}"
        f"{_tabs_html('records', token)}{body_html}"
        f"{theme_switch_html('records', theme, token)}"
        f"{rows_switch_html('records', rows_n, token)}"
        "<div class='foot'><span class='muted'>手机可用 · 无外部资源 · "
        "设置页可修改实盘控制项</span></div></div></body></html>")


def _csv_stream(deps: AdminDeps, slug: str, f: Dict[str, Any],
                tf: Optional[float], tt: Optional[float]):
    """CSV 生成器：同筛选条件**全量**流式写出（不分页；id 游标分批取防大表撑内存）。

    UTF-8 带 BOM（Excel 打开中文不乱码）；首行表头；时间列北京时间全格式。
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([h for h, _fn in _CSV_COLS[slug]])
    yield "\ufeff" + buf.getvalue()
    if slug == "ledger":
        rows = [_rowd(r) for r in
                (deps.db.list_subpage_rows("ledger", filters=f, time_from=tf, time_to=tt)
                 or [])]
        no_flows = _flows_unsupported(deps)
        if no_flows:
            # 与页面同一口径：Kraken 只导成交行，余额列（全量流水累计）不适用 → 留空。
            rows = _ledger_trade_rows(rows)
        # 余额列口径与子页/主记录页一致：全量正序预计算（复用 PR #53 实现）
        for r, bal in zip(rows, hl_funding.running_balances(rows)):
            r["_bal"] = None if no_flows else bal
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerow(
                [str(_csv_safe(fn(r))) for _h, fn in _CSV_COLS[slug]])
            yield buf.getvalue()
        return
    last_id: Optional[int] = None
    while True:
        rows = list(deps.db.list_subpage_rows(slug, limit=500, before=last_id,
                                              filters=f, time_from=tf, time_to=tt) or [])
        if not rows:
            return
        for r in rows:
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerow(
                [str(_csv_safe(fn(_rowd(r)))) for _h, fn in _CSV_COLS[slug]])
            yield buf.getvalue()
        last_id = _rowd(rows[-1]).get("id")        # DESC 序的最后一行 = 本批最小 id
        if len(rows) < 500:
            return


# ---------------------------------------------------------------- 页面骨架
# 2026-10-30 面板精简：随表单页删除，.field/.src/.rad/details.sw-help/details.lowfreq/
# .banner.warn 这些只服务于表单字段与折叠说明的 CSS 已一并删掉（不留死样式）。
ADMIN_CSS = """<style>
.tabs{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0 14px}
.tabs a{font-size:13px;padding:7px 13px;border-radius:8px;background:var(--card);
        border:1px solid var(--line);color:var(--link);text-decoration:none;white-space:nowrap}
.tabs a.on{background:var(--btn);border-color:var(--btn);color:#fff;font-weight:600}
table{font-size:13px}
th,td{padding:6px 8px}
.alllink{float:right;font-size:12px;font-weight:400;color:var(--link)}
.hint{width:100%;font-size:12.5px;color:var(--muted);margin:2px 0 6px;line-height:1.5}
.hint.big{font-size:13px;color:var(--fg)}
.chk{display:flex;align-items:center;gap:8px;font-size:13px;margin:7px 0}
.chk input{width:17px;height:17px;accent-color:var(--btn)}
.banner.ok{border-color:var(--okb-line);background:var(--okb-bg);color:var(--okb-fg)}
.card.danger{border:2px solid var(--neg)}
button{display:inline-block;background:var(--btn);color:#fff;border:0;border-radius:6px;
       padding:9px 15px;font-size:13.5px;cursor:pointer;margin:6px 8px 0 0}
button.gray{background:var(--btn-gray)}button.red{background:var(--neg)}
@media (max-width:640px){body{padding:9px;font-size:13px}h1{font-size:17px}
   .badge{padding:5px 9px;font-size:11.5px}h2{font-size:13px}
   .grid{grid-template-columns:1fr}table{font-size:13px}th,td{padding:5px 7px}}
summary{touch-action:manipulation}.danger summary{padding:12px 0;font-weight:600}
.card.danger{border:1px solid var(--line)}.danger button{min-height:44px}
.history .msgdetails,.history .fullmsg,.history td[data-label="内容"]{white-space:normal;overflow-wrap:anywhere;max-width:45ch}
.history .fullmsg{white-space:pre-wrap}.history summary{white-space:normal}
@media(max-width:640px){
 .tabs a{flex:1;text-align:center;padding:10px 4px}.bar-secondary{font-size:12px}
 .history::after{display:none}.history .tablewrap{border:0}
 .history table,.history tbody{display:block;width:100%;min-width:0}
 .history thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
 .history tbody tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px 12px;padding:10px 0;border-top:1px solid var(--line)}
 .history tbody tr td{display:block;min-width:0;max-width:none;text-align:left;padding:0;border:0;white-space:normal;overflow-wrap:anywhere}
 .history td::before{content:attr(data-label);color:var(--muted);font-size:11px;margin-right:6px}
 .history td:is([colspan],[data-label="错误"],[data-label="内容"],[data-label="备注"]){grid-column:1/-1}
 .history td[data-label="内容"]::before{display:none}.history summary{padding:5px 0}
 .history .msgdetails,.history .fullmsg{max-width:100%;min-width:0;overflow-wrap:anywhere;white-space:pre-wrap}
}
</style>"""


def _age_txt(f: float) -> str:
    """「X 秒/分钟/小时前」的唯一格式化入口（数据徽章与延迟徽章的标题共用，避免两种写法）。"""
    if f < 60:
        return f"{int(f)} 秒前"
    if f < 3600:
        return f"{int(f // 60)} 分钟前"
    return f"{f / 3600:.1f} 小时前"


def _panel_age_badge(age: Any) -> str:
    """数据新鲜度徽章（阶段 B）：读数是快照时标出「多旧」；实时读取时返回空串。

    只有「读数来自调度器快照」才会传 age 进来 —— 实时读取（PanelInfo/直连）没有 age_s。
    超过 10 分钟转琥珀：monitor 每 5 分钟一轮，两轮没刷新就说明调度器出问题了。
    """
    f = _opt_num(age)
    if f is None or f < 0:
        return ""
    return _badge("muted" if f < 600 else "warn", "数据", _age_txt(f),
                  "面板读数是调度器最近一轮的读数（每 5 分钟刷新一次），不是此刻的实时值；"
                  "下单/对账/熔断走的始终是实时读数", "badge-small")


def _status_strip(p: dict) -> str:
    """顶部常显状态条（P0-2 分层）：第一层 3 个核心结论，第二层辅助读数。

    第一层：模式 / 系统健康（熔断+对账+卡单 已合并成一句）/ 持仓。
    第二层（字号更小）：Kraken 延迟 / API 有效期 / 数据新鲜度 / 更新时间。

    合并的理由：熔断、对账、卡单回答的是同一个问题（系统现在能不能放心跑），
    平铺三枚圆点只是刷屏；正常态合成一枚绿点「系统 正常」（细节在 title），
    异常时把出问题的那一项写进值里。持仓是「手里有没有东西」，属核心结论。
    两层都是 width:100% 的 flex 容器，靠父 .bar 的 flex-wrap 各占一行（纯 CSS，零 JS）。
    """
    mode = str(p.get("mode") or "off")
    if mode not in _MODE_TXT:
        mode = "off"
    kill = bool(p.get("kill"))
    system = p.get("system") or {}
    net = p.get("network") or {}
    # 读数来自调度器快照时，本次渲染**没有访问交易所** ⇒ 渲染时测到的耗时（毫秒级的 SQLite 读）
    # 绝不能当成网络延迟显示（曾显示成「1 ms」）。快照里带了调度器那一轮实测的耗时就用它，
    # 老快照（没有 `panel_net`）则显「—」。
    from_snapshot = _opt_num(p.get("panel_age_s")) is not None
    lat_from_snapshot = bool(net.get("latency_from_snapshot"))
    lat = _opt_num(net.get("latency_ms")) if (not from_snapshot or lat_from_snapshot) else None
    if lat is not None and lat_from_snapshot:
        age_txt = _opt_num(net.get("latency_age_s"))
        lat_title = ("调度器上一轮" + (f"（{_age_txt(age_txt)}）" if age_txt is not None else "")
                     + "读 Kraken 的耗时；本次渲染没有访问交易所，也不是你到面板的延迟")
    elif from_snapshot:
        lat_title = "读数是调度器快照，本次渲染没有访问交易所 —— 所以这里不显示网络延迟"
    else:
        lat_title = "服务器请求 Kraken 的耗时，与你到面板的延迟无关"
    kill_reason = str(p.get("kill_reason") or "").strip()
    # 第一层：3 个核心结论（模式 / 系统健康 / 持仓），与 /hl 状态条同一套徽章函数。
    primary = [
        _badge(_MODE_CLS[mode], "模式", _MODE_TXT[mode], "", "badge-status"),
        _health_badge_html(system, kill, kill_reason),
        _positions_badge_html(p.get("positions"), p.get("mr"),
                              reachable=bool(net.get("reachable", True))),
    ]
    # 第二层：辅助读数，字号更小（badge-small）—— 出问题要看得到，但不是第一眼。
    secondary = [
        _badge("pos" if lat is not None else "muted", "Kraken 延迟",
               f"{lat:.0f} ms" if lat is not None else "—", lat_title, "badge-small"),
        # API 有效期徽章（P3 R3）：唯一常驻出处，≤14 天琥珀、≤7 天红、已清仓红。
        _agent_badge_html(p.get("agent"), "badge-small"),
        # 数据新鲜度（阶段 B）：读数来自调度器快照时标出「几秒/几分钟前」，
        # 实时读取时不渲染（避免正常态多一个恒为「0 秒」的噪音徽章）。
        _panel_age_badge(p.get("panel_age_s")),
        _badge("muted", "更新（北京）", _ts(p.get("ts")), "", "badge-small"),
    ]
    agent = p.get('agent') or {}
    healthy = (net.get('reachable') and agent.get('verified') is True
               and agent.get('configured') and agent.get('last_read_ok') is not False
               and not kill and not system.get('mismatch'))
    details = ('<details><summary>系统详情</summary>' + ''.join(secondary[:2]) + '</details>'
               if healthy else ''.join(secondary[:2]))
    return ("<div class='bar'>"
            + "<span class='bar-primary'>" + "".join(primary) + "</span>"
            + "<div class='bar-secondary'>" + ''.join(secondary[2:]) + details + "</div>"
            + "</div>")


def _tabs_html(tab: str, k: str) -> str:
    out = ["<div class='tabs'>"]
    for key, label in TABS:
        cls = "on" if key == tab else ""
        out.append(f"<a class='{cls}' href='{_with_k(f'/admin?tab={key}', k)}'>{label}</a>")
    out.append("</div>")
    return "".join(out)


def _overview_body(deps: AdminDeps, payload: dict, cfg: Any = None) -> str:
    """总览：完全复用 hl/views._render_body（仓位表/盈亏曲线/挂单/事件一块都不重写）。

    _render_body 自带 <h1> 和它自己的状态条，而本面板顶部已有标题 + 状态条，
    所以把这两块剥掉，避免同一屏出现两个 <h1>、两条状态条。

    2026-11-10（P1-3）：**总览不再挂任何运维卡**。「API 有效期」状态卡与「管理」卡
    （拉闸 / MR 开关 / 更新 API）搬到了二级页 tab=settings，见 :func:`_settings_body`；
    总览只回答「现在什么行情、我有什么仓」。``cfg`` 形参保留，仅为调用点/测试签名稳定
    （本函数不再用它）。

    「为什么没开仓」（/why）已经并进 views._render_body 的「标的动态」板块（原因行 /
    闸门异常行），数据源是这里现算并注入 payload["why"] —— 见 PR-5：面板不重算判定，
    只喂数据；`why_rows_fn` 可注入（测试用固定行，绝不触网）。
    """
    if "why" not in payload:
        payload = dict(payload)
        payload["why"] = _why_rows_for(deps)
    if payload.get('flows_supported') is False:
        payload = dict(payload, _mr_totals=_call(getattr(deps.db, 'mr_panel_totals', None)))
    body = _render_body(payload)
    # 剥掉 _render_body 自带的 <h1> + 副题（.h1sub）和它自己的状态条：
    # 本面板顶部已有「双均线交易台」标题 + 状态条，避免同一屏出现两个 h1、两条状态条。
    body = re.sub(r"<h1>.*?</h1>\s*(?:<div class='h1sub'>.*?</div>\s*)?", "", body,
                  count=1, flags=re.S)
    body = re.sub(r"<div class='bar'>.*?</div>\s*", "", body, count=1, flags=re.S)
    return body


def _settings_body(deps: AdminDeps, cfg: Any = None) -> str:
    """设置页（``GET /admin?tab=settings``）：运维卡集中地，2026-11-10 从总览页尾搬来。

    页面 = 顶部状态条 + tabs（由 :func:`_page` 统一组装，这里只出正文）+
    「API 有效期」状态卡 + 「管理」卡。两张卡**原样复用**（``render_agent_card`` /
    ``render_admin_card``），内容、字段、form action 一字未动 —— 本轮只改它们出现在哪个
    页面。每张卡各自 fail-soft：一张渲染失败不影响另一张，也不会 500。
    """
    if cfg is None:
        cfg = _call(deps.config_fn)
    o: List[str] = []
    try:
        o.append(render_agent_card(deps))
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] API 有效期卡片渲染失败：%s", e)
    try:
        o.append(render_admin_card(deps, cfg))
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] 管理卡渲染失败：%s", e)
    return "".join(o)


def _why_rows_for(deps: AdminDeps) -> List[Dict[str, Any]]:
    """总览的 /why 行：优先用注入的函数，否则走 app.why.build_rows（只读）。

    单独一层的原因：运维只想看面板时不该因为「取行情失败」看到 500 —— 任何异常都
    退回空列表（区块整体不渲染），与标的动态的 fail-soft 同口径。
    """
    fn = getattr(deps, "why_rows_fn", None)
    if callable(fn):
        try:
            return list(fn() or [])
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] 注入的 /why 数据源失败（区块略去）：%s", e)
            return []
    try:
        from app.hl.views import _why_rows
        return _why_rows(deps.hl_deps)
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] /why 诊断失败（区块略去）：%s", e)
        return []


# ---------------------------------------------------------------- API 有效期卡片
_LEVEL_CLS = {"ok": "pos", "near": "warn", "urgent": "neg", "cleanup": "neg",
              "expired": "neg", "unknown": "muted", "no_expiry": "pos"}


def _agent_source_txt(src: str) -> str:
    return {"api": "面板录入", "manual": "手工兜底", "none": ""}.get(str(src or ""), "")


def render_agent_card(deps: AdminDeps) -> str:
    """「API 有效期」状态卡（设置页 tab=settings）：地址（截断）/到期日/剩余天数/状态词/自动清仓开关。

    数据只来自 ``hl_agent_state``（DB 缓存）—— 渲染**零网络调用**，面板在交易所接口
    全挂时也能打开。state 缺失/损坏时显示「未知」并给出「下一个整点会刷新」的说明。

    **只渲染状态，不渲染写操作**：「更新 API（续期）」表单在「管理」卡里，
    见 :func:`render_agent_renew_block`。
    """
    from app.hl import agent as agent_mod
    state = {}
    if deps.agent_state_fn is not None:
        try:
            state = deps.agent_state_fn() or {}
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] 读 API 有效期状态失败：%s", e)
            state = {}
    if not isinstance(state, dict):
        state = {}

    on = True
    if deps.cleanup_enabled_fn is not None:
        try:
            on = bool(deps.cleanup_enabled_fn())
        except Exception as e:                                    # noqa: BLE001
            logger.warning("[admin] 读自动清仓开关失败（按开显示）：%s", e)
            on = True

    until = state.get("valid_until_ms")
    days = state.get("days_left")
    try:
        days_i = int(days) if days not in (None, "") else None
    except (TypeError, ValueError):
        days_i = None
    level = str(state.get("level") or "")
    if not level:
        # 老 state / 手写 state 没有 level 字段时的兜底（有 until 就按毫秒重算）
        level = agent_mod.level_ms(until, state.get("checked_ms")) if until else "unknown"
    if level not in agent_mod.LEVEL_TXT:
        level = "unknown"
    cleanup_state = str(state.get("cleanup") or "none")
    state_word = agent_mod.LEVEL_TXT.get(level, "未知")
    if cleanup_state == "done" and level != "expired":
        state_word = "已清仓"
    elif cleanup_state == "failed":
        state_word = "清仓失败（待重试）"
    elif cleanup_state == "skipped":
        state_word = "未自动清仓（执行器 off）"
    elif level == "no_expiry":
        state_word = "不限期"
    elif level == "cleanup":
        # 「临界」这个词手机上读不出多重：明确写清楚 ≤3 天会做什么
        state_word = "临界（3 天内自动清仓）" if on else "临界（不会自动清仓）"
    cls = _LEVEL_CLS.get(level, "muted")

    addr = agent_mod.mask_addr(state.get("address"))
    src = _agent_source_txt(str(state.get("source") or ""))
    if str(state.get("source") or "") == "kraken-key-no-expiry":
        # Kraken：key 无到期、无代理钱包地址、无「到期前自动清仓」这套东西 ——
        # 只报一行状态，不摆五行空壳（手机上一张卡够用）。
        #
        # **但这一行必须是三态真值**（第七轮 B2）：旧版无条件写「已配置 · 无到期」，
        # 于是 key 被清空/写错/半对时卡片永远是绿的 —— 面板上唯一能看凭据状态的地方
        # 给了假阳性，切 live 后执行器 fail-closed 停手却查不出原因。
        configured = state.get("configured")
        verified = state.get("verified") is True
        last_ok = state.get("last_read_ok")
        age = _opt_num(state.get("verify_age_s"))
        if configured is None:
            # 老 state / 没接三态字段：如实说「不知道」，不冒充已配置
            word, cls = "状态未知", "muted"
            note = "该状态来源没有「是否配置/是否已验证」字段（旧版本写入）。"
        elif not configured:
            word, cls = "未配置", "neg"
            note = ("Kraken API key/secret 缺失或不成对（半对不会混搭两个来源）："
                    "执行器无法签名，私有读会失败。请在下方「更新 API」保存一对 key/secret。")
        elif last_ok is False:
            word, cls = "已配置 · 读取失败", "neg"
            note = ("最近一次私有读取失败"
                    + (f"（{_esc(str(state.get('verify_error') or ''))}）"
                       if state.get("verify_error") else "")
                    + "。key 存在不等于能签名 —— 请核对 key/secret 是否是同一对、"
                      "是否被 Kraken 停用；下一轮调度成功读取后转「已验证」。")
        elif verified:
            when = f"（{age:.0f} 秒前）" if age is not None else ""
            word, cls = "已配置 · 已验证", "pos"
            note = f"最近一次调度轮私有读取成功{when}：key/secret 能正常签名。"
        else:
            word, cls = "已配置 · 未验证", "warn"
            note = ("key/secret 成对存在，但还没有成功的私有读证据"
                    + (f"（最近一次成功在 {age:.0f} 秒前，已超出有效期）"
                       if age is not None else "")
                    + "：下一轮调度读取成功后才算可用。")
        src_txt = {"db": "DB", "env": "环境变量"}.get(str(state.get("cred_source") or ""), "")
        return ("<details class='card agent-card'><summary>API 状态</summary>"
                "<div class='grid'><div class='kv'>"
                "<span class='k'>Kraken Futures API</span>"
                f"<span class='v {cls}'>{word}</span></div>"
                + (f"<div class='kv'><span class='k'>凭据来源</span>"
                   f"<span class='v'>{src_txt}</span></div>" if src_txt else "")
                + "<div class='kv'><span class='k'>到期</span>"
                  "<span class='v'>不限期（Kraken API 无到期）</span></div></div>"
                f"<div class='legend'>{note}</div>"
                "<div class='legend'>key/secret 只存服务器 DB，只用于签名，不能提币；"
                "换 key 走下方「更新 API」——保存后要等下一轮私有读成功才会显示"
                "「已验证」。</div></details>")
    if level == "no_expiry":
        until_txt = "不限期（Kraken API 无到期）"
        left_txt = "不会到期"
    elif until:
        until_txt = agent_mod.fmt_bj(until)
        # 白话、不重复数字：剩余天数只在「还剩」一句出现一次
        if level == "expired":
            left_txt = "已过期"
        elif days_i is not None and days_i <= 0:
            left_txt = "不到 1 天"
        elif days_i is not None:
            left_txt = f"还剩 {days_i} 天"
        else:
            left_txt = "—"
    else:
        until_txt = "未知（还没查到授权有效期）"
        left_txt = "下一个整点自动检查"

    o: List[str] = []
    # P3 R3：整卡从常驻 h2+card 降级为总览末尾的 <details>（默认收起，零 JS）；
    # 剩余 ≤14 天（THRESH_NEAR，与提醒同一阈值）或已触发清仓/已过期时服务端渲染
    # open —— 零 JS 的「自动展开」。徽章（状态条）是唯一常驻出处，这里是低频详情。
    open_attr = ""
    if ((days_i is not None and days_i <= agent_mod.THRESH_NEAR)
            or level in ("cleanup", "expired")):
        open_attr = " open"
    o.append(f"<details class='card agent-card'{open_attr}><summary>API 状态</summary>")
    o.append("<div class='grid'>")
    o.append(_kv("代理钱包地址", f"<span class='mono'>{_esc(addr)}</span>",
                 title="执行器用来签名的 API 钱包（不是主钱包地址）"))
    o.append(_kv("到期日", _esc(until_txt)))
    o.append(_kv("剩余", _esc(left_txt)))
    o.append(_kv("状态", _esc(state_word), cls))
    o.append(_kv("到期前自动清仓", "已开启" if on else "已关闭",
                 "pos" if on else "neg",
                 title="剩余 3 天以内自动撤单并平掉全部仓位，避免到期后想平也平不了"))
    o.append("</div>")
    if not src:
        o.append("<div class='hint'>API 状态：还没读到授信信息（系统每个整点检查一次）。"
                 "Kraken API key 在「更新 API」卡维护，无到期概念。</div>")
    elif src == "manual":
        o.append("<div class='hint'>有效期来自 DB 里的手工兜底值（交易所侧授权接口没查到同名 Hermes）；"
                 "可在「设置」页「管理」卡里清除。</div>")
    o.append("<div class='legend'>到期后执行器不能再开仓、平仓、撤单；到期前系统会按剩余天数提醒"
             f"（≤{agent_mod.THRESH_CLEANUP} 天且有仓位时自动清仓；agent_expiry_cleanup 沿用 DB 里的 "
             "值，面板不再提供切换入口）。</div>")
    o.append("</details>")
    return "".join(o)


def render_agent_renew_block(deps: AdminDeps) -> str:
    """「更新 API（续期）」折叠表单（设置页「管理」卡里的一块，2026-10-30 迁入）。

    2026-10-19 从总览状态卡里**原样搬出**、2026-10-30 随参数页删除搬回总览的
    「管理」卡：动作、表单 action、字段、步骤文案一字未改，只是外层 ``card`` +
    ``sec`` 由 :func:`render_admin_card` 提供（不再自己套一层卡，避免卡中卡）。

    渲染**零网络调用**（只需当前 token），失败由调用方 try/except 兜底。
    """
    from app.hl import agent as agent_mod
    o: List[str] = []
    # 原生 <details>，零 JS：无 JS 的手机也能展开粘贴。
    # Kraken 版（PR-4）：Derivatives 账户 → API → Generate key；General API=Full、
    # Withdrawal API=No Access（不能提币）。key/secret 是网页上分开的两条，各一个框。
    o.append("<details class=\"msgdetails\"><summary>粘贴 Kraken Derivatives API key</summary>"
             "<div class=\"fullmsg\">"
             "<div class='hint'>Kraken → Derivatives → More → API：<b>General API=Full</b>、"
             "<b>Withdrawal=No Access</b>；把 Key 与 Secret（base64）粘到下面保存。</div>"
             "<form method='post' action='/admin/hl/agent/renew' autocomplete='off'>"
             f"{_hidden_k(_token_of(deps))}"
             f"{_csrf_field(deps)}"
             "<input type='text' name='apikey' autocomplete='off' spellcheck='false' "
             "placeholder='API Key' required>"
             "<input type='password' name='apisecret' autocomplete='off' spellcheck='false' "
             "placeholder='API Secret（base64）' required>"
             "<button type='submit'>校验并保存</button></form>"
             "<div class='hint'>保存即生效。key/secret 只进服务器 DB，不回显、不进日志。</div>"
             "</div></details>")
    return "".join(o)


def render_admin_card(deps: AdminDeps, cfg: Any = None) -> str:
    """设置页「管理」卡：面板**仅存**的三个写动作 + 只读状态（2026-10-30 精简后）。

    2026-11-10（P1-3）整卡从总览页尾搬到 tab=settings：内容、字段、form action、
    三个 POST 路由与鉴权一字未改，只有所在页面与 POST 后的 redirect 目标变了。

    精简原则是「只移除可变性」：参数页/开关页删掉以后，页面里还能改东西的只剩这三条，
    而且每一条都是「钱/权限遇到事」时才用的应急动作，所以集中在页尾一张红框卡里，
    日常滑屏不会顺手碰到：

      - **拉闸 / 解除**（POST /admin/switch/kill，字段 on=1/0）：提交语义、按钮文案、
        颜色切换与原来开关页的「应急操作」卡逐字一致；解除 DD 熔断时重置 peak 的
        现有逻辑在 POST 里，本轮不动（规格 A2-6：展开后确认）。
      - **更新 API（续期）**（:func:`render_agent_renew_block`）：原样搬来的私钥表单。
      - **清除手工兜底有效期**（POST /admin/hl/agent/fallback/clear）：仅当 DB 里
        真有兜底值时渲染 —— 没值就没什么可清，渲染出来只是噪音。**设置**入口已随
        参数表单删除（防陈旧兜底值误平仓），要设置走容器内 sqlite（runbook）。

    执行模式、钱包地址与私钥配置状态一律**只读**：面板不再提供切模式/改凭据的控件，
    值照旧来自 DB/env（Config.apply_db / hl_params），显示在这里只是为了让值班的人
    一眼看到「现在是实盘还是影子、凭据在不在」。

    ``cfg`` 缺省时自己取（保持与 _overview_body 一样的可调用性）；整卡 fail-soft，
    任何字段读不到都退化成一个提示，绝不抛异常。
    """
    if cfg is None:
        cfg = _call(deps.config_fn)
    mode = str(_call(deps.mode_fn, "off") or "off")
    if mode not in _MODE_TXT:
        mode = "off"
    kill = deps.kill_on()
    addr = str(_call(deps.address_fn, "") or "").strip()
    has_key = bool(str(_call(deps.private_key_fn, "") or "").strip())
    cur_until = str(getattr(cfg, "hl_agent_valid_until_ms", "") or "").strip()

    o: List[str] = []
    o.append("<div class='card danger'><div class='sec'>管理</div>")
    # ---- 只读：执行模式 + 地址/私钥（原开关页的说明段搬到这里）----
    o.append("<div class='hint'>执行模式："
             + _badge(_MODE_CLS[mode], "模式", _MODE_TXT[mode],
                      "改模式：改 compose 里的 HL_EXEC_MODE 后重建容器")
             + "</div>")

    # ---- 拉闸（kill switch）：交互与开关页「应急操作」卡逐字一致 ----
    o.append("<div class='sec'>拉闸（kill switch）</div>")
    if kill:
        o.append("<div class='banner'>&#9888;&#65039; <b>已触发</b>：执行器暂停开新仓"
                 "（仍允许人工平仓/撤单）。</div>")
    else:
        o.append("<div class='hint'>当前未触发。触发后执行器不再开新仓。</div>")
    action = '解除暂停' if kill else '暂停开仓'
    o.append(f"<details><summary>{action}</summary>"
             "<form method='post' action='/admin/switch/kill'>"
             f"{_hidden_k(_token_of(deps))}{_csrf_field(deps)}"
             f"<button class='red' type='submit' name='on' value='{int(not kill)}'>"
             f"确认{action}</button></form></details>")
    # 解除 DD 熔断会顺带重置回撤基线（否则下一轮又立刻熔断）；说明收进 title，
    # 手机上不再多几行字。
    o.append("<div class='hint' title='origin=dd 时「解除」会同时重置回撤基线，其它来源只解锁'>"
             "触发后只挡新开仓，平仓与交易所止损照常。</div>")

    # ---- MR 腿（QQQ 超跌反弹）：与拉闸同一张卡，不单独占一栏（2026-11-02 用户要求）----
    # 它是**独立腿**（Kraken 的 PF_QQQXUSD，默认停用），但开关语义与拉闸一致：
    # 只挡新入场，已持仓照常按信号离场。所以放在这里而不是单开一张卡 ——
    # 页尾这张卡是面板唯一的写入口，MR 开关排在应急动作之后、续期之前。
    o.append("<div class='sec'>MR 腿（QQQ 超跌反弹）</div>")
    mr_on, mr_bits = _mr_switch(deps)
    o.append("<div class='hint'>当前：<b>" + ("已启用" if mr_on else "已停用") + "</b>"
             + (f" · {_esc(mr_bits)}" if mr_bits else "")
             + "&nbsp;｜ PF_QQQXUSD · 名义 = 权益×0.5 · 只挡新入场</div>")
    action = '停用 MR 腿' if mr_on else '启用 MR 腿'
    o.append(f"<details><summary>{action}</summary>"
             "<form method='post' action='/admin/hl/mr'>"
             f"{_hidden_k(_token_of(deps))}{_csrf_field(deps)}"
             f"<button class='red' type='submit' name='on' value='{int(not mr_on)}'>"
             f"确认{action}</button></form></details>")

    # ---- 更新 API ----
    o.append("<div class='sec'>更新 API</div>")
    o.append(render_agent_renew_block(deps))
    o.append("</div>")
    return "".join(o)


_MR_STATE_TXT = {
    "disabled": "停用", "flat": "空仓等信号", "holding": "持仓中",
    "entered": "刚入场", "exited": "刚离场", "order_rejected": "下单被拒",
    "entry_not_filled": "入场未成交", "exit_not_filled": "离场未成交（仍有仓）",
    "recon_err": "对账不平（需人工）", "no_data": "数据不足", "no_equity": "权益不可读",
    "error": "异常", "mode_off": "执行器 off", "margin_mode_failed": "保证金设置失败",
}


def _mr_switch(deps: AdminDeps) -> tuple:
    """MR 腿开关 → (是否启用, 运行态人话)。

    开关**读 DB**（`configuration.mr_enabled`）—— 它是唯一权威；运行态来自 main 的
    `_MR_STATUS`（读不到就留空，不冒充「正常」）。
    """
    raw = ""
    try:
        raw = str(deps.db.get_config_str("mr_enabled", "0") or "0").strip().lower()
    except Exception as e:                                        # noqa: BLE001
        logger.warning("[admin] 读 mr_enabled 失败：%s", e)
        raw = str(deps.get_all().get("mr_enabled") or "0").strip().strip('"').lower()
    on = raw in ("1", "true", "on")
    bits: List[str] = []
    try:
        mr = deps.mr_fn() if deps.mr_fn is not None else None
    except Exception:                                             # noqa: BLE001
        mr = None
    if isinstance(mr, dict) and mr:
        state = str(mr.get("state") or "")
        bits.append(_MR_STATE_TXT.get(state, state or "—"))
        if mr.get("recon"):
            bits.append(f"对账 {mr['recon']}")
        pos = mr.get("pos")
        if isinstance(pos, dict) and pos.get("qty"):
            bits.append(f"持仓 {pos.get('qty')}")
        if mr.get("error"):
            bits.append(f"错误 {str(mr['error'])[:80]}")
    return on, " · ".join(bits)


def _with_k(url: str, k: str) -> str:
    """给 URL 追加 ``k`` 参数；k 为空就**整段省略**（Cookie/Bearer 会话不需要它）。"""
    token = str(k or "")
    if not token:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}k={quote(token, safe='')}"


def _strip_k(url: str) -> str:
    """摘掉 URL 查询串里的 ``k`` 参数。

    用于转发客户端给的 ``back``：即使旧书签/旧链接里带着 token，也不许它经这条
    302 再回显到 Location（浏览器历史 / 反代日志都会留档）。
    """
    path, sep, query = str(url or "").partition("?")
    if not sep:
        return path
    keep = [p for p in query.split("&") if p and not p.startswith("k=")]
    return f"{path}?{'&'.join(keep)}" if keep else path


def _hidden_k(token: str) -> str:
    """表单里的 k 隐藏域：token 为空就**整个不渲染**（Cookie/Bearer 会话不需要它）。"""
    t = str(token or "")
    return f"<input type='hidden' name='k' value='{_esc(t)}'>" if t else ""


def _hidden_csrf(token: str) -> str:
    """表单里的 CSRF 隐藏域（由 ADMIN_TOKEN 派生，**不是** token 本身）。

    Cookie 会话的写操作要求同源 Origin + 这个令牌（见 ``app/auth.py``）；表单带它，
    页面照样不含 ADMIN_TOKEN。三个写表单（拉闸 / MR / 更新 API）必须**一致**都带 ——
    少一个就会出现「有的按钮能点、有的被 403」这种更难排查的半套状态。
    """
    value = authn.csrf_token(str(token or ""))
    return f"<input type='hidden' name='csrf' value='{_esc(value)}'>" if value else ""


def _csrf_field(deps: "AdminDeps") -> str:
    """取当前 ADMIN_TOKEN（只在服务端用于派生），渲染成隐藏域。"""
    try:
        token = str(_call(deps.token_fn, "") or "")
    except Exception:                                             # noqa: BLE001
        token = ""
    return _hidden_csrf(token)


def _links_k(request: Request, token: str) -> str:
    """HTML/跳转里要不要带 k：**永远不带**。

    P1-C 收口：任何已通过鉴权的管理/面板 HTML（包括只用 ``?k=`` 的第一跳）都不许
    出现 ADMIN_TOKEN 真值 —— 一旦落进 HTML，它就会进浏览器历史、截图、粘贴板与
    任何共享链接。凭据改由 Cookie 承担：第一跳由 ``_session_cookie`` 种下
    ``cma_admin``（HttpOnly），后续页内链接只带路径与业务参数。

    代价（已与用户确认）：**不支持 Cookie 的客户端**（纯 curl 且不存 cookie jar）
    只能自己每次手带 ``?k=`` 或 Authorization 头，页内链接不再替他携带密钥。
    直连 query 访问本身仍然可用（``/admin?k=…`` 照常 200）。

    保留 request/token 形参只为调用点稳定（旧签名被测试与调用方引用）。
    """
    return ""


def _session_cookie(resp: Any, request: Request, token: str, k: Optional[str] = None) -> Any:
    """凭据来自 URL（?k= / 表单 k）时，把会话写成 HttpOnly Cookie 再返回响应。

    页内链接与 Location 都不再带 k，浏览器只能靠这个 Cookie 继续访问；不种的话
    「第一跳之后全 401」。Bearer 会话与已有 Cookie 会话不需要重种。
    """
    return authn.set_session_cookie(resp, request, token, k or None)


def _token_of(deps: AdminDeps) -> str:
    """页面里给表单用的 k：**永远空串**（token 不进 HTML）。

    P1-C 收口后隐藏域与链接都不带真值；表单提交靠 Cookie 鉴权（第一跳已种）。
    保留函数是为了不改四个调用点（``_all_link``/卡片表单都按「k 可空」写成）。
    """
    return ""


#: 总览自动刷新间隔（秒）。
OVERVIEW_REFRESH_S = 60


def _page(token: str, tab: str, strip_html: str, body_html: str, msg: str = "",
          theme: str = DEFAULT_THEME, rows_n: int = DEFAULT_ROWS) -> HTMLResponse:
    label = dict(TABS).get(tab, "总览")
    banner = ""
    if msg:
        banner = f"<div class='banner ok'>{_esc(msg)}</div>"
    attr = theme_attr(theme)
    attr_html = f" data-theme='{attr}'" if attr else ""
    from app.hl.views import THEME_CSS
    # 总览零 JS 自动刷新：读数本来就是调度器每 5 分钟一轮的快照，60s 足够；
    # 设置页（写表单）与记录页（翻页/筛选）不刷，避免打断输入或跳页。
    refresh_meta = (f"<meta http-equiv='refresh' content='{OVERVIEW_REFRESH_S}'>"
                    if tab == "overview" else "")
    return HTMLResponse(
        f"<!doctype html><html lang='zh-CN'{attr_html}><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"{refresh_meta}{ICON_LINKS}"
        f"<title>{PRODUCT_NAME} · {label}</title>{THEME_CSS}{DASH_CSS}{ADMIN_CSS}</head>"
        f"<body><div class='wrap'>{H1_BLOCK}"
        f"{strip_html}{_tabs_html(tab, token)}{banner}{body_html}"
        f"{theme_switch_html(tab, theme, token)}"
        f"{rows_switch_html(tab, rows_n, token) if tab == 'records' else ''}"
        "<div class='foot'><span class='muted'>手机可用 · 无外部资源 · "
        "设置页可修改实盘控制项</span></div></div></body></html>")


def _back(token: str, tab: str, msg: str = "已保存") -> str:
    q = [f"tab={tab}"]
    if str(token or ""):
        q.append(f"k={quote(str(token))}")
    if msg:
        q.append(quote(msg, safe=""))
        q[-1] = "msg=" + q[-1]
    return "/admin?" + "&".join(q)


def _auth(deps: AdminDeps, request: Request, k: Optional[str]) -> str:
    token = str(_call(deps.token_fn, "") or "")
    if not token:
        raise HTTPException(500, "ADMIN_TOKEN 未配置")
    if not authn.is_admin(request, token, k):
        raise HTTPException(401, _AUTH_HINT)
    return token


def _auth_write(deps: AdminDeps, request: Request, k: Optional[str],
                csrf: Optional[str] = None) -> str:
    """写操作鉴权：401（没认出来是谁）→ 403（Cookie 会话跨源/无 CSRF）→ token。

    与 ``main._admin_write_guard`` 同一口径，差别只在 token 的来源（deps 注入 vs
    ``config.admin_token``）—— 两条实现都调同一个 ``authn.write_denied``。
    """
    token = _auth(deps, request, k)
    denied = authn.write_denied(request, token, k, csrf)
    if denied:
        raise HTTPException(403, "写操作被拒：" + denied)
    return token


# ---------------------------------------------------------------- 路由
def build_admin_router(deps: AdminDeps) -> APIRouter:
    """合并后的管理面板路由（GET /admin 四 Tab + 三个 POST + 三条旧地址重定向）。"""
    router = APIRouter(tags=["admin"])

    @router.get("/admin", response_class=HTMLResponse)
    def admin_panel(request: Request, tab: str = "overview",
                    k: Optional[str] = None, msg: str = ""):
        token = _auth(deps, request, k or None)
        # P1-C：HTML 里不带 k（含只用 ?k= 的第一跳）——凭据改由这一跳种下的 Cookie 承担。
        link_k = _links_k(request, token)
        if tab not in _TAB_KEYS:
            tab = "overview"
        cfg = _call(deps.config_fn)
        # 每页行数：?n= 优先（页脚链接会用），否则读 cookie，认不出回落默认 20
        rows_n = normalize_rows(request.query_params.get("n")
                                or request.cookies.get(ROWS_COOKIE))
        payload = get_payload(deps)
        # 盈亏曲线时间窗（P1）：总览复用 views._render_body，它从 payload 读
        # curve_span / admin_k —— 不在这里注入的话 span 参数被静默忽略（恒 7 天）。
        payload["curve_span"] = normalize_span(request.query_params.get("span"))
        payload["admin_k"] = link_k          # 恒 ""（上面的 _links_k）
        # 注：payload["rows"] 已删除（2026-10-18）—— 总览不再有长表切片，唯一消费者
        # views._render_body 的两张表搬到了记录页，记录页直接用 rows_n 走 DB 取数。
        strip = _status_strip(payload)
        # 三个页签：总览（当下行情/仓位）/ 记录 / 设置（管理卡 + API 有效期）。旧书签里的
        # tab=params|switch 不认，上面已回落成 overview —— 不 404（书签来自已发消息，
        # 落在总览最有用）。
        if tab == "overview":
            body = _overview_body(deps, payload, cfg)
        elif tab == "settings":
            body = _settings_body(deps, cfg)
        else:
            body = render_records(deps, rows_n, payload.get("signals"))
        resp = _page(link_k, tab, strip, body, msg,
                     theme=normalize_theme(request.cookies.get(THEME_COOKIE)),
                     rows_n=rows_n)
        # Cookie 必须设在返回的 response 上：Starlette 在函数返回新 Response 时会丢弃
        # 注入的 response 上写的头（所以这里不能用依赖注入的 response）。
        # 只在「凭据来自 URL」时种 —— 页内链接已不带 k，这一跳是 Cookie 的唯一来源。
        return _session_cookie(resp, request, token, k)

    # ---------------- kill switch（设置页「管理」卡，2026-10-30 从开关页迁来） ----------------
    # 迁移**只动位置与 redirect 目标**（tab=switch → tab=overview → 2026-11-10 起 tab=settings）：
    # 字段（on=1/0）、路由、事件文案、DD 熔断解除时重置基线的那段逻辑全部原样保留。
    @router.post("/admin/switch/kill")
    def admin_switch_kill(request: Request, on: Optional[str] = Form(None),
                          k: str = Form(""), csrf: Optional[str] = Form(None)):
        token = _auth_write(deps, request, k or None, csrf)
        link_k = _links_k(request, token)
        # on 必须显式：缺字段/未知值 → 400 且**不改状态**（旧版缺字段 = 解除熔断）。
        want = _on_flag(on)
        if want is None:
            raise HTTPException(400, "on 字段必须是 1/0（true/false、on/off、yes/no 也接受）；"
                                     "缺失或未知值不改动 kill 状态")
        if deps.hl_set_kill is not None:
            # 【v2·高2】解除**回撤熔断**时必须同时把回撤基线重置掉：
            # dd 熔断永不自解，但 peak 不重置的话，下一轮 DD 仍是 31% → 立刻又置 kill
            # （实测解除后 60s kill 就回来了）⇒「人工解」形同虚设。
            # 必须在本请求内先重置、再解锁：分两步做的话，中间那一轮 tick 会抢先置 kill。
            # 其它 origin（manual/reconcile/daily_loss/size/expiry）**不**重置基线：
            # 那些停手与回撤无关，顺手把基线抹掉等于替用户绕过回撤熔断。
            #
            # 【第七轮 B7】**已实现亏损熔断**（origin=realized_dd）不走重置路线：
            # 判据是 30 天滚动窗口，重置窗口 = 改风控口径。仍越阈值时拒绝解除并解释
            # 剩余亏损/阈值；窗口已回正时只解锁、不动窗口。
            note = ""
            if not want and _kill_origin(deps) == "realized_dd":
                refusal = _realized_dd_refusal(deps)
                if refusal:
                    deps.log_event("kill", "面板解除已实现亏损熔断被拒：" + refusal)
                    return _session_cookie(
                        RedirectResponse(_back(link_k, "settings", refusal), status_code=303),
                        request, token, k)
                note = "；30 天亏损窗口已回正（窗口不重置，继续滚动）"
            if not want and _kill_origin(deps) == "dd":
                ok, msg = _reset_dd_peak(deps)
                note = (("；" + msg) if ok else
                        ("；⚠️ 回撤基线未能重置（" + msg + "）"))
                deps.log_event("kill", f"解除回撤熔断（origin=dd）→ {'重置基线成功' if ok else '重置基线失败'}：{msg}")
            _manual_kill(deps, want, "人工" if want else "")
            deps.log_event("kill", f"面板{'触发' if want else '解除'} kill switch")
            _invalidate(deps)
            return _session_cookie(
                RedirectResponse(
                    _back(link_k, "settings", (f"已解除 kill switch{note}" if not want
                                               else "已触发 kill switch")),
                    status_code=303), request, token, k)
        # 没有真实动作就不记「已触发」事件 —— 事件与事实必须一致
        deps.log_event("kill", f"面板请求{'触发' if want else '解除'} kill switch，"
                               "但执行器未接线（无动作）")
        return _session_cookie(RedirectResponse(_back(link_k, "settings"), status_code=303),
                               request, token, k)

    # ---------------- 清除手工兜底有效期（M3 的显式入口） ----------------
    @router.post("/admin/hl/agent/fallback/clear")
    def admin_agent_fallback_clear(request: Request, k: str = Form(""),
                                   csrf: Optional[str] = Form(None)):
        """清掉手工兜底有效期（把空串写进 DB）。

        2026-10-30 起「设置兜底值」的输入框随参数表单一起删除了（防陈旧兜底值
        误平仓：资金路径类教训 #4）——「清除」这条**保留**，因为它只做减法，
        且是唯一能删掉 DB 里已有脏值的入口。要**设置**兜底值走容器内 sqlite 直改
        （docs/HL_RUNBOOK.md）。
        """
        token = _auth_write(deps, request, k or None, csrf)
        link_k = _links_k(request, token)
        err = deps.put("hl_agent_valid_until_ms", "")
        if err:
            raise HTTPException(400, f"清除失败：{err}")
        deps.log_event("decision", "面板清除手工兜底有效期（hl_agent_valid_until_ms）")
        _invalidate(deps)
        return _session_cookie(
            RedirectResponse(_back(link_k, "settings", "已清除手工兜底有效期"),
                             status_code=303), request, token, k)

    # ---------------- 更新 API（到期续期后热切换私钥） ----------------
    @router.post("/admin/hl/agent/renew")
    def admin_agent_renew(request: Request, apikey: str = Form(""),
                          apisecret: str = Form(""), k: str = Form(""),
                          csrf: Optional[str] = Form(None)):
        """保存 Kraken Derivatives API key/secret（form 字段 apikey/apisecret）。

        失败一律 400 + 人话指引；**响应与日志都不含凭据任何片段**。
        校验只做格式（key 非空、secret 是 base64）；真实有效性由下一轮执行器
        请求 fail-closed 暴露（签名错 = 全部私有读数报错并停手，不会错单）。
        """
        token = _auth_write(deps, request, k or None, csrf)
        link_k = _links_k(request, token)
        if deps.renew_fn is None:
            raise HTTPException(400, "更新 API 未接线（执行器模块未装配），本次没有保存任何东西")
        try:
            res = deps.renew_fn(apikey, apisecret)
        except Exception as e:                                    # noqa: BLE001
            # 只记异常类型：异常 repr 里理论上可能带上入参
            logger.error("[admin] 更新 API 异常：%s", type(e).__name__)
            raise HTTPException(400, "保存失败（内部错误），凭据未保存，请稍后重试")
        ok, msg = (res if isinstance(res, (tuple, list)) and len(res) >= 2 else (False, str(res)))
        if not ok:
            raise HTTPException(400, str(msg))
        return _session_cookie(
            RedirectResponse(_back(link_k, "settings", str(msg)), status_code=303),
            request, token, k)

    # ---------------- 主题切换（零 JS：设 cookie 后跳回） ----------------
    @router.get("/admin/theme")
    def admin_theme(request: Request, t: str = DEFAULT_THEME, tab: str = "overview",
                    k: Optional[str] = None):
        theme = normalize_theme(t)
        tab = tab if tab in _TAB_KEYS else "overview"
        # 未带 k 且 cookie 已登录 → 用 cookie 鉴权（页脚链接只有 admin 页里有，已登录场景）
        token = _auth(deps, request, k or None)
        https_ = request.url.scheme == "https" or \
            str(request.headers.get("x-forwarded-proto", "")).lower() == "https"
        resp = RedirectResponse(_with_k(f"/admin?tab={tab}", _links_k(request, token)),
                                status_code=302)
        # max_age=0 删除；auto 也写死成 cookie（显式「跟随系统」选择）
        resp.set_cookie(THEME_COOKIE, theme, max_age=365 * 86400,
                        secure=https_, samesite="lax")
        return _session_cookie(resp, request, token, k)

    # ---------------- 每页行数切换（零 JS：设 cookie 后跳回） ----------------
    @router.get("/admin/rows")
    def admin_rows(request: Request, n: str = str(DEFAULT_ROWS), tab: str = "records",
                   k: Optional[str] = None):
        rows_n = normalize_rows(n)
        tab = tab if tab in _TAB_KEYS else "overview"
        token = _auth(deps, request, k or None)
        https_ = request.url.scheme == "https" or \
            str(request.headers.get("x-forwarded-proto", "")).lower() == "https"
        resp = RedirectResponse(_with_k(f"/admin?tab={tab}", _links_k(request, token)),
                                status_code=302)
        resp.set_cookie(ROWS_COOKIE, str(rows_n), max_age=365 * 86400,
                        secure=https_, samesite="lax")
        return _session_cookie(resp, request, token, k)

    # ---------------- 列表子页：行数切换（切完回本子页带原筛选参数） ----------------
    # 必须声明在 /admin/list/{slug} **之前**：否则 "rows" 会被当成 slug 吃掉。
    @router.get("/admin/list/rows")
    def admin_list_rows(request: Request, n: str = str(DEFAULT_ROWS), back: str = "",
                        k: Optional[str] = None):
        token = _auth(deps, request, k or None)
        link_k = _links_k(request, token)
        rows_n = normalize_rows(n)
        # back 只接受本面板的子页路径（防开放跳转）；没有/不像 → 回记录页。
        # 深链（无 cookie 只带 k）靠这条 302 顺手种 cma_admin Cookie 活过跳转
        # —— 链接里已经不带 k 了，Cookie 是唯一的会话载体。
        target = _strip_k(back) if back.startswith("/admin/list/") else \
            _with_k("/admin?tab=records", link_k)
        https_ = request.url.scheme == "https" or \
            str(request.headers.get("x-forwarded-proto", "")).lower() == "https"
        resp = RedirectResponse(target, status_code=302)
        resp.set_cookie(ROWS_COOKIE, str(rows_n), max_age=365 * 86400,
                        secure=https_, samesite="lax")
        return _session_cookie(resp, request, token, k)

    # ---------------- 列表子页（记录页每块「全部 ›」的落点） ----------------
    @router.get("/admin/list/{slug}", response_class=HTMLResponse)
    def admin_list_subpage(request: Request, slug: str, k: Optional[str] = None):
        token = _auth(deps, request, k or None)
        if slug not in _LIST_SUBPAGE_CFG:
            raise HTTPException(404, "未知列表子页")
        # ?n= 优先（行数切换链接会用），否则读 cookie，与主记录页同一口径
        rows_n = normalize_rows(request.query_params.get("n")
                                or request.cookies.get(ROWS_COOKIE))
        link_k = _links_k(request, token)
        body = render_list_subpage(deps, slug, rows_n, request.query_params)
        resp = _subpage_page(link_k, slug, body,
                             theme=normalize_theme(request.cookies.get(THEME_COOKIE)),
                             rows_n=rows_n)
        return _session_cookie(resp, request, token, k)

    # ---------------- 列表子页：CSV 导出（同筛选全量流式） ----------------
    @router.get("/admin/export")
    def admin_export(request: Request, table: str = "", k: Optional[str] = None):
        token = _auth(deps, request, k or None)
        if table not in _LIST_SUBPAGE_CFG:
            raise HTTPException(404, "未知导出表")
        parsed = _subpage_parse(deps, table, request.query_params)
        # 先探一次 DB（方法缺失/视图坏了在这里给 500 人话，别等流式响应中途断掉）
        try:
            deps.db.list_subpage_count(table, filters=parsed["filters"],
                                       time_from=parsed["tf"], time_to=parsed["tt"])
        except Exception as e:                                        # noqa: BLE001
            logger.warning("[admin] CSV 导出 %s 失败：%s", table, e)
            raise HTTPException(500, "导出失败（数据库读取异常），请稍后重试或查日志")
        stamp = dt.datetime.now(engine.DISPLAY_TZ).strftime("%Y%m%d-%H%M%S")
        headers = {"Content-Disposition": f"attachment; filename=cma-{table}-{stamp}.csv"}
        return StreamingResponse(_csv_stream(deps, table, parsed["filters"],
                                             parsed["tf"], parsed["tt"]),
                                 media_type="text/csv; charset=utf-8", headers=headers)

    # ---------------- 旧地址兼容（302 到新位置；k 一律不再透传，改种 Cookie） ----------------
    @router.get("/hl", response_class=HTMLResponse)
    def hl_redirect(request: Request, k: Optional[str] = None, refresh: int = 0):
        """旧入口：跳到合并面板总览。

        以前把 ``k`` 原样拼进 Location —— 那会把 token 写进浏览器历史、反代日志与
        转发给别人的链接。现在只在 k 有效时种会话 Cookie，Location 保持干净。
        """
        token = str(_call(deps.token_fn, "") or "")
        resp = RedirectResponse(_with_k("/admin?tab=overview", _links_k(request, token)),
                                status_code=302)
        return _session_cookie(resp, request, token, k)

    @router.get("/admin/rules", response_class=HTMLResponse)
    def rules_redirect(request: Request, k: Optional[str] = None):
        # 旧参数页书签：参数页已删（2026-10-30），落到总览。
        token = _auth(deps, request, k or None)
        resp = RedirectResponse(_with_k("/admin?tab=overview", _links_k(request, token)),
                                status_code=302)
        return _session_cookie(resp, request, token, k)

    @router.get("/admin/logs", response_class=HTMLResponse)
    def logs_redirect(request: Request, k: Optional[str] = None):
        token = _auth(deps, request, k or None)
        resp = RedirectResponse(_with_k("/admin?tab=records", _links_k(request, token)),
                                status_code=302)
        return _session_cookie(resp, request, token, k)

    return router
