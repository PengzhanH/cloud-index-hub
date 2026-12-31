"""Isolated WebView2 login popup for zero-copy-paste OAuth token / Cookie capture.

Run as a short-lived subprocess so each login gets a fresh private WebView2 session
(preventing multi-account cookie collisions) without blocking the main app event loop.

Usage:
    python -m core.auth_capture --platform baidu --out /path/to/result.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BAIDU_PASSPORT_LOGIN_URL = (
    "https://passport.baidu.com/v2/?login&tpl=netdisk&u=https%3A%2F%2Fpan.baidu.com%2F"
)

PLATFORM_AUTH_META: dict[str, dict[str, str]] = {
    "baidu": {
        "entry_url": "https://api.oplist.org/?driver_txt=baiduyun_go&server_use=true",
        "driver_txt": "baiduyun_go",
        "request_path": "/baiduyun/requests?client_uid=&client_key=&driver_txt=baiduyun_go&server_use=true&secret_key=",
        "loading_text": "正在进入百度网盘登录界面（支持微信/QQ/手机验证码）…",
        "title": "百度网盘登录授权（支持微信扫码 / QQ / 手机验证码）",
    },
    "aliyun": {
        "entry_url": "https://api.oplist.org/?driver_txt=alicloud_go&server_use=true",
        "driver_txt": "alicloud_go",
        "request_path": "/alicloud/requests?client_uid=&client_key=&driver_txt=alicloud_go&server_use=true",
        "loading_text": "正在进入阿里云盘官方登录/扫码界面，请稍候…",
        "title": "阿里云盘登录授权（扫码或手机号登录后自动完成）",
    },
    "quark": {
        "entry_url": "https://pan.quark.cn/",
        "driver_txt": "",
        "request_path": "",
        "loading_text": "",
        "title": "夸克网盘登录（扫码进入网盘后自动完成）",
    },
}


def build_auto_redirect_js(
    request_path: str,
    driver_txt: str,
    loading_text: str,
    auto_navigate: bool = True,
) -> str:
    """Set api.oplist.org session cookies and fetch official OAuth URL inside WebView2.

    When auto_navigate=True (Aliyun), redirects straight to the OAuth URL.
    When auto_navigate=False (Baidu), stores the OAuth URL in window.__hubResolvedOAuthUrl
    so Python can first open modern Baidu Passport (WeChat/QQ/SMS) and then jump to OAuth via SSO.
    """
    safe_path = json.dumps(request_path)
    safe_driver = json.dumps(driver_txt)
    safe_text = json.dumps(loading_text)
    nav_flag = "true" if auto_navigate else "false"
    return f"""
(() => {{
  if (window.__hubAutoRedirectStarted) return "already";
  window.__hubAutoRedirectStarted = true;
  window.__hubResolvedOAuthUrl = "";

  try {{
    let overlay = document.getElementById("__hub_loading_overlay");
    if (!overlay && document.body) {{
      overlay = document.createElement("div");
      overlay.id = "__hub_loading_overlay";
      overlay.style.cssText = [
        "position:fixed",
        "inset:0",
        "z-index:2147483647",
        "background:#f8fafc",
        "color:#0f172a",
        "display:flex",
        "flex-direction:column",
        "align-items:center",
        "justify-content:center",
        "gap:14px",
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif",
        "font-size:15px",
        "font-weight:600"
      ].join(";");
      const msg = document.createElement("div");
      msg.id = "__hub_loading_msg";
      msg.textContent = {safe_text};
      const sub = document.createElement("div");
      sub.style.cssText = "font-size:12px;font-weight:400;color:#64748b;";
      sub.textContent = "已自动应用 OpenList 官方默认参数，正在建立安全授权会话…";
      overlay.appendChild(msg);
      overlay.appendChild(sub);
      document.body.appendChild(overlay);
    }}
  }} catch (_e) {{}}

  try {{
    document.cookie = "driver_txt=" + {safe_driver} + "; path=/";
    document.cookie = "server_use=true; path=/";
  }} catch (_e) {{}}

  const runFetch = (attempt) => {{
    fetch({safe_path}, {{
      method: "GET",
      credentials: "include",
      headers: {{ "Content-Type": "application/json" }}
    }})
      .then(r => r.json())
      .then(d => {{
        if (d && typeof d.text === "string" && d.text.startsWith("http")) {{
          window.__hubResolvedOAuthUrl = d.text;
          if ({nav_flag}) {{
            window.location.replace(d.text);
          }}
        }} else if (attempt < 2) {{
          setTimeout(() => runFetch(attempt + 1), 1200);
        }} else {{
          const m = document.getElementById("__hub_loading_msg");
          if (m) m.textContent = "获取官方授权链接失败，请关闭窗口后重试";
        }}
      }})
      .catch(() => {{
        if (attempt < 2) {{
          setTimeout(() => runFetch(attempt + 1), 1200);
        }} else {{
          const m = document.getElementById("__hub_loading_msg");
          if (m) m.textContent = "网络请求超时，请检查网络或关闭窗口后重试";
        }}
      }});
  }};
  runFetch(0);
  return "started";
}})()
"""

# Keep QQ / WeChat OAuth popups inside the WebView2 window instead of escaping to OS browser
STAY_IN_WEBVIEW_JS = r"""
(() => {
  if (window.__hubNoPopupPatched) return "already";
  window.__hubNoPopupPatched = true;
  window.open = function (url) {
    if (url && typeof url === "string") {
      window.location.href = url;
    }
    return window;
  };
  document.addEventListener(
    "click",
    function (ev) {
      const a = ev.target && ev.target.closest && ev.target.closest("a[target='_blank']");
      if (a && a.href && a.href.startsWith("http")) {
        ev.preventDefault();
        window.location.href = a.href;
      }
    },
    true
  );
  return "patched";
})()
"""

# JS snippet to detect populated refresh_token on api.oplist.org
OPLIST_DOM_TOKEN_JS = r"""
(() => {
  try {
    const host = (window.location.hostname || "").toLowerCase();
    if (!host.includes("oplist.org")) return "";

    // 1. Check URL query string or hash
    for (const rawQs of [window.location.search || "", (window.location.hash || "").split("?")[1] || ""]) {
      if (!rawQs) continue;
      const sp = new URLSearchParams(rawQs);
      const qTok = (sp.get("refresh_token") || "").trim();
      if (qTok && qTok !== "undefined" && qTok.length >= 20) return qTok;
    }

    // 2. Inspect textareas/inputs by checking nearby label/sibling/ancestor text
    const isTokenLike = (v) => v && v.length >= 20 && v !== "undefined" && !/\s/.test(v);
    const fields = Array.from(document.querySelectorAll("textarea, input"));
    const tokenTextareas = [];

    for (const el of fields) {
      const val = (el.value || "").trim();
      if (!isTokenLike(val)) continue;
      if (el.tagName === "TEXTAREA") tokenTextareas.push({ el, val });

      const prevText = [
        el.id,
        el.name,
        el.placeholder,
        el.getAttribute("aria-label"),
        el.previousElementSibling?.innerText || "",
        el.parentElement?.previousElementSibling?.innerText || "",
        el.parentElement?.innerText || "",
        el.parentElement?.parentElement?.innerText || "",
      ]
        .join(" ")
        .toLowerCase();

      const hasRefresh =
        prevText.includes("refresh_token") ||
        prevText.includes("refresh token") ||
        prevText.includes("刷新令牌");
      const immediate = [
        el.previousElementSibling?.innerText || "",
        el.parentElement?.previousElementSibling?.innerText || "",
      ]
        .join(" ")
        .toLowerCase();
      const isImmediateAccess =
        (immediate.includes("access token") || immediate.includes("访问令牌")) &&
        !immediate.includes("refresh") &&
        !immediate.includes("刷新");

      if (hasRefresh && !isImmediateAccess) {
        return val;
      }
    }

    // 3. Fallback on api.oplist.org token panel: 1st textarea = Access Token, 2nd textarea = Refresh Token
    if (tokenTextareas.length >= 2) {
      return tokenTextareas[1].val;
    }

    // 4. Fallback: check raw JSON body displaying {"refresh_token": "..."}
    const rawBody = (document.body && document.body.innerText) || "";
    const bodyMatch = rawBody.match(/"refresh_token"\s*:\s*"([^"]{20,})"/);
    if (bodyMatch && bodyMatch[1]) return bodyMatch[1].trim();
  } catch (_e) {}
  return "";
})()
"""

# JS snippet to verify user has finished logging into pan.quark.cn main drive view
QUARK_LOGGED_IN_JS = r"""
(() => {
  try {
    const host = (window.location.hostname || "").toLowerCase();
    const href = window.location.href || "";
    if (!host.includes("pan.quark.cn")) return false;
    if (href.includes("/login") || href.includes("account.quark.cn")) return false;
    const text = (document.body && document.body.innerText) || "";
    return text.includes("全部文件") || text.includes("云文件") || href.includes("/list");
  } catch (_e) {
    return false;
  }
})()
"""


def is_oplist_host(url: str) -> bool:
    """Check strictly by hostname (never query string redirect_uri) whether url is on oplist.org."""
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host == "oplist.org" or host.endswith(".oplist.org")


def extract_refresh_token_from_url(url: str) -> str:
    """Extract refresh_token query parameter from an api.oplist.org callback URL."""
    if not is_oplist_host(url):
        return ""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    vals = qs.get("refresh_token") or []
    for v in vals:
        cleaned = (v or "").strip()
        if cleaned and cleaned.lower() != "undefined" and len(cleaned) >= 20:
            return cleaned
    return ""


def has_baidu_session_cookies(cookie_pairs: list[tuple[str, str]]) -> bool:
    """Return True if Baidu SSO login cookie (BDUSS / BDUSS_BFESS / STOKEN) is present."""
    for k, v in cookie_pairs:
        if (k or "").strip() in ("BDUSS", "BDUSS_BFESS", "STOKEN") and len((v or "").strip()) >= 16:
            return True
    return False


def format_quark_cookies(cookie_pairs: list[tuple[str, str]]) -> str:
    """Build Quark Cookie header string if required authenticated session keys exist."""
    dedup: dict[str, str] = {}
    for k, v in cookie_pairs:
        key = (k or "").strip()
        val = (v or "").strip()
        if key and val:
            dedup[key] = val

    # Quark web login sets __pus together with session keys like __puus / b-user-id / __kp / kps
    has_auth = "__pus" in dedup and any(
        k in dedup for k in ("__puus", "b-user-id", "__kp", "kps", "vcode")
    )
    if not has_auth:
        return ""
    return "; ".join(f"{k}={v}" for k, v in dedup.items())


def _extract_cookies_from_webview(window: Any, domain_filter: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    try:
        raw_cookies = window.get_cookies() or []
    except Exception:
        return pairs

    for item in raw_cookies:
        # pywebview returns list[SimpleCookie] or cookie-like objects depending on version
        if hasattr(item, "items"):
            for key, morsel in item.items():
                dom = str(morsel.get("domain", "") if hasattr(morsel, "get") else "").lower()
                if domain_filter and dom and domain_filter not in dom:
                    continue
                val = getattr(morsel, "value", str(morsel))
                pairs.append((str(key), str(val)))
        elif hasattr(item, "key") and hasattr(item, "value"):
            dom = str(getattr(item, "domain", "") or "").lower()
            if domain_filter and dom and domain_filter not in dom:
                continue
            pairs.append((str(item.key), str(item.value)))
    return pairs


def run_capture(platform: str, out_path: Path, timeout_seconds: int = 300) -> int:
    plat = platform.strip().lower()
    if plat not in PLATFORM_AUTH_META:
        out_path.write_text(
            json.dumps({"ok": False, "error": f"Unsupported platform: {platform}"}, ensure_ascii=False),
            encoding="utf-8",
        )
        return 2

    try:
        import webview
    except ImportError:
        out_path.write_text(
            json.dumps(
                {"ok": False, "error": "pywebview 未安装，请先运行 pip install pywebview"},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return 1

    meta = PLATFORM_AUTH_META[plat]
    url = meta["entry_url"]
    title = meta["title"]
    request_path = meta["request_path"]
    driver_txt = meta["driver_txt"]
    loading_text = meta["loading_text"]
    result: dict[str, Any] = {"ok": False, "cancelled": True, "credential": "", "error": ""}
    done_event = threading.Event()
    visited_provider = False
    start_hidden = plat in ("baidu", "aliyun")
    window_shown = not start_hidden
    baidu_oauth_url = ""
    baidu_jumped_to_passport = False
    baidu_jumped_to_oauth = False

    window = webview.create_window(
        title=title,
        url=url,
        width=1120,
        height=780,
        resizable=True,
        hidden=start_hidden,
    )

    def _ensure_shown() -> None:
        nonlocal window_shown
        if not window_shown:
            window_shown = True
            try:
                window.show()
            except Exception:
                pass

    def _finish_with_token(tok: str) -> None:
        if done_event.is_set():
            return
        result["ok"] = True
        result["cancelled"] = False
        result["credential"] = tok
        done_event.set()
        try:
            window.destroy()
        except Exception:
            pass

    def _maybe_jump_baidu_oauth(cur_url: str) -> bool:
        nonlocal baidu_jumped_to_oauth
        if plat != "baidu" or not baidu_oauth_url or baidu_jumped_to_oauth:
            return False
        cur_host = (urlparse(cur_url).hostname or "").lower()
        # Trigger as soon as we are on any baidu.com host (passport/phoenix/pan) except openapi
        if not (cur_host == "baidu.com" or cur_host.endswith(".baidu.com")):
            return False
        if cur_host == "openapi.baidu.com":
            return False

        # Keep QQ/WeChat login links inside this WebView2 window instead of opening external browser
        try:
            window.evaluate_js(STAY_IN_WEBVIEW_JS)
        except Exception:
            pass

        low_url = cur_url.lower()
        baidu_cookies = _extract_cookies_from_webview(window, "baidu.com")
        if (cur_host == "pan.baidu.com" and "/disk/" in low_url) or has_baidu_session_cookies(
            baidu_cookies
        ):
            baidu_jumped_to_oauth = True
            try:
                window.load_url(baidu_oauth_url)
            except Exception:
                pass
            return True
        return False

    def _on_closed() -> None:
        done_event.set()

    def _on_loaded() -> None:
        nonlocal visited_provider
        if done_event.is_set() or plat not in ("baidu", "aliyun"):
            return
        try:
            cur_url = window.get_current_url() or ""
        except Exception:
            return

        # 1. Capture immediately if callback returned refresh_token
        tok = extract_refresh_token_from_url(cur_url)
        if tok:
            _finish_with_token(tok)
            return

        low = cur_url.lower()
        on_oplist = is_oplist_host(cur_url)

        # 2. Left api.oplist.org onto official Baidu/Aliyun login page -> show immediately!
        if low.startswith("http") and not on_oplist:
            visited_provider = True
            _ensure_shown()
            _maybe_jump_baidu_oauth(cur_url)
            return

        # 2b. Returned to api.oplist.org after user approved -> hide immediately so user never sees token page flash
        if on_oplist and visited_provider:
            try:
                window.hide()
            except Exception:
                pass
            return

        # 3. Initial entry on api.oplist.org -> set cookies and resolve official OAuth URL
        if (
            request_path
            and on_oplist
            and not visited_provider
            and "/callback" not in low
            and "refresh_token=" not in low
        ):
            try:
                window.evaluate_js(
                    build_auto_redirect_js(
                        request_path,
                        driver_txt,
                        loading_text,
                        auto_navigate=(plat != "baidu"),
                    )
                )
            except Exception:
                pass

    window.events.closed += _on_closed
    window.events.loaded += _on_loaded

    def _poll_loop() -> None:
        nonlocal visited_provider, baidu_oauth_url, baidu_jumped_to_passport, baidu_jumped_to_oauth
        started_at = time.time()
        deadline = started_at + timeout_seconds
        while not done_event.is_set() and time.time() < deadline:
            time.sleep(0.35)
            if done_event.is_set():
                break
            try:
                cur_url = window.get_current_url() or ""
            except Exception:
                continue

            if plat in ("baidu", "aliyun"):
                tok = extract_refresh_token_from_url(cur_url)
                if tok and not re.match(r"^(your_|example|placeholder)", tok, re.I):
                    _finish_with_token(tok)
                    return

                low = cur_url.lower()
                on_oplist = is_oplist_host(cur_url)
                cur_host = (urlparse(cur_url).hostname or "").lower()

                if low.startswith("http") and not on_oplist:
                    visited_provider = True
                    _ensure_shown()
                    _maybe_jump_baidu_oauth(cur_url)
                    continue

                # Safety fallback: show loading/error status if redirect takes > 12s
                if not window_shown and (time.time() - started_at) > 12.0:
                    _ensure_shown()

                # Backup trigger only BEFORE visiting provider
                if (
                    request_path
                    and on_oplist
                    and not visited_provider
                    and "/callback" not in low
                    and "refresh_token=" not in low
                ):
                    try:
                        window.evaluate_js(
                            build_auto_redirect_js(
                                request_path,
                                driver_txt,
                                loading_text,
                                auto_navigate=(plat != "baidu"),
                            )
                        )
                    except Exception:
                        pass

                    # For Baidu: once api.oplist.org sets cookies & returns OAuth URL,
                    # open modern Baidu Passport (WeChat/QQ/SMS/QR) first!
                    if plat == "baidu" and not baidu_jumped_to_passport:
                        try:
                            resolved = window.evaluate_js("window.__hubResolvedOAuthUrl || ''")
                            if isinstance(resolved, str) and resolved.startswith("http"):
                                baidu_oauth_url = resolved.strip()
                                baidu_jumped_to_passport = True
                                window.load_url(BAIDU_PASSPORT_LOGIN_URL)
                        except Exception:
                            pass
                    continue

                # Returned to api.oplist.org after provider authorization -> hide immediately & inspect DOM
                if on_oplist and visited_provider:
                    try:
                        window.hide()
                    except Exception:
                        pass
                    try:
                        dom_tok = window.evaluate_js(OPLIST_DOM_TOKEN_JS)
                        if isinstance(dom_tok, str) and len(dom_tok.strip()) >= 20:
                            clean_tok = dom_tok.strip()
                            if not re.match(r"^(your_|example|placeholder)", clean_tok, re.I):
                                _finish_with_token(clean_tok)
                                return
                    except Exception:
                        pass

            elif plat == "quark":
                try:
                    logged_in = bool(window.evaluate_js(QUARK_LOGGED_IN_JS))
                except Exception:
                    logged_in = False
                if logged_in:
                    pairs = _extract_cookies_from_webview(window, "quark.cn")
                    cookie_str = format_quark_cookies(pairs)
                    if cookie_str:
                        result["ok"] = True
                        result["cancelled"] = False
                        result["credential"] = cookie_str
                        done_event.set()
                        try:
                            window.destroy()
                        except Exception:
                            pass
                        return

        if not done_event.is_set():
            result["cancelled"] = False
            result["error"] = "等待授权超时（5 分钟），请重试"
            done_event.set()
            try:
                window.destroy()
            except Exception:
                pass

    def _start_poller() -> None:
        t = threading.Thread(target=_poll_loop, daemon=True)
        t.start()

    # private_mode=True guarantees isolated cookies per login popup (zero multi-account clash)
    webview.start(_start_poller, gui="edgechromium", private_mode=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0 if result["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated WebView2 auth capture helper")
    parser.add_argument("--platform", required=True, choices=("baidu", "aliyun", "quark"))
    parser.add_argument("--out", required=True, help="Output JSON file path")
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    return run_capture(args.platform, Path(args.out), timeout_seconds=args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
