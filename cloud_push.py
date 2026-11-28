#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火柴人 · 云端大脑（在 GitHub Actions 上每半小时跑一次，电脑关机也照常工作）

每次运行：
  1. 抓各个信息源的新文章
  2. DeepSeek 挑出值得知道的、去重、写中文摘要、打「重要程度」分 —— token 只在这里花一遍
  3. 结果写进 news.json（只留最近 3 天，自动补新删旧）。workflow 会把它存到仓库的 news-data 分支，
     桌面火柴人直接下载这个文件，自己不再抓、不再花 token
  4. 每天早上（config 里的 cloud_push_hour 点以后）从最近 24 小时里挑最重要的 1 条，带精简讲解推到飞书

需要的 GitHub Secrets（仓库 Settings → Secrets and variables → Actions）：
  DEEPSEEK_API_KEY   DeepSeek 的 Key
  FEISHU_WEBHOOK     飞书群机器人的 webhook 地址
  FEISHU_SECRET      飞书机器人的签名密钥（没开签名校验就不用填）
"""

import calendar
import json
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

HERE = Path(__file__).resolve().parent
os.environ.setdefault("AI_NEWS_PET_DATA", str(HERE / "data" / "state"))
sys.path.insert(0, str(HERE))

import feedparser  # noqa: E402
import requests  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

import core  # noqa: E402
from core import UA, clean_text, load_json, log, save_json, today_str  # noqa: E402

NEWS_FILE = Path(os.environ.get("NEWS_FILE") or (HERE / "data" / "news.json"))
SEEN_FILE = core.DATA_DIR / "seen.json"              # 看过的文章链接（避免重复总结、重复花钱）
PUSHED_FILE = core.DATA_DIR / "feishu_pushed.json"   # 推过飞书的新闻链接
FORMAT_VERSION = 1      # news.json 的格式版本；桌面火柴人靠它判断读不读得懂
MAX_PER_DAY = 15        # 保险丝：一天最多收录多少条，防止某个源突然刷屏


# ------------------------------------------------------------------ 抓新闻
def fetch_rss(src):
    r = requests.get(src["url"], headers=UA, timeout=20)
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    items = []
    for e in feed.entries[:30]:
        link = e.get("link") or ""
        if not link:
            continue
        ts = None
        for k in ("published_parsed", "updated_parsed"):
            if e.get(k):
                ts = calendar.timegm(e[k])
                break
        items.append({
            "id": link,
            "link": link,
            "title": clean_text(e.get("title"), 200),
            "snippet": clean_text(e.get("summary") or e.get("description"), 400),
            "source": src["name"],
            "ts": ts,
        })
    return items


def fetch_page(src):
    """给没有 RSS 的网站用：读新闻列表页，找出文章链接。"""
    r = requests.get(src["url"], headers=UA, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    pat = re.compile(src["link_pattern"])
    seen, items = set(), []
    for a in soup.find_all("a", href=True):
        link = urljoin(src["url"], a["href"]).split("#")[0].split("?")[0]
        if not pat.search(link) or link in seen:
            continue
        text = clean_text(a.get_text(" ", strip=True), 200)
        if len(text) < 6:
            continue
        seen.add(link)
        items.append({"id": link, "link": link, "title": text, "snippet": "",
                      "source": src["name"], "ts": None})
        if len(items) >= 20:
            break
    return items


def fetch_one(src):
    try:
        items = fetch_page(src) if src.get("type") == "page" else fetch_rss(src)
        log("{}：拿到 {} 条".format(src["name"], len(items)))
        return items
    except Exception as ex:
        log("{}：抓取失败（{}）".format(src["name"], ex))
        return []


def fetch_all(sources):
    sources = [s for s in list(sources) if s.get("enabled", True)]
    out = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for items in pool.map(fetch_one, sources):
            out.extend(items)
    return out


# ------------------------------------------------------------------ AI 挑选和打分
PROMPT = """你是一个 AI 新闻编辑，帮用户挑出值得知道的 AI 新闻。

用户的标准：
{interests}

最近几天已经收录过的新闻（同一件事不要再选，除非有重大新进展）：
{already}

请你：
1. 从下面的新条目里，只挑真正值得知道的，最多 {max_n} 条。没有值得推的就返回空列表，宁缺毋滥。
2. 同一件事被多个来源报道时只留一条，优先保留官方来源。
3. 每条写：中文标题（不超过 30 字）、一句话中文摘要（不超过 70 字）、一句很短的推荐理由（不超过 20 字）。
4. 每条打一个重要程度分 score（1-10 的整数）：
   10 = 行业格局级大事；7-9 = 重要发布、明显突破、影响很多人的事；4-6 = 值得一看；1-3 = 可看可不看。
   特别重大的另外标 "major": true。

只输出 JSON，格式如下：
{{"picks": [{{"i": 编号, "title": "中文标题", "summary": "一句话摘要", "reason": "推荐理由", "score": 7, "major": false}}]}}

新条目（编号、来源、标题、简介）：
{items}"""


def summarize(cfg, cands, key, already, max_n):
    """返回挑出来的新闻（已按重要程度从高到低排好）。失败会抛异常。"""
    from openai import OpenAI
    core.check_daily_budget(cfg)
    lines = []
    for i, c in enumerate(cands):
        snippet = (" —— " + c["snippet"][:200]) if c["snippet"] else ""
        lines.append("[{}]（{}）{}{}".format(i, c["source"], c["title"], snippet))
    prompt = PROMPT.format(
        interests=cfg.get("interests", "AI 领域的重要新闻"),
        already="\n".join("- " + n["title"] for n in already[:40]) or "（无）",
        max_n=max_n, items="\n".join(lines))
    client = OpenAI(api_key=key, base_url=cfg["base_url"], timeout=120)
    resp = client.chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    try:
        core.record_usage(cfg, getattr(resp, "usage", None))
    except Exception as ex:
        log("记录用量失败：{}".format(ex))
    text = resp.choices[0].message.content or ""
    m = re.search(r"\{.*\}", text, re.S)
    data = json.loads(m.group(0)) if m else {"picks": []}

    now = time.time()
    out = []
    for p in data.get("picks", [])[:max_n]:
        try:
            c = cands[int(p["i"])]
        except Exception:
            continue
        try:
            score = max(1, min(10, int(p.get("score", 5))))
        except Exception:
            score = 5
        out.append({
            "id": c["link"], "link": c["link"], "source": c["source"],
            "title": (p.get("title") or c["title"])[:60],
            "summary": (p.get("summary") or "")[:140],
            "reason": (p.get("reason") or "")[:30],
            "score": score, "major": bool(p.get("major")),
            "date": today_str(), "time": datetime.now().strftime("%m-%d %H:%M"),
            "added": now, "published": c["ts"],
        })
    out.sort(key=lambda n: (-n["score"], not n["major"]))
    return out


# ------------------------------------------------------------------ news.json
def load_news():
    data = load_json(NEWS_FILE, {})
    return data.get("news", []) if isinstance(data, dict) else []


def keep_recent(news, days):
    keep = {core.day_str(i) for i in range(days)}
    return [n for n in news if n.get("date") in keep]


def save_news(news):
    NEWS_FILE.parent.mkdir(parents=True, exist_ok=True)
    save_json(NEWS_FILE, {
        "version": FORMAT_VERSION,
        "updated": time.time(),
        "updated_text": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "news": news,
    })


# ------------------------------------------------------------------ 每天推一条到飞书
def maybe_push_daily(cfg, news):
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        log("没设置 FEISHU_WEBHOOK，跳过飞书推送")
        return
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"   # 手动点 Run workflow：不用等到点
    if not manual and datetime.now().hour < int(cfg.get("cloud_push_hour", 9)):
        return
    limit = int(cfg.get("cloud_daily_limit", 1))
    left = limit - core.feishu_sent_today()
    if left <= 0:
        return

    pushed = load_json(PUSHED_FILE, [])
    since = time.time() - 24 * 3600
    cands = [n for n in news if n.get("added", 0) >= since and n["link"] not in pushed]
    cands.sort(key=lambda n: (-n.get("score", 0), not n.get("major")))
    picks = []
    for n in cands:
        if len(picks) >= left:
            break
        ok, why = core.link_ok_for_feishu(cfg, n["link"])
        if ok:
            picks.append(n)
        else:
            log("飞书跳过：{}（{}）".format(n["title"], why))
    if not picks:
        log("最近 24 小时还没有能推到飞书的新闻，下次再看")
        return

    # webhook 只写在临时文件夹里，不会存进 news-data 分支
    core.FEISHU_FILE = Path(tempfile.mkdtemp()) / "feishu.json"
    save_json(core.FEISHU_FILE, {"webhook": webhook, "secret": os.environ.get("FEISHU_SECRET", "").strip()})
    explains = core.explains_for_feishu(cfg, picks)
    if not core.send_feishu(picks, title="🤖 今日 AI 新闻", explains=explains):
        log("推送飞书失败，下次运行再试")
        return
    core.add_feishu_sent(len(picks))
    save_json(PUSHED_FILE, (pushed + [n["link"] for n in picks])[-300:])
    log("已推送到飞书：" + "；".join(n["title"] for n in picks))


# ------------------------------------------------------------------ 主流程
def main():
    core.LOG_FILE = Path(tempfile.mkdtemp()) / "log.txt"   # 日志只看 Actions 页面，不存进新闻文件
    cfg = core.load_config()
    key = core.get_api_key()
    days = max(1, min(int(cfg.get("history_days", 3)), 7))
    news = keep_recent(load_news(), days)

    # 1) 抓新闻
    items = fetch_all(cfg["sources"])
    if not items:
        save_news(news)
        log("一条都没抓到，可能是网络问题")
        return 1

    seen_list = load_json(SEEN_FILE, None)
    first_run = seen_list is None
    seen_list = seen_list or []
    seen = set(seen_list)
    new, ids = [], set()
    for x in items:
        if x["id"] not in seen and x["id"] not in ids:
            ids.add(x["id"])
            new.append(x)

    # 只看最近发布的：RSS 看发布时间（36 小时内）；网页源没有发布时间，第一次运行时当旧闻跳过
    since = time.time() - (24 if first_run else 36) * 3600
    cands = [x for x in new if (x["ts"] and x["ts"] >= since) or (x["ts"] is None and not first_run)]
    cands.sort(key=lambda x: x["ts"] or time.time(), reverse=True)
    cands = cands[:40]
    log("抓到 {} 条，新的 {} 条，候选 {} 条".format(len(items), len(new), len(cands)))

    def mark_seen():
        seen_list.extend(x["id"] for x in new)
        save_json(SEEN_FILE, seen_list[-5000:])

    # 2) DeepSeek 挑选、打分（失败就不记「看过」，下次重试）
    room = MAX_PER_DAY - sum(1 for n in news if n.get("date") == today_str())
    max_n = min(int(cfg.get("max_news_per_push", 3)), room)
    if cands and max_n > 0:
        if not key:
            log("没设置 DEEPSEEK_API_KEY，没法挑新闻")
        else:
            try:
                picks = summarize(cfg, cands, key, news, max_n)
                links = {n["link"] for n in news}
                picks = [n for n in picks if n["link"] not in links]
                news = picks + news
                mark_seen()
                log("本轮收录 {} 条：{}".format(len(picks), "；".join(
                    "[{}分] {}".format(n["score"], n["title"]) for n in picks) or "没有值得推的"))
            except Exception as ex:
                log("挑新闻失败（下次重试）：{}".format(ex))
    else:
        mark_seen()
    save_news(news)

    # 3) 到点了就推飞书
    try:
        maybe_push_daily(cfg, news)
    except Exception as ex:
        log("飞书推送出错：{}".format(ex))
    log("今天云端共花费约 ¥{:.4f}".format(core.usage_summary()[0]["cost"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
