#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B站 APP 登录态自动续期（GitHub Actions 云端用）。

流程：
  1. 读取 BILI_STATE_DIR/auth.json（随 bili-state 缓存跨轮保存）
  2. 首次没有缓存时，用 Secrets 初始化：
       BILI_ACCESS_KEY / BILI_REFRESH_TOKEN / BILI_COOKIE
  3. 用 nav 接口检查当前 Cookie；失效或临近过期时调用 APP 刷新接口：
       POST https://passport.bilibili.com/x/passport-login/oauth2/refresh_token
     刷新会同时轮换 access_key 和 refresh_token，旧的立即失效，
     所以拿到新 token 必须立刻写回 auth.json。
  4. 把最终 Cookie 写入 GITHUB_ENV 的 BILI_COOKIE，供后续 bili_block.py 使用。

用法：
  python bili_auth.py                 # 检查 / 必要时刷新（workflow 用）
  python bili_auth.py --force-refresh # 强制刷新一次（本地测试用）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

# Android 客户端 appkey / appsec（刷新接口签名用）
APP_KEY = "783bbb7264451d82"
APP_SEC = "2653583c8873dea268ab9386918b1d65"

REFRESH_URL = "https://passport.bilibili.com/x/passport-login/oauth2/refresh_token"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

REQUIRED_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID")
REFRESH_AHEAD_SECONDS = 3 * 24 * 3600   # 距到期不足 3 天时提前刷新
FAIL_COOLDOWN_SECONDS = 6 * 3600        # 刷新后新 Cookie 仍不可用时，暂缓重复刷新
TZ_CN = timezone(timedelta(hours=8))


def state_dir() -> str:
    return os.environ.get("BILI_STATE_DIR") or os.path.dirname(os.path.abspath(__file__))


def auth_file() -> str:
    return os.path.join(state_dir(), "auth.json")


def fmt_ts(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), TZ_CN).strftime("%Y-%m-%d %H:%M:%S +08")
    except Exception:
        return "?"


def clean_cookie(raw) -> str:
    ck = (raw or "").strip().strip('"').strip("'").strip()
    ck = ck.replace("\r", " ").replace("\n", " ")
    ck = " ".join(ck.split())
    return ck


def cookie_fields(cookie: str) -> dict:
    fields = {}
    for part in (cookie or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            fields[k.strip()] = v.strip()
    return fields


def parse_sessdata_expiry(cookie: str) -> int:
    """从 SESSDATA 的 `xxx%2C<时间戳>%2C...` 里取出内嵌到期时间戳。"""
    val = cookie_fields(cookie).get("SESSDATA", "")
    if not val:
        return 0
    parts = urllib.parse.unquote(val).split(",")
    if len(parts) >= 2 and parts[1].strip().isdigit():
        return int(parts[1].strip())
    return 0


def missing_required_cookies(cookie: str) -> list:
    fields = cookie_fields(cookie)
    return [k for k in REQUIRED_COOKIES if not fields.get(k)]


# ----------------------------- 状态读写 -----------------------------
def load_auth():
    """返回 (auth, dirty)。dirty 表示需要把补齐后的初始状态写回 auth.json。"""
    auth = {}
    dirty = False
    path = auth_file()
    existed = os.path.exists(path)
    if existed:
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                auth = loaded
            else:
                dirty = True
        except Exception as e:
            print(f"[auth] ⚠ 读取 {os.path.basename(path)} 失败，尝试用 Secrets 重新初始化：{e}")
            auth = {}
            dirty = True

    for key, env_name in (("access_key", "BILI_ACCESS_KEY"), ("refresh_token", "BILI_REFRESH_TOKEN")):
        if not auth.get(key):
            v = (os.environ.get(env_name) or "").strip()
            if v:
                auth[key] = v
                dirty = True
    if not auth.get("cookie"):
        v = clean_cookie(os.environ.get("BILI_COOKIE", ""))
        if v:
            auth["cookie"] = v
            dirty = True
    if auth.get("cookie"):
        auth["cookie"] = clean_cookie(auth["cookie"])
    if not existed and any(auth.get(k) for k in ("access_key", "refresh_token", "cookie")):
        dirty = True
    return auth, dirty


def save_auth(auth: dict):
    """原子写入 auth.json（权限 0600），避免半写导致 refresh_token 丢失。"""
    path = auth_file()
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".auth.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(auth, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ----------------------------- B站接口 -----------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 不走环境代理，和 update_bili_cookie.py 保持一致
    s.headers.update({"User-Agent": UA})
    return s


def check_cookie(sess: requests.Session, cookie: str):
    """返回 (status, detail)：status 为 valid / invalid / unknown。"""
    try:
        r = sess.get(
            NAV_URL,
            headers={"Cookie": cookie, "Referer": "https://www.bilibili.com/"},
            timeout=15,
        )
        data = r.json()
    except Exception as e:
        return "unknown", f"请求失败：{type(e).__name__}: {e}"
    d = data.get("data") or {}
    if data.get("code") == 0 and d.get("isLogin"):
        return "valid", f"mid={d.get('mid')} uname={d.get('uname')}"
    return "invalid", f"code={data.get('code')} message={data.get('message') or ''}"


def sign_params(params: dict) -> str:
    """按参数名排序、URL 编码后拼接 appsec 做 MD5，返回带 sign 的表单体。"""
    query = urllib.parse.urlencode(sorted(params.items()))
    sign = hashlib.md5((query + APP_SEC).encode("utf-8")).hexdigest()
    return f"{query}&sign={sign}"


def extract_cookie_from_refresh(data: dict) -> str:
    """从刷新响应里拼出 Cookie 字符串（保留接口返回的全部字段）。"""
    cookie_lists = []
    for key in ("cookie_info", "cookieInfo", "cookie"):
        obj = data.get(key)
        if isinstance(obj, dict) and isinstance(obj.get("cookies"), list):
            cookie_lists.append(obj["cookies"])
    if isinstance(data.get("cookies"), list):
        cookie_lists.append(data["cookies"])

    pairs = {}
    for cookies in cookie_lists:
        for c in cookies:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            value = c.get("value")
            if name and value is not None and str(value) != "":
                pairs[name] = str(value)
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def refresh_auth(sess: requests.Session, auth: dict):
    """调用刷新接口，返回 (new_auth, warnings)。成功拿到新 token 后会保留旧状态直到调用方保存。"""
    access_key = (auth.get("access_key") or "").strip()
    refresh_token = (auth.get("refresh_token") or "").strip()
    if not refresh_token:
        raise RuntimeError("缺少 refresh_token")

    params = {
        "access_key": access_key,
        "actionKey": "appkey",
        "appkey": APP_KEY,
        "refresh_token": refresh_token,
        "ts": str(int(time.time())),
    }
    body = sign_params(params)
    r = sess.post(
        REFRESH_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=20,
    )
    try:
        payload = r.json()
    except Exception:
        raise RuntimeError(f"刷新接口返回非 JSON（HTTP {r.status_code}）")

    if payload.get("code") != 0:
        raise RuntimeError(f"刷新失败：code={payload.get('code')} message={payload.get('message') or ''}")

    data = payload.get("data") or {}
    token = data.get("token_info") or data.get("tokenInfo") or data
    new_access = token.get("access_token") or token.get("accessToken") or ""
    new_refresh = token.get("refresh_token") or token.get("refreshToken") or ""
    if not new_access or not new_refresh:
        raise RuntimeError("刷新响应缺少新的 access_token / refresh_token")

    cookie = extract_cookie_from_refresh(data)
    expires_in = token.get("expires_in") or token.get("expiresInSeconds") or 0
    try:
        expires_in = int(expires_in)
    except Exception:
        expires_in = 0

    now = int(time.time())
    expires_at = parse_sessdata_expiry(cookie) or (now + expires_in if expires_in > 0 else 0)
    new_auth = {
        "mid": token.get("mid") or auth.get("mid") or 0,
        "access_key": new_access,
        "refresh_token": new_refresh,
        "cookie": cookie,
        "expires_at": expires_at,
        "updated_at": now,
    }
    warnings = []
    missing = missing_required_cookies(cookie)
    if missing:
        warnings.append(f"刷新响应中的 Cookie 缺少字段：{', '.join(missing)}")
    return new_auth, warnings


# ----------------------------- 主流程 -----------------------------
def ensure_cookie(force_refresh: bool = False) -> str:
    sess = make_session()
    auth, dirty = load_auth()
    cookie = clean_cookie(auth.get("cookie") or "")
    now = int(time.time())
    expires_at = int(auth.get("expires_at") or 0) or parse_sessdata_expiry(cookie)
    if expires_at and auth.get("expires_at") != expires_at:
        auth["expires_at"] = expires_at
        dirty = True

    need_refresh = False
    reason = ""
    if force_refresh:
        need_refresh = True
        reason = "强制刷新"
    elif not cookie:
        need_refresh = True
        reason = "当前没有 Cookie"
    elif expires_at and expires_at - now <= REFRESH_AHEAD_SECONDS:
        need_refresh = True
        reason = f"Cookie 距到期不足 {REFRESH_AHEAD_SECONDS // 86400} 天（到期 {fmt_ts(expires_at)}）"
    else:
        status, detail = check_cookie(sess, cookie)
        if status == "valid":
            print(f"[auth] Cookie 有效（{detail}，到期 {fmt_ts(expires_at) if expires_at else '未知'}）")
        elif status == "invalid":
            need_refresh = True
            reason = f"Cookie 校验未通过（{detail}）"
        else:
            # 网络/接口异常时不贸然轮换 token，先用现有 Cookie 跑
            print(f"[auth] ⚠ 暂时无法校验 Cookie（{detail}），本轮不刷新")

    blocked_until = int(auth.get("refresh_blocked_until") or 0)
    if need_refresh and blocked_until > now:
        print(f"[auth] ⚠ 上次刷新后仍校验失败，{fmt_ts(blocked_until)} 前不重复刷新")
        need_refresh = False

    if need_refresh:
        print(f"[auth] 需要刷新登录态：{reason}")
        # 先把可能来自 Secrets 的初始状态落盘/保留，refresh 成功后会立刻覆盖保存
        if dirty and not force_refresh:
            try:
                save_auth(auth)
                dirty = False
            except Exception as e:
                print(f"[auth] ⚠ 写初始状态失败：{e}")
        try:
            new_auth, warns = refresh_auth(sess, auth)
            save_auth(new_auth)  # 立刻保存轮换后的 refresh_token
            auth = new_auth
            cookie = clean_cookie(auth.get("cookie") or "")
            dirty = False
            print(f"[auth] 刷新成功：新登录态已保存（mid={auth.get('mid')}，到期 {fmt_ts(auth.get('expires_at'))}）")
            for w in warns:
                print(f"[auth] ⚠ {w}")

            if not cookie or missing_required_cookies(cookie):
                print("[auth] ⚠ 新 Cookie 不可用，本轮只能沿用旧 Cookie")
            else:
                status, detail = check_cookie(sess, cookie)
                if status == "valid":
                    print(f"[auth] 新 Cookie 校验有效（{detail}）")
                    if auth.pop("refresh_blocked_until", None) is not None:
                        save_auth(auth)
                else:
                    print(f"[auth] ⚠ 新 Cookie 校验未通过（{detail}），{FAIL_COOLDOWN_SECONDS // 3600} 小时内不重复刷新")
                    auth["refresh_blocked_until"] = int(time.time()) + FAIL_COOLDOWN_SECONDS
                    save_auth(auth)
        except Exception as e:
            print(f"[auth] ⚠ 自动刷新失败：{e}")
            print("[auth] 本轮继续使用旧 Cookie；若仍失效会由 bili_block.py 发提醒邮件")
    elif dirty:
        try:
            save_auth(auth)
            print(f"[auth] 初始登录态已保存到 {os.path.basename(auth_file())}")
        except Exception as e:
            print(f"[auth] ⚠ 保存登录态失败：{e}")

    if not cookie:
        cookie = clean_cookie(os.environ.get("BILI_COOKIE", ""))
    return cookie


def export_github_env(cookie: str):
    """给后续步骤（bili_block.py）注入新的 BILI_COOKIE。"""
    path = os.environ.get("GITHUB_ENV")
    if not path or not cookie:
        return
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{cookie}")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"BILI_COOKIE={cookie}\n")
    print("[auth] 已将最新 Cookie 写入 GITHUB_ENV（BILI_COOKIE）")


def mask_secrets_in_actions(auth: dict):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for key in ("access_key", "refresh_token", "cookie"):
        val = auth.get(key)
        if val:
            print(f"::add-mask::{val}")


def main():
    ap = argparse.ArgumentParser(description="B站 APP 登录态检查与自动续期")
    ap.add_argument("--force-refresh", action="store_true", help="忽略当前 Cookie 状态，强制刷新一次")
    ap.add_argument("--state-dir", help="状态目录（默认取 BILI_STATE_DIR 或脚本目录）")
    args = ap.parse_args()
    if args.state_dir:
        os.environ["BILI_STATE_DIR"] = args.state_dir

    try:
        # 提前读取并遮蔽敏感值（仅 GitHub Actions 输出 add-mask 指令）
        raw, _ = load_auth()
        mask_secrets_in_actions(raw)
        cookie = ensure_cookie(force_refresh=args.force_refresh)
        final, _ = load_auth()
        mask_secrets_in_actions(final)
    except Exception as e:
        print(f"[auth] ⚠ 未预期错误：{type(e).__name__}: {e}")
        cookie = clean_cookie(os.environ.get("BILI_COOKIE", ""))
        try:
            with open(auth_file(), "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict) and saved.get("cookie"):
                cookie = clean_cookie(saved["cookie"])
        except Exception:
            pass

    if cookie:
        export_github_env(cookie)
    else:
        print("[auth] ⚠ 当前没有可用 Cookie（后续步骤会按 Cookie 失效处理）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
