"""面板网页登录（GET/POST /login）：密码表单 → HttpOnly 会话 Cookie。

与 ``?k=`` / Bearer 的关系：
- 登录密码来自 env ``ADMIN_PASSWORD``（只给浏览器表单用，自动化仍走 ``ADMIN_TOKEN``）；
- 密码不落库、不进 HTML/日志；Cookie 里存的仍是 ``ADMIN_TOKEN``（既有会话口径不变）；
- 未登录的浏览器打开 /admin 等页面时，由 main.py 的 401 处理器 303 到本页，
  登录后跳回原页面。JSON API 的 401 保持原样。
"""
from __future__ import annotations

import html
import logging
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import auth as authn
from app.ui_theme import ICON_LINKS, THEME_CSS, THEME_COOKIE, normalize_theme, theme_attr

logger = logging.getLogger("cma")

PRODUCT_NAME = "双均线交易台"

LOGIN_CSS = """<style>
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
     font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
     font-size:15px;line-height:1.5}
.login-wrap{max-width:360px;margin:0 auto;padding:48px 20px}
.login-wrap h1{font-size:22px;margin:0 0 2px}
.h1sub{color:var(--muted);font-size:13px;margin-bottom:22px}
.login-card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;
            display:flex;flex-direction:column;gap:8px}
.login-card label{font-size:13px;color:var(--muted)}
.login-card input[type=text],.login-card input[type=password]{width:100%;padding:11px 12px;
    border:1px solid var(--line);border-radius:8px;background:var(--input);color:var(--fg);font-size:16px}
.login-btn{margin-top:6px;padding:12px;border:0;border-radius:8px;background:var(--btn);
           color:#fff;font-size:16px;font-weight:600}
.login-err{color:var(--neg);font-size:13px;margin:2px 0 0}
.login-foot{color:var(--muted);font-size:12px;margin-top:14px;text-align:center}
</style>"""


def safe_next(raw: Any) -> str:
    """只接受本站相对路径作为登录后的落点；其余一律回 /admin。"""
    s = str(raw or "").strip()
    if not s or not s.startswith("/") or s.startswith("//") or "\\" in s:
        return "/admin"
    if any(ord(c) < 32 for c in s):
        return "/admin"
    try:
        parts = urlsplit(s)
    except ValueError:
        return "/admin"
    if parts.scheme or parts.netloc:
        return "/admin"
    if parts.path == "/login":
        return "/admin"
    pairs = [(a, b) for a, b in parse_qsl(parts.query, keep_blank_values=True)
             if a.lower() != "k"]
    out = parts.path or "/admin"
    if pairs:
        out += "?" + urlencode(pairs)
    return out


def render_login(request: Request, error: str = "", next: str = "/admin") -> str:
    theme = normalize_theme(getattr(request, "cookies", {}).get(THEME_COOKIE))
    attr = theme_attr(theme)
    attr_html = f" data-theme='{attr}'" if attr else ""
    nxt = html.escape(safe_next(next), quote=True)
    err_html = (f"<div class='login-err' role='alert'>{html.escape(error)}</div>"
                if error else "")
    body = (
        "<div class='login-wrap'>"
        f"<h1>{PRODUCT_NAME}</h1><div class='h1sub'>后台登录</div>"
        "<form method='post' action='/login' class='login-card' autocomplete='on'>"
        f"<input type='hidden' name='next' value='{nxt}'>"
        "<label for='lg-u'>用户名</label>"
        "<input id='lg-u' name='username' type='text' value='admin' autocomplete='username'"
        " autocapitalize='off' autocorrect='off' spellcheck='false'>"
        "<label for='lg-p'>密码</label>"
        "<input id='lg-p' name='password' type='password' autocomplete='current-password'"
        " required autofocus enterkeyhint='go'>"
        f"{err_html}"
        "<button class='login-btn' type='submit'>登录</button>"
        "</form>"
        "<div class='login-foot'>登录一次后可交给手机钥匙串保存；持续使用会自动续期</div>"
        "</div>"
    )
    return (f"<!doctype html><html lang='zh-CN'{attr_html}><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"{ICON_LINKS}<title>{PRODUCT_NAME} · 登录</title>{THEME_CSS}{LOGIN_CSS}"
            f"</head><body>{body}</body></html>")


class LoginThrottle:
    """登录失败节流（进程内）：窗口期内失败次数达到上限就暂时拒绝。"""

    def __init__(self, max_fails: int = 5, window_s: float = 600.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_fails = int(max_fails)
        self.window_s = float(window_s)
        self._clock = clock
        self._fails: list = []
        self._lock = threading.Lock()

    def _prune(self) -> None:
        cutoff = self._clock() - self.window_s
        self._fails = [t for t in self._fails if t > cutoff]

    def retry_after(self) -> int:
        """0 = 允许尝试；>0 = 还需等待的秒数。"""
        with self._lock:
            self._prune()
            if len(self._fails) < self.max_fails:
                return 0
            return max(1, int(self.window_s - (self._clock() - self._fails[0])))

    def record_failure(self) -> None:
        with self._lock:
            self._prune()
            self._fails.append(self._clock())

    def reset(self) -> None:
        with self._lock:
            self._fails = []


_DEFAULT_THROTTLE = LoginThrottle()


def build_login_router(token_fn: Callable[[], str], password_fn: Callable[[], str],
                       throttle: Optional[LoginThrottle] = None) -> APIRouter:
    router = APIRouter(tags=["auth"])
    limiter = throttle if throttle is not None else _DEFAULT_THROTTLE

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = ""):
        token = str(token_fn() or "")
        target = safe_next(next)
        if token and authn.is_admin(request, token, None):
            resp = RedirectResponse(target, status_code=302)
            return authn.set_session_cookie(resp, request, token, None)
        if not authn.login_password_ready(password_fn()):
            return HTMLResponse(render_login(
                request, next=target,
                error="登录密码未配置（服务端设置 ADMIN_PASSWORD，至少 8 位）"))
        return HTMLResponse(render_login(request, next=target))

    @router.post("/login", response_class=HTMLResponse)
    def login_submit(request: Request, password: str = Form(""),
                     next: str = Form(""), username: str = Form("")):
        token = str(token_fn() or "")
        if not token:
            raise HTTPException(500, "ADMIN_TOKEN 未配置")
        target = safe_next(next)
        expected = str(password_fn() or "")
        ok_origin, why = authn.same_origin(request)
        if not ok_origin:
            return HTMLResponse(render_login(request, "来源校验失败，请从本站登录页重试", target),
                                status_code=403)
        if not authn.login_password_ready(expected):
            return HTMLResponse(
                render_login(request, "登录密码未配置（服务端设置 ADMIN_PASSWORD，至少 8 位）", target),
                status_code=503)
        wait = limiter.retry_after()
        if wait > 0:
            mins = max(1, (wait + 59) // 60)
            return HTMLResponse(
                render_login(request, f"尝试次数过多，请约 {mins} 分钟后再试", target),
                status_code=429)
        if not authn.password_matches(password, expected):
            limiter.record_failure()
            logger.warning("面板密码登录失败")
            return HTMLResponse(render_login(request, "密码不正确", target), status_code=401)
        limiter.reset()
        logger.info("面板密码登录成功")
        resp = RedirectResponse(target, status_code=303)
        return authn.issue_session_cookie(resp, request, token)

    return router
