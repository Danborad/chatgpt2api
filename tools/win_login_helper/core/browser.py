from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from playwright.async_api import Browser, BrowserContext, Page, Playwright


def get_totp_remaining_seconds(now: float | None = None) -> float:
    """返回当前 30 秒 TOTP 周期剩余的秒数。"""
    ts = time.time() if now is None else now
    return 30.0 - (ts % 30.0)


def compute_totp(secret: str, now: float | None = None) -> str:
    """标准 HMAC-SHA1 30 秒 6 位动态验证码（TOTP）计算。无需第三方依赖。"""
    clean_secret = re.sub(r"[^A-Z2-7=]", "", str(secret or "").strip().upper())
    if not clean_secret:
        raise ValueError("2FA 密钥为空或不包含有效的 Base32 字符")
    padding = "=" * ((8 - len(clean_secret) % 8) % 8)
    key = base64.b32decode(clean_secret + padding, casefold=True)
    ts = time.time() if now is None else now
    counter = int(ts // 30)
    msg = struct.pack(">Q", counter)
    mac = hmac.new(key, msg, hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code_int = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % 1000000:06d}"


def parse_card_key_accounts(text: str) -> list[dict[str, str]]:
    """超强智能卡密解析器：
    - 支持标准分隔符（----, ---, --, |, \t, 冒号, 空格）；
    - 支持带序号（1. / [1] / 第1张）；
    - 支持带说明文字或 otpauth:// 协议 URL；
    - 支持多行模式（第一行邮箱，下一行密码，再下一行2FA）。
    """
    if not text or not text.strip():
        return []

    results: list[dict[str, str]] = []
    email_re = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,24}")
    otpauth_re = re.compile(r"otpauth://[^\s\"']+?[?&]secret=([a-zA-Z2-7=]+)", re.IGNORECASE)
    base32_token_re = re.compile(r"^[A-Za-z2-7]{16,64}={0,6}$")

    raw_lines = [line.strip() for line in text.strip().splitlines() if line.strip()]

    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]

        if line.startswith("#") or (("发货" in line or "使用说明" in line or "不要" in line) and not email_re.search(line)):
            i += 1
            continue

        emails = email_re.findall(line)
        if not emails:
            i += 1
            continue

        email = emails[0].strip()

        # 检查是否为多行模式
        if i + 1 < len(raw_lines):
            next_l = raw_lines[i + 1]
            if not email_re.search(next_l) and any(k in next_l.lower() for k in ("密码", "password", "pwd", "pass")):
                pwd_match = re.search(r"(?:密码|password|pwd|pass)[:：\s]+([^\s]+)", next_l, re.IGNORECASE)
                pwd = pwd_match.group(1).strip() if pwd_match else next_l.split()[-1].strip()
                two_fa = ""
                i += 2
                if i < len(raw_lines):
                    third_l = raw_lines[i]
                    if not email_re.search(third_l) and any(k in third_l.lower() for k in ("2fa", "密钥", "secret", "key", "totp", "验证码")):
                        m3 = re.search(r"(?:2fa|密钥|secret|key|totp|验证码)[:：\s]+([A-Za-z2-7]{16,64})", third_l, re.IGNORECASE)
                        if m3:
                            two_fa = m3.group(1).strip().upper()
                        else:
                            for token in re.split(r"[\s:：]+", third_l):
                                clean_t = token.replace(" ", "").upper()
                                if base32_token_re.match(clean_t):
                                    two_fa = clean_t
                                    break
                        i += 1
                results.append({"email": email, "password": pwd, "two_factor_secret": two_fa})
                continue

        # 单行模式解析
        two_fa = ""
        access_token = ""

        # 0. 优先提取 Access Token (JWT 格式: eyJ... . eyJ... . ...)
        jwt_m = re.search(r"\b(eyJ[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+){2})\b", line)
        line_clean = line
        if jwt_m:
            access_token = jwt_m.group(1).strip()
            line_clean = f"{line[: jwt_m.start()]} {line[jwt_m.end() :]}".strip()

        # 1. 优先提取 otpauth://
        otp_m = otpauth_re.search(line_clean)
        if otp_m:
            two_fa = otp_m.group(1).strip().upper()
            line_clean = f"{line_clean[: otp_m.start()]} {line_clean[otp_m.end() :]}".strip()

        line_clean = re.sub(r"\(.*?\)|（.*?）", "", line_clean).strip()

        em_idx = line_clean.find(email)
        after_email = line_clean[em_idx + len(email) :].strip() if em_idx != -1 else line_clean

        if not two_fa:
            twofa_label_m = re.search(r"(?:2fa|密钥|secret|key|totp|验证码)[:：\s]+([A-Za-z2-7]{16,64})", after_email, re.IGNORECASE)
            if twofa_label_m:
                two_fa = twofa_label_m.group(1).strip().upper()
                after_email = f"{after_email[:twofa_label_m.start()]} {after_email[twofa_label_m.end():]}".strip()

        password = ""
        pwd_label_m = re.search(r"(?:密码|password|pwd|pass)[:：\s]+([^\s]+)", after_email, re.IGNORECASE)
        if pwd_label_m:
            password = pwd_label_m.group(1).strip()
            after_email = f"{after_email[:pwd_label_m.start()]} {after_email[pwd_label_m.end():]}".strip()

        after_email = re.sub(r"^[\s\-_|:,]+", "", after_email).strip()

        if password:
            if not two_fa and after_email:
                b32_match = re.search(r"\b([A-Za-z2-7]{16,64})\b", after_email)
                if b32_match:
                    two_fa = b32_match.group(1).upper()
            res_item = {"email": email, "password": password, "two_factor_secret": two_fa}
            if access_token:
                res_item["access_token"] = access_token
            results.append(res_item)
            i += 1
            continue

        # 优先按标准 "----" 分割，防止强密码中包含 "--"、":"、"," 或 "|" 时被误切分
        if "----" in after_email:
            parts = [p.strip() for p in re.split(r"\s*-{4,}\s*", after_email) if p.strip()]
        else:
            sep_pattern = re.compile(r"\s*(?:---+|--+|[|:,]|\t+)\s*")
            parts = [p.strip() for p in sep_pattern.split(after_email) if p.strip()]
            if len(parts) <= 1:
                parts = [p.strip() for p in after_email.split() if p.strip()]

        clean_parts = []
        for p in parts:
            p_clean = re.sub(r"^(?:账号|账户|邮箱|user|username|email|密码|password|pwd|pass|2fa|密钥|secret|key|totp)[:：\s-]*", "", p, flags=re.IGNORECASE).strip()
            if p_clean:
                clean_parts.append(p_clean)

        if clean_parts:
            if not two_fa and len(clean_parts) >= 2:
                last_token = clean_parts[-1].replace(" ", "").upper()
                if base32_token_re.match(last_token):
                    two_fa = last_token
                    password = clean_parts[0]
                else:
                    password = clean_parts[0]
                    two_fa = clean_parts[1].replace(" ", "").upper()
            else:
                password = clean_parts[0]
                if not two_fa and len(clean_parts) > 1:
                    two_fa = clean_parts[1].replace(" ", "").upper()

        if email and password:
            res_item = {
                "email": email,
                "password": password,
                "two_factor_secret": two_fa,
            }
            if access_token:
                res_item["access_token"] = access_token
            results.append(res_item)
        i += 1

    return results


BASE_STEALTH_JS = """
// 仅做最小且安全的辅助防检，绝不破坏 navigator.plugins 原型链
if (!window.chrome) {
    window.chrome = { runtime: {} };
}
"""

_SSO_BUTTON_BLACKLIST = (
    "Google",
    "Apple",
    "电话",
    "Phone",
    "发送消息",
    "一次性验证码",
    "one-time",
    "passwordless",
    "忘记",
    "Forgot",
    "找不到",
)
_OAUTH_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
_OAUTH_REDIRECT_URI = "https://platform.openai.com/auth/callback"
_HOME_LOGIN_BTN_SEL = (
    '[data-testid="login-button"], button[data-login-button], '
    'header button:text-is("登录"), header button:text-is("Log in"), '
    'button:text-is("登录"), button:text-is("Log in")'
)


async def _click_scoped_submit(input_locator: Any, btn_selector: str) -> bool:
    """严格在当前输入框所属表单/弹窗内点击提交按钮，避免误触外部遮罩或第三方按钮。"""
    clicked = False
    try:
        # 逐层从最近祖先 form -> dialog -> modal 查找可点击按钮，避免用 | 并集取到最外层节点
        for xpath_expr in (
            "xpath=ancestor::form[1]",
            'xpath=ancestor::div[@role="dialog"][1]',
            'xpath=ancestor::div[contains(@class, "modal")][1]',
        ):
            cand = input_locator.locator(xpath_expr)
            if await cand.count() <= 0:
                continue
            scoped_container = cand.first
            submit_btn = scoped_container.locator(btn_selector)
            cnt = await submit_btn.count()
            for idx in range(cnt):
                btn = submit_btn.nth(idx)
                if await btn.is_visible():
                    box = await btn.bounding_box()
                    if box and (box["width"] <= 1 or box["height"] <= 1):
                        continue
                    txt = (await btn.text_content() or "").strip()
                    if any(sso in txt for sso in _SSO_BUTTON_BLACKLIST):
                        continue
                    await btn.click(timeout=3000)
                    clicked = True
                    break
            if clicked:
                break
    except Exception:
        pass

    if not clicked:
        try:
            await input_locator.press("Enter")
            clicked = True
        except Exception:
            pass
    return clicked


async def _click_home_login_button(page: Page) -> bool:
    """稳健点击主页可见且尺寸正常的登录入口按钮。"""
    try:
        btns = page.locator(_HOME_LOGIN_BTN_SEL)
        cnt = await btns.count()
        for idx in range(min(cnt, 10)):
            btn = btns.nth(idx)
            if not await btn.is_visible():
                continue
            box = await btn.bounding_box()
            if not box or box["width"] <= 1 or box["height"] <= 1:
                continue
            try:
                await btn.click(timeout=3000)
                return True
            except Exception:
                continue
    except Exception:
        pass
    return False


async def _try_click_turnstile(page: Page) -> bool:
    """尝试检测并点击页面中的 Cloudflare Turnstile 验证复选框。"""
    try:
        cf_frame = page.frame_locator('iframe[src*="cloudflare.com"], iframe[src*="turnstile"]').first
        cf_btn = cf_frame.locator('input[type="checkbox"], #challenge-stage, .ctp-checkbox-label')
        if await cf_btn.count() > 0 and await cf_btn.first.is_visible():
            await cf_btn.first.click(timeout=2000)
            await page.wait_for_timeout(1200)
            return True
    except Exception:
        pass
    return False


async def _try_switch_to_password_login(page: Page) -> bool:
    """若 OpenAI 引导到了邮箱一次性验证码登录页，尝试点击“改用密码登录”（跳过注册建号链接）。"""
    try:
        pwd_switch = page.locator(
            'button:has-text("使用密码"), button:has-text("改用密码"), button:has-text("输入密码"), '
            'button:has-text("密码登录"), a:has-text("使用密码"), a:has-text("密码登录"), '
            'button:has-text("Use password"), button:has-text("Enter password"), '
            'button:has-text("password instead"), a:has-text("Use password"), a:has-text("Enter password")'
        )
        cnt = await pwd_switch.count()
        for idx in range(min(cnt, 3)):
            el = pwd_switch.nth(idx)
            if await el.is_visible():
                href = str(await el.get_attribute("href") or "")
                if "create-account" in href:
                    continue
                await el.click(timeout=2500)
                await page.wait_for_timeout(1200)
                return True
    except Exception:
        pass
    return False


async def _is_signup_email_verification(page: Page) -> bool:
    """检测是否落入“未注册需创建账户”的邮箱验证码页。"""
    if "email-verification" not in page.url and "create-account" not in page.url:
        return False
    try:
        txt = await page.locator("body").inner_text(timeout=1500)
    except Exception:
        return False
    return any(k in txt for k in ("创建你的账户", "创建账户", "Create your account", "create-account"))


async def _first_visible_locator(page: Page, selector: str) -> Any | None:
    """在所有匹配元素中返回第一个真实可见且有尺寸的 Locator（过滤 width=0 隐藏节点）。"""
    try:
        loc = page.locator(selector)
        cnt = await loc.count()
        for idx in range(min(cnt, 10)):
            item = loc.nth(idx)
            if await item.is_visible():
                box = await item.bounding_box()
                if box and box["width"] > 1 and box["height"] > 1:
                    return item
    except Exception:
        pass
    return None


async def _page_diagnostic_snippet(page: Page) -> str:
    """提取当前页面 URL、标题和可见文本摘要，便于定位卡住页面。"""
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        body_txt = re.sub(r"\s+", " ", await page.locator("body").inner_text(timeout=1500)).strip()[:140]
    except Exception:
        body_txt = ""
    return f"URL={page.url} | 标题={title} | 内容={body_txt}"


async def _try_recover_route_error(page: Page) -> bool:
    """检测可见文本是否出现 Route Error 并尝试自动点击重试。"""
    try:
        visible_text = await page.locator("body").inner_text(timeout=2000)
    except Exception:
        return False

    if any(marker in visible_text for marker in ("Route Error", "發生錯誤", "出错了", "Something went wrong")):
        try:
            retry_btn = page.locator('button:has-text("重试"), button:has-text("重試"), button:has-text("Retry")')
            if await retry_btn.count() > 0 and await retry_btn.first.is_visible():
                await retry_btn.first.click()
                await page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
    return False


async def _read_visible_error(page: Page, selector: str) -> str:
    """读取页面当前可见错误提示文本。"""
    try:
        err_loc = page.locator(selector)
        cnt = await err_loc.count()
        for idx in range(min(cnt, 3)):
            el = err_loc.nth(idx)
            if await el.is_visible():
                msg = (await el.text_content() or "").strip()
                if msg:
                    return msg
    except Exception:
        pass
    return ""


async def _exchange_oauth_rt(
    page: Page,
    email: str,
    proxy: str,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], str]:
    """在已登录会话中换取 Platform OAuth Refresh Token，返回 (tokens_dict, error_reason)。"""
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    oauth_params = {
        "issuer": "https://auth.openai.com",
        "client_id": _OAUTH_CLIENT_ID,
        "audience": "https://api.openai.com/v1",
        "redirect_uri": _OAUTH_REDIRECT_URI,
        "device_id": str(secrets.token_hex(16)),
        "screen_hint": "login_or_signup",
        "scope": "openid profile email offline_access",
        "response_type": "code",
        "response_mode": "query",
        "state": "state_" + secrets.token_hex(8),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "login_hint": email,
    }
    oauth_url = f"https://auth.openai.com/api/accounts/authorize?{urlencode(oauth_params)}"

    if log_cb:
        log_cb("  [RT] 正在换取永久 Refresh Token...")

    try:
        await page.goto(oauth_url, wait_until="domcontentloaded", timeout=35000)
    except Exception as exc:
        return {}, f"跳转 OAuth 授权页失败: {exc}"

    callback_url = ""
    start_t = time.time()
    while time.time() - start_t < 35:
        if "platform.openai.com/auth/callback" in page.url and "code=" in page.url:
            callback_url = page.url
            break
        try:
            btn = page.locator(
                'button:has-text("Authorize"), button:has-text("授权"), '
                'button:text-is("Continue"), button:text-is("继续")'
            )
            if await btn.count() > 0 and await btn.first.is_visible():
                await btn.first.click()
        except Exception:
            pass
        await page.wait_for_timeout(800)

    if not callback_url:
        return {}, f"等待 OAuth 回调超时（当前停留在: {page.url[:120]}）"

    code = parse_qs(urlparse(callback_url).query).get("code", [""])[0]
    if not code:
        return {}, "OAuth 回调地址中缺少 code 参数"

    token_payload = {
        "client_id": _OAUTH_CLIENT_ID,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _OAUTH_REDIRECT_URI,
    }

    last_reason = ""
    # 1. 优先在浏览器上下文内发起 fetch（继承真实 TLS 指纹）
    try:
        token_res = await page.evaluate(
            """async (payload) => {
                try {
                    const res = await fetch("https://auth.openai.com/api/accounts/oauth/token", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            "Origin": "https://platform.openai.com",
                            "Referer": "https://platform.openai.com/"
                        },
                        body: JSON.stringify(payload)
                    });
                    const text = await res.text();
                    try {
                        return { status: res.status, data: JSON.parse(text) };
                    } catch {
                        return { status: res.status, raw: text.slice(0, 300) };
                    }
                } catch (e) {
                    return { error: String(e) };
                }
            }""",
            token_payload,
        )
        if isinstance(token_res, dict):
            data = token_res.get("data")
            if isinstance(data, dict) and data.get("refresh_token"):
                return data, ""
            if isinstance(data, dict) and data.get("error"):
                last_reason = f"浏览器兑换 RT 拒绝: {data.get('error_description') or data.get('error')}"
            elif token_res.get("error"):
                last_reason = f"浏览器 fetch 异常: {token_res.get('error')}"
            elif token_res.get("status"):
                last_reason = f"浏览器兑换 RT 返回 HTTP {token_res.get('status')}: {token_res.get('raw', '')}"
    except Exception as exc:
        last_reason = f"浏览器执行 token fetch 异常: {exc}"

    if log_cb and last_reason:
        log_cb(f"  [RT] {last_reason}，尝试 requests 备用兑换...")

    # 2. 回退到 requests（支持 HTTP/HTTPS/SOCKS5 代理）
    try:
        real_ua = await page.evaluate("() => navigator.userAgent")
    except Exception:
        real_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    try:
        proxies = {"http": proxy, "https": proxy} if proxy else None
        resp = await asyncio.to_thread(
            requests.post,
            "https://auth.openai.com/api/accounts/oauth/token",
            json=token_payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": str(real_ua),
                "Referer": "https://platform.openai.com/",
                "Origin": "https://platform.openai.com",
            },
            proxies=proxies,
            timeout=25,
        )
        if resp.status_code == 200:
            py_tokens = resp.json()
            if isinstance(py_tokens, dict) and py_tokens.get("refresh_token"):
                return py_tokens, ""
            return {}, "OAuth 响应缺少 refresh_token"
        return {}, f"requests 兑换 RT 返回 HTTP {resp.status_code}: {resp.text[:200]}"
    except Exception as exc:
        return {}, f"{last_reason}; requests 回退失败: {exc}".strip("; ")


async def perform_windows_login(
    playwright: Playwright,
    email: str,
    password: str,
    two_factor_secret: str = "",
    proxy: str = "",
    browser_config: dict[str, Any] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """在 Windows 桌面启动真实浏览器（有头/无痕）执行 ChatGPT 登录，提取完整 Token 凭据。"""
    b_cfg = browser_config or {}
    channel = str(b_cfg.get("channel") or "msedge").strip().lower()
    headless = bool(b_cfg.get("headless", False))
    timeout_sec = int(b_cfg.get("timeout_seconds") or 90)
    slow_mo = int(b_cfg.get("slow_mo_ms") or 50)

    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
    ]

    launch_kwargs: dict[str, Any] = {
        "headless": headless,
        "args": launch_args,
        "slow_mo": slow_mo,
    }

    if channel in ("msedge", "chrome"):
        launch_kwargs["channel"] = channel

    if proxy:
        launch_kwargs["proxy"] = {"server": proxy}

    browser: Browser | None = None
    try:
        browser = await playwright.chromium.launch(**launch_kwargs)
    except Exception as exc:
        # 若指定 msedge/chrome 失败，尝试默认 chromium
        if "channel" in launch_kwargs:
            del launch_kwargs["channel"]
            browser = await playwright.chromium.launch(**launch_kwargs)
        else:
            raise RuntimeError(f"启动 Windows 本地浏览器失败: {exc}") from exc

    context: BrowserContext | None = None
    try:
        context_kwargs: dict[str, Any] = {
            "locale": "zh-CN",
            "viewport": {"width": 1280, "height": 800},
        }
        if proxy:
            context_kwargs["proxy"] = {"server": proxy}

        context = await browser.new_context(**context_kwargs)
        await context.add_init_script(BASE_STEALTH_JS)
        page: Page = await context.new_page()
        page.set_default_timeout(timeout_sec * 1000)

        # 1. 访问首页，建立自然会话上下文并触发进入登录
        if log_cb:
            log_cb("  [登录] 正在打开 ChatGPT 主页...")
        try:
            await page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)
        except Exception:
            pass

        email_input_sel = (
            'input[type="email"], input#mobile-auth-email, input[name="login_hint"], '
            'input[name="username"], input[name="email"], input[autocomplete="email"], input#email-input'
        )
        password_input_sel = (
            'input[type="password"], input[name="password"], input[name="current-password"], '
            'input[autocomplete="current-password"], input#password'
        )
        otp_sel = (
            'input[name="code"], input[placeholder*="验证码"], '
            'input[placeholder*="code" i], input[autocomplete="one-time-code"], input[maxlength="6"]'
        )

        start_wait = time.time()
        last_click_t = 0.0
        email_el = None
        pwd_el = None
        while time.time() - start_wait < 60:
            email_el = await _first_visible_locator(page, email_input_sel)
            if email_el is not None:
                break
            pwd_el = await _first_visible_locator(page, password_input_sel)
            if pwd_el is not None:
                break

            await _try_click_turnstile(page)

            # 仅在仍停留主页时每隔 6 秒单次点击主登录按钮，防止慢网络下打断正在打开/跳转的弹窗
            if "chatgpt.com" in page.url and "/auth" not in page.url and "auth.openai.com" not in page.url:
                if time.time() - last_click_t > 6.0:
                    last_click_t = time.time()
                    if await _click_home_login_button(page) and log_cb:
                        log_cb("  [登录] 已点击主页登录按钮，等待登录窗加载...")

            await page.wait_for_timeout(1200)

        if email_el is None and pwd_el is None:
            diag = await _page_diagnostic_snippet(page)
            raise RuntimeError(f"未找到邮箱输入框 | {diag}")

        # 2. 填写邮箱并推进至密码页/下一步（兼容慢网络、跳到 auth.openai.com 后再次出现邮箱页或“改用密码”）
        if pwd_el is None and email_el is not None:
            if log_cb:
                log_cb(f"  [登录] 已定位邮箱输入框 ({page.url[:80]})")
            await page.wait_for_timeout(1000)
            await email_el.fill(email)
            await page.wait_for_timeout(1500)
            await _click_scoped_submit(email_el, 'button[type="submit"], button:text-is("继续"), button:text-is("Continue")')
            if log_cb:
                log_cb("  [登录] 已点击【继续】提交邮箱，等待页面跳转...")
            await page.wait_for_timeout(2500)

        # 3. 状态机等待进入密码输入框（适应慢网络，最多 55 秒）
        start_t = time.time()
        email_resubmit_count = 0
        last_email_action_t = time.time()
        last_progress_log_t = time.time()
        already_logged_in = False
        mfa_needed = False
        while time.time() - start_t < 55:
            pwd_el = await _first_visible_locator(page, password_input_sel)
            if pwd_el is not None:
                break

            if log_cb and time.time() - last_progress_log_t >= 8.0:
                last_progress_log_t = time.time()
                log_cb(f"  [登录] 节点加载中，当前 URL: {page.url[:90]}")

            # 仅在看起来已无登录入口且不在 auth 路由时，通过真实 session 接口核实是否已登录（防止白屏过渡期误判）
            if (
                "chatgpt.com" in page.url
                and "/auth" not in page.url
                and "mfa" not in page.url
                and "login" not in page.url
                and await _first_visible_locator(page, _HOME_LOGIN_BTN_SEL) is None
                and await _first_visible_locator(page, email_input_sel) is None
            ):
                try:
                    has_tok = await page.evaluate(
                        """async () => {
                            try {
                                const r = await fetch('https://chatgpt.com/api/auth/session', {credentials:'include'});
                                const d = await r.json();
                                return !!(d && d.accessToken);
                            } catch { return false; }
                        }"""
                    )
                    if has_tok:
                        already_logged_in = True
                        break
                except Exception:
                    pass

            if await _try_click_turnstile(page):
                if log_cb:
                    log_cb("  [登录] 检测到 Cloudflare Turnstile 质询，已尝试点击验证...")
                continue

            if await _try_recover_route_error(page):
                if log_cb:
                    log_cb("  [登录] 检测到 Route Error，已点击重试...")
                continue

            if await _try_switch_to_password_login(page):
                if log_cb:
                    log_cb("  [登录] 检测到引导切换，已点击改用密码登录...")
                continue

            if await _is_signup_email_verification(page):
                raise RuntimeError(f"OpenAI 判定该邮箱未注册或需邮箱验证码创建账户 ({page.url[:90]})")

            # 若跳转后输入框被清空则尽快补填；若邮箱仍在输入框内则放宽至 10 秒再重试，避免打断慢网请求
            email_el_again = await _first_visible_locator(page, email_input_sel)
            if email_el_again is not None:
                try:
                    cur_val = (await email_el_again.input_value() or "").strip().lower()
                except Exception:
                    cur_val = ""
                need_refill = cur_val != email.strip().lower()
                wait_gap = 3.5 if need_refill else 10.0
                if time.time() - last_email_action_t >= wait_gap and email_resubmit_count < 3:
                    email_resubmit_count += 1
                    last_email_action_t = time.time()
                    if log_cb:
                        log_cb(f"  [登录] 页面仍停留在邮箱阶段 ({page.url[:80]})，补填/重试提交 ({email_resubmit_count}/3)...")
                    if need_refill:
                        await email_el_again.fill(email)
                        await page.wait_for_timeout(1200)
                    await _click_scoped_submit(
                        email_el_again,
                        'button[type="submit"], button:text-is("继续"), button:text-is("Continue")',
                    )
                    await page.wait_for_timeout(2000)
                    continue

            err_msg = await _read_visible_error(
                page,
                '[data-testid="error"], #error-element-password, .ulp-alert-error, form [role="alert"]',
            )
            if err_msg:
                raise RuntimeError(f"提交邮箱后提示错误: {err_msg}")
            await page.wait_for_timeout(800)

        if not already_logged_in and pwd_el is None:
            diag = await _page_diagnostic_snippet(page)
            if log_cb:
                log_cb(f"  [诊断] 未找到密码输入框 -> {diag}")
            raise RuntimeError(f"未找到密码输入框 | {diag}")

        # 4. 填写密码并单次触发提交
        if not already_logged_in and pwd_el is not None:
            if log_cb:
                log_cb(f"  [登录] 已进入密码输入页 ({page.url[:80]})")
            await page.wait_for_timeout(1200)
            await pwd_el.fill(password)
            await page.wait_for_timeout(1500)
            pwd_btn_sel = (
                'button[name="intent"][value="validate"], button[type="submit"]:text-is("继续"), '
                'button[type="submit"]:text-is("Continue"), button[type="submit"], '
                'button:text-is("继续"), button:text-is("Continue"), button:text-is("登录"), button:text-is("Log in")'
            )
            await _click_scoped_submit(pwd_el, pwd_btn_sel)
            await page.wait_for_timeout(2500)

            # 5. 等待 2FA 界面或直接跳转成功（适应慢网，最多 45 秒）
            start_t = time.time()
            pwd_retried = False
            while time.time() - start_t < 45:
                if "chatgpt.com" in page.url and "/auth" not in page.url and "mfa" not in page.url and "login" not in page.url:
                    break
                if "mfa" in page.url or "challenge" in page.url:
                    mfa_needed = True
                    break
                if await _first_visible_locator(page, otp_sel) is not None:
                    mfa_needed = True
                    break

                await _try_click_turnstile(page)
                await _try_recover_route_error(page)
                err_msg = await _read_visible_error(
                    page,
                    '#error-element-password, .ulp-alert-error, [data-testid="error"], form [role="alert"]',
                )
                if err_msg:
                    raise RuntimeError(f"密码错误: {err_msg}")

                # 若页刚 hydrate 导致首击无效，12 秒后仍停在密码页则补点一次提交
                if not pwd_retried and time.time() - start_t >= 12.0:
                    pwd_el_now = await _first_visible_locator(page, password_input_sel)
                    if pwd_el_now is not None:
                        pwd_retried = True
                        if log_cb:
                            log_cb("  [登录] 密码页尚未跳转，补点一次提交按钮...")
                        try:
                            if not (await pwd_el_now.input_value()):
                                await pwd_el_now.fill(password)
                                await page.wait_for_timeout(800)
                        except Exception:
                            pass
                        await _click_scoped_submit(pwd_el_now, pwd_btn_sel)

                await page.wait_for_timeout(800)

        # 6. 处理 2FA 验证码（临界窗口自动等待新周期，防止刚填完就过期）
        if mfa_needed:
            if not two_factor_secret:
                raise RuntimeError("该账号已开启 2FA 双重认证，但卡密中未提供 2FA 密钥")
            if log_cb:
                log_cb(f"  [登录] 已进入 2FA 验证页 ({page.url[:80]})")
            await page.wait_for_timeout(1000)

            remaining = get_totp_remaining_seconds()
            if remaining < 4.5:
                wait_sec = remaining + 0.6
                if log_cb:
                    log_cb(f"  [2FA] 当前验证码即将过期（剩余 {remaining:.1f}s），等待 {wait_sec:.1f}s 获取下一周期新码...")
                await asyncio.sleep(wait_sec)

            totp = compute_totp(two_factor_secret)
            otp_input = await _first_visible_locator(page, otp_sel)
            if otp_input is None:
                diag = await _page_diagnostic_snippet(page)
                raise RuntimeError(f"未找到 2FA 验证码输入框 | {diag}")
            await otp_input.fill(totp)
            await page.wait_for_timeout(1500)
            await _click_scoped_submit(
                otp_input,
                'button[name="intent"][value="verify"], button[type="submit"]:text-is("继续"), '
                'button[type="submit"]:text-is("Continue"), button[type="submit"], '
                'button:text-is("继续"), button:text-is("Continue"), button:text-is("验证"), button:text-is("Verify")',
            )
            await page.wait_for_timeout(3000)

        # 7. 等待完全进入 ChatGPT 主界面（适应慢网，最多 40 秒）
        start_t = time.time()
        logged_in = False
        while time.time() - start_t < 40:
            if "chatgpt.com" in page.url and "/auth" not in page.url and "mfa" not in page.url:
                logged_in = True
                break
            err_msg = await _read_visible_error(page, '#error-element-code, [data-testid="error"], form [role="alert"]')
            if err_msg:
                raise RuntimeError(f"2FA 验证码提交失败: {err_msg}")
            await page.wait_for_timeout(800)

        if not logged_in:
            raise RuntimeError(f"未能跳转至 chatgpt.com 主界面，最后停留在: {page.url}")

        await page.wait_for_timeout(1000)

        # 8. 提取 Web Session 与完整作用域 Web Access Token
        session_info = await page.evaluate("""async () => {
            try {
                const res = await fetch('https://chatgpt.com/api/auth/session', { credentials: 'include' });
                return await res.json();
            } catch (e) {
                return { error: String(e) };
            }
        }""")
        web_access_token = str(session_info.get("accessToken") or "").strip()
        session_token = str(session_info.get("sessionToken") or session_info.get("session_token") or "").strip()

        cookies = await context.cookies()
        cookie_header = "; ".join([f"{c['name']}={c['value']}" for c in cookies if "chatgpt" in c.get("domain", "")])

        # 9. 静默换取 Platform OAuth Refresh Token（拥有长期自动续期权限）
        oauth_tokens, rt_error = await _exchange_oauth_rt(page=page, email=email, proxy=proxy, log_cb=log_cb)
        if rt_error and log_cb:
            log_cb(f"  [提示] 获取永久 RT 未成功: {rt_error}")

        # 必须优先保留具备 model.request 完整作用域的 web_access_token，避免被 Platform Token 覆盖导致生图 404
        final_access_token = web_access_token or (oauth_tokens.get("access_token") if oauth_tokens else "")
        if not final_access_token:
            raise RuntimeError("登录成功但未能提取到有效的 Access Token")

        return {
            "email": email,
            "password": password,
            "two_factor_secret": two_factor_secret,
            "access_token": final_access_token,
            "refresh_token": (oauth_tokens.get("refresh_token") if oauth_tokens else "") or "",
            "id_token": (oauth_tokens.get("id_token") if oauth_tokens else "") or "",
            "session_token": session_token,
            "cookie": cookie_header,
            "source_type": "web",
            "registration_engine": "win_desktop_helper",
            "user_id": str((session_info.get("user") or {}).get("id") or ""),
            "plan_type": str((session_info.get("account") or {}).get("planType") or "free"),
            "expires_at": str(session_info.get("expires") or ""),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "_rt_error": rt_error,
        }

    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
