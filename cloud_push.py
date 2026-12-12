#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火柴人 · 云端大脑（在 GitHub Actions 上每半小时跑一次，电脑关机也照常工作）

每次运行：
  1. 抓各个信息源的新文章
  2. DeepSeek 挑出值得知道的、去重、写中文摘要、打「重要程度」分 —— token 只在这里花一遍
  3. 结果写进 news.json（只留最近 3 天，自动补新删旧）。workflow 会把它存到仓库的 news-data 分支，
     桌面火柴人直接下载这个文件，自己不再抓、不再花 token
  4. 每周一早上：信息源体检、淘汰、发现新源，写周报（桌面火柴人弹卡片，详见 evolve.py）

需要的 GitHub Secrets（仓库 Settings → Secrets and variables → Actions）：
  DEEPSEEK_API_KEY   DeepSeek 的 Key
"""

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ.setdefault("AI_NEWS_PET_DATA", str(HERE / "data" / "state"))
sys.path.insert(0, str(HERE))

import core  # noqa: E402
import evolve  # noqa: E402
from core import load_json, log, save_json, today_str  # noqa: E402

NEWS_FILE = Path(os.environ.get("NEWS_FILE") or (HERE / "data" / "news.json"))
SEEN_FILE = core.DATA_DIR / "seen.json"              # 看过的文章链接（避免重复总结、重复花钱）
FORMAT_VERSION = 1      # news.json 的格式版本；桌面火柴人靠它判断读不读得懂
MAX_PER_DAY = 15        # 保险丝：一天最多收录多少条，防止某个源突然刷屏
MAX_PER_RUN = 3         # 保险丝：每次最多收录几条


# ------------------------------------------------------------------ AI 挑选和打分
PROMPT = """你是一个 AI 新闻编辑，帮一位用户挑出对他有用的 AI 新闻。他做 AI 产品，不写代码。

他的标准：
{interests}

最近几天已经收录过的新闻（同一件事不要再选，除非有重大新进展）：
{already}

请你：
1. 从下面的新条目里，只挑对他真正有用的，最多 {max_n} 条。判断标准不是「技术上重不重要」，而是「对他有没有用」。
   纯技术和学术研究（论文、算法、跑分、底层工程、硬件、加密、基础设施细节）一律不选，除非它直接改变了 AI 产品能做什么。
   没有合适的就返回空列表，宁缺毋滥。
2. 同一件事被多个来源报道时只留一条，优先保留官方来源。
3. 每条写：中文标题（不超过 30 字）、一句话中文摘要（不超过 70 字）、一句很短的推荐理由（不超过 20 字）。
   标题和摘要用大白话，写给不懂技术的人看：不用术语，不堆数字和参数；说清楚这是什么、能用来做什么。
   推荐理由写「这对他有什么用」，比如「竞品新功能，做产品可参考」「马上能用的新工具」「行业格局在变」。
4. 每条按「对他的价值」打分 score（1-10 的整数）：
   10 = 行业格局级大事；7-9 = 做 AI 产品必须知道的发布、功能、商业动态；4-6 = 值得一看；1-3 = 可看可不看。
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


def usage_block():
    """云端的账：今天、本月花了多少，最近做了哪些事。桌面火柴人会读它，和桌面的账合在一起给你看。"""
    today, month, _ = core.usage_summary()
    return {"date": today_str(),
            "today": {"cost": round(today["cost"], 6), "tokens": today["in"] + today["out"], "calls": today["calls"]},
            "month": {"cost": round(month["cost"], 6), "tokens": month["in"] + month["out"], "calls": month["calls"]},
            "ledger": core.ledger_recent(30)}


def save_news(news, report=None):
    NEWS_FILE.parent.mkdir(parents=True, exist_ok=True)
    save_json(NEWS_FILE, {
        "version": FORMAT_VERSION,
        "updated": time.time(),
        "updated_text": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "news": news,
        "usage": usage_block(),
        "report": report,          # 最近一次的信息源周报（桌面火柴人会弹卡片）
    })


# ------------------------------------------------------------------ 主流程
def main():
    core.LOG_FILE = Path(tempfile.mkdtemp()) / "log.txt"   # 日志只看 Actions 页面，不存进新闻文件
    cfg = core.load_config()
    key = core.get_api_key()
    days = max(1, min(int(cfg.get("history_days", 3)), 7))
    news = keep_recent(load_news(), days)
    reg = evolve.load_registry(cfg)
    try:
        return run(cfg, key, news, reg)
    finally:
        evolve.save_registry(reg)          # 不管成功失败，体检记录都存下来


def run(cfg, key, news, reg):
    report = reg.get("last_report")

    # 1) 抓新闻（顺便给每个源体检）
    items = evolve.fetch_all(reg)
    if not items:
        save_news(news, report)
        log("一条都没抓到，可能是网络问题")
        evolve.note_problem(reg, "所有信息源都没抓到", "可能是网络问题")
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
    evolve.record_new(reg, new)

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
    max_n = min(MAX_PER_RUN, room)
    if cands and max_n > 0:
        if not key:
            log("没设置 DEEPSEEK_API_KEY，没法挑新闻")
            evolve.note_problem(reg, "没设置 DEEPSEEK_API_KEY")
        else:
            try:
                with core.track("挑新闻", "{} 条候选".format(len(cands))) as t:
                    picks = summarize(cfg, cands, key, news, max_n)
                    t.title = "{} 条候选，收录 {} 条".format(len(cands), len(picks))
                links = {n["link"] for n in news}
                picks = [n for n in picks if n["link"] not in links]
                news = picks + news
                evolve.record_picks(reg, picks)
                mark_seen()
                log("本轮收录 {} 条：{}".format(len(picks), "；".join(
                    "[{}分] {}".format(n["score"], n["title"]) for n in picks) or "没有值得推的"))
            except Exception as ex:
                log("挑新闻失败（下次重试）：{}".format(ex))
                evolve.note_problem(reg, "挑新闻失败", ex)
    else:
        mark_seen()
    save_news(news, report)

    # 3) 每周一：信息源进化 + 周报
    if evolve.weekly_due(reg):
        try:
            report = evolve.run_weekly(cfg, reg, key, news)
        except Exception as ex:
            log("每周信息源维护出错：{}".format(ex))
            evolve.note_problem(reg, "每周信息源维护出错", ex)
    save_news(news, report)          # 再存一次，把周报花的钱也记进去
    log("今天云端共花费约 ¥{:.4f}".format(core.usage_summary()[0]["cost"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
