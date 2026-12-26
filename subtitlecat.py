#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
subtitlecat.com 字幕抓取（javzimu 缺字幕时的兜底来源）

站点是传统 PHP 页面，直接解析 HTML 即可，不需要浏览器、不需要验证码。

接口（逆向自站点 HTML 与 /js）：
    搜索   GET /index.php?search=<番号>[&show=1000]
    详情   GET /subs/<id>/<slug>.html
    下载   GET /subs/<id>/<slug>-<lang>.srt

详情页里每种语言是一个 .sub-single 块，下载链接形如：
    <a id="download_zh-TW" onclick="..." href="/subs/629/MIDV-001-zh-TW.srt" ...>Download</a>

注意：**每种语言的 <id> 不一定相同**（zh-CN 可能是 /subs/635/…，zh-TW 是 /subs/629/…），
所以必须从详情页解析真实 href，不能自己拼 URL。

本模块不做文件名/落盘处理，只负责取回字节内容，由调用方决定怎么保存。
"""

from __future__ import annotations

import http.cookiejar
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence

DEFAULT_BASE = "https://www.subtitlecat.com"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

# 语言优先级：优先繁体，其次简体
DEFAULT_LANG_PREFERENCE = ("zh-TW", "zh-CN", "zh-HK", "zh")

# 语言代码 -> 中文说明（用于日志）
LANG_NAMES = {
    "zh-TW": "繁中",
    "zh-CN": "简中",
    "zh-HK": "繁中(港)",
    "zh": "中文",
}

# 搜索结果里的一行
_ROW_RE = re.compile(
    r"<tr>\s*<td>\s*<a\s+href=\"([^\"]+)\"[^>]*>(.*?)</a>(.*?)</td>(.*?)</tr>",
    re.S | re.I,
)
_NUM_RE = re.compile(r"([\d,]+)\s*downloads?", re.I)


@dataclass
class ScResult:
    """subtitlecat 的一条搜索结果。"""
    path: str          # 详情页相对路径，如 subs/629/MIDV-001.html
    title: str         # 标题
    size: str          # 如 "61 KB"
    downloads: int     # 下载次数
    languages: int     # 语言数量
    exact: bool = False  # 标题是否精确包含所搜番号


@dataclass
class ScSubtitle:
    """成功取回的一条字幕。"""
    code: str
    lang: str          # zh-TW / zh-CN …
    content: bytes
    source_title: str
    detail_path: str
    download_path: str


def _strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    s = (s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
          .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " "))
    return re.sub(r"\s+", " ", s).strip()


def encode_path(path: str) -> str:
    """把路径里的空格/括号/逗号等转义，变成合法 URL。

    站点详情页里的下载链接是**未转义**的，例如：
        /subs/986/MIDV-001 JAV Subtitle Indonesia, ... (xx@gmail.com)-zh-TW.srt
    直接丢给 urllib 会报 "URL can't contain control characters"。
    已有的 %XX 编码要保留（safe 里带上 %）。
    """
    parts = urllib.parse.urlsplit(path)
    quoted = urllib.parse.quote(parts.path, safe="/%")
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, quoted, parts.query, parts.fragment))


class SubtitleCatClient:
    """subtitlecat.com 客户端。"""

    def __init__(
        self,
        base: str = DEFAULT_BASE,
        delay: float = 1.0,
        timeout: int = 45,
        retries: int = 3,
        proxy: Optional[str] = None,
        log: Optional[Callable[[str], None]] = None,
        stop_event: Optional[threading.Event] = None,
        lang_preference: Sequence[str] = DEFAULT_LANG_PREFERENCE,
    ) -> None:
        self.base = base.rstrip("/")
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.retries = max(1, retries)
        self.lang_preference = tuple(lang_preference) or DEFAULT_LANG_PREFERENCE
        self.log = log or (lambda m: None)
        self.stop_event = stop_event or threading.Event()

        cj = http.cookiejar.CookieJar()
        handlers: List[urllib.request.BaseHandler] = [
            urllib.request.HTTPCookieProcessor(cj)
        ]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        self._opener = urllib.request.build_opener(*handlers)
        self._opener.addheaders = [
            ("User-Agent", DEFAULT_UA),
            ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
            ("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8"),
            ("Referer", self.base + "/"),
        ]
        self._last_req = 0.0
        self.stats = {"search": 0, "detail": 0, "download": 0}

    # ------------------------------------------------------------------ 基础
    def _stopped(self) -> bool:
        return self.stop_event.is_set()

    def _sleep(self, sec: float) -> None:
        end = time.time() + sec
        while time.time() < end:
            if self._stopped():
                return
            time.sleep(min(0.2, max(0.0, end - time.time())))

    def _throttle(self) -> None:
        """subtitlecat 未公布限流头，用固定间隔保持礼貌。"""
        gap = time.time() - self._last_req
        if gap < self.delay:
            self._sleep(self.delay - gap)
        self._last_req = time.time()

    def get(self, path: str, *, raw: bool = False, referer: Optional[str] = None):
        """GET 请求，返回 (status, body)。失败会重试。"""
        url = path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"
        url = encode_path(url)
        last_err: Optional[Exception] = None
        for attempt in range(self.retries):
            if self._stopped():
                raise RuntimeError("已取消")
            self._throttle()
            headers = {"Referer": referer} if referer else None
            req = urllib.request.Request(url, headers=headers or {})
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    body = resp.read()
                    return resp.status, (body if raw else body.decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                body = e.read()
                if e.code == 429:
                    wait = 15.0 * (attempt + 1)
                    try:
                        ra = e.headers.get("Retry-After")
                        if ra:
                            wait = float(ra) + 0.5
                    except Exception:
                        pass
                    self.log(f"    · subtitlecat 限流，等待 {wait:.0f}s")
                    self._sleep(wait)
                    continue
                if e.code in (500, 502, 503, 504):
                    last_err = e
                    self._sleep(min(2 ** attempt, 8))
                    continue
                return e.code, (body if raw else body.decode("utf-8", "replace"))
            except Exception as e:
                last_err = e
                wait = min(2 ** attempt, 8)
                self._sleep(wait)
        raise RuntimeError(f"请求失败：{last_err}")

    # ------------------------------------------------------------------ 搜索
    def search(self, query: str) -> List[ScResult]:
        """搜索番号，返回结果列表（已按相关性排序）。"""
        norm = re.sub(r"[^A-Za-z0-9]", "", query).upper()
        qs = urllib.parse.urlencode({"search": query, "show": 1000})
        try:
            status, html = self.get(f"/index.php?{qs}")
        except Exception as e:
            self.log(f"    ! subtitlecat 搜索失败：{e}")
            return []
        if status != 200:
            self.log(f"    ! subtitlecat 搜索返回 HTTP {status}")
            return []
        self.stats["search"] += 1

        results: List[ScResult] = []
        for m in _ROW_RE.finditer(html):
            path, title_html, tail, rest = m.group(1), m.group(2), m.group(3), m.group(4)
            title = _strip_tags(title_html)
            if not title:
                continue
            # 先去掉标签再解析，否则 "2<span> downloads</span>" 这种取不到数字
            blob = _strip_tags(tail + rest)
            dl = _NUM_RE.search(blob)
            downloads = int(dl.group(1).replace(",", "")) if dl else 0
            mlang = re.search(r"([\d,]+)\s*languages?", blob, re.I)
            langs = int(mlang.group(1).replace(",", "")) if mlang else 0
            msize = re.search(r"([\d.]+\s*[KMG]?B)", blob)
            results.append(ScResult(
                path=path.strip(),
                title=title,
                size=msize.group(1) if msize else "",
                downloads=downloads,
                languages=langs,
                exact=bool(norm) and norm in re.sub(r"[^A-Za-z0-9]", "", title).upper(),
            ))

        # 精确匹配优先，其次下载量高的
        results.sort(key=lambda r: (not r.exact, -r.downloads))
        return results

    # ------------------------------------------------------------------ 详情
    def languages(self, detail_path: str) -> Dict[str, str]:
        """解析详情页，返回 {语言代码: 下载链接}。"""
        try:
            status, html = self.get(detail_path, referer=self.base + "/")
        except Exception as e:
            self.log(f"    ! subtitlecat 详情页失败：{e}")
            return {}
        if status != 200:
            return {}
        self.stats["detail"] += 1

        found: Dict[str, str] = {}
        # 每个 <a> 标签里同时找 id="download_<lang>" 和 href
        for tag in re.findall(r"<a\b[^>]*>", html, re.I):
            mid = re.search(r'id="download_([^"]+)"', tag, re.I)
            mhref = re.search(r'href="([^"]+)"', tag, re.I)
            if mid and mhref:
                lang = mid.group(1).strip()
                href = mhref.group(1).strip()
                if lang and href and lang not in found:
                    found[lang] = href
        return found

    # ------------------------------------------------------------------ 取字幕
    def fetch(
        self,
        code: str,
        *,
        prefer: Optional[Sequence[str]] = None,
        max_candidates: int = 4,
    ) -> Optional[ScSubtitle]:
        """按番号取一条中文字幕：优先繁体，其次简体。

        会在前若干条精确匹配的结果里逐个尝试，找到第一个含目标语言的就返回。
        """
        prefer = tuple(prefer) if prefer else self.lang_preference
        results = self.search(code)
        if not results:
            return None

        exact = [r for r in results if r.exact]
        pool = exact if exact else []
        if not pool:
            self.log(f"    · subtitlecat 无精确匹配（{len(results)} 条结果均不相关）")
            return None
        pool = pool[:max_candidates]

        for r in pool:
            if self._stopped():
                return None
            langs = self.languages(r.path)
            if not langs:
                continue
            for lang in prefer:
                href = langs.get(lang)
                if not href:
                    continue
                try:
                    status, content = self.get(href, raw=True,
                                               referer=self.base + "/" + r.path.lstrip("/"))
                except Exception as e:
                    self.log(f"    ! subtitlecat 下载失败：{e}")
                    continue
                if status == 200 and content:
                    self.stats["download"] += 1
                    return ScSubtitle(
                        code=code, lang=lang, content=content,
                        source_title=r.title, detail_path=r.path, download_path=href,
                    )
        return None


def lang_label(lang: str) -> str:
    """语言代码 -> 可读名称。"""
    return LANG_NAMES.get(lang, lang)
