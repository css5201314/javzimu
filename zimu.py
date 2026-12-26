#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
javzimu.com 番号字幕批量下载工具（核心引擎 / 命令行）

功能
----
1. 批量输入番号（命令行 / 文本文件 / 标准输入），自动规范化（roe001 -> ROE-001）。
2. 自动破解图片验证码：站点验证码是 SVG，字符以 <text> 节点明文存在，
   按 x 坐标排序即为答案，准确率 100%，无需 OCR / 打码平台。
3. 自动维持搜索额度：验证一次 = 5 次搜索；额度耗尽或触发 Cloudflare Turnstile
   时自动重新取验证码并验证，全程无需人工干预。
4. 搜索并解析结果，按番号过滤 + 去重 + 打分挑选最佳字幕。
5. 批量下载字幕文件（.srt / .ass）到指定目录，带重试与限速。
6. 支持 --list 只列不下载、--json 输出、--all 下载全部版本、断点续传（跳过已存在）。

仅使用 Python 标准库，零第三方依赖。Python 3.8+。

作者备注：接口逆向自站点前端 bundle，若站点改版需相应调整。
"""

from __future__ import annotations

import argparse
import base64
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence

DEFAULT_BASE = "https://javzimu.com"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# 站点每次通过验证码后可进行的搜索次数
SEARCH_QUOTA_PER_CAPTCHA = 5

# 站点限流策略（服务端通过 RateLimit-* 响应头公布，这里是兜底默认值）
#   RateLimit-Limit: 10
#   RateLimit-Policy: 10;w=60      -> 所有接口共享：每 60 秒 10 次请求
DEFAULT_RATE_LIMIT = 10
DEFAULT_RATE_WINDOW = 60.0
# 留出安全余量，避免正好卡在边界上被 429
RATE_SAFETY_MARGIN = 1

# 每个番号大致消耗的请求数：1 搜索 + 1 下载 + 2/5 验证码开销
REQUESTS_PER_CODE = 2.4

# 兜底源 subtitlecat 的语言代码 -> 中文名（不硬依赖 subtitlecat 模块）
SC_LANG_NAMES = {
    "zh-TW": "繁中", "zh-CN": "简中", "zh-HK": "繁中(港)", "zh": "中文",
}
# 兜底时的语言优先顺序：先繁体，再简体
DEFAULT_FALLBACK_LANGS = "zh-TW,zh-CN"


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def normalize_code(raw: str) -> str:
    """把各种写法的番号规范化为站点更容易命中的形式。

    roe001 / ROE 001 / roe_001  ->  ROE-001
    MIDV-001                    ->  MIDV-001
    fc2ppv1234567               ->  FC2-PPV-1234567 (尽力而为)
    """
    s = (raw or "").strip()
    if not s:
        return ""
    # 全角转半角
    s = s.translate(str.maketrans(
        "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ",
        "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    ))
    s = re.sub(r"[\s_]+", "-", s).upper()
    s = re.sub(r"-{2,}", "-", s).strip("-")
    if "-" not in s:
        m = re.fullmatch(r"([A-Z]+)(\d+)", s)
        if m:
            s = f"{m.group(1)}-{m.group(2)}"
        else:
            m = re.fullmatch(r"(FC2)(PPV)(\d+)", s)
            if m:
                s = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return s


def code_variants(code: str) -> List[str]:
    """返回一个番号的若干等价写法，用于兜底重试。"""
    out = [code]
    nospace = code.replace("-", "")
    if nospace and nospace != code:
        out.append(nospace)
    if code.startswith("FC2-") and code.count("-") == 1:
        parts = code.split("-")
        if len(parts) == 2 and parts[1].startswith("PPV"):
            out.append(f"{parts[0]}-{parts[1]}")
    # 去重保序
    seen, res = set(), []
    for c in out:
        if c and c not in seen:
            seen.add(c)
            res.append(c)
    return res


# --------------------------------------------------------------------------- #
# 范围表达式（如 ROE-001至ROE-560）
# --------------------------------------------------------------------------- #
# 单个范围最多展开多少个番号，防止误输入把内存/时间打爆
MAX_RANGE_SIZE = 3000

# 范围分隔符：至 / 到 / ~ / ～ / .. / — 等
_RANGE_SEP_RE = re.compile(r"\s*(?:至|到|~|～|\.\.|—|－|–|→)\s*")
# 拆出「前缀 + 数字」，例如 ROE-001 -> ('ROE', 1, 3)
_CODE_PARTS_RE = re.compile(r"^([A-Za-z0-9\-_]*?)[\s\-_]*(\d+)$")


def _code_parts(s: str):
    """'ROE-001' -> ('ROE', 1, 3)。解析不出来返回 None。"""
    m = _CODE_PARTS_RE.match((s or "").strip())
    if not m:
        return None
    return m.group(1).strip(" -_"), int(m.group(2)), len(m.group(2))


def expand_range(token: str, max_size: int = MAX_RANGE_SIZE) -> Optional[List[str]]:
    """把范围表达式展开成番号列表；不是范围表达式则返回 None。

    支持的写法：
        ROE-001至ROE-560      ROE-001到ROE-560
        ROE-001~ROE-560       ROE-001..ROE-560
        ROE-001-ROE-560       （连字符连接两个完整番号）
        ROE-001至560          ROE-001~560      （结尾只写数字）
    序号补零宽度按两侧较宽的一边对齐，例如 ROE-01至ROE-560 -> ROE-001…ROE-560。

    展开数量超过 max_size 时抛 ValueError。
    """
    t = (token or "").strip()
    if not t:
        return None

    left: Optional[str] = None
    right: Optional[str] = None

    # 形式 A：显式分隔符
    parts = [p.strip() for p in _RANGE_SEP_RE.split(t) if p.strip()]
    if len(parts) == 2:
        left, right = parts

    # 形式 B：ROE-001-ROE-560（两段都是「前缀+数字」）
    if left is None:
        m = re.fullmatch(
            r"([A-Za-z][A-Za-z0-9\-_]*?)[\-_ ]?(\d+)\s*[-–—]\s*"
            r"([A-Za-z][A-Za-z0-9\-_]*?)[\-_ ]?(\d+)", t)
        if m:
            left, right = f"{m.group(1)}-{m.group(2)}", f"{m.group(3)}-{m.group(4)}"

    # 形式 C：ROE-001-560（结尾只写数字）
    if left is None:
        m = re.fullmatch(r"(.+?)[\-_ ]?(\d+)\s*[-–—]\s*(\d+)", t)
        if m and _CODE_PARTS_RE.match(f"{m.group(1)}-{m.group(2)}"):
            left, right = f"{m.group(1)}-{m.group(2)}", m.group(3)

    if left is None or right is None:
        return None

    lp, rp = _code_parts(left), _code_parts(right)
    if not lp or not rp:
        return None
    p1, n1, w1 = lp
    p2, n2, w2 = rp
    if p1 and p2 and p1.upper() != p2.upper():
        return None                     # 两侧前缀不一致，不当范围处理
    prefix = p1 or p2
    if not prefix:
        return None                     # 纯数字范围没有意义
    if n1 > n2:
        n1, n2 = n2, n1
    count = n2 - n1 + 1
    if count > max_size:
        raise ValueError(
            f"范围过大：{token} 会展开出 {count} 个番号，超过上限 {max_size}。"
            f"请拆分后再试，或用 --max-range 调整上限。")
    width = max(w1, w2)
    return [f"{prefix.upper()}-{i:0{width}d}" for i in range(n1, n2 + 1)]


def parse_codes_from_lines(lines: Iterable[str],
                           max_range: int = MAX_RANGE_SIZE) -> List[str]:
    """解析多行输入 -> 规范化去重后的番号列表。

    每行支持：范围表达式、`#` 注释、逗号/分号/空格分隔多个。
    """
    out: List[str] = []
    seen = set()

    def add(code: str) -> None:
        code = normalize_code(code)
        if code and code not in seen:
            seen.add(code)
            out.append(code)

    for raw in lines:
        line = re.split(r"[#＃]", raw)[0].strip()
        if not line:
            continue

        # 整行先按范围解析（这样 "ROE-001 至 ROE-560" 带空格也能识别）
        rng = expand_range(line, max_range)
        if rng:
            for c in rng:
                add(c)
            continue

        for piece in re.split(r"[,，;；\s]+", line):
            if not piece:
                continue
            rng = expand_range(piece, max_range)
            if rng:
                for c in rng:
                    add(c)
            else:
                add(piece)
    return out


def solve_svg_captcha(svg_text: str) -> str:
    """从验证码 SVG 中还原答案。

    站点把每个字符渲染为一个 <text x=... >字符</text>，按 x 坐标排序拼接即答案。
    """
    items = []
    for attrs, text in re.findall(r"<text([^>]*)>(.*?)</text>", svg_text, flags=re.S):
        mx = re.search(r'\bx="([-\d.]+)"', attrs)
        x = float(mx.group(1)) if mx else 0.0
        # 去掉可能的实体/标签残留
        ch = re.sub(r"<[^>]+>", "", text)
        ch = (ch.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                .replace("&quot;", '"').replace("&#39;", "'")).strip()
        if ch:
            items.append((x, ch))
    items.sort(key=lambda t: t[0])
    return "".join(c for _, c in items)


def sanitize_filename(name: str) -> str:
    """清理文件名中的非法字符（兼容 Windows）。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" .")
    return name or "subtitle"


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n}B"


def effective_rate_per_minute(max_rate: int = 0) -> float:
    """按站点限流策略算出每分钟可用的请求数（留出安全余量）。"""
    limit = max_rate if max_rate > 0 else DEFAULT_RATE_LIMIT
    return max(1, limit - RATE_SAFETY_MARGIN) * 60.0 / DEFAULT_RATE_WINDOW


def human_minutes(minutes: float) -> str:
    if minutes < 1:
        return "不到 1 分钟"
    if minutes < 60:
        return f"{minutes:.0f} 分钟"
    h, m = divmod(int(round(minutes)), 60)
    return f"{h} 小时 {m} 分" if m else f"{h} 小时"


def human_duration(ms: int) -> str:
    """毫秒 -> H:MM:SS（0 表示未知）。"""
    if not ms or ms <= 0:
        return "--:--"
    total = ms // 1000
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class Subtitle:
    """一条字幕搜索结果。"""
    code: str                 # 请求的番号
    name: str                 # 原始文件名，如 MIDV-001.srt
    ext: str                  # srt / ass
    cid: str
    gcid: str
    duration: int
    extra_name: str
    mt: int
    ts: int
    sig: str
    score: int = 0            # 内部排序分（越大越优先）
    exact: bool = False       # 文件名是否精确包含所搜番号

    @property
    def download_url(self) -> str:
        q = urllib.parse.urlencode({
            "cid": self.cid,
            "ext": self.ext,
            "name": self.name,
            "_ts": self.ts,
            "_sig": self.sig,
        })
        return f"/api/download?{q}"


@dataclass
class CodeResult:
    """一个番号的整体处理结果。"""
    code: str
    status: str = "pending"       # ok / empty / error
    message: str = ""
    found: int = 0
    saved: List[str] = field(default_factory=list)
    subtitles: List[Subtitle] = field(default_factory=list)


class CaptchaError(RuntimeError):
    """验证码无法自动通过。"""


class RateLimited(RuntimeError):
    """被限流，需要退避重试。"""


# --------------------------------------------------------------------------- #
# 核心客户端
# --------------------------------------------------------------------------- #
class JavzimuClient:
    """javzimu.com 接口客户端，封装验证码自动处理与下载。"""

    def __init__(
        self,
        base: str = DEFAULT_BASE,
        delay: float = 1.2,
        timeout: int = 45,
        retries: int = 4,
        proxy: Optional[str] = None,
        log: Optional[Callable[[str], None]] = None,
        stop_event: Optional[threading.Event] = None,
        loose: bool = False,
        rate_limit: int = 0,
    ) -> None:
        self.base = base.rstrip("/")
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.retries = max(1, retries)
        self.loose = loose
        self.log = log or (lambda m: None)
        self.stop_event = stop_event or threading.Event()
        self._lock = threading.Lock()

        cj = http.cookiejar.CookieJar()
        handlers: List[urllib.request.BaseHandler] = [urllib.request.HTTPCookieProcessor(cj)]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        self._opener = urllib.request.build_opener(*handlers)
        self._opener.addheaders = [
            ("User-Agent", DEFAULT_UA),
            ("Referer", self.base + "/"),
            ("Origin", self.base),
            ("Accept", "*/*"),
            ("Accept-Language", "zh-CN,zh;q=0.9"),
        ]
        self._remaining = 0        # 当前验证码剩余搜索次数
        self._captcha_count = 0    # 累计自动通过验证码次数

        # ---- 限流控制（按服务端 RateLimit-* 响应头自我节流）----
        self._rl_limit = DEFAULT_RATE_LIMIT        # 窗口内请求上限
        self._rl_window = DEFAULT_RATE_WINDOW      # 窗口秒数
        self._rl_remaining: Optional[int] = None   # 服务端报告的剩余额度
        self._rl_reset_at = 0.0                    # 窗口重置的本地时间戳
        self._req_times: List[float] = []          # 本地滑动窗口内的请求时间
        self._last_throttle_log = 0.0              # 上次打印限速提示的时间
        self._rl_learned = False                   # 是否已从响应头学到真实策略
        self._rl_forced = rate_limit > 0           # 用户是否手动指定了速率
        if self._rl_forced:
            self._rl_limit = rate_limit

    # ---------------------------- 基础请求 ---------------------------- #
    def _stopped(self) -> bool:
        return self.stop_event.is_set()

    def _sleep(self, sec: float) -> None:
        """可被 stop_event 打断的睡眠。"""
        end = time.time() + sec
        while time.time() < end:
            if self._stopped():
                return
            time.sleep(min(0.2, max(0.0, end - time.time())))

    def _read_rate_limit(self, headers) -> None:
        """从响应头学习服务端的限流策略与剩余额度。

        站点返回标准 IETF 限流头：
            RateLimit-Limit: 10
            RateLimit-Policy: 10;w=60
            RateLimit-Remaining: 7
            RateLimit-Reset: 42        （还有多少秒窗口重置）
        """
        if not headers:
            return
        try:
            get = headers.get
            limit = get("RateLimit-Limit")
            policy = get("RateLimit-Policy")
            remaining = get("RateLimit-Remaining")
            reset = get("RateLimit-Reset")

            if not self._rl_forced:
                if policy:
                    m = re.match(r"\s*(\d+)\s*;\s*w\s*=\s*(\d+)", str(policy))
                    if m:
                        self._rl_limit = int(m.group(1))
                        self._rl_window = float(m.group(2))
                        self._rl_learned = True
                elif limit:
                    self._rl_limit = int(limit)
                    self._rl_learned = True

            if remaining is not None:
                self._rl_remaining = int(remaining)
            if reset is not None:
                self._rl_reset_at = time.time() + float(reset)
        except Exception:
            pass

    def _throttle(self) -> None:
        """请求前自我节流，确保不超过站点公布的额度。

        本地维护一个与服务端同规格的滑动窗口：窗口内请求数达到
        `limit - 安全余量` 时，睡到最早那次请求滑出窗口为止。
        这样能跑满额度又不会撞 429，比盲目指数退避高效得多。
        """
        limit = max(1, self._rl_limit or DEFAULT_RATE_LIMIT)
        window = self._rl_window or DEFAULT_RATE_WINDOW
        budget = max(1, limit - RATE_SAFETY_MARGIN)

        # 服务端明确说没额度了 -> 直接等到它说的时间
        now = time.time()
        if self._rl_remaining is not None and self._rl_remaining <= 0 \
                and self._rl_reset_at > now:
            wait = self._rl_reset_at - now + 0.3
            self._log_throttle(wait, limit, window)
            self._sleep(wait)

        # 本地滑动窗口
        now = time.time()
        self._req_times = [t for t in self._req_times if now - t <= window]
        if len(self._req_times) >= budget:
            wait = window - (now - self._req_times[0]) + 0.3
            if wait > 0:
                self._log_throttle(wait, limit, window)
                self._sleep(wait)
                now = time.time()
                self._req_times = [t for t in self._req_times if now - t <= window]
        self._req_times.append(time.time())

    def _log_throttle(self, wait: float, limit: int, window: float) -> None:
        """限速提示不要刷屏：超过 3 秒且距上次提示 30 秒以上才打印。"""
        now = time.time()
        if wait >= 3 and now - self._last_throttle_log >= 30:
            self._last_throttle_log = now
            self.log(f"    · 站点限速 {limit} 次/{window:.0f} 秒，额度用满，"
                     f"等待 {wait:.0f}s 后继续")

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        raw: bool = False,
    ):
        """发一个请求，返回 (status, body)。body 为 bytes(raw=True) 或 str。"""
        url = path if path.startswith("http") else self.base + path
        last_err: Optional[Exception] = None
        last_429 = None
        for attempt in range(self.retries):
            if self._stopped():
                raise RuntimeError("已取消")
            # 请求前先按站点公布的额度自我节流，避免撞 429
            self._throttle()
            req = urllib.request.Request(url, data=data, method=method)
            for k, v in (headers or {}).items():
                req.add_header(k, v)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    body = resp.read()
                    self._read_rate_limit(resp.headers)
                    return resp.status, (body if raw else body.decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                body = e.read()
                self._read_rate_limit(e.headers)
                if e.code == 429:
                    # 万一还是撞上了，严格按服务端给的 Retry-After 等待
                    last_429 = (e.code, body if raw else body.decode("utf-8", "replace"))
                    wait = self._parse_retry_after(e.headers)
                    if wait is None:
                        wait = min(15.0 * (attempt + 1), 70.0)
                    self.log(f"    · 触发站点限流，按服务端要求等待 {wait:.0f}s 后重试")
                    self._rl_remaining = 0
                    self._rl_reset_at = time.time() + wait
                    self._sleep(wait)
                    continue
                if e.code in (500, 502, 503, 504):
                    last_err = e
                    self._sleep(min(2 ** attempt, 8))
                    continue
                return e.code, (body if raw else body.decode("utf-8", "replace"))
            except Exception as e:  # 网络抖动 / 超时 / 连接重置
                last_err = e
                wait = min(2 ** attempt, 8)
                self.log(f"    ! 网络异常({type(e).__name__})，{wait}s 后重试 {attempt + 1}/{self.retries}")
                self._sleep(wait)
        if last_429 is not None:
            return last_429
        raise RuntimeError(f"请求失败：{last_err}")

    @staticmethod
    def _parse_retry_after(headers) -> Optional[float]:
        """读取 429 响应里的 Retry-After（秒），加一点缓冲。"""
        if not headers:
            return None
        try:
            ra = headers.get("Retry-After")
            if ra is None:
                return None
            return max(0.0, float(ra)) + 0.5
        except Exception:
            return None

    # ---------------------------- 验证码 ---------------------------- #
    def solve_captcha(self) -> bool:
        """获取验证码 -> 自动识别 -> 提交验证。成功返回 True。"""
        if self._stopped():
            return False
        attempts = max(self.retries + 2, 8)
        for attempt in range(attempts):
            if self._stopped():
                return False
            try:
                status, body = self.request("/api/captcha/challenge")
                if status != 200:
                    info = self._json(body)
                    if status == 429:
                        # 验证码接口限流：指数退避，耐心重试
                        wait = min(6 * (attempt + 1), 45)
                        self.log(f"    ! 验证码接口限流(429)，退避 {wait}s 后重试")
                        self._sleep(wait)
                        continue
                    if info.get("captcha_blocked") and info.get("blocked_until"):
                        wait = max(0, (info["blocked_until"] / 1000.0) - time.time())
                        wait = min(wait, 60)
                        self.log(f"    ! 验证码被临时封禁，等待 {wait:.0f}s")
                        self._sleep(wait + 1)
                        continue
                    self.log(f"    ! 获取验证码失败 HTTP {status}")
                    self._sleep(min(3 * (attempt + 1), 20))
                    continue

                info = self._json(body)
                cid = info.get("captchaId")
                image = info.get("image", "")
                if not cid or "," not in image:
                    self.log("    ! 验证码响应异常")
                    self._sleep(2)
                    continue

                svg = base64.b64decode(image.split(",", 1)[1]).decode("utf-8", "replace")
                answer = solve_svg_captcha(svg)
                if not answer:
                    self.log("    ! 验证码解析为空，重试")
                    self._sleep(1)
                    continue

                payload = json.dumps({"captchaId": cid, "answer": answer}).encode()
                st, rb = self.request(
                    "/api/captcha/verify", method="POST", data=payload,
                    headers={"Content-Type": "application/json"},
                )
                rinfo = self._json(rb)
                if st == 200 and rinfo.get("success"):
                    self._captcha_count += 1
                    self._remaining = int(rinfo.get("remaining") or SEARCH_QUOTA_PER_CAPTCHA)
                    self.log(f"    √ 验证码自动通过：{answer}（剩余搜索 {self._remaining} 次）")
                    return True
                self.log(f"    ! 验证码校验未通过（{rinfo.get('error', rb[:80])}），重新获取")
                self._sleep(1)
            except Exception as e:
                self.log(f"    ! 验证码流程异常：{e}")
                self._sleep(2)
        raise CaptchaError("验证码自动通过失败，可能站点已改版或 IP 被限制")

    def ensure_quota(self) -> None:
        """确保有可用搜索额度。"""
        with self._lock:
            if self._remaining <= 0:
                self.solve_captcha()

    # ---------------------------- 搜索 ---------------------------- #
    @staticmethod
    def _json(body) -> dict:
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        try:
            obj = json.loads(body)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def search(self, code: str) -> List[Subtitle]:
        """搜索一个番号，返回解析后的字幕列表（已按相关度过滤排序）。"""
        last_error = ""
        for variant in code_variants(code):
            if self._stopped():
                raise RuntimeError("已取消")
            subtitles, err = self._search_once(variant, code)
            if subtitles:
                return subtitles
            if err == "empty":
                last_error = "empty"
                continue
            if err:
                last_error = err
        if last_error == "empty":
            return []
        if last_error:
            raise RuntimeError(last_error)
        return []

    def _search_once(self, query: str, orig_code: str):
        """执行一次搜索请求，返回 (列表, 错误标识)。错误标识 'empty' 表示确实无结果。"""
        for round_no in range(self.retries + 2):
            if self._stopped():
                raise RuntimeError("已取消")
            self.ensure_quota()
            path = "/api/search?" + urllib.parse.urlencode({"name": query})
            try:
                status, body = self.request(path)
            except Exception as e:
                raise RuntimeError(str(e))
            info = self._json(body)

            if status == 200 and "data" in info:
                with self._lock:
                    self._remaining = max(0, self._remaining - 1)
                return self._parse_results(info.get("data") or [], orig_code), None

            err_text = str(info.get("error", body))[:120]
            if info.get("captcha_required") or info.get("turnstile_required") or status in (401, 403):
                self.log(f"    · 触发验证（{err_text}），自动重新验证…")
                with self._lock:
                    self._remaining = 0
                self.solve_captcha()
                continue
            if "too many" in err_text.lower() or status == 429:
                wait = min(5 * (round_no + 1), 30)
                self.log(f"    · 请求过于频繁，退避 {wait}s")
                self._sleep(wait)
                with self._lock:
                    self._remaining = 0
                continue
            if info.get("captcha_blocked"):
                self._sleep(10)
                continue
            # 其它错误
            return [], err_text or f"HTTP {status}"
        return [], "重试次数用尽"

    def _parse_results(self, rows: Sequence[dict], code: str) -> List[Subtitle]:
        """把原始结果转成 Subtitle，严格按番号过滤 + 去重 + 打分排序。

        站点搜索是模糊分词匹配，搜 ROE-001 会返回一堆毫不相关的综艺字幕
        （例如 RunningMan ... E001）。因此必须做「文件名精确包含番号」的强过滤，
        否则会把无关字幕当成结果下载下来。
        """
        norm = code.replace("-", "").upper()
        subs: List[Subtitle] = []
        seen = set()
        for r in rows:
            try:
                name = str(r.get("name", ""))
                cid = str(r.get("cid") or r.get("gcid") or "")
                ext = str(r.get("ext", "")).lower()
                if not cid or not ext:
                    continue
                key = (cid, name, ext)
                if key in seen:
                    continue
                seen.add(key)
                s = Subtitle(
                    code=code,
                    name=name,
                    ext=ext,
                    cid=cid,
                    gcid=str(r.get("gcid") or cid),
                    duration=int(r.get("duration") or 0),
                    extra_name=str(r.get("extra_name") or ""),
                    mt=int(r.get("mt") or 0),
                    ts=int(r.get("_ts") or 0),
                    sig=str(r.get("_sig") or ""),
                )
                s.exact = bool(norm) and norm in s.name.replace("-", "").upper()
                s.score = self._score(s, norm)
                subs.append(s)
            except Exception:
                continue

        if not subs:
            return []

        matched = [s for s in subs if s.exact]
        if matched:
            pool = matched
        elif self.loose:
            # 宽松模式：没有精确匹配时退回全部结果（有下载到无关字幕的风险）
            pool = subs
        else:
            # 严格模式（默认）：宁可报告「未找到」，也不下载不相关字幕
            return []

        pool.sort(key=lambda s: (-s.score, -s.duration, s.name))
        return pool

    @staticmethod
    def _score(s: Subtitle, norm_code: str) -> int:
        """打分：精确含番号 > 时长有效 > 扩展名偏好。"""
        score = 100 if s.exact else 0
        if s.duration > 0:
            score += 20
        score += 10 if s.ext == "srt" else 6
        stem = s.name.rsplit(".", 1)[0]
        # 纯哈希文件名（无番号）通常是从别处搬运的，稍降权
        if re.fullmatch(r"[0-9A-Fa-f]{32,}", stem):
            score -= 30
        # 规范形如 XXX-123 的文件名加一点分
        if re.fullmatch(r"[A-Za-z0-9]+-\d+", stem.upper()):
            score += 5
        return score

    # ---------------------------- 下载 ---------------------------- #
    def download(self, sub: Subtitle, dest_dir: str, filename: Optional[str] = None) -> str:
        """下载单条字幕，返回保存路径。"""
        os.makedirs(dest_dir, exist_ok=True)
        fname = sanitize_filename(filename or f"{sub.code}.{sub.ext}")
        if not fname.lower().endswith("." + sub.ext):
            fname += "." + sub.ext
        dest = os.path.join(dest_dir, fname)

        for attempt in range(self.retries + 3):
            if self._stopped():
                raise RuntimeError("已取消")
            try:
                status, body = self.request(sub.download_url, raw=True)
            except Exception as e:
                self.log(f"    ! 下载异常：{e}")
                self._sleep(min(2 ** attempt, 12))
                continue
            if status == 200 and body and len(body) > 0:
                tmp = dest + ".part"
                with open(tmp, "wb") as f:
                    f.write(body)
                os.replace(tmp, dest)
                self.log(f"    √ 已保存 {fname}（{human_size(len(body))}）")
                return dest

            info = self._json(body)
            msg = str(info.get("error", f"HTTP {status}"))[:100]
            if info.get("captcha_required") or info.get("turnstile_required"):
                with self._lock:
                    self._remaining = 0
                self.solve_captcha()
                continue
            if status == 429 or "too many" in msg.lower():
                # request() 已按 Retry-After 等待过，这里只需再走一轮
                continue
            self.log(f"    ! 下载失败：{msg}")
            self._sleep(min(1.5 * (attempt + 1), 10))
        raise RuntimeError(f"下载失败：{sub.name}")

    # ---------------------------- 组合流程 ---------------------------- #
    def process_code(
        self,
        code: str,
        dest_dir: str,
        *,
        mode: str = "best",          # best / all
        ext_pref: Optional[str] = None,
        overwrite: bool = False,
        list_only: bool = False,
    ) -> CodeResult:
        """处理单个番号：搜索 -> 挑选 -> 下载。"""
        res = CodeResult(code=code)
        try:
            subs = self.search(code)
        except Exception as e:
            res.status = "error"
            res.message = str(e)
            return res

        if ext_pref:
            filtered = [s for s in subs if s.ext == ext_pref]
            if filtered:
                subs = filtered

        res.found = len(subs)
        res.subtitles = subs
        if not subs:
            res.status = "empty"
            res.message = "未找到字幕"
            return res
        if list_only:
            res.status = "ok"
            res.message = f"找到 {len(subs)} 条"
            return res

        picks = subs if mode == "all" else subs[:1]
        used_names = set()
        failed: List[str] = []
        seq = 0
        for sub in picks:
            if mode == "all":
                # 全部版本按相关度排序，依次编号：CODE_01 / CODE_02 …
                seq += 1
                fname = f"{code}_{seq:02d}.{sub.ext}"
            else:
                fname = f"{code}.{sub.ext}"
            if fname.lower() in used_names:
                continue
            used_names.add(fname.lower())

            dest = os.path.join(dest_dir, fname)
            if os.path.exists(dest) and not overwrite:
                res.saved.append(dest)
                self.log(f"    = 已存在，跳过 {fname}")
                continue
            try:
                self.download(sub, dest_dir, fname)
                res.saved.append(dest)
            except Exception as e:
                failed.append(fname)
                self.log(f"    × {fname} 失败：{e}")

        if res.saved and failed:
            res.status = "partial"
            res.message = f"成功 {len(res.saved)} 个，失败 {len(failed)} 个"
        elif res.saved:
            res.status = "ok"
            res.message = f"已下载 {len(res.saved)} 个文件"
        else:
            res.status = "error"
            res.message = f"全部下载失败（{len(failed)} 个）"
        return res


# --------------------------------------------------------------------------- #
# 命令行入口
# --------------------------------------------------------------------------- #
def read_codes(args) -> List[str]:
    raw: List[str] = []
    if args.codes:
        raw.extend(args.codes)
    if args.file:
        for path in args.file:
            if not os.path.isfile(path):
                print(f"[警告] 文件不存在：{path}", file=sys.stderr)
                continue
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                raw.extend(f.read().splitlines())
    if args.stdin or (not raw and not sys.stdin.isatty()):
        raw.extend(sys.stdin.read().splitlines())

    try:
        return parse_codes_from_lines(raw, max_range=args.max_range)
    except ValueError as e:
        print(f"[错误] {e}", file=sys.stderr)
        raise SystemExit(2)


def init_console() -> None:
    """让 Windows 控制台 / 重定向输出都能正确显示中文。

    - 控制台：切换输出代码页到 UTF-8，避免中文变乱码；
    - 管道/重定向：把 stdout/stderr 编码固定为 UTF-8，
      避免 locale 为 cp936 时输出 UTF-8 中文出现 mojibake 或 UnicodeEncodeError。
    """
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


def make_subtitlecat_client(
    *,
    proxy: Optional[str] = None,
    timeout: int = 45,
    retries: int = 4,
    delay: float = 1.0,
    lang_preference: Optional[Sequence[str]] = None,
    log: Optional[Callable[[str], None]] = None,
    stop_event: Optional[threading.Event] = None,
):
    """延迟导入 subtitlecat 模块并构造客户端；模块缺失时返回 None。

    单独放一个函数，是为了让 zimu.py 在没有 subtitlecat.py 时也能正常工作。
    """
    try:
        from subtitlecat import SubtitleCatClient
    except ImportError:
        return None
    return SubtitleCatClient(
        delay=delay,
        timeout=timeout,
        retries=retries,
        proxy=proxy,
        log=log,
        stop_event=stop_event,
        lang_preference=lang_preference or None,
    )


def parse_lang_list(text: str) -> List[str]:
    """'zh-TW,zh-CN' -> ['zh-TW', 'zh-CN']"""
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="zimu.py",
        description="javzimu.com 番号字幕批量下载工具（自动过验证码）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
示例：
  python zimu.py MIDV-001 SONE-001
  python zimu.py -f codes.txt -o downloads
  python zimu.py -f codes.txt --all --ext srt
  python zimu.py -f codes.txt --list
  type codes.txt | python zimu.py -o downloads
""",
    )
    p.add_argument("codes", nargs="*", help="番号或范围，如 MIDV-001 或 ROE-001至ROE-560")
    p.add_argument("-f", "--file", action="append", metavar="FILE",
                   help="从文本文件读取番号（每行一个，支持 # 注释与范围），可多次指定")
    p.add_argument("--stdin", action="store_true", help="从标准输入读取番号")
    p.add_argument("-o", "--out", default="downloads", help="输出目录（默认 downloads）")
    p.add_argument("--mode", choices=["best", "all"], default="best",
                   help="best=每个番号取最佳一条（默认）；all=下载全部版本")
    p.add_argument("--all", dest="mode", action="store_const", const="all",
                   help="等价于 --mode all")
    p.add_argument("--ext", choices=["srt", "ass"], help="只下载指定格式")
    p.add_argument("--list", dest="list_only", action="store_true", help="只列出结果，不下载")
    p.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 输出结果")
    p.add_argument("--overwrite", action="store_true", help="覆盖已存在的文件")
    p.add_argument("--loose", action="store_true",
                   help="宽松匹配：没有精确匹配时也下载模糊搜索结果（可能下载到无关字幕）")
    p.add_argument("--no-fallback", dest="fallback", action="store_false",
                   help="关闭 subtitlecat 兜底（默认开启：javzimu 缺的番号去 subtitlecat 补中文）")
    p.add_argument("--fallback-lang", default=DEFAULT_FALLBACK_LANGS, metavar="LANGS",
                   help=f"兜底语言优先级，逗号分隔（默认 {DEFAULT_FALLBACK_LANGS}，即先繁体后简体）")
    p.add_argument("--fallback-delay", type=float, default=1.0, metavar="SEC",
                   help="subtitlecat 请求间隔秒数（默认 1.0）")
    p.add_argument("--max-range", type=int, default=MAX_RANGE_SIZE, metavar="N",
                   help=f"单个范围最多展开多少个番号（默认 {MAX_RANGE_SIZE}）")
    p.add_argument("--delay", type=float, default=0.0,
                   help="额外请求间隔秒数（默认 0，程序已按站点限速自动节流）")
    p.add_argument("--max-rate", type=int, default=0, metavar="N",
                   help="每分钟最多请求次数，0=采用站点公布的额度（默认 10 次/分钟）")
    p.add_argument("--timeout", type=int, default=45, help="单请求超时秒数")
    p.add_argument("--retries", type=int, default=4, help="失败重试次数")
    p.add_argument("--proxy", help="代理，如 http://127.0.0.1:7890")
    p.add_argument("--base", default=DEFAULT_BASE, help="站点地址（默认 %(default)s）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    init_console()
    args = build_parser().parse_args(argv)
    codes = read_codes(args)
    if not codes:
        build_parser().print_help()
        print("\n[错误] 没有提供任何番号。", file=sys.stderr)
        return 2

    verbose = not args.as_json
    def log(msg: str) -> None:
        if verbose:
            print(msg, flush=True)

    client = JavzimuClient(
        base=args.base, delay=args.delay, timeout=args.timeout,
        retries=args.retries, proxy=args.proxy, log=log, loose=args.loose,
        rate_limit=args.max_rate,
    )

    rate = effective_rate_per_minute(args.max_rate)
    limit = args.max_rate if args.max_rate > 0 else DEFAULT_RATE_LIMIT
    log(f"共 {len(codes)} 个番号，输出目录：{os.path.abspath(args.out)}")
    log(f"站点限速：{limit} 次请求 / {DEFAULT_RATE_WINDOW:.0f} 秒"
        f"（搜索/验证码/下载共享同一额度），已自动按此节流")
    if len(codes) > 12:
        est = len(codes) * REQUESTS_PER_CODE / rate
        log(f"范围已展开：{codes[0]} … {codes[-1]}（共 {len(codes)} 个）")
        log(f"按此速度预计耗时约 {human_minutes(est)}"
            f"（受站点限速约束，无法更快；中途 Ctrl+C 可中断，已下载的不会重复下）")
    show_phase = args.fallback and not args.list_only
    if show_phase:
        log("=" * 56)
        log(f"【阶段 1/2】javzimu 主源：共 {len(codes)} 个番号")
        log("=" * 56)
    log("首次搜索会先自动完成一次验证码，请稍候…\n")

    results: List[CodeResult] = []
    t0 = time.time()
    for idx, code in enumerate(codes, 1):
        log(f"[{idx}/{len(codes)}] {code}")
        res = client.process_code(
            code, args.out, mode=args.mode, ext_pref=args.ext,
            overwrite=args.overwrite, list_only=args.list_only,
        )
        results.append(res)
        if res.status in ("ok", "partial"):
            log(f"    → {res.message}")
        elif res.status == "empty":
            log("    → 未找到字幕")
        else:
            log(f"    → 失败：{res.message}")
        if args.list_only and res.subtitles:
            for s in res.subtitles[:20]:
                log(f"       · {s.name:42} [{s.ext:3}] 时长 {human_duration(s.duration)}")
        if idx < len(codes):
            time.sleep(max(0.0, args.delay))

    ok = sum(1 for r in results if r.status == "ok")
    partial = sum(1 for r in results if r.status == "partial")
    empty = sum(1 for r in results if r.status == "empty")
    err = sum(1 for r in results if r.status == "error")
    if show_phase:
        log("\n" + "-" * 56)
        log(f"阶段 1 完成：成功 {ok} · 无结果 {empty} · 失败 {err}"
            f" · 耗时 {time.time() - t0:.1f}s")

    # ------------------------------------------------------------------ #
    # 阶段 2：等 javzimu **全部跑完**之后，才去 subtitlecat 补缺失的番号
    # ------------------------------------------------------------------ #
    fb_ok = fb_miss = 0
    if args.fallback and not args.list_only and not client._stopped():
        missing = [r.code for r in results if not r.saved]
        if not missing:
            log("\n所有番号都从 javzimu 拿到了字幕，无需兜底。")
        else:
            langs = parse_lang_list(args.fallback_lang)
            log("\n" + "=" * 56)
            log(f"【阶段 2/2】javzimu 已全部跑完，"
                f"{len(missing)} 个番号没拿到字幕，转 subtitlecat 兜底")
            log(f"语言优先：{'/'.join(SC_LANG_NAMES.get(x, x) for x in langs)}")
            log("=" * 56)
            sc = make_subtitlecat_client(
                proxy=args.proxy, timeout=args.timeout, retries=args.retries,
                delay=args.fallback_delay, lang_preference=langs,
                log=log, stop_event=client.stop_event,
            )
            if sc is None:
                log("! 找不到 subtitlecat 模块，已跳过兜底")
            else:
                for i, code in enumerate(missing, 1):
                    if client._stopped():
                        log(">>> 已停止。")
                        break
                    log(f"[兜底 {i}/{len(missing)}] {code}")
                    try:
                        sub = sc.fetch(code)
                    except Exception as e:
                        log(f"    ! subtitlecat 出错：{e}")
                        sub = None
                    if not sub:
                        fb_miss += 1
                        log("    → subtitlecat 也没有中文字幕")
                        continue
                    dest = os.path.join(args.out, f"{code}.srt")
                    if os.path.exists(dest) and not args.overwrite:
                        fb_ok += 1
                        log("    = 已存在，跳过")
                        continue
                    try:
                        os.makedirs(args.out, exist_ok=True)
                        tmp = dest + ".part"
                        with open(tmp, "wb") as f:
                            f.write(sub.content)
                        os.replace(tmp, dest)
                        fb_ok += 1
                        log(f"    √ 已保存 {code}.srt（"
                            f"{SC_LANG_NAMES.get(sub.lang, sub.lang)}，"
                            f"{human_size(len(sub.content))}）"
                            f"来源《{sub.source_title[:36]}》")
                    except Exception as e:
                        fb_miss += 1
                        log(f"    ! 保存失败：{e}")
                log(f"subtitlecat 兜底完成：成功 {fb_ok} · 仍缺 {fb_miss}")

    log("\n" + "=" * 56)
    log(f"javzimu：成功 {ok} · 部分成功 {partial} · 无结果 {empty} · 失败 {err}")
    if args.fallback and not args.list_only and (fb_ok or fb_miss):
        log(f"subtitlecat 兜底：补到 {fb_ok} · 仍缺 {fb_miss}")
    log(f"耗时 {time.time() - t0:.1f}s · 自动通过验证码 {client._captcha_count} 次")
    if not args.list_only:
        log(f"文件目录：{os.path.abspath(args.out)}")
    log("=" * 56)

    if args.as_json:
        print(json.dumps({
            "ok": ok, "partial": partial, "empty": empty, "error": err,
            "captcha_passed": client._captcha_count,
            "results": [{
                "code": r.code, "status": r.status, "message": r.message,
                "found": r.found, "saved": r.saved,
                "subtitles": [{"name": s.name, "ext": s.ext, "duration": s.duration,
                               "cid": s.cid, "score": s.score} for s in r.subtitles],
            } for r in results],
        }, ensure_ascii=False, indent=2))

    return 0 if err == 0 else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        raise SystemExit(130)
