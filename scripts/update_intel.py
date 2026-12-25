# -*- coding: utf-8 -*-
"""
每日具身智能行业情报抓取脚本（GitHub Actions 定时运行）
数据源：
  1. arXiv API      —— 具身智能/人形机器人/VLA 最新论文（免费、无需密钥）
  2. GitHub Search  —— 相关开源仓库动态（Actions 内置 GITHUB_TOKEN 提额）
  3. 国内媒体 RSS   —— 机器之心 / 量子位 / 36氪（可选，失败自动跳过）
输出：data/intel.json  { updated_at, items: [...] }
仅使用 Python 标准库，无需安装任何依赖。
"""
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

OUT = os.path.join(os.path.dirname(__file__), "..", "data", "intel.json")
UA = "embodied-intel-mgmt-daily-intel/1.0 (+https://github.com/Depression372112/embodied-intel-mgmt)"
MAX_ITEMS = 300          # 数据文件最多保留条数
KEEP_DAYS = 60           # 以及最多保留天数
SUMMARY_LEN = 200        # 摘要截断长度

stats = {"arxiv": 0, "github": 0, "rss": 0, "errors": []}


def http_get(url, timeout=25, headers=None):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "*/*")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.URLError as e:
        # urllib 将 SSL 证书错误包装在 URLError.reason 中
        if "CERTIFICATE_VERIFY_FAILED" not in str(e.reason):
            raise
        # 部分环境（如 Windows 本地 Python）证书链不全，对公开只读数据降级处理
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.read()


def parse_xml_lenient(raw):
    """容错解析 RSS/Atom：先修正常见的不规范 XML（裸 &、HTML 实体）"""
    text = raw.decode("utf-8", errors="replace")
    text = re.sub(r"&(?!#?\w+;)", "&amp;", text)
    text = re.sub(r"&nbsp;?", " ", text)
    return ET.fromstring(text.encode("utf-8"))


def clean(text, limit=SUMMARY_LEN):
    text = re.sub(r"\s+", " ", (text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def fetch_arxiv():
    """arXiv Atom API：按提交日期倒序取最新论文"""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    queries = [
        'all:"embodied intelligence"',
        'all:"humanoid robot"',
        'all:"vision-language-action"',
    ]
    items = []
    for q in queries:
        url = (
            "http://export.arxiv.org/api/query?search_query="
            + urllib.parse.quote(q)
            + "&sortBy=submittedDate&sortOrder=descending&max_results=8"
        )
        try:
            root = ET.fromstring(http_get(url))
            for entry in root.findall("a:entry", ns):
                title = clean(entry.findtext("a:title", default="", namespaces=ns), 150)
                link = entry.findtext("a:id", default="", namespaces=ns).strip()
                published = entry.findtext("a:published", default="", namespaces=ns)[:10]
                authors = [
                    a.findtext("a:name", default="", namespaces=ns)
                    for a in entry.findall("a:author", ns)
                ]
                summary = clean(entry.findtext("a:summary", default="", namespaces=ns))
                items.append({
                    "date": published,
                    "category": "论文",
                    "company": "arXiv",
                    "title": title,
                    "detail": ("作者：" + "、".join(authors[:3]) + (" 等" if len(authors) > 3 else "") + "｜" if authors else "") + summary,
                    "source": "arXiv",
                    "url": link,
                })
            stats["arxiv"] += 1
        except Exception as e:  # 单查询失败不影响其他源
            stats["errors"].append("arxiv %s: %s" % (q, e))
        time.sleep(3)  # arXiv 官方建议请求间隔
    return items


def fetch_semantic_scholar():
    """Semantic Scholar Graph API（免费匿名）：arXiv 被限流时的论文备用源
    bulk 接口支持按出版日期倒序，取最新论文"""
    items = []
    for q in ['"embodied intelligence"', '"humanoid robot"']:
        url = (
            "https://api.semanticscholar.org/graph/v1/paper/search/bulk?query="
            + urllib.parse.quote(q)
            + "&fields=title,abstract,authors,publicationDate,url,externalIds"
            + "&sort=publicationDate:desc"
        )
        try:
            data = json.loads(http_get(url, timeout=25).decode("utf-8"))
            for p in (data.get("data") or [])[:8]:
                title = clean(p.get("title"), 150)
                if not title:
                    continue
                authors = [a.get("name", "") for a in (p.get("authors") or [])]
                ext = p.get("externalIds") or {}
                link = ("https://arxiv.org/abs/" + ext["ArXiv"]) if ext.get("ArXiv") else (p.get("url") or "")
                items.append({
                    "date": p.get("publicationDate") or "",
                    "category": "论文",
                    "company": "Semantic Scholar",
                    "title": title,
                    "detail": ("作者：" + "、".join(authors[:3]) + (" 等" if len(authors) > 3 else "") + "｜" if authors else "") + clean(p.get("abstract") or ""),
                    "source": "Semantic Scholar",
                    "url": link,
                })
        except Exception as e:
            stats["errors"].append("s2 %s: %s" % (q, e))
        time.sleep(2)
    return items


def fetch_github():
    """GitHub Search API：相关开源仓库（按最近更新排序）"""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    items = []
    for q in ["embodied intelligence", "humanoid robot"]:
        url = (
            "https://api.github.com/search/repositories?q="
            + urllib.parse.quote(q)
            + "&sort=updated&order=desc&per_page=6"
        )
        try:
            data = json.loads(http_get(url, headers=headers).decode("utf-8"))
            for r in data.get("items", []):
                desc = r.get("description") or ""
                items.append({
                    "date": (r.get("pushed_at") or "")[:10],
                    "category": "开源",
                    "company": r.get("owner", {}).get("login", "GitHub"),
                    "title": r["full_name"] + "：" + clean(desc, 80),
                    "detail": "★ %s ｜ 语言：%s ｜ 最近更新：%s" % (
                        r.get("stargazers_count", 0),
                        r.get("language") or "—",
                        (r.get("pushed_at") or "")[:10],
                    ),
                    "source": "GitHub",
                    "url": r.get("html_url", ""),
                })
            stats["github"] += 1
        except Exception as e:
            stats["errors"].append("github %s: %s" % (q, e))
        time.sleep(2)
    return items


def fetch_rss():
    """国内媒体 RSS（可选源）：机器人相关关键词过滤，失败自动跳过"""
    feeds = [
        ("量子位", "https://www.qbitai.com/feed"),
        ("IT之家", "https://www.ithome.com/rss/"),
    ]
    kw = re.compile(r"机器人|具身|人形|机器狗|humanoid|robot|embodied", re.I)
    items = []
    for name, url in feeds:
        try:
            raw = http_get(url, timeout=15)
            root = parse_xml_lenient(raw)
            count = 0
            # RSS 2.0：<channel><item>；Atom：<entry>
            entries = root.findall(".//item")
            if not entries:
                entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
            for it in entries:
                if count >= 4:
                    break
                title = clean(it.findtext("title") or "", 120)
                desc = clean(it.findtext("description") or it.findtext("summary") or "")
                if not (kw.search(title) or kw.search(desc)):
                    continue
                link = (it.findtext("link") or "").strip()
                if not link:  # Atom 的 link 是属性
                    le = it.find("{http://www.w3.org/2005/Atom}link")
                    link = le.get("href", "") if le is not None else ""
                pub = (it.findtext("pubDate") or it.findtext("published") or it.findtext("updated") or "")
                date = ""
                m = re.search(r"(\d{4})-(\d{2})-(\d{2})", pub)
                if m:
                    date = m.group(0)
                else:  # RFC 822 格式：Tue, 23 Dec 2026 08:00:00 +0800
                    try:
                        date = datetime.strptime(pub.strip(), "%a, %d %b %Y %H:%M:%S %z").strftime("%Y-%m-%d")
                    except Exception:
                        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                items.append({
                    "date": date,
                    "category": "媒体",
                    "company": name,
                    "title": title,
                    "detail": desc,
                    "source": name,
                    "url": link,
                })
                count += 1
            stats["rss"] += 1
        except Exception as e:
            stats["errors"].append("rss %s: %s" % (name, e))
    return items


def main():
    print("开始抓取每日情报…")
    papers = fetch_arxiv()
    if not papers:  # arXiv 对云 IP 限流（429）时，降级到 Semantic Scholar
        print("arXiv 不可用，切换到 Semantic Scholar 备用论文源…")
        papers = fetch_semantic_scholar()
    fresh = papers + fetch_github() + fetch_rss()
    print("本次抓取：论文 %d 条，开源 %d 条，媒体 %d 条" % (
        sum(1 for i in fresh if i["category"] == "论文"),
        sum(1 for i in fresh if i["category"] == "开源"),
        sum(1 for i in fresh if i["category"] == "媒体"),
    ))

    # 读取历史数据，按 URL 去重合并（新条目在前）
    old_items = []
    if os.path.exists(OUT):
        try:
            with open(OUT, encoding="utf-8") as f:
                old_items = json.load(f).get("items", [])
        except Exception:
            old_items = []
    seen = set()
    merged = []
    for it in fresh + old_items:
        key = it.get("url") or it.get("title")
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(it)

    # 只保留 KEEP_DAYS 天内的数据，且总量封顶
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    merged = [i for i in merged if (i.get("date") or "9999") >= cutoff][:MAX_ITEMS]

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": merged,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print("已写入 %s：共 %d 条（历史合并去重后）" % (OUT, len(merged)))
    if stats["errors"]:
        print("部分源异常（已容错跳过）：")
        for e in stats["errors"]:
            print("  - " + e)


if __name__ == "__main__":
    main()
