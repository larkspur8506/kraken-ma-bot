"""面板密码登录（/login）与 Cookie 滑动续期的回归测试。

覆盖：
1. 密码就绪判据（>=8 位）与常量时间比较。
2. 登录页 HTML（密码框 + iOS 钥匙串可保存的 username/current-password 属性 + 无 token）。
3. 登录成功种 cma_admin（365 天）、回跳只接受本站路径、错误密码 401、不泄露密码。
4. 失败节流：窗口内超限 → 429（正确密码也先拦）；窗口过后恢复。
5. 浏览器未登录访问 /admin → 303 到 /login?next=…（Accept 含 text/html）；
   API / curl 仍是 401 JSON（行为不变）。
6. Cookie 会话每次响应重发 Cookie（滑动续期）；Bearer 不重发。
7. ADMIN_PASSWORD 未配置/过短 → 登录页给提示（503），不影响旧 ?k=/Cookie 会话。
"""
from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TOKEN = "test-admin-token-not-real"
PASSWORD = "correct-horse-9"

try:
    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse
    from fastapi.testclient import TestClient
    from app import auth as authn
    from app.config import Config
    from app.login_ui import LoginThrottle, build_login_router, safe_next
except ImportError:                         # pragma: no cover - CI 里必然已装
    FastAPI = TestClient = None
    PlainTextResponse = None
    authn = None
    Config = None
    LoginThrottle = build_login_router = safe_next = None

BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


class FakeRequest:
    """只给 auth.set_session_cookie / issue_session_cookie 用的最小请求件。"""

    def __init__(self, cookies=None, bearer="", scheme="https", fwd="https"):
        self.cookies = dict(cookies or {})
        self.headers = {"x-forwarded-proto": fwd}
        if bearer:
            self.headers["authorization"] = f"Bearer {bearer}"
        self.url = type("U", (), {"scheme": scheme})()
        self.query_params = {}


class FakeResponse:
    def __init__(self):
        self.cookies = {}

    def set_cookie(self, name, value, **kw):
        self.cookies[name] = (value, kw)


class TestAuthHelpers(unittest.TestCase):
    def test_password_ready_and_matches(self):
        self.assertFalse(authn.login_password_ready(""))
        self.assertFalse(authn.login_password_ready("1234567"))
        self.assertTrue(authn.login_password_ready("12345678"))
        self.assertTrue(authn.password_matches("12345678", "12345678"))
        self.assertFalse(authn.password_matches("12345679", "12345678"))
        self.assertFalse(authn.password_matches("", ""))
        self.assertFalse(authn.password_matches("anything", "short"))  # 未启用恒 False

    def test_cookie_attrs_365_days(self):
        resp = FakeResponse()
        authn.issue_session_cookie(resp, FakeRequest(), TOKEN)
        value, kw = resp.cookies["cma_admin"]
        self.assertEqual(value, TOKEN)
        self.assertTrue(kw["httponly"])
        self.assertTrue(kw["secure"])
        self.assertEqual(kw["samesite"], "lax")
        self.assertEqual(kw["max_age"], 365 * 86400)

    def test_cookie_session_rolling_reseed(self):
        req = FakeRequest(cookies={"cma_admin": TOKEN})
        resp = authn.set_session_cookie(FakeResponse(), req, TOKEN, None)
        self.assertIn("cma_admin", resp.cookies, "Cookie 会话必须重发 Cookie（滑动续期）")

    def test_bearer_and_empty_do_not_set_cookie(self):
        req = FakeRequest(bearer=TOKEN)
        resp = authn.set_session_cookie(FakeResponse(), req, TOKEN, None)
        self.assertNotIn("cma_admin", resp.cookies, "Bearer 会话不需要 Cookie")
        resp2 = authn.set_session_cookie(FakeResponse(), FakeRequest(), TOKEN, None)
        self.assertNotIn("cma_admin", resp2.cookies, "空手请求不该被种 Cookie")

    def test_safe_next(self):
        self.assertEqual(safe_next(""), "/admin")
        self.assertEqual(safe_next(None), "/admin")
        self.assertEqual(safe_next("/admin?tab=records"), "/admin?tab=records")
        self.assertEqual(safe_next("/admin?tab=records&k=SECRET"), "/admin?tab=records")
        self.assertEqual(safe_next("/admin/list/orders?x=1"), "/admin/list/orders?x=1")
        for bad in ("https://evil.example/x", "//evil.example/x", "/\\evil", "/login",
                    "javascript:alert(1)", "/ok\r\nX: y"):
            self.assertEqual(safe_next(bad), "/admin", f"非法 next 必须回落：{bad!r}")


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestLoginRouter(unittest.TestCase):
    def _app(self, password=PASSWORD, throttle=None):
        app = FastAPI()
        app.include_router(build_login_router(token_fn=lambda: TOKEN,
                                              password_fn=lambda: password,
                                              throttle=throttle))
        return app

    def test_login_page_html_attrs(self):
        c = TestClient(self._app())
        r = c.get("/login", headers=BROWSER, follow_redirects=False)
        self.assertEqual(r.status_code, 200)
        for s in ("type='password'", "autocomplete='current-password'",
                  "autocomplete='username'", "name='username'", "action='/login'",
                  "method='post'", "autofocus", "双均线交易台"):
            self.assertIn(s, r.text, s)
        self.assertNotIn(TOKEN, r.text, "登录页不许出现 ADMIN_TOKEN")
        self.assertNotIn(PASSWORD, r.text, "登录页不许回显密码")

    def test_login_success_sets_cookie_and_redirects(self):
        c = TestClient(self._app())
        r = c.post("/login", data={"username": "admin", "password": PASSWORD, "next": "/admin?tab=records"},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/admin?tab=records")
        sc = r.headers.get("set-cookie", "")
        self.assertIn("cma_admin=", sc)
        self.assertIn("HttpOnly", sc)
        self.assertIn("Max-Age=31536000", sc)
        self.assertNotIn(TOKEN, r.headers["location"])

    def test_login_bad_next_falls_back(self):
        c = TestClient(self._app())
        r = c.post("/login", data={"password": PASSWORD, "next": "https://evil.example/"},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/admin")

    def test_wrong_password_401_no_cookie(self):
        c = TestClient(self._app())
        r = c.post("/login", data={"password": "wrong-password"}, follow_redirects=False)
        self.assertEqual(r.status_code, 401)
        self.assertIn("密码不正确", r.text)
        self.assertNotIn("cma_admin=", r.headers.get("set-cookie", ""))

    def test_password_not_configured_gives_503(self):
        for pw in ("", "short"):
            c = TestClient(self._app(password=pw))
            page = c.get("/login", headers=BROWSER, follow_redirects=False)
            self.assertEqual(page.status_code, 200)
            self.assertIn("ADMIN_PASSWORD", page.text)
            r = c.post("/login", data={"password": pw}, follow_redirects=False)
            self.assertEqual(r.status_code, 503, f"password={pw!r}")
            self.assertIn("ADMIN_PASSWORD", r.text)

    def test_cross_origin_post_is_403(self):
        c = TestClient(self._app())
        r = c.post("/login", data={"password": PASSWORD},
                   headers={"Origin": "https://evil.example"},
                   follow_redirects=False)
        self.assertEqual(r.status_code, 403)

    def test_throttle_after_max_fails_and_recovers(self):
        clock = _Clock()
        th = LoginThrottle(max_fails=2, window_s=600.0, clock=clock)
        c = TestClient(self._app(throttle=th))
        self.assertEqual(c.post("/login", data={"password": "bad"}).status_code, 401)
        self.assertEqual(c.post("/login", data={"password": "bad"}).status_code, 401)
        # 已超限：即使密码正确也先 429
        r = c.post("/login", data={"password": PASSWORD})
        self.assertEqual(r.status_code, 429)
        self.assertIn("尝试次数过多", r.text)
        clock.t += 601
        r = c.post("/login", data={"password": PASSWORD}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def test_already_authed_goes_to_next(self):
        c = TestClient(self._app())
        c.cookies.set("cma_admin", TOKEN)
        r = c.get("/login", params={"next": "/admin?tab=records"}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "/admin?tab=records")
        r = c.get("/login", params={"next": "https://evil.example"}, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/admin")

    def test_old_query_credential_on_login_page_still_works(self):
        c = TestClient(self._app())
        r = c.get("/login", params={"k": TOKEN, "next": "/admin"}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["location"], "/admin")
        self.assertIn("cma_admin=", r.headers.get("set-cookie", ""))


class TestFullAppLogin(unittest.TestCase):
    """挂到真实 app.main：浏览器 401→登录页、API 仍 401、Cookie 滑动续期。"""

    def setUp(self):
        if FastAPI is None:
            self.skipTest("fastapi 未安装")
        self.tmp = tempfile.mkdtemp(prefix="login_full_")
        self._env = {k: os.environ.get(k) for k in (
            "DB_PATH", "ENABLE_SCHEDULER", "ADMIN_TOKEN", "ADMIN_PASSWORD",
            "TOKEN_SECRET", "BASE_URL", "DRY_RUN")}
        os.environ["DB_PATH"] = os.path.join(self.tmp, "login.db")
        os.environ["ENABLE_SCHEDULER"] = "false"
        os.environ["ADMIN_TOKEN"] = TOKEN
        os.environ["ADMIN_PASSWORD"] = PASSWORD
        os.environ["TOKEN_SECRET"] = "login-full-secret"
        os.environ["BASE_URL"] = "https://full.example"
        os.environ["DRY_RUN"] = "true"
        import app.hl.info as _hi
        self._real_hl_info_cls = _hi.HlInfo

        class _FakeHlInfo:
            def __init__(self, *a, **kw):
                pass

            def snapshot(self, address, mids=None):
                return {"ts": 1_760_000_000.0, "equity_total": 100.0, "equity": 100.0,
                        "spot_usdc": 100.0, "unified": True, "withdrawable": 90.0,
                        "margin_used": 10.0, "notional": 0.0, "positions": [],
                        "open_orders": []}

            def all_mids(self):
                return {}

        _hi.HlInfo = _FakeHlInfo
        importlib.reload(importlib.import_module("app.config"))
        self.mod = importlib.import_module("app.main")
        importlib.reload(self.mod)
        self.client = TestClient(self.mod.app)

    def tearDown(self):
        import app.hl.info as _hi
        _hi.HlInfo = self._real_hl_info_cls
        shutil.rmtree(self.tmp, ignore_errors=True)
        for key, val in self._env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

    def test_browser_401_redirects_to_login(self):
        r = self.client.get("/admin", params={"tab": "records"},
                            headers=BROWSER, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        loc = r.headers["location"]
        self.assertTrue(loc.startswith("/login?next="), loc)
        self.assertIn("tab%3Drecords", loc)
        self.assertNotIn(TOKEN, loc)

    def test_api_and_curl_keep_401_json(self):
        r = self.client.get("/admin", follow_redirects=False)
        self.assertEqual(r.status_code, 401)
        self.assertIn("需要 ADMIN_TOKEN", r.text)
        r = self.client.get("/api/hl/status", follow_redirects=False)
        self.assertEqual(r.status_code, 401)

    def test_login_then_panel_and_sliding_cookie(self):
        page = self.client.get("/login", headers=BROWSER, follow_redirects=False)
        self.assertEqual(page.status_code, 200)
        self.assertIn("type='password'", page.text)
        self.assertEqual(page.headers.get("cache-control"), "no-store")
        self.assertNotIn(TOKEN, page.text)
        r = self.client.post("/login", data={"username": "admin", "password": PASSWORD,
                                             "next": "/admin?tab=records"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("cma_admin=", r.headers.get("set-cookie", ""))
        r = self.client.get("/admin?tab=records", follow_redirects=False)
        self.assertEqual(r.status_code, 200)
        self.assertIn("双均线交易台", r.text)
        self.assertIn("cma_admin=", r.headers.get("set-cookie", ""),
                      "Cookie 会话访问必须重发 Cookie（滑动续期）")

    def test_wrong_password_stays_on_login_page(self):
        r = self.client.post("/login", data={"password": "wrong-password"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 401)
        self.assertIn("密码不正确", r.text)
        self.assertNotIn("cma_admin=", r.headers.get("set-cookie", ""))


if __name__ == "__main__":
    unittest.main()
