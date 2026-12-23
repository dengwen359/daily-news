#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日新闻收集器
----------------
纯标准库实现，零依赖、零费用、可长期运行。
抓取 RSS -> 按关键词过滤 -> 去重 -> 按主题分组 -> 生成 Markdown 日报 ->（可选）发邮件

用法：
    python collector.py              # 正常抓取
    python collector.py --dry-run    # 只看结果不写文件
"""

import os
import re
import sys
import copy
import json
import html
import ssl
import socket
import time
import smtplib
import hashlib
import argparse
import datetime as dt
import urllib.request
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header
from email.utils import parsedate_to_datetime, formatdate, make_msgid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.yaml")
STATE_PATH = os.path.join(BASE_DIR, ".state", "seen.json")
# 已推送邮件的条目登记。放在 data/ 下随仓库提交，云端的早报和晚报
# 之间靠它衔接：早报发过的内容晚报不再重复（.state/ 被 gitignore，不能放那）。
MAILED_PATH = os.path.join(BASE_DIR, "data", "mailed.json")
# 每天两个发信时段（早报/晚报）各自的发送记录。
# GitHub 的定时任务会延迟甚至漏跑，所以一天要跑好几次，靠这个文件保证
# 每个时段只发一封——谁先跑起来谁发，发过的绝不重复。
MAILSTATE_PATH = os.path.join(BASE_DIR, "data", "mailstate.json")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


# ---------------------------------------------------------------- 极简 YAML 解析
# 只支持本配置用到的子集：map / list / 字符串 / 数字 / 布尔
# 这样就不需要装 PyYAML，保证"装完就能一直用"
def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f]

    root = {}
    # stack of (indent, container)
    stack = [(-1, root)]
    pending_key = [None]  # 需要挂载子结构的父键

    def parse_scalar(s):
        s = s.strip()
        if not s:
            return ""
        # 去掉行尾注释（引号内的 # 不算）
        if s[0] not in ('"', "'") and " #" in s:
            s = s.split(" #", 1)[0].strip()
        if not s:
            return ""
        if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
            return s[1:-1]
        low = s.lower()
        if low in ("true", "yes"):
            return True
        if low in ("false", "no"):
            return False
        if low in ("null", "~"):
            return None
        if re.fullmatch(r"-?\d+", s):
            return int(s)
        if re.fullmatch(r"-?\d+\.\d+", s):
            return float(s)
        return s

    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if not raw.strip() or raw.strip().startswith("#"):
            continue

        indent = len(raw) - len(raw.lstrip(" "))
        content = raw.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        cur = stack[-1][1]

        if content.startswith("- "):
            item = content[2:].strip()
            if isinstance(cur, list):
                # 只有 "key: value" 形式（冒号后有空格或行尾）才当字典，URL 的 :// 不算
                m = re.match(r"^([\w\u4e00-\u9fff._-]+):(\s+.*|)$", item)
                if m:
                    k = m.group(1)
                    v = (m.group(2) or "").strip()
                    d = {}
                    d[k] = parse_scalar(v) if v else None
                    cur.append(d)
                    stack.append((indent, d))
                else:
                    cur.append(parse_scalar(item))
            continue

        if ":" in content:
            key, _, val = content.partition(":")
            key = key.strip()
            val = val.strip()
            if val == "":
                # 决定是 dict 还是 list：看下一行
                nxt = None
                for j in range(i, len(lines)):
                    if lines[j].strip() and not lines[j].strip().startswith("#"):
                        nxt = lines[j]
                        break
                if nxt is not None and nxt.strip().startswith("- "):
                    new = []
                else:
                    new = {}
                if isinstance(cur, dict):
                    cur[key] = new
                stack.append((indent, new))
            else:
                if isinstance(cur, dict):
                    cur[key] = parse_scalar(val)

    # 顶层排他表注入到「国内政策」栏。
    # 放在顶层写，是因为 topics 里每个栏目下再嵌一层列表时，
    # 缩进稍错就会被这个解析器吞进 keywords，排查起来很费劲。
    cn_ex = root.get("cn_exclude") or []
    tp = (root.get("topics") or {}).get("国内政策") if isinstance(root.get("topics"), dict) else None
    if cn_ex and isinstance(tp, dict):
        tp["exclude"] = list(cn_ex)
    return root


# ---------------------------------------------------------------- 抓取
def proxy_alive(proxy, timeout=1.5):
    """代理端口 TCP 探活。电脑关机 / 客户端没开时 1.5 秒内返回 False，
    避免整班在境外源的握手超时上干等（用户口径：用不了就跳过，不要死等）。"""
    if not proxy:
        return False
    try:
        u = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
        if u.scheme not in ("http", "https"):
            print("  [代理] 只支持 http:// 端点，socks5 请先开一个 HTTP 口")
            return False
        host, port = u.hostname, u.port or 80
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _build_opener(ctx, proxy=""):
    """构造 opener。ProxyHandler({}) 表示强制直连，屏蔽系统全局代理，
    保证央行/中新网这类境内源不会因机器上配了代理而被绕到境外 IP。"""
    ph = (urllib.request.ProxyHandler({"http": proxy, "https": proxy})
          if proxy else urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(
        ph, urllib.request.HTTPSHandler(context=ctx))


def fetch(url, timeout=20, retries=2, use_proxy=False):
    """带重试的抓取，遇到 429/网络抖动会自动退避重试。

    use_proxy=True 且环境变量 NEWS_PROXY 非空时，本次请求走代理；
    否则一律直连。没配代理时行为与旧版完全一致。
    """
    proxy = (os.environ.get("NEWS_PROXY") or "").strip() if use_proxy else ""
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/rss+xml, application/xml, text/xml, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            })
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            opener = _build_opener(ctx, proxy)
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
            for enc in ("utf-8", "gb18030", "latin-1"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="ignore")
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(2.5 * (attempt + 1))  # 退避
    raise last_err


def strip_html(s):
    if not s:
        return ""
    # 先把被转义的标签还原成真标签，再统一剥离
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S)
    for _ in range(2):  # 处理双重转义
        s = html.unescape(s)
    s = re.sub(r"<script.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]*>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def tag_text(block, tag):
    # 贪婪匹配到最后一个闭合标签，避免内部嵌套标签导致截断
    m = re.search(rf"<{tag}[^>]*>(.*)</{tag}>", block, flags=re.S | re.I)
    return m.group(1) if m else ""


def parse_feed(xml_text):
    """返回 [(title, link, summary, pubdate)]"""
    items = []
    # RSS 2.0
    for m in re.finditer(r"<item[ >].*?</item>", xml_text, flags=re.S | re.I):
        blk = m.group(0)
        title = strip_html(tag_text(blk, "title"))
        link = strip_html(tag_text(blk, "link"))
        if not link:
            lm = re.search(r'<link[^>]*href="([^"]+)"', blk, re.I)
            link = lm.group(1) if lm else ""
        summary = strip_html(tag_text(blk, "description")) or strip_html(tag_text(blk, "content:encoded"))
        pub = tag_text(blk, "pubDate") or tag_text(blk, "dc:date")
        items.append((title, link, summary, pub))
    if items:
        return items
    # Atom
    for m in re.finditer(r"<entry[ >].*?</entry>", xml_text, flags=re.S | re.I):
        blk = m.group(0)
        title = strip_html(tag_text(blk, "title"))
        lm = re.search(r'<link[^>]*href="([^"]+)"', blk, re.I)
        link = lm.group(1) if lm else ""
        summary = strip_html(tag_text(blk, "summary")) or strip_html(tag_text(blk, "content"))
        pub = tag_text(blk, "updated") or tag_text(blk, "published")
        items.append((title, link, summary, pub))
    return items


def parse_json_lives(text):
    """华尔街见闻快讯（JSON 接口）→ 与 parse_feed 相同的 (title, link, summary, pubdate) 格式。

    快讯大多没有标题（title 为空），退化成用正文首句当标题；
    display_time 是 unix 秒，转成本地 ISO 字符串交给 parse_time 统一处理。
    """
    d = json.loads(text)
    rows = ((d.get("data") or {}).get("items")) or []
    out = []
    for it in rows:
        body = strip_html(it.get("content_text") or it.get("content") or "")
        title = (it.get("title") or it.get("highlight_title") or "").strip()
        if not title:
            m = re.match(r"^\s*(.{6,60}?[。！？；])", body)
            title = m.group(1) if m else body[:40]
        title = title.strip()
        link = it.get("uri") or ""
        ts = it.get("display_time")
        try:
            pub = dt.datetime.fromtimestamp(int(ts)).astimezone().isoformat() if ts else ""
        except Exception:
            pub = ""
        if not title or len(title) < 4 or not link:
            continue
        out.append((title, link, body, pub))
    return out


def parse_pbc(html):
    """央行官网「沟通交流 > 新闻发布」列表页 → 与 parse_feed 相同格式。

    官网没有 RSS（/rss/*.xml 全部 302），只能解析列表页 HTML：
    - 条目链接形如 /goutongjiaoliu/113456/113469/YYYYMMDDHHMMSSxxxx/index.html，
      URL 里自带发布时间（精确到秒），比页面上的日期字段可靠；
    - 必须走 https，http 会被 302 挡掉。
    """
    out = []
    base = "https://www.pbc.gov.cn"
    cn = dt.timezone(dt.timedelta(hours=8))
    for m in re.finditer(
            r'href="(/goutongjiaoliu/\d+/\d+/(\d{14})\d*/index\.html)"[^>]*>([^<]+)<',
            html):
        link, ts, title = m.group(1), m.group(2), m.group(3)
        title = re.sub(r"\s+", " ", title).strip()
        if len(title) < 6:
            continue
        try:
            # URL 时间戳是北京时间字面值，必须显式声明时区再转本地，
            # 否则 GitHub Actions（UTC 容器）会把它当 UTC，显示时间差 8 小时
            pub = dt.datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=cn).astimezone().isoformat()
        except Exception:
            pub = ""
        out.append((title, base + link, "", pub))
    return out


def parse_time(s):
    s = (s or "").strip()
    if not s:
        return None
    # 有些源用 CDATA 包裹时间，先剥掉，否则时区会被误判成本地时间
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S).strip()
    s = re.sub(r"<[^>]*>", "", s).strip()
    if not s:
        return None

    local_tz = dt.datetime.now().astimezone().tzinfo

    def to_local(d):
        """统一转成带时区的本地时间，保证可比较"""
        if d.tzinfo is None:
            d = d.replace(tzinfo=local_tz)   # 无时区信息 -> 当作本地时间
        return d.astimezone(local_tz)

    try:
        return to_local(parsedate_to_datetime(s))
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%Y年%m月%d日 %H:%M", "%Y年%m月%d日"):
        try:
            return to_local(dt.datetime.strptime(s.replace("GMT", "+0000").strip(), fmt))
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- 正文提取
# RSS 摘要经常只有一句导语（"中新网北京10月26日电(记者 xxx)…"），
# 真正的内容要点拿不到。所以打开原文页面，把正文前几段抽出来放进日报。
_BODY_SKIP = re.compile(
    r"(责任编辑|责编\s*[:：]|编辑\s*[:：]|来源\s*[:：]|供稿|原标题|扫一扫|二维码|分享到|"
    r"点击进入|点击查看|转载请注明|免责声明|版权声明|相关阅读|相关新闻|延伸阅读|"
    r"上一篇|下一篇|热门推荐|猜你喜欢|责任编辑|Copyright|All rights reserved|"
    r"Sign up|Subscribe|Read more|Advertisement|Cookie|JavaScript)", re.I)
_CREDIT_LINE = re.compile(r"^[（(][^）)]{0,40}(记者|编辑|摄影|通讯员|编译)[^）)]{0,60}[）)]$")
_CUT_MARK = re.compile(
    r"(相关阅读|相关新闻|延伸阅读|推荐阅读|猜你喜欢|热门推荐|责任编辑|责编\s*[:：]|"
    r"版权声明|免责声明|扫一扫|class=\"[^\"]*(?:related|recommend|ydtj|hotnews|tuijian)[^\"]*\")", re.I)
_SENT_END = re.compile(r"[。！？…”’][\"'”’]?$|[.!?][\"'”’)]$")


def _clean_para(s):
    s = re.sub(r"<[^>]*>", "", s)
    s = html.unescape(s)
    s = s.replace("\u3000", " ").replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()


def trim_sentence(text, limit):
    """按句号截断，不要把一个句子砍一半"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    ends = list(re.finditer(r"[。！？…]|[.!?](?=\s|$)", cut))
    if ends and ends[-1].end() >= limit * 0.5:
        return cut[:ends[-1].end()]
    return cut.rstrip() + "…"


def extract_body(page, target_chars=280, title=""):
    """从新闻页面 HTML 里抽出正文前几段"""
    page = re.sub(r"<!--.*?-->", " ", page, flags=re.S)   # 注释里常藏着残留标签
    scope = page
    # 尽量缩小到正文容器，找不到就用整页
    for pat in (r'<article[^>]*>(.*?)</article>',
                r'<div[^>]+(?:id|class)="[^"]*(?:article|content|detail|post|body|txt)[^"]*"[^>]*>(.*)'):
        m = re.search(pat, page, re.S | re.I)
        if m and m.group(1).count("<p") >= 2:
            scope = m.group(1)
            break

    tnorm = norm_title(title)
    paras, blank = [], 0
    for m in re.finditer(r"<p[^>]*>(.*?)</p>", scope, re.S | re.I):
        blk = m.group(1)
        p = _clean_para(blk)
        if len(p) < 10:
            continue
        # 整段被 <a> 包住的，是"相关推荐"里的标题链接，不是正文
        head = scope[:m.start()]
        if head.rfind("<a ") > head.rfind("</a>"):
            blank += 1
            if blank >= 2 and paras:
                break
            continue
        if _BODY_SKIP.search(p) or _CREDIT_LINE.match(p) or "-->" in p:
            continue
        if tnorm and norm_title(p)[:12] == tnorm[:12]:
            continue                      # 正文第一段往往是标题重复
        # 正文里的段落一般不带链接；带链接的短段落基本都是"相关推荐"的标题
        looks_like_headline = ("<a " in blk.lower() and len(p) < 70) or (
            not _SENT_END.search(p) and len(p) < 60)
        if looks_like_headline:
            blank += 1
            if blank >= 2 and paras:
                break                     # 后面是推荐阅读的标题列表
            continue
        blank = 0
        if p not in paras:
            paras.append(p)
        if sum(len(x) for x in paras) >= target_chars:
            break

    if not paras:
        m = re.search(
            r'<meta[^>]+(?:name|property)="(?:description|og:description)"[^>]+content="([^"]{40,})"',
            page, re.I)
        if m:
            paras = [_clean_para(m.group(1))]

    if not paras:
        return ""
    sep = "" if is_cjk_text(paras[0]) else " "
    return trim_sentence(sep.join(paras), target_chars)


def fetch_body(url, target_chars=280, timeout=10, title=""):
    try:
        page = fetch(url, timeout=timeout, retries=0)
    except Exception:
        return ""
    try:
        return extract_body(page, target_chars, title)
    except Exception:
        return ""


def enrich_items(items, cfg):
    """给摘要过短的新闻补抓正文，让每条下面都有内容可读"""
    ec = cfg.get("enrich", {}) or {}
    if ec.get("enabled", True) is False:
        return
    target = int(ec.get("target_chars", 280))
    min_chars = int(ec.get("min_chars", 150))
    max_items = int(ec.get("max_items", 60))
    timeout = int(ec.get("timeout", 10))
    workers = int(ec.get("workers", 6))

    # 必看优先，其次中文稿优先（英文稿的 RSS 摘要本来就比较完整），再按分数
    order = sorted(items, key=lambda x: (-x.get("level", 0),
                                         0 if is_cjk_text(x.get("title", "")) else 1,
                                         -x["score"], -(x["ts"] or 0)))
    todo = [it for it in order
            if it.get("link") and len(it.get("summary", "")) < min_chars][:max_items]
    if not todo:
        return
    print(f"  补抓正文：{len(todo)} 条（并发 {workers}）…")
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_body, it["link"], target, timeout, it["title"]): it for it in todo}
        for f in as_completed(futs):
            it = futs[f]
            try:
                body = f.result()
            except Exception:
                body = ""
            if body and len(body) > len(it.get("summary", "")):
                it["body"] = body
                it["summary"] = body
                done += 1
    print(f"  补抓正文：{done}/{len(todo)} 条成功")


# ---------------------------------------------------------------- 过滤打分
def _kw_pattern(kw):
    """
    关键词匹配规则：
    - 纯英文/数字（如 AI、IPO、5G）要求词边界，避免 "AI" 命中 "Steam"、"每日AI" 里的字母片段
    - 中文词直接子串匹配
    """
    if re.fullmatch(r"[A-Za-z0-9]+", kw):
        return re.compile(rf"(?<![A-Za-z0-9]){re.escape(kw)}(?![A-Za-z0-9])", re.I)
    return re.compile(re.escape(kw), re.I)


_KW_CACHE = {}


def kw_hit(kw, text):
    if not kw:
        return False
    p = _KW_CACHE.get(kw)
    if p is None:
        p = _kw_pattern(kw)
        _KW_CACHE[kw] = p
    return p.search(text) is not None


def match_topics(text, topics, weak=None, title=""):
    """
    命中哪些主题 + 命中了哪些词
    weak: 泛词集合，这些词只在标题里出现才算命中
    """
    hits = []
    words = []
    weak = weak or set()
    for name, cfg in topics.items():
        # 排他词：命中即认定这条不属于该栏。
        # 例如国内政策里的「降息」「央行行长」会被「欧洲央行降息」「英国央行行长」
        # 误命中，用 exclude 先挡掉，比逐个补限定词可靠。
        excludes = cfg.get("exclude", []) or []
        if any(kw_hit(k, text) for k in excludes):
            continue
        kws = cfg.get("keywords", []) or []
        for kw in kws:
            if kw in weak:
                if not kw_hit(kw, title):
                    continue
            elif not kw_hit(kw, text):
                continue
            if name not in hits:
                hits.append(name)
            if kw not in words:
                words.append(kw)
    return hits, words


def title_hits(title, topics):
    """标题命中数，用于加权（标题命中比正文命中更重要）"""
    n = 0
    for cfg in topics.values():
        for kw in (cfg.get("keywords", []) or []):
            if kw_hit(kw, title):
                n += 1
    return n


def item_id(link, title):
    return hashlib.md5((link or title).encode("utf-8", "ignore")).hexdigest()[:16]


def norm_title(t):
    """标题归一化：去掉栏目前缀和标点空格，便于比较相似度"""
    t = t or ""
    # 去掉"外媒：""快讯丨""【独家】"这类栏目前缀，它们会让同一事件的标题看起来不一样
    t = re.sub(r"^\s*(?:【[^】]{0,10}】\s*)+", "", t)
    t = re.sub(
        r"^\s*(?:外媒|快讯|快讯丨|直击|独家|视频|受权发布|受权发布丨|观察|观察丨|聚焦|关注|"
        r"热点|现场|图集|专访|解读|评论|重磅|最新|突发|视频丨|直播)[：:丨|\s]+\s*", "", t)
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", t.lower())
    return t


def longest_common(a, b):
    """最长公共子串长度：同一事件的不同稿件往往共享一长串原文"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                v = prev[j - 1] + 1
                cur[j] = v
                if v > best:
                    best = v
        prev = cur
    return best


def similar(a, b):
    """判断两个归一化标题是否表达同一件事"""
    if not a or not b:
        return False
    if a == b:
        return True
    # 数字对不上的一定不是同一条：公司财报、行情、比分这类标题句式一模一样，
    # 只有数字不同（"紫光国微…10.45 亿元" vs "长川科技…17.65 亿元"）
    na, nb = numbers_in(a), numbers_in(b)
    if na and nb and na != nb:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    # 短标题被长标题完整包含，且长度接近（防止"AI"这种短词误判）
    if len(short) >= 8 and short in long_ and len(short) / len(long_) >= 0.72:
        return True
    # 快速预筛：字符重合太少，不可能是同一件事
    if len(set(a) & set(b)) < 4:
        return False
    # 长度差太大，跳过昂贵计算
    if abs(len(a) - len(b)) > max(len(a), len(b)) * 0.75:
        return False
    # 连续相同片段够长，说明是同一事件的不同写法
    lcs = longest_common(a, b)
    if lcs >= 6 and lcs / min(len(a), len(b)) >= 0.3:
        return True
    # 编辑距离近似（只比较长度接近的）
    if abs(len(a) - len(b)) <= max(4, int(len(long_) * 0.2)):
        if ratio_close(a, b) >= 0.85:
            return True
    return False


def ratio_close(a, b):
    """快速相似度：基于二元组重合率"""
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    A = {a[i:i + 2] for i in range(len(a) - 1)}
    B = {b[i:i + 2] for i in range(len(b) - 1)}
    inter = len(A & B)
    return 2.0 * inter / (len(A) + len(B))


# ---------------------------------------------------------------- 同一事件聚类
# 标题相似度只能抓住"用词几乎一样"的稿子，抓不住：
#   「卢拉将第四次出任巴西总统」/「外媒：巴西总统卢拉赢得连任」/「外交部：中方祝贺卢拉在巴西总统大选中获胜」
# 这几条是同一件事，但标题写法差得远、相似度只有 0.3 左右。
# 所以换一种判法：把两条标题共有的原文片段找出来（"巴西总统""卢拉"），
# 去掉"外交部""表示""事故"这类官话套话之后，如果共有的实体片段够长、够多，
# 就判定为同一事件——合并成一条，其余来源作为"同题另报"链接列出，一条都不丢。
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")

# 官话套话：出现在共有片段里就丢掉，它们不能证明两条新闻讲的是同一件事
_ENT_BAD = (
    "外交", "交部", "发言", "言人", "记者", "采访", "报道", "消息", "表示", "宣布",
    "发布", "举行", "召开", "会议", "工作", "情况", "有关", "相关", "方面", "问题",
    "进行", "推进", "加强", "推动", "发展", "建设", "管理", "服务", "活动", "内容",
    "时间", "地方", "今年", "去年", "明年", "目前", "近日", "今天", "昨天", "我们",
    "他们", "其中", "此外", "以及", "通过", "实现", "事故", "发生", "致人", "受伤",
    "死亡", "遇难", "救援", "调查", "原因", "一起", "多人", "全国", "国家", "美国",
    "中国", "中方", "美方", "双方", "国际", "全球", "世界", "市场", "公司", "亿元",
    "美元", "同比", "增长", "下降", "上涨", "下跌", "季度", "净利润", "营收",
    "反对", "呼吁", "谴责", "支持", "合作", "携手", "一道", "继续", "深化", "促进",
    # 行业/主题大类词：两条新闻都提到"新能源汽车"不代表讲的是同一件事
    "新能源", "能源", "汽车", "机器人", "智能", "芯片", "手机", "半导体", "电动车",
    "房地产", "银行", "股市", "股价", "医药", "军工", "航天", "人工智能",
)

_EN_STOP = {
    "the", "and", "for", "with", "from", "that", "this", "who", "why", "how",
    "what", "after", "before", "over", "into", "says", "said", "new", "his",
    "her", "its", "are", "was", "were", "has", "have", "had", "will", "would",
    "could", "should", "not", "but", "they", "their", "you", "your", "about",
    "more", "most", "than", "then", "when", "where", "which", "while", "amid",
    "ahead", "against", "between", "during", "under", "also", "just", "one",
    "two", "three", "first", "last", "next", "back", "down", "out", "off",
    "top", "get", "gets", "can", "may", "now", "still", "even", "here",
    "there", "these", "those", "such", "some", "many", "much", "very",
}

_NUM_TOKEN = re.compile(r"\d+(?:\.\d+)?")


def numbers_in(s):
    return set(_NUM_TOKEN.findall(s or ""))


def is_cjk_text(s):
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


def common_spans(a, b, min_len=2):
    """两条标题共有的原文片段（重叠的会合并成一段）"""
    if not a or not b:
        return []
    la, lb = len(a), len(b)
    dp = [[0] * (lb + 1) for _ in range(la + 1)]
    raw = []
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            if a[i - 1] == b[j - 1]:
                v = dp[i - 1][j - 1] + 1
                dp[i][j] = v
                if v >= min_len:
                    raw.append((i, v))
    if not raw:
        return []
    # 只保留"自身已是最长"的匹配，再把重叠的合并
    spans = []
    for i, v in raw:
        if any(i2 == i and v2 > v for i2, v2 in raw):
            continue
        spans.append((i - v, v))
    spans.sort()
    merged = []
    for s0, L in spans:
        if merged and s0 <= merged[-1][0] + merged[-1][1]:
            ps, pl = merged[-1]
            merged[-1] = (ps, max(ps + pl, s0 + L) - ps)
        else:
            merged.append((s0, L))
    return [a[s0:s0 + L] for s0, L in merged]


def same_event(a, b, same_source=False):
    """两条归一化标题是否在讲同一件事"""
    if not a or not b:
        return False
    if is_cjk_text(a) != is_cjk_text(b):
        return False           # 中英文稿不做跨语言匹配（没有翻译能力，容易误判）
    # 数字对不上的一定不是同一条：财报、行情类标题句式一模一样，只有数字不同
    na, nb = numbers_in(a), numbers_in(b)
    if na and nb and na != nb:
        return False

    if not is_cjk_text(a):
        wa = {w for w in _LATIN_WORD.findall(a.lower()) if w not in _EN_STOP}
        wb = {w for w in _LATIN_WORD.findall(b.lower()) if w not in _EN_STOP}
        inter = wa & wb
        return len(inter) >= 4 and len(inter) / max(1, min(len(wa), len(wb))) >= 0.5

    if similar(a, b):
        return True

    spans = [sp for sp in common_spans(a, b)
             if not any(bad in sp for bad in _ENT_BAD)]
    if not spans:
        return False
    total = sum(len(sp) for sp in spans)
    longest = max(len(sp) for sp in spans)
    if same_source:
        # 同一家媒体：共享 4 个字以上的实体片段就算（同一编辑部常换角度重写）
        return longest >= 4 and total >= 4
    # 不同来源：要求更硬，避免把同一主题的两条不同新闻合并掉
    return longest >= 6 and total >= 8


def cluster_items(items):
    """把讲同一件事的条目合并成一条，其余来源挂在 also 里，链接一个不丢"""
    norms = [norm_title(it.get("title", "")) for it in items]
    clusters = []
    for idx, it in enumerate(items):
        home = None
        for cl in clusters:
            if len(cl["members"]) >= 5:
                continue
            m = cl["rep"]          # 只跟代表条目比，避免 A→B→C 的连环误合并
            if same_event(norms[idx], norms[m],
                          same_source=(it.get("group") == items[m].get("group"))):
                home = cl
                break
        if home:
            home["members"].append(idx)
        else:
            clusters.append({"rep": idx, "members": [idx]})

    out = []
    for cl in clusters:
        members = cl["members"]
        # 用户口径（2026-11-06）：同一事件多个源只留最早发布的那条当正文（源文），
        # 其余源全部挂进"同题另报"。没有时间的条目视为最晚；全都没时间时
        # 保持原顺序（分高者当代表），不让缺时间的快讯把有时间的正文挤掉。
        def _ts_key(i):
            t = items[i].get("ts") or 0
            return (0, t) if t else (1, 0.0)
        rep_i = min(members, key=_ts_key)
        rep = items[rep_i]
        # 重新聚类场景：代表/成员身上可能已挂着上一轮的 also（跨批次累加），
        # 全部摊平收进来，按链接去重，一条不丢也不重复
        seen = {rep.get("link", "")}
        also = []
        for m in members:
            other = items[m]
            batch = []
            if m != rep_i:
                batch.append({"src": other.get("source", ""),
                              "t": other.get("title", ""),
                              "u": other.get("link", "")})
                # 合并时保留更高的重要级别和命中的必收词
                if other.get("level", 0) > rep.get("level", 0):
                    rep["level"] = other["level"]
                if other.get("why") and not rep.get("why"):
                    rep["why"] = other["why"]
            batch.extend(other.get("also") or [])
            for a in batch:
                key = a.get("u") or a.get("t", "")
                if not key or key in seen:
                    continue
                seen.add(key)
                also.append({"src": a.get("src", ""),
                             "t": a.get("t", ""),
                             "u": a.get("u", "")})
        rep["also"] = also
        out.append(rep)
    return out


# ---------------------------------------------------------------- 状态
def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state, max_age_days=7):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    cutoff = (dt.datetime.now() - dt.timedelta(days=max_age_days)).timestamp()
    state = {k: v for k, v in state.items() if isinstance(v, (int, float)) and v >= cutoff}
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f)


# ---------------------------------------------------------------- 推送层事件去重
# mailed.json 只记条目 id：同一件事换个源、换种写法，id 就变了，
# 上一封发过的内容下一封还会再出现（实测：特朗普把美股大跌怪民主党，
# 中新网和华尔街见闻两条写法差很远，same_event 判 False，都进了晚报）。
# 这里额外记一份"事件指纹"（归一化标题），推送时按同题比对。
# 口径（用户 2026-11-07）：只挡"同一件事、又没有新进展"的；
# 有新动作/新数字/新时间标记的一律放行——宁可漏挡，不误杀新消息。
MAILED_EVENTS_PATH = os.path.join(BASE_DIR, "data", "mailed_events.json")

# 出现这些词说明事情有了新动作/新进展，不能当重复挡掉
# 只认「事情状态变了」的词。单次报道常见的套话（宣布/发布/决定/回应/最新/刚刚）
# 一律不算新进展——同一件事两家媒体一个写"宣布任命"、一个写"评价"，
# 只是措辞差异，把它们当新进展会让去重形同虚设（2026-11-07 实测踩过）。
_DEV_WORDS = (
    "加码", "升级", "改口", "推翻", "达成", "中止", "暂停", "恢复", "延长",
    "扩大", "缩减", "辞职", "上任", "降息", "加息", "减税", "加征", "制裁",
    "首次", "再次", "再度", "进一步", "正式", "后续", "进展", "通过", "批准",
    "签署", "签发", "起诉", "判决", "当选", "就职", "访华", "获批", "生效",
)


def push_same_event(a, b):
    """推送层同题判定：比聚类宽，专门抓"换源换写法"的同一件事。
    a/b 都是 norm_title 之后的标题。"""
    if not a or not b:
        return False
    if is_cjk_text(a) != is_cjk_text(b):
        return False
    # 数字不同 → 新数据/新进展，不当重复（降息25 vs 降息50 是两条新闻）
    if numbers_in(a) != numbers_in(b):
        return False
    if similar(a, b):
        return True

    def _hit(x, y):
        # common_spans 的合并逻辑不对称（片段按 x 的位置合并），
        # 两个方向都算一遍，任一方向命中就算同题
        spans = [sp for sp in common_spans(x, y)
                 if not any(bad in sp for bad in _ENT_BAD)]
        return (len(spans) >= 3
                and sum(len(sp) for sp in spans) >= 7
                and max(len(sp) for sp in spans) >= 3)

    # 3 个以上不同实体片段、总长 >= 7、且至少有一个 >= 3 字的实词
    return _hit(a, b) or _hit(b, a)


def has_development(new_t, old_t):
    """新标题相对已推送的旧标题有没有新进展信号。有就放行，别当重复挡掉。"""
    if numbers_in(new_t) - numbers_in(old_t):
        return True
    return any(w in new_t and w not in old_t for w in _DEV_WORDS)


def load_mailed_events():
    """已推送条目的事件指纹 [{t: 归一化标题, ts: 推送时间}]，保留 3 天。

    老版本只有 mailed.json（id→ts），首次升级时从最近几天的 data/*.json
    反查标题自动回填，不用手工迁移，云端 checkout 后也能自己补上。
    """
    if os.path.exists(MAILED_EVENTS_PATH):
        try:
            with open(MAILED_EVENTS_PATH, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                return d
        except Exception:
            pass
    out, seen = [], set()
    try:
        mailed = load_mailed()
        dd = os.path.join(BASE_DIR, "data")
        for fn in sorted(os.listdir(dd)):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", fn):
                continue
            with open(os.path.join(dd, fn), encoding="utf-8") as f:
                for it in (json.load(f).get("items") or []):
                    iid = it.get("id")
                    if iid not in mailed:
                        continue
                    nt = norm_title(it.get("title", ""))
                    if nt and nt not in seen:
                        seen.add(nt)
                        out.append({"t": nt, "ts": mailed[iid]})
    except Exception:
        pass
    if out:
        save_mailed_events(out)
    return out


def save_mailed_events(events, keep_days=3):
    cutoff = (dt.datetime.now() - dt.timedelta(days=keep_days)).timestamp()
    events = [e for e in events
              if isinstance(e, dict) and e.get("t")
              and e.get("ts", cutoff) >= cutoff]
    os.makedirs(os.path.dirname(MAILED_EVENTS_PATH), exist_ok=True)
    with open(MAILED_EVENTS_PATH, "w", encoding="utf-8") as f:
        json.dump(events, f, ensure_ascii=False)


def drop_pushed_repeats(rows, pushed_titles, chosen):
    """挑完稿后再过一道：同题且无新进展的丢掉，宁少勿重。
    pushed_titles 是历史已推送的归一化标题，chosen 是本封已选中的。"""
    keep = []
    seen = [t for t in list(pushed_titles) + list(chosen) if t]
    for it in rows:
        nt = norm_title(it.get("title", ""))
        if any(push_same_event(nt, old) and not has_development(nt, old)
               for old in seen):
            continue
        keep.append(it)
        if nt:
            seen.append(nt)   # 本封留下的也算已出现，后面同题的不再进
    return keep


def load_mailed():
    """最近推送过邮件的条目登记：{条目id: 推送时间戳}

    早报发过的晚报不再发，昨天发过的今天不再发——宁少勿重，
    哪怕这一轮只剩一条可发，也只发那一条。
    """
    if os.path.exists(MAILED_PATH):
        try:
            with open(MAILED_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_mailed(mailed, max_age_days=3):
    cutoff = (dt.datetime.now() - dt.timedelta(days=max_age_days)).timestamp()
    mailed = {k: v for k, v in mailed.items()
              if isinstance(v, (int, float)) and v >= cutoff}
    os.makedirs(os.path.dirname(MAILED_PATH), exist_ok=True)
    with open(MAILED_PATH, "w", encoding="utf-8") as f:
        json.dump(mailed, f, ensure_ascii=False)


def mail_slot(now):
    """当前属于哪一份邮件：08:30 之后到 15:00 是早报（直接发，不依赖电脑开机），
    20:30 之后是晚报。注：主流程并未调用本函数，时段判断在 main() 内联完成，
    这里仅保持口径一致。"""
    hm = now.hour * 100 + now.minute
    if 830 <= hm < 1500:
        return "am"
    if hm >= 2030:
        return "pm"
    return None


def load_mailstate():
    try:
        with open(MAILSTATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_mailstate(st, keep_days=5):
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).strftime("%Y-%m-%d")
    st = {k: v for k, v in st.items() if k >= cutoff}
    os.makedirs(os.path.dirname(MAILSTATE_PATH), exist_ok=True)
    with open(MAILSTATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


# ---------------------------------------------------------------- 生成报告
def _meta_line(r, mark_key=False):
    bits = []
    if r["dt"]:
        bits.append(r["dt"].strftime("%m-%d %H:%M"))
    bits.append(r["source"])
    if mark_key:
        if r.get("why"):
            bits.append(f"**{r['why']}**")
        elif r.get("tier") == "must":
            bits.append("**权威源**")
    elif r["words"]:
        bits.append(f"命中 {'、'.join(r['words'][:4])}")
    return " · ".join(bits)


def _also_line(r, style="md"):
    also = r.get("also") or []
    if not also:
        return ""
    # 老数据里 also 只存了来源名字符串，这里统一兼容一下
    norm = [(a if isinstance(a, dict) else {"src": str(a), "t": "", "u": ""}) for a in also]
    if style == "md":
        parts = []
        for a in norm[:4]:
            if not a.get("u"):
                parts.append(a.get("src", ""))
                continue
            t = a.get("t", "")
            label = f"{a['src']}｜{t[:22] + '…' if len(t) > 22 else t}" if t else a["src"]
            parts.append(f"[{label}]({a['u']})")
        return f"　<sub>同题另报：{' · '.join(parts)}</sub>"
    parts = [f"{a['src']} {a['u']}".strip() for a in norm[:2]]
    return "   同题另报：" + "；".join(parts)


def render_item(r, mark_key=False):
    L = [f"- **[{r['title']}]({r['link']})**",
         f"  <sub>{_meta_line(r, mark_key)}</sub>"]
    body = clean_body_text(r.get("body") or r.get("summary"))
    if body:
        L.append(f"  {body}")
    extra = _also_line(r)
    if extra:
        L.append(extra)
    L.append("")
    return L


def split_en(items):
    """英文稿单独放一块：中英文没法比对，混在中文里会显得重复"""
    en = [it for it in items if not is_cjk_text(it.get("title", ""))]
    zh = [it for it in items if is_cjk_text(it.get("title", ""))]
    return zh, en


def cap_by_source(items, per_source):
    """每个源最多留几条，多的折叠起来（避免一个源刷满整屏）"""
    seen, keep, overflow = {}, [], []
    for it in items:
        n = seen.get(it["source"], 0)
        if n < per_source:
            seen[it["source"]] = n + 1
            keep.append(it)
        else:
            overflow.append(it)
    return keep, overflow


def diverse_pick(items, limit, per_source):
    """按分数挑前 N 条，但同一个源最多占几条，保证邮件里不全是同一家的通稿"""
    seen, picked = {}, []
    for it in items:
        if len(picked) >= limit:
            break
        n = seen.get(it["source"], 0)
        if n >= per_source:
            continue
        seen[it["source"]] = n + 1
        picked.append(it)
    return picked


def clean_body_text(s):
    s = (s or "").strip()
    s = re.sub(r"[（(](完|全文|end)[）)]\s*$", "", s).strip()
    return s


def build_report(items, cfg, run_time, feed_stats, hot=None):
    hw = cfg.get("hours_window", 30)
    topics = cfg.get("topics", {}) or {}
    lim = cfg.get("limits", {}) or {}
    per_src = int(lim.get("max_per_feed", 8))
    per_topic = int(lim.get("max_per_topic", 12))

    lv0 = [it for it in items if it.get("level", 0) == 0]
    main = [it for it in items if it.get("level", 0) > 0]

    # 主区按三栏分组，一条只出现一次（2026-11-06 下午定稿）。
    # 之前"必看区 + 重大区 + 栏目区"三套分区并存，同一条新闻在
    # 必看区和"突发事件"栏各出现一次，用户明确不要这种重复：
    # 共 N 条新闻就只展示 N 个条目。英文条目也并入所属栏，
    # 不再单列"外媒原文"区。栏内：突发(2)在重大(1)前面。
    order_names = list(topics.keys()) + ["其他"]
    grouped_main = {name: [] for name in order_names}
    for it in main:
        t = (it.get("topics") or [None])[0]
        grouped_main.setdefault(t or "其他", []).append(it)
    for t in grouped_main:
        grouped_main[t].sort(
            key=lambda x: (-x.get("level", 0), -x["score"], -(x["ts"] or 0)))

    # lv0 现在基本恒空（新口径全部条目都是要闻级以上），逻辑保留兜底
    lv0_zh, lv0_en = split_en(lv0)
    grouped = {name: [] for name in topics}
    grouped["其他"] = []
    for it in lv0_zh:
        placed = False
        for t in it["topics"]:
            if t in grouped:
                grouped[t].append(it)
                placed = True
        if not placed:
            grouped["其他"].append(it)

    total = len(items)
    sources_ok = sum(1 for v in feed_stats.values() if v["ok"])
    sources_fail = len(feed_stats) - sources_ok
    n_break = sum(1 for it in main if it.get("level", 0) == 2)

    L = []
    L.append(f"# 每日新闻简报 · {run_time.strftime('%Y-%m-%d')}")
    L.append("")
    L.append(f"> 生成时间：{run_time.strftime('%Y-%m-%d %H:%M')}　|　"
             f"突发 **{n_break}** 条 · 共 **{total}** 条　|　"
             f"时间窗：最近 {hw} 小时")
    L.append(f"> 信息源：{sources_ok} 个正常" +
             (f"，{sources_fail} 个暂不可用（已自动跳过）" if sources_fail else ""))
    L.append("> 每条都带原文链接和正文摘录；同一事件多家报道只列一条，其余收在“同题另报”。")
    L.append("")

    # 三栏正文：美国重大 / 国内政策 / 突发事件，栏内突发置顶
    for t in order_names:
        rows = grouped_main[t]
        if not rows:
            continue
        show, more = cap_by_source(rows, per_src)
        L.append(f"## {t}（{len(rows)} 条）")
        L.append("")
        for r in show:
            L.extend(render_item(r, mark_key=True))
        if more:
            L.append(f"<details><summary>展开该栏其余 {len(more)} 条</summary>")
            L.append("")
            for r in more:
                L.extend(render_item(r, mark_key=True))
            L.append("</details>")
            L.append("")

    # lv0 兜底区（恒空时自动跳过）
    for name in order_names:
        rows = grouped[name]
        if not rows:
            continue
        rows.sort(key=lambda x: (-x["score"], -(x["ts"] or 0)))
        show, more = rows[:per_topic], rows[per_topic:]
        L.append(f"## 其他关注 · {name}（{len(rows)} 条）")
        L.append("")
        for r in show:
            L.extend(render_item(r))
        if more:
            L.append("<details><summary>展开该主题其余 "
                     f"{len(more)} 条</summary>")
            L.append("")
            for r in more:
                L.extend(render_item(r))
            L.append("</details>")
            L.append("")

    if hot:
        L.append("---")
        L.append("")
        L.append("## 热搜榜（去重后）")
        L.append("")
        for h in hot:
            L.append(f"- {h['word']} <sub>({h['source']} · {h.get('time', '')})</sub>")
        L.append("")

    L.append("---")
    L.append("")
    L.append("<details><summary>信息源状态</summary>")
    L.append("")
    for name, st in feed_stats.items():
        if st["ok"]:
            L.append(f"- ✅ {name}：{st['count']} 条")
        else:
            L.append(f"- ⚠️ {name}：{st['error']}")
    L.append("")
    L.append("</details>")
    L.append("")
    return "\n".join(L)


def select_mail_rows(items, cfg, run_time, exclude=None, pushed_titles=None):
    """挑出这封邮件真正要发的内容。

    exclude 是之前推送过的条目 id 集合：早报发过的晚报不再发，
    昨天发过的今天不再发。宁可发得少，也不拿旧闻凑条数——
    哪怕这一轮只剩一条没推过，就只发那一条。
    pushed_titles 是历史已推送的归一化标题，用来挡"换源换写法"的同一件事
    （id 不同但讲的是同一条新闻），只挡无新进展的，看板/日报不受影响。
    """
    lim = cfg.get("limits", {}) or {}
    excl = exclude or set()
    lv2 = [it for it in items if it.get("level", 0) == 2 and it["id"] not in excl]
    lv1 = [it for it in items if it.get("level", 0) == 1 and it["id"] not in excl]
    lv0 = [it for it in items if it.get("level", 0) == 0 and it["id"] not in excl]
    # 国家级大事加权在选稿层再补一道：收集打分加了，这里也加，
    # 保证已经抓回来的旧数据（打分时还没这个功能）同样能排上来
    heavy_kw = (cfg.get("heavy_events", {}) or {}).get("keywords", []) or []

    def _heavy_boost(rows):
        for it in rows:
            n = sum(1 for k in heavy_kw if k in (it.get("title") or ""))
            if n:
                it["score"] = it.get("score", 0) + min(n, 2) * 6

    for lst in (lv2, lv1, lv0):
        _heavy_boost(lst)
        lst.sort(key=lambda x: (-x["score"], -(x["ts"] or 0)))

    lv1_zh, lv1_en = split_en(lv1)
    lv0_zh, lv0_en = split_en(lv0)

    per_src = int(lim.get("mail_per_feed", 4))
    must_rows = diverse_pick(lv2, int(lim.get("mail_must", 20)), per_src)
    lv1_rows = diverse_pick(lv1_zh, int(lim.get("mail_level1", 12)), per_src)
    lv0_rows = diverse_pick(lv0_zh, int(lim.get("mail_interest", 8)), per_src)
    en_rows = lv1_en + lv0_en
    en_rows.sort(key=lambda x: (-x.get("level", 0), -x["score"], -(x["ts"] or 0)))
    en_rows = en_rows[:int(lim.get("mail_en", 3))]

    # 推送层去重：同题且无新进展的只留一条（突发 > 要闻 > 兴趣 > 外媒）。
    # 历史已推送的和本封已选中的一起比，挡掉的不再补位，宁少勿重。
    if pushed_titles is not None:
        chosen = []
        for bucket in (must_rows, lv1_rows, lv0_rows, en_rows):
            kept = drop_pushed_repeats(bucket, pushed_titles, chosen)
            chosen.extend(norm_title(r.get("title", "")) for r in kept)
            bucket[:] = kept

    return {
        "must": must_rows,
        "lv1": lv1_rows,
        "lv0": lv0_rows,
        "en": en_rows,
        # 这一轮真正发出去的条目，发送成功后登记，下一轮不再发
        "ids": {r["id"] for r in must_rows + lv1_rows + lv0_rows + en_rows},
        "skipped": sum(1 for it in items if it["id"] in excl),
        "rest_must": len(lv2) - len(must_rows),
        "rest_lv1": len(lv1_zh) - len(lv1_rows),
        "rest_lv0": len(lv0_zh) - len(lv0_rows),
    }


def build_mail_body(items, cfg, run_time, exclude=None, edition=None,
                    pushed_titles=None, hot=None):
    """邮件纯文本版。

    邮件要满足三件事：每条有原文链接、每条有正文摘录、条数不能太多。
    之前推送过的内容（exclude）直接跳过，不重复占版面。
    edition：补发时外部指定叫早报还是晚报（不传就按时间自动判断）。
    """
    sel = select_mail_rows(items, cfg, run_time, exclude, pushed_titles)
    if not edition:
        edition = "早报" if run_time.hour < 15 else "晚报"
    site = cfg.get("site_url", "")

    L = []
    L.append(f"新闻{edition} · {run_time.strftime('%Y年%m月%d日')}")
    L.append("=" * 34)
    head = (f"本次新增 {len(sel['ids'])} 条（其中突发 {len(sel['must'])} 条）")
    if sel["skipped"]:
        head += f"（另有 {sel['skipped']} 条之前已推送过，不再重复）"
    L.append(head)
    L.append(f"生成于 {run_time.strftime('%H:%M')}，覆盖最近 {cfg.get('hours_window', 30)} 小时")

    def block(title, rows, note=""):
        if not rows:
            return
        L.append("")
        L.append(f"【{title}】")
        L.append("-" * 34)
        if note:
            L.append(note)
        for i, r in enumerate(rows, 1):
            L.append(f"{i}. {r['title']}")
            meta = []
            if r["dt"]:
                meta.append(r["dt"].strftime("%m-%d %H:%M"))
            meta.append(r["source"])
            if r.get("why"):
                meta.append(r["why"])
            L.append("   " + " · ".join(meta))
            # 纯文本只当兜底（正文和样式都在 HTML 版里），不重复正文，省下的
            # 体积留给 HTML——139 邮箱对整封信的大小很敏感，超了会被判垃圾。
            L.append(f"   {r['link']}")

    # 邮件按三栏分节，和看板、桌面弹窗保持一致。
    # 用户打开邮件看到的就是"美国重大 / 国内政策 / 突发事件"三块，
    # 不用再猜哪条属于哪类。突发（level 2）在同栏里排最前面。
    # 英文条目（sel["en"]）也并入所属栏，不再单列"外媒原文"区——
    # 单列的话，总数对不上（23 条新闻邮件里要出现 23+ 条目），
    # 且英文条目明明属于"美国重大"却不在该栏，看着像漏了。
    order = list((cfg.get("topics", {}) or {}).keys())
    by_block = {t: [] for t in order}
    for r in sel["must"] + sel["lv1"] + sel["en"]:
        t = (r.get("topics") or [None])[0]
        by_block.setdefault(t or "其他", []).append(r)
    # 同栏内：突发 > 重大，再按分数
    for t in by_block:
        by_block[t].sort(key=lambda r: (-r.get("level", 0), -r.get("score", 0)))
    notes = {
        "美国重大": "总统与白宫表态、美联储、国会立法、关税与 AI 芯片监管、美股剧震。",
        "国内政策": "中央与国务院、央行与监管、财政与宏观数据。",
        "突发事件": "战争、天灾、重大事故，以及欧央行/日央行/OPEC 的重大决议。",
    }
    for t in order + ["其他"]:
        block(t, by_block.get(t) or [], notes.get(t, ""))
    if sel["rest_must"] + sel["rest_lv1"] > 0:
        L.append("")
        L.append(f"   还有 {sel['rest_must'] + sel['rest_lv1']} 条在网页版")

    if site:
        L.append("")
        L.append("=" * 34)
        L.append(f"完整 {len(items)} 条（按主题分类、可翻历史）：")
        L.append(site)
        L.append("")

    if hot:
        L.append("")
        L.append("【热搜前3 · 抖音/微博去重】")
        for h in hot:
            L.append(f"  · {h['word']}（{h['source']}）")
    L.append("— 新闻收集器自动发送，不要回复本邮件")
    return "\n".join(L), edition, sel


# ---------------------------------------------------------------- HTML 邮件
# 样式放在 <style> 里用类选择器，不要每条内联——内联会让 20 条新闻多出
# 四五 KB，中文本来一个字符 3 字节，整封信很容易超 139 的体积红线。
_MAIL_CSS = """<style>
body{margin:0}
.wrap{max-width:640px;margin:0 auto;padding:12px;font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#1a1d21;font-size:14px;line-height:1.6}
h2{font-size:18px;margin:0 0 4px}
h3{font-size:14px;margin:16px 0 4px;padding-bottom:5px;border-bottom:1px solid #e6e8ec}
h3.gold{color:#a8841c}
.sub{color:#999;font-size:12px;margin:0 0 10px}
.btn{display:inline-block;padding:6px 13px;margin:0 6px 6px 0;border:1px solid #2b5c8a;border-radius:15px;color:#2b5c8a;text-decoration:none;font-size:12px}
.btn.gold{border-color:#a8841c;color:#a8841c}
.it{padding:8px 0;border-bottom:1px solid #eee}
.tt{color:#1a1d21;font-weight:600;text-decoration:none}
.mt{color:#999;font-size:12px;margin-top:2px}
.mt b{color:#a8841c}
.bd{color:#666;font-size:13px;margin-top:4px}
.ai{margin-top:5px;padding:7px 9px;background:#f2f6fb;border-left:3px solid #2b5c8a;border-radius:4px;color:#41506b;font-size:12.5px;line-height:1.65}
.board{margin-top:16px;padding:11px;background:#eaf1f8;border-radius:8px;text-align:center}
.board a{color:#2b5c8a;text-decoration:none;font-size:13px;font-weight:600}
.foot{color:#999;font-size:11px;margin-top:12px}
</style>"""


def build_mail_html(items, cfg, run_time, sel, edition=None, hot=None):
    """HTML 版邮件：顶部一排类别按钮，点哪个跳哪个分类，
    手机邮箱里也能像网页看板那样挑着看。"""
    lim = cfg.get("limits", {}) or {}
    body_chars = int(lim.get("mail_body_chars", 90))
    if not edition:
        edition = "早报" if run_time.hour < 15 else "晚报"
    site = cfg.get("site_url", "")
    e = html.escape

    def item_html(r):
        meta = []
        if r["dt"]:
            meta.append(r["dt"].strftime("%m-%d %H:%M"))
        meta.append(e(r["source"]))
        if r.get("why"):
            meta.append(f"<b>{e(r['why'])}</b>")
        also = r.get("also") or []
        if also:
            meta.append(f"同题另报 {len(also)} 家")
        body = clean_body_text(r.get("body") or r.get("summary"))
        if body:
            body = trim_sentence(body, body_chars)
        # 一条只留一个链接（标题本身就是链接），省一份重复链接
        h = [f'<div class="it"><a class="tt" href="{e(r["link"], True)}">'
             f'{e(r["title"])}</a><div class="mt">' + " · ".join(meta) + "</div>"]
        if body:
            h.append(f'<div class="bd">{e(body)}</div>')
        # AI 影响分析：只有突发必看和重大新闻才有这个字段
        if r.get("ai"):
            h.append(f'<div class="ai">AI分析：{e(r["ai"])}</div>')
        h.append("</div>")
        return "".join(h)

    def section(sid, name, rows, gold=False, custom=""):
        cls = ' class="gold"' if gold else ""
        return (f'<a id="sec-{sid}"></a><h3{cls}>{e(name)}（{len(rows)}）</h3>'
                + (custom or "".join(item_html(r) for r in rows)))

    # 三栏分组：正文分节、顶部按钮、看板三处用同一套栏目名。
    # 英文条目并入所属栏（不再单列"外媒原文"区），保证一条只出现一次。
    topics_order = list((cfg.get("topics", {}) or {}).keys()) + ["其他"]
    _g = {t: [] for t in topics_order}
    for r in sel["must"] + sel["lv1"] + sel["en"]:
        t = (r.get("topics") or [None])[0] or "其他"
        _g.setdefault(t, []).append(r)
    for t in _g:
        _g[t].sort(key=lambda r: (-r.get("level", 0), -r.get("score", 0)))
    groups = [(t, rows) for t, rows in _g.items() if rows]

    # 顶部按钮：只有实际有内容的分类才出现。
    # 注意：手机邮箱 App（139/QQ 等）普遍不支持邮件内锚点跳转，点了没反应，
    # 所以按钮直接打开网页看板并定位到对应分类（看板支持 ?t=分类 参数）。
    def _btn(label, topic, gold=False):
        href = (f"{site}?t={urllib.parse.quote(topic, safe='')}" if site
                else f"#sec-{topic}")
        cls = ' class="btn gold"' if gold else ' class="btn"'
        return (f'<a href="{e(href, True)}"{cls} target="_blank" '
                f'rel="noopener">{label}</a>')

    btns = []
    for t, rows in groups:
        n2 = sum(1 for r in rows if r.get("level") == 2)
        label = f"{t} {len(rows)}" + (f"（突发 {n2}）" if n2 else "")
        btns.append(_btn(label, t, gold=(n2 > 0)))

    head = f'本次新增 {len(sel["ids"])} 条'
    if sel["skipped"]:
        head += f'，另有 {sel["skipped"]} 条之前已推送过（不再重复）'

    parts = [_MAIL_CSS, '<div class="wrap">',
             f'<h2>新闻{edition} · {run_time.strftime("%Y年%m月%d日")}</h2>',
             f'<p class="sub">{e(head)}</p>',
             '<div>' + "".join(btns) + "</div>",
             '<p class="sub">↑ 点分类按钮，在浏览器里打开该分类的完整列表</p>']

    for t, rows in groups:
        n2 = sum(1 for r in rows if r.get("level") == 2)
        parts.append(section(f"g-{topics_order.index(t)}", t, rows, gold=(n2 > 0)))

    if hot:
        rows = "".join(
            f'<div class="it"><span class="tt">{e(h["word"])}</span>'
            f'<div class="mt">{e(h["source"])} · 热搜前3（已去重）</div></div>'
            for h in hot)
        parts.append(section("g-hot", "热搜前3 · 抖音/微博", hot, custom=rows))

    if site:
        parts.append(f'<div class="board"><a href="{e(site, True)}">'
                     f'打开完整看板（按主题分类、可翻历史） ›</a></div>')
    parts.append('<p class="foot">— 新闻收集器自动发送，不要回复本邮件</p>')
    parts.append("</div>")
    return "".join(parts)


def send_mail(cfg, subject, body, body_html=""):
    """发邮件，成功返回 True（调用方据此决定是否登记"已推送"）。"""
    ec = cfg.get("email", {}) or {}
    if not ec.get("enabled"):
        return False

    # 优先读环境变量（GitHub Actions 用 Secrets 注入，密码不会进仓库）
    sender = os.environ.get("NEWS_MAIL_SENDER") or ec.get("sender")
    password = os.environ.get("NEWS_MAIL_PASSWORD") or ec.get("password")
    receiver_raw = os.environ.get("NEWS_MAIL_RECEIVER") or ec.get("receiver") or sender
    # 额外收件人：新增邮箱/测试时用，不动主收件人配置
    extra_raw = (os.environ.get("NEWS_MAIL_RECEIVER_EXTRA")
                 or ec.get("receiver_extra") or "")
    if extra_raw:
        receiver_raw = f"{receiver_raw},{extra_raw}"
    host = os.environ.get("NEWS_MAIL_HOST") or ec.get("smtp_host", "smtp.qq.com")
    port = int(os.environ.get("NEWS_MAIL_PORT") or ec.get("smtp_port", 465))

    # 支持多个收件人：用逗号或分号分隔
    receivers = [x.strip() for x in re.split(r"[,;，；]", receiver_raw or "") if x.strip()]
    if not receivers:
        receivers = [sender]

    if not password or not sender:
        print("  [邮件] 未配置账号密码，跳过")
        return False
    if body_html:
        # 纯文本打底（老客户端/反垃圾降级时兜底），HTML 版带类别按钮
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(body_html, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)
    # 缺 Date 和 Message-ID 会被邮件服务商当成垃圾邮件的典型特征，
    # 139 邮箱实测会因此拒收（550 Mail rejected score）。
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg["X-Mailer"] = "news-collector"
    text = msg.as_string()

    # 465 走 SSL；连不上时退到 587 + STARTTLS。网络类错误整体重试两轮，
    # GitHub/NAS 跑机器偶尔和邮件服务器握手超时，重试一次基本都能过；
    # 但内容类拒收（5xx/550）只试一次即放弃，靠漏发检测后续补发。
    plans = [(host, port, port != 465)]
    if port == 465:
        plans.append((host, 587, True))
    last_err = None
    rejected = False
    for attempt in range(2):
        for h, p, use_tls in plans:
            try:
                ctx = ssl.create_default_context()
                if use_tls:
                    with smtplib.SMTP(h, p, timeout=30) as s:
                        s.ehlo()
                        s.starttls(context=ctx)
                        s.ehlo()
                        s.login(sender, password)
                        s.sendmail(sender, receivers, text)
                else:
                    with smtplib.SMTP_SSL(h, p, context=ctx, timeout=30) as s:
                        s.login(sender, password)
                        s.sendmail(sender, receivers, text)
                print(f"  [邮件] 已发送至 {len(receivers)} 个地址：{', '.join(receivers)}"
                      f"（{h}:{p}）")
                return True
            except Exception as e:
                last_err = e
                emsg = str(e)
                # 139 反垃圾明确拒收（5xx，典型 550 Mail rejected）：内容问题，
                # 重试必败，只试一次即放弃，避免每个班次徒劳重试多端口/多轮。
                is_reject = ("550" in emsg or "Mail rejected" in emsg
                             or "reject" in emsg.lower()
                             or (isinstance(e, smtplib.SMTPResponseException)
                                 and getattr(e, "smtp_code", 0) >= 500))
                if is_reject:
                    rejected = True
                    print(f"  [邮件] 第 {attempt + 1} 轮 {h}:{p} 失败：{e}（内容被拒，停止重试）")
                    break
        if rejected:
            break
        time.sleep(5)
    if rejected:
        print("  [邮件] 发送被拒（疑似反垃圾拦截），本班不再重试；将靠漏发检测在后续班次补发")
    else:
        print(f"  [邮件] 发送失败：{last_err}")
    return False


def load_today_json(cfg, date_str):
    """读回当天已保存的数据，转成内部结构，用于同一天多次运行时累加"""
    data_dir = cfg.get("data_dir", "data")
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(BASE_DIR, data_dir)
    fp = os.path.join(data_dir, f"{date_str}.json")
    if not os.path.exists(fp):
        return []
    try:
        with open(fp, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []

    out = []
    for it in d.get("items", []):
        d_obj = None
        if it.get("time"):
            try:
                d_obj = dt.datetime.strptime(
                    f"{date_str} {it['time']}", "%Y-%m-%d %H:%M"
                ).astimezone()
            except Exception:
                d_obj = None
        title = it.get("title", "")
        link = it.get("link", "")
        out.append({
            "id": it.get("id") or item_id(link, title),
            "title": title,
            "link": link,
            "summary": it.get("summary", ""),
            "body": it.get("body", ""),
            "source": it.get("source", ""),
            "topics": it.get("topics", []) or [],
            "words": it.get("words", []) or [],
            "score": it.get("score", 0),
            "dt": d_obj,
            "ts": d_obj.timestamp() if d_obj else 0,
            "also": it.get("also", []) or [],
            "ntitle": norm_title(title),
            "is_key": it.get("level", 0) > 0,
            "level": it.get("level", 0),
            "why": it.get("why", ""),
            "tier": it.get("tier", ""),
            "group": it.get("group", ""),
        })
    return out


# ---------------------------------------------------------------- AI 影响分析
# 用 Pollinations 的免费文本接口（OpenAI 兼容、免注册、免key）。
# 只给突发必看和重大新闻做，分析结果缓存到 data/ai.json 随仓库提交，
# 同一条新闻绝不重复分析。调用失败就跳过，不影响发信主流程。
# （GitHub Models 实测整个域只返回占位响应，已弃用）
AI_CACHE_PATH = os.path.join(BASE_DIR, "data", "ai.json")
AI_ENDPOINTS = [("https://text.pollinations.ai/openai", False)]

_AI_PROMPT = (
    "你是新闻分析助手。针对下面这条新闻，用中文写2句话、总共不超过100字，"
    "分析它可能对哪些方面造成影响（如宏观政策、相关行业、金融市场、民生等）。"
    "要求：客观中性、基于常识推理、不夸大、不给投资建议、不编造事实和数据。"
    "直接输出分析文字，不要任何前缀、标题或格式标记。\n"
    "新闻标题：{title}\n新闻内容：{content}"
)


def _load_ai_cache():
    try:
        with open(AI_CACHE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_ai_cache(cache, keep_days=7):
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).strftime("%Y-%m-%d")
    cache = {k: v for k, v in cache.items()
             if isinstance(v, dict) and v.get("t", "") >= cutoff}
    os.makedirs(os.path.dirname(AI_CACHE_PATH), exist_ok=True)
    with open(AI_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)


def _ai_chat(model, title, content, token):
    prompt = _AI_PROMPT.format(title=title, content=content)
    errs = []
    for url, strip_org in AI_ENDPOINTS:
        body = json.dumps({
            "model": model.split("/")[-1] if strip_org else model,
            "messages": [
                {"role": "system", "content":
                 "你是新闻分析助手，用中文客观简洁地回答。"},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 220,
            "temperature": 0.4,
        }).encode()
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "news-collector"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
            try:
                d = json.loads(raw.decode("utf-8", "ignore"))
            except Exception:
                # 把最终URL/类型/响应开头带出来，方便在日志里确诊
                raise RuntimeError(
                    f"响应不是JSON: {raw[:120]!r} (final={r.geturl()}, "
                    f"ct={r.headers.get('Content-Type')})")
            choices = d.get("choices") or []
            return ((choices[0].get("message") or {}).get("content") or "").strip()
        except Exception as e:
            errs.append(f"{urllib.parse.urlsplit(url).netloc}: {str(e)[:130]}")
            continue  # 换下一个端点
    raise RuntimeError(" | ".join(errs) if errs else "无可用端点")


def ai_analyze(rows, cfg):
    """给重点条目补 AI 影响分析，成功后写到条目的 ai 字段。"""
    ac = cfg.get("ai", {}) or {}
    if not ac.get("enabled", True):
        return
    model = ac.get("model", "openai")
    max_items = int(ac.get("max_items", 16))

    cache = _load_ai_cache()
    todo = []
    for it in rows:
        iid = it.get("id")
        if not iid or it.get("ai"):
            continue
        if iid in cache:
            it["ai"] = cache[iid].get("a", "")
        else:
            todo.append(it)
    todo = todo[:max_items]
    if not todo:
        return
    print(f"  [AI] 需要新分析 {len(todo)} 条（模型 {model}）")

    fails = 0
    today = dt.date.today().strftime("%Y-%m-%d")
    for it in todo:
        content = clean_body_text(it.get("body") or it.get("summary") or "")[:400]
        if not content:
            content = it.get("title", "")
        try:
            txt = _ai_chat(model, it.get("title", ""), content, "")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                print("  [AI] 免费额度限流，剩余条目下次运行再补")
                break
            print(f"  [AI] 调用失败 HTTP {e.code}")
            fails += 1
        except Exception as e:
            print(f"  [AI] 调用失败：{str(e)[:80]}")
            fails += 1
        else:
            fails = 0
            if txt:
                it["ai"] = txt
                cache[it["id"]] = {"a": txt, "t": today}
        if fails >= 2:
            print("  [AI] 连续失败，停止本轮分析（不影响发邮件）")
            break
    _save_ai_cache(cache)


def write_json(items, cfg, run_time, feed_stats, hot=None):
    """把当天结果存成 data/YYYY-MM-DD.json，供网页看板渲染"""
    data_dir = cfg.get("data_dir", "data")
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(BASE_DIR, data_dir)
    os.makedirs(data_dir, exist_ok=True)

    # 分析结果从缓存带出来：就算这一轮没做新分析（比如只抓取的轮次），
    # 之前分析过的条目在看板上也照样显示
    ai_cache = _load_ai_cache()

    payload = {
        "date": run_time.strftime("%Y-%m-%d"),
        "generated_at": run_time.strftime("%Y-%m-%d %H:%M"),
        "hours_window": int(cfg.get("hours_window", 30)),
        "count": len(items),
        "sources_ok": sum(1 for v in feed_stats.values() if v["ok"]),
        "sources_total": len(feed_stats),
        "topics_order": list((cfg.get("topics", {}) or {}).keys()) + ["其他"],
        # 热搜独立字段：不混进 items，不参与三栏判定/必看区/邮件去重
        "hot": hot or [],
        "items": [
            {
                "id": it["id"],
                "title": it["title"],
                "link": it["link"],
                "summary": it["summary"][:400],
                "body": it.get("body", "")[:400],
                "source": it["source"],
                "also": it.get("also", [])[:5],
                "topics": it["topics"],
                "words": it["words"][:5],
                # 时间带日期前缀（月-日 时:分）。看板和桌面通知都读这个字段，
                # 延迟发送/隔天查看时才能分清新闻是哪天的（用户 2026-11-10 要求）。
                "time": it["dt"].strftime("%m-%d %H:%M") if it["dt"] else "",
                "score": round(it["score"], 1),
                "level": it.get("level", 0),
                "why": it.get("why", ""),
                "tier": it.get("tier", ""),
                "group": it.get("group", ""),
                "ai": (ai_cache.get(it["id"]) or {}).get("a", ""),
            }
            for it in items
        ],
    }
    fp = os.path.join(data_dir, f"{run_time.strftime('%Y-%m-%d')}.json")
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"数据已保存：{fp}")


def cleanup_old(output_dir, keep_days):
    if not os.path.isdir(output_dir):
        return
    cutoff = dt.datetime.now() - dt.timedelta(days=keep_days)
    for fn in os.listdir(output_dir):
        if not fn.endswith(".md"):
            continue
        fp = os.path.join(output_dir, fn)
        try:
            if dt.datetime.fromtimestamp(os.path.getmtime(fp)) < cutoff:
                os.remove(fp)
        except Exception:
            pass


# ---------------------------------------------------------------- 热搜榜
def _hot_overlap(a, b):
    """热搜词与另一条热搜词/新闻标题是否说同一件事（短词也适用）"""
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # 数字对不上（两边都有且不同）通常是两件事，别硬并
    n1, n2 = numbers_in(na), numbers_in(nb)
    if n1 and n2 and n1 != n2:
        return False
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    # 短词（>=4 字）被长标题完整包含 → 同一件事
    if len(short) >= 4 and short in long_:
        return True
    # 中文二元组重合度：同一件事的不同写法常只差个别修饰字（"9名"）
    ba = {na[i:i + 2] for i in range(len(na) - 1)}
    bb = {nb[i:i + 2] for i in range(len(nb) - 1)}
    if ba and bb and len(ba & bb) / len(ba | bb) >= 0.5:
        return True
    lcs = longest_common(na, nb)
    if lcs >= 4 and lcs / len(short) >= 0.6:
        return True
    return similar(na, nb)


def fetch_hot(cfg, items, run_time):
    """抓抖音/微博热搜前 N，做两层去重：
    ① 热搜之间撞车只留一条（按源顺序 + 榜顺序）
    ② 与当天正式新闻撞车时优先保留正式新闻（丢热搜，不动 items）
    结果单独返回，不混进 items，因此不参与三栏判定、不占必看区名额。
    """
    hcfg = cfg.get("hot_search") or {}
    if not hcfg.get("enabled", False):
        return []
    top_n = int(hcfg.get("top_n", 3))
    sources = hcfg.get("sources") or []
    out = []
    seen_hot = []
    news_titles = [it.get("title", "") for it in items]
    for src in sources:
        name = src.get("name", "热搜")
        kind = src.get("kind", "")
        url = src.get("url", "")
        if not url:
            continue
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": ("https://weibo.com/" if kind == "weibo"
                            else "https://www.douyin.com/"),
            })
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            cands = []
            if kind == "douyin":
                for x in (data.get("word_list") or []):
                    w = (x.get("word") or "").strip()
                    if w:
                        cands.append((w, x.get("hot_value") or 0))
            elif kind == "weibo":
                for x in ((data.get("data") or {}).get("realtime") or []):
                    if x.get("is_ad"):      # 微博榜里插的广告位，不算热搜
                        continue
                    w = (x.get("word") or "").strip().strip("#")
                    if w:
                        cands.append((w, x.get("num") or 0))
            kept = 0
            for w, heat in cands:
                if kept >= top_n:
                    break
                if any(_hot_overlap(w, t) for t in news_titles):
                    continue
                if any(_hot_overlap(w, s) for s in seen_hot):
                    continue
                seen_hot.append(w)
                out.append({
                    "word": w, "source": name, "heat": int(heat or 0),
                    "time": run_time.strftime("%m-%d %H:%M"),
                })
                kept += 1
            print(f"  ✅ {name}：{kept} 条（前 {top_n}）")
        except Exception as e:
            print(f"  ⚠️ {name}：跳过（{str(e)[:60]}）")
    return out


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="不写文件，只打印统计")
    ap.add_argument("--no-dedup", action="store_true",
                    help="忽略历史记录，生成完整报告（云端定时任务用）")
    ap.add_argument("--no-merge", action="store_true",
                    help="不合并当天已生成的内容，直接覆盖")
    ap.add_argument("--no-mail", action="store_true",
                    help="只抓取不发邮件（用于白天加密抓取，避免频繁打扰）")
    ap.add_argument("--force-mail", action="store_true",
                    help="测试：强制发一封，跳过节流和去重判断，且不登记发送状态")
    ap.add_argument("--config", default=CONFIG_PATH)
    args = ap.parse_args()

    cfg = load_config(args.config)
    topics = cfg.get("topics", {}) or {}
    excludes = cfg.get("exclude_keywords", []) or []
    title_excludes = cfg.get("title_excludes", []) or []
    weak = set(cfg.get("weak_keywords", []) or [])
    breaking_kw = (cfg.get("breaking", {}) or {}).get("keywords", []) or []
    heavy_kw = (cfg.get("heavy_events", {}) or {}).get("keywords", []) or []
    # 2026-11-06 新口径：只收三类大事（美国重大 / 国内政策 / 突发事件）。
    # 准入必须同时满足：命中某一栏的关键词 + 命中事件强度词。
    # 只命中栏目的（英伟达发新品、AI 评测榜）一律丢弃，不再留兴趣区。
    intensity_kw = (cfg.get("intensity", {}) or {}).get("keywords", []) or []
    # 总统级公开表态单独放行（用户点名要的一类，标题常无强度词）
    _sp = cfg.get("speech_rules", {}) or {}
    speech_subj = _sp.get("subjects", []) or []
    speech_verb = _sp.get("verbs", []) or []
    speech_geo = _sp.get("geo", []) or []
    # 产业巨头通道（2026-11-10）：具名主体 + 产业事件词 → 美国重大
    _ind = cfg.get("industry_rules", {}) or {}
    ind_person = _ind.get("persons", []) or []
    ind_subj = _ind.get("subjects", []) or []
    ind_verb = _ind.get("verbs", []) or []
    ind_excl = _ind.get("exclude", []) or []
    # A 层（2026-11-10）：监管/司法机构 + 重大事件词。命中即算重大，不进 B 层噪音过滤
    ind_auth = _ind.get("authority", []) or []
    ind_major = _ind.get("major_verbs", []) or []
    feeds = [f for f in (cfg.get("feeds", []) or []) if f.get("enabled", True)]
    hours_window = int(cfg.get("hours_window", 30))
    # 没有时间字段的源，每个源最多取多少条
    max_undated = int(cfg.get("max_undated", 15))

    run_time = dt.datetime.now().astimezone()
    cutoff = run_time - dt.timedelta(hours=hours_window)
    state = load_state()

    print(f"开始抓取 {len(feeds)} 个信息源…")
    feed_stats = {}
    pool = {}
    intl_fail = 0          # 连续失败的海外源数量
    proxy_cfg = (os.environ.get("NEWS_PROXY") or "").strip()
    proxy_on = False
    skip_intl = False
    if proxy_cfg:
        if proxy_alive(proxy_cfg):
            proxy_on = True
            # 代理地址可能带账号密码，日志里只报「在线」，不打印端点
            print("  [代理] 在线：仅 intl 源走代理，境内源保持直连")
        else:
            skip_intl = True
            # 端点不在线（电脑关机 / 客户端没开）→ 本班外媒源直接跳过，零等待
            print("  [代理] 端点不在线，本班跳过外媒源（境内源照常，不等握手）")

    for fd in feeds:
        name = fd.get("name", fd.get("url", "?"))
        is_intl = bool(fd.get("intl"))
        if is_intl and skip_intl:
            feed_stats[name] = {"ok": False, "count": 0,
                                "error": "代理不在线，本班跳过外媒源"}
            continue
        # 海外源连续失败 3 个，说明当前网络到不了境外，剩下的直接跳过
        if is_intl and intl_fail >= 3:
            feed_stats[name] = {"ok": False, "count": 0, "error": "网络无法访问境外源，已跳过"}
            print(f"  ⏭️ {name}：跳过（境外源不可达）")
            continue
        # 支持 url 写成列表：主地址失败时按顺序切备用地址
        urls = fd.get("url", "")
        if isinstance(urls, str):
            urls = [urls]
        try:
            xml_text = None
            last_err = None
            # 没配代理：境外源短超时、不重试（连不上通常是网络不通，重试没意义）
            # 配了代理：握手可能慢，给足 20 秒并允许重试一次
            if is_intl and proxy_on:
                tmo, rty = 20, 1
            elif is_intl:
                tmo, rty = 8, 0
            else:
                tmo, rty = 20, 2
            for u in urls:
                try:
                    xml_text = fetch(u, timeout=tmo, retries=rty,
                                     use_proxy=(is_intl and proxy_on))
                    break
                except Exception as e:
                    last_err = e
            if xml_text is None:
                raise last_err
            if fd.get("type") == "json_lives":
                entries = parse_json_lives(xml_text)
            elif fd.get("type") == "pbc_html":
                entries = parse_pbc(xml_text)
            else:
                entries = parse_feed(xml_text)
            if not entries:
                raise ValueError("未解析到条目")
            is_live = bool(fd.get("live"))
            cnt = 0
            undated = 0
            for title, link, summary, pub in entries:
                if not title or len(title) < 4:
                    continue
                pdt = parse_time(pub)
                if pdt:
                    if pdt < cutoff:
                        continue
                else:
                    # 源没提供时间（如新华网），无法判断新鲜度，
                    # 只按顺序取前若干条（RSS 一般最新在前），避免倒出整库旧闻
                    if undated >= max_undated:
                        continue
                    undated += 1
                text = f"{title} {summary}"
                # 排除
                if any(kw and kw in text for kw in excludes):
                    continue
                # 过滤评论、图解、纪录片等非新闻栏目
                if any(kw and kw in title for kw in title_excludes):
                    continue
                # 源级黑名单：机构源"源即准入"后，用它挡日常事务。
                # 央行官网一天好几条"行长会见XX集团董事长"，全是外事应酬，
                # 不挡的话这些全进国内政策要闻。
                if any(kw and kw in title for kw in (fd.get("deny") or [])):
                    continue

                # 栏目归属只看标题：摘要里几乎每篇都会提到"美国""关税""美联储"，
                # 用摘要匹配会把整版稿子都灌进美国栏（实测：英国央行加息被归到美国）。
                hits, words = match_topics(title, topics, weak, title)

                # 突发词、强度词都只在标题里匹配：正文顺带提一句的不算
                hit_breaking = [k for k in breaking_kw if kw_hit(k, title)]
                hit_int = [k for k in intensity_kw if kw_hit(k, title)]
                hit_heavy = [k for k in heavy_kw if kw_hit(k, title)]

                # ---- 准入门槛（2026-11-06 重构）----
                # 只收三种：美国重大、国内政策、突发事件。
                # ① 命中某一栏 → 决定进哪一栏
                # ② 命中事件强度词 → 证明这事真的发生了
                # 只满足①的（英伟达发新品、AI 评测榜）直接丢，不再留兴趣区。
                # 例外：美联储、SEC、统计局这类机构源发的就是事件，源即准入。
                is_inst = bool(fd.get("institution"))
                fd_block = fd.get("block") or ""
                # 总统/白宫的表态本身就是信号，不需要"事件强度词"
                subj_hit = any(kw_hit(k, title) for k in speech_subj)
                verb_hit = any(kw_hit(k, title) for k in speech_verb)
                geo_hit = any(kw_hit(k, title) for k in speech_geo)
                hit_speech = subj_hit and verb_hit
                # 地缘安全网（2026-11-10）：主语提到地缘实体即算美国重大，
                # 恢复被删动词误伤的重要地缘表态（"特朗普称不后悔发动伊朗战事"）。
                hit_geo_speech = subj_hit and geo_hit
                # 产业巨头通道（2026-11-10）：分 A/B 两层。
                # A 层｜重大事件：主体 + 监管/司法机构（国会、FBI、SEC、国家安全…）
                #   或司法人事词（调查、起诉、免职…）→ 直接算重大，并豁免产品噪音排除。
                #   锚点用【机构名】而不是动词——"免去CEO职务""出席闭门简报"
                #   这类表述永远穷举不完动词（英伟达 -16.4% 那轮就是整条漏掉）。
                # B 层｜经营事件：主体 + 财报/订单/产能等，且不含产品噪音。
                ind_person_hit = any(kw_hit(k, title) for k in ind_person)
                ind_subj_hit = any(kw_hit(k, title) for k in ind_subj)
                ind_verb_hit = any(kw_hit(k, title) for k in ind_verb)
                ind_excl_hit = any(kw_hit(k, title) for k in ind_excl)
                ind_auth_hit = [k for k in ind_auth if kw_hit(k, title)]
                ind_major_hit = [k for k in ind_major if kw_hit(k, title)]
                # 人物冒号放行：只认"黄仁勋：xxx"这种人物名紧跟冒号的形式。
                # 不认"马斯克描绘…童话："——那是观点/软文，不是产业表态。
                ind_person_colon = any(
                    re.search(re.escape(k) + r"\s*[：:]", title) for k in ind_person)
                ind_core = ind_person_hit or ind_subj_hit
                hit_industry_major = ind_core and bool(ind_auth_hit or ind_major_hit)
                hit_industry = hit_industry_major or (
                    (not ind_excl_hit)
                    and ((ind_core and ind_verb_hit) or ind_person_colon))
                if not hits and (hit_speech or hit_geo_speech or hit_industry):
                    hits, words = ["美国重大"], []
                if not hits and fd_block and (is_inst or (hit_int and fd.get("intl"))):
                    # 只给外媒兜底：英文标题常不写机构全名（"Fed cuts rates"）。
                    # 中文源不能用源级兜底——中新网国内一天几十条通稿，
                    # 兜底等于把地方小文件全收进国内政策。
                    hits, words = [fd_block], []
                if not hits:
                    continue
                if not (is_inst or hit_int or hit_speech or hit_geo_speech or hit_industry):
                    continue
                # 主语提到地缘实体：归美国重大（override 到首栏），宁可不漏重要地缘
                # 产业主体被监管/司法打击：同样 override 到首栏，且定为重大
                if hit_geo_speech or hit_industry_major:
                    hits = ["美国重大"]
                # 一条只留一个主归属：同一条稿子可能同时命中美国栏和国际栏
                # （比如"特朗普宣布制裁伊朗"），按 weight 取主栏，
                # 免得同一条新闻在三个栏目里各出现一次。
                hits.sort(key=lambda t: -topics.get(t, {}).get("weight", 1))
                hits = hits[:1]
                # 2=突发（战争、天灾、重大事故、总统级宣布）
                # 1=重大（政策发布、监管动作、宏观数据）
                # 产业主体被调查/免职/起诉 → 按 2 处理，它跟突发一样冲击股价
                level = 2 if (hit_breaking or hit_industry_major) else 1

                why = hit_breaking[0] if hit_breaking else (hit_int[0] if hit_int else "")
                if hit_industry_major and not why:
                    why = "监管司法·" + "、".join((ind_auth_hit + ind_major_hit)[:2])
                iid = item_id(link, title)
                score = 0
                for t in hits:
                    score += topics[t].get("weight", 1)
                score += title_hits(title, topics) * 2
                # 分级加权：必看最优先，要闻次之
                if level == 2:
                    score += 12
                elif level == 1:
                    score += 5
                if hit_breaking:
                    score += min(len(hit_breaking), 3) * 2
                if hit_int:
                    score += min(len(hit_int), 3) * 2
                # 国家级大事加权：五中全会、国务院常务会议这类不能被同源通稿挤掉
                if hit_heavy:
                    score += min(len(hit_heavy), 2) * 6
                # 时效加权：越新越靠前
                if pdt:
                    age_h = (run_time - pdt).total_seconds() / 3600
                    score += max(0, 3 - age_h / 8)

                if iid in pool:
                    old = pool[iid]
                    if score > old["score"]:
                        old["score"] = score
                    if level > old.get("level", 0):
                        old["level"] = level
                    if why and not old.get("why"):
                        old["why"] = why
                    continue

                pool[iid] = {
                    "id": iid,
                    "title": title,
                    "link": link,
                    "summary": summary,
                    "source": name,
                    "topics": hits,
                    "words": words,
                    "score": score,
                    "dt": pdt,
                    "ts": pdt.timestamp() if pdt else 0,
                    "level": level,
                    "why": why,
                    "tier": fd.get("tier", ""),
                    "group": fd.get("group") or name,
                }
                cnt += 1
            feed_stats[name] = {"ok": True, "count": cnt, "error": ""}
            print(f"  ✅ {name}：{cnt} 条")
            if is_intl:
                intl_fail = 0
        except Exception as e:
            msg = str(e)[:60] or e.__class__.__name__
            feed_stats[name] = {"ok": False, "count": 0, "error": msg}
            print(f"  ⚠️ {name}：跳过（{msg}）")
            if is_intl:
                intl_fail += 1
        time.sleep(0.8)  # 源之间留间隔，避免触发限流

    items = list(pool.values())

    # ---- 同一事件合并：巴西大选被六家媒体各写一条，只留一条，其余挂在"同题另报" ----
    items.sort(key=lambda x: (-x["level"], -x["score"], -(x["ts"] or 0)))
    before = len(items)
    items = cluster_items(items)
    if before > len(items):
        print(f"  同题合并：{before} 条合并为 {len(items)} 条（其余来源记在“同题另报”）")

    # 过滤已推送过的（首次运行不启用，避免第一天空白）
    # --no-dedup 时跳过这一步：云端每天只跑一次，不需要增量过滤
    is_first_run = len(state) == 0
    if not args.no_dedup and not is_first_run:
        fresh = [it for it in items if it["id"] not in state]
        skipped = len(items) - len(fresh)
        if skipped:
            print(f"  去重：跳过 {skipped} 条已推送过的")
        items = fresh

    items.sort(key=lambda x: (-x["score"], -(x["ts"] or 0)))
    print(f"\n本次新增 {len(items)} 条")

    # 摘要太短的去原文页面补抓正文，让每条新闻下面都有实质内容
    enrich_items(items, cfg)

    # 同一天多次运行时，把新内容累加到已有日报，而不是覆盖。
    # 一天跑两次时，晚上那次不会因为某个源临时失败而丢掉早上的内容。
    date_str = run_time.strftime("%Y-%m-%d")
    if not args.no_merge:
        prev = load_today_json(cfg, date_str)
        if prev:
            # 只累加属于当前栏目的条目。改口径那天（比如从"科技/财经/时政"
            # 换成"美国重大/国内政策/突发事件"）旧数据的标签已经不存在了，
            # 不滤掉就会把几百条旧分类混进当天，看板上新老栏目一起出现。
            valid_topics = set((cfg.get("topics", {}) or {}).keys())
            prev = [p for p in prev
                    if (p.get("topics") or [None])[0] in valid_topics]
            have = {it["id"] for it in items}
            merged = items + [p for p in prev if p["id"] not in have]
            merged.sort(key=lambda x: (-x["score"], -(x["ts"] or 0)))
            if len(merged) > len(items):
                print(f"  累加当天已收录的 {len(prev)} 条，共 {len(merged)} 条")
            # 跨批次重新聚类：同一条新闻分两次抓到（比如早上中新网、下午华尔街见闻），
            # 各自批次内聚过类、互相之间没比过，不重聚就会出现一张事件两张卡
            before = len(merged)
            merged = cluster_items(merged)
            if before > len(merged):
                print(f"  跨批次同题合并：{before} 条并为 {len(merged)} 条")
            items = merged

    # AI 影响分析：只给这封信要发的突发必看 + 重大新闻做，
    # 分析挂在条目对象上，后面的邮件和看板数据都会带上
    if not args.no_mail and not args.dry_run:
        _pt = [] if getattr(args, "force_mail", False) else [
            e["t"] for e in load_mailed_events() if e.get("t")]
        _sel_prev = select_mail_rows(items, cfg, run_time,
                                     exclude=set(load_mailed()), pushed_titles=_pt)
        ai_analyze(_sel_prev["must"] + _sel_prev["lv1"], cfg)

    # 没有内容时不覆盖当天已有的日报（避免把好报告刷成空）
    output_dir = cfg.get("output_dir", "reports")
    if not os.path.isabs(output_dir):
        output_dir = os.path.join(BASE_DIR, output_dir)
    today_fp = os.path.join(output_dir, f"{date_str}.md")

    if not items:
        if os.path.exists(today_fp):
            print("今天没有新内容，保留已有日报不覆盖")
        else:
            print("今天没有新内容，且无历史日报，跳过生成")
        # 仍然可以发一封"无更新"的邮件，这里选择不发
        return

    # 热搜榜：与当天正式新闻去重后单独成栏，不参与三栏/必看区/邮件节流
    hot = fetch_hot(cfg, items, run_time)
    if hot:
        print(f"  热搜榜：{len(hot)} 条（已去重）")

    report = build_report(items, cfg, run_time, feed_stats, hot=hot)

    if args.dry_run:
        print("\n--- 预览前 5 条 ---")
        for it in items[:5]:
            print(f"  [{it['source']}] {it['title']}")
        return

    os.makedirs(output_dir, exist_ok=True)
    with open(today_fp, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"报告已保存：{today_fp}")

    # 同时存一份结构化数据，供网页看板读取
    write_json(items, cfg, run_time, feed_stats, hot=hot)

    # 更新状态
    now_ts = run_time.timestamp()
    for it in items:
        state[it["id"]] = now_ts
    save_state(state)

    cleanup_old(output_dir, int(cfg.get("keep_days", 90)))

    # 邮件
    run_hm = run_time.hour * 100 + run_time.minute
    today_key = run_time.strftime("%Y-%m-%d")
    mstate = load_mailstate()
    force = getattr(args, "force_mail", False)
    if args.no_mail and not force:
        print("  [邮件] 本次只抓取，不发邮件")
        return
    # 一天跑好几次，但每个时段只发一封：谁先跑起来谁发，发过就跳过。
    # GitHub 定时任务经常漏跑/严重延迟（实测晚报三个点能连续几天全跳），
    # 所以时段外也别白跑：凌晨补昨天的晚报，下午补今天的早报。
    slot = state_key = edition = None
    if force:
        # 测试发信：不看时段、不看已推送记录，也不登记任何状态，
        # 保证不会占掉今晚/明早那一封正式的。
        slot = "pm" if run_hm >= 1500 else "am"
        state_key = today_key
        edition = "晚报" if slot == "pm" else "早报"
        print("  [邮件] 测试模式：跳过节流与时段判断，本次不登记发送状态")
    elif 830 <= run_hm < 1500:
        slot, state_key = "am", today_key
    elif run_hm >= 2030:
        slot, state_key = "pm", today_key
    elif run_hm < 900:
        # 凌晨（00:00-08:59）：昨天晚报还没发过 -> 补发
        ykey = (run_time - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        if not (mstate.get(ykey) or {}).get("pm"):
            slot, state_key, edition = "pm", ykey, "晚报"
    else:
        # 下午（15:00-20:29）：今天早报还没发过 -> 补发
        if not (mstate.get(today_key) or {}).get("am"):
            slot, state_key, edition = "am", today_key, "早报"
    if not slot:
        print(f"  [邮件] {run_time.strftime('%H:%M')} 该发的都发过了，本次只抓取")
        return
    # 早报从 08:30 起直接发（不依赖电脑开机/代理在线）：盘前必有境内早报；
    # 若 08:30 用户未开机则外媒为空，9 点后抓到的外媒只进看板/晚报，不重发早报。
    # 旧逻辑「代理不在线留信到开机班」已取消——用户常 12 点后才开机，会拖到中午。
    if edition:
        print(f"  [邮件] 发现 {state_key} 的{edition}漏发，本次补发")
    if not force and (mstate.get(state_key) or {}).get(slot):
        label = "早报" if slot == "am" else "晚报"
        print(f"  [邮件] {state_key} 的{label}已发过"
              f"（{mstate[state_key][slot]}），本次跳过")
        return
    # 排除之前推送过的：早报发过的晚报不发，昨天发过的今天不发，宁少勿重
    mailed = load_mailed()
    exclude_ids = set() if force else set(mailed)
    # 事件指纹：挡住"换个源/换种写法又出现一次"的同一件事（id 拦不住）
    mailed_events = [] if force else load_mailed_events()
    pushed_titles = [e["t"] for e in mailed_events if e.get("t")]
    # 体积兜底：139 邮箱对整封信大小很敏感，超了容易被判垃圾邮件，
    # 所以先按配置生成，太大就自动减条目、缩摘要，直到落进上限。
    max_kb = float((cfg.get("limits", {}) or {}).get("mail_max_kb", 17))
    tiers = [
        {},
        {"mail_must": 8, "mail_level1": 6, "mail_interest": 4,
         "mail_en": 2, "mail_body_chars": 70},
        {"mail_must": 6, "mail_level1": 5, "mail_interest": 3,
         "mail_en": 1, "mail_body_chars": 55},
    ]
    plain = html_mail = sel = None
    size_kb = 0
    ed_fix = edition  # 补发时固定叫"早报/晚报"，不按当前时间判断
    for over in tiers:
        cfg_try = copy.deepcopy(cfg)
        if over:
            cfg_try.setdefault("limits", {}).update(over)
        plain, edition, sel = build_mail_body(
            items, cfg_try, run_time, exclude=exclude_ids, edition=ed_fix,
            pushed_titles=pushed_titles, hot=hot)
        if not sel["ids"]:
            print(f"  [邮件] 本轮 {len(items)} 条内容之前都推送过，不发邮件（宁少勿重）")
            return
        html_mail = build_mail_html(items, cfg_try, run_time, sel,
                                    edition=ed_fix, hot=hot)
        size_kb = (len(plain.encode("utf-8")) + len(html_mail.encode("utf-8"))) / 1024
        if size_kb <= max_kb:
            break
        print(f"  [邮件] {size_kb:.0f} KB 超过 {max_kb:.0f} KB 上限，自动精简后重排")
    print(f"  [邮件] {len(sel['ids'])} 条，体积 {size_kb:.0f} KB")
    subject = (
        f"新闻{edition} {run_time.strftime('%m-%d')} · "
        f"突发 {len(sel['must'])} 条 / 新增 {len(sel['ids'])} 条")
    if force:
        subject = "[测试] " + subject
    ok = send_mail(cfg, subject, plain, html_mail)
    # 发送成功才登记：条目登记（防重复）和时段登记（防重发）
    if ok and force:
        print("  [邮件] 测试发信成功，不登记状态")
    elif ok:
        now_ts = run_time.timestamp()
        for iid in sel["ids"]:
            mailed[iid] = now_ts
        save_mailed(mailed)
        # 登记事件指纹：下一封邮件/下一轮通知不再出现同一件事
        have_t = {e.get("t") for e in mailed_events}
        for it in items:
            if it["id"] not in sel["ids"]:
                continue
            nt = norm_title(it.get("title", ""))
            if nt and nt not in have_t:
                have_t.add(nt)
                mailed_events.append({"t": nt, "ts": now_ts})
        save_mailed_events(mailed_events)
        mstate.setdefault(state_key, {})[slot] = run_time.strftime("%H:%M")
        save_mailstate(mstate)


if __name__ == "__main__":
    main()
