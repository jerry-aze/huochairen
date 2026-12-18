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
CFG_NOW = [{}]          # 这次运行的设置（把正在用的模型写进 news.json）
ALERT = [None]          # 要你处理的问题（余额不足、快用完），写进 news.json，桌面弹卡片告诉你
FORMAT_VERSION = 1      # news.json 的格式版本；桌面火柴人靠它判断读不读得懂
MAX_PER_DAY = 15        # 保险丝：一天最多收录多少条，防止某个源突然刷屏
MAX_PER_RUN = 3         # 保险丝：每次最多收录几条


# ------------------------------------------------------------------ AI 挑选和打分
PROMPT = """你是一个 AI 新闻编辑，帮一位用户挑出对他有用的 AI 新闻。他做 AI 产品，不写代码。

他的标准：
{interests}

他自己每天在用、而且要第一时间盯着动向的 AI 公司和工具：{tools}

最近几天已经收录过的新闻（同一件事不要再选，除非有重大新进展）：
{already}

请你：
1. 从下面的新条目里，只挑对他真正有用的普通新闻，最多 {max_n} 条（可以是 0 条）。第 5 条说的「盯的公司的动向」不占这个名额，另外最多再选 3 条。判断标准不是「技术上重不重要」，而是「对他有没有用」。
   纯技术和学术研究（论文、算法、跑分、底层工程、硬件、加密、基础设施细节）一律不选，除非它直接改变了 AI 产品能做什么。
   来源是「GitHub 热门榜」的，只挑两种：突然爆火、不写代码的人也能用的 AI 应用或 Agent（或者代表一种新的 AI 产品形态）；
   他盯的公司开源了新模型、新工具。给程序员用的开发工具、库、插件一律不选。
   没有合适的就返回空列表，宁缺毋滥。
2. 同一件事被多个来源报道时只留一条，优先保留官方来源。
   如果某条新条目是「已经收录过的」某条旧新闻的后续，而且应该取代它（最常见：之前收录的是传闻、现在正式发布了；或者之前是预告、现在上线了），
   在这条的 replaces 里写那条旧新闻的编号，比如 ["旧3"]，旧的会被撤掉。只是相关、不是同一件事的，不要写。
   旧条目里还说了别的、还没发生的事（比如一条传闻里讲了两个产品，现在只发布了其中一个），就不要取代，留着它。
3. 标题、摘要、推荐理由都是直接写给他看的：要么用「你」，要么不用人称，绝对不要出现「他」「用户」。
   每条写：中文标题（不超过 30 字）、一句话中文摘要（不超过 70 字）、一句很短的推荐理由（不超过 20 字）。
   标题和摘要用大白话，写给不懂技术的人看：不用术语，不堆数字和参数；说清楚这是什么、能用来做什么。
   标题要读起来是一句完整的话，不能像没写完（比如不要用「FTC 被要求查」这种戛然而止的结尾，写成「隐私组织要求 FTC 调查」）。
   推荐理由写「这对他有什么用」，比如「竞品新功能，做产品可参考」「马上能用的新工具」「行业格局在变」。
   不要写「需关注」「值得关注」「做产品需关注」「需第一时间知道」这种套话，说不出具体用处就写最短的事实（如「监管在收紧」）。
4. 每条按「对他的价值」打分 score（1-10 的整数）：
   10 = 行业格局级大事；7-9 = 做 AI 产品必须知道的发布、功能、商业动态；4-6 = 值得一看；1-3 = 可看可不看。
   特别重大的另外标 "major": true。
5. 他盯的这些公司的任何重要动向，他都要第一时间知道，标 "for_you": true，并在 who 里只写公司名（如「Claude」「DeepSeek」「Google」），不超过 10 个字，不要括号、不要写产品型号：
   - 发布了新模型、模型升级、新产品、新功能、新入口、价格或额度变化 → score 至少 8
   - 准备发布、即将上线、内测、可信的爆料和风声 → score 至少 7，在摘要里说清楚「还没正式发布」或「是传闻」
   - 上市、大额融资、收购合并、重要战略调整 → score 至少 7
   这条规则优先于「不推纯技术」：这些公司发新模型，哪怕偏技术也要选，用大白话讲它能做什么。
   只是普通论文、小的人事变动、营销活动，不算。
   这类条目的 reason 直接说是什么变化，越短越好，比如「模型换代」「新功能上线」「降价」「传闻：下月发新模型」。
   能看出对他有具体用处的，可以再补半句（如「模型换代，写代码更强」）；看不出就不补，不要编。
   不要加「需第一时间知道」「值得关注」「有新动静」这种套话。
   传闻、爆料、内测这类还没官方确认的，reason 必须写清是谁传的、怎么知道的，格式像
   「传闻（TestingCatalog 在 App 代码里发现）：要加新推理模式」「传闻（The Information 爆料）：下月发新模型」；
   条目里看不出是谁传的，就写「传闻（来源不明）：……」。不要把传闻写成已经确定的事。
   如果他现在就能用上，再写 how_to：一句话告诉他怎么用（在哪打开、哪些账号能用），不超过 40 字；
   how_to 只能写条目里看得到的信息，看不出来或还不能用就写空字符串，不要猜。

只输出 JSON，格式如下：
{{"picks": [{{"i": 编号, "title": "中文标题", "summary": "一句话摘要", "reason": "推荐理由", "score": 7, "major": false, "for_you": false, "who": "", "how_to": "", "replaces": []}}]}}

新条目（编号、来源、标题、简介）：
{items}"""


def _old_ids(v, n):
    """把模型给的 replaces（如 [3] 或 ["旧3"]）变成旧新闻的序号。"""
    out = []
    for x in (v or []):
        m = re.search(r"\d+", str(x))
        if m and int(m.group(0)) < n:
            out.append(int(m.group(0)))
    return out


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
        tools="、".join(cfg.get("my_tools", [])) or "（没填）",
        already="\n".join("[旧{}] {}".format(j, n["title"]) for j, n in enumerate(already[:40])) or "（无）",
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
    n_normal = n_watch = 0
    for p in data.get("picks", []):
        watch = bool(p.get("for_you"))
        if (watch and n_watch >= 3) or (not watch and n_normal >= max_n):   # 普通新闻守名额；盯的公司另外最多 3 条
            continue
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
            "for_you": watch, "who": re.split(r"[（(/]", p.get("who") or "")[0].strip()[:20],
            "how_to": (p.get("how_to") or "")[:60],
            "_replaces": [already[k]["link"] for k in _old_ids(p.get("replaces"), len(already[:40]))],
            "date": today_str(), "time": datetime.now().strftime("%m-%d %H:%M"),
            "added": now, "published": c["ts"],
        })
        if watch:
            n_watch += 1
        else:
            n_normal += 1
    out.sort(key=lambda n: (not n["for_you"], -n["score"], not n["major"]))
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
        "model": CFG_NOW[0].get("model"),   # 云端正在用的模型：桌面的深入浅出也跟着用
        "alert": ALERT[0],                   # 要你处理的问题（比如 DeepSeek 没钱了）
    })


# ------------------------------------------------------------------ 永远用最好的模型
SKIP_MODEL_WORDS = ("vision", "ocr", "embed", "exp", "audio", "image", "tts", "speech")   # 专用模型，不拿来写字


def model_rank(name):
    """模型好坏的粗排：先比版本号（v5 > v4.1 > v4），再比档次（pro/max/ultra > 普通 > flash/lite/mini）。"""
    n = name.lower()
    m = re.search(r"v(\d+(?:\.\d+)?)", n)
    ver = float(m.group(1)) if m else 0.0
    tier = 2 if any(w in n for w in ("pro", "max", "ultra")) else 0 if any(w in n for w in ("flash", "lite", "mini", "small")) else 1
    return (ver, tier)


def try_model(cfg, key, name):
    """用新模型试一次（要求返回 JSON，和挑新闻的用法一样）。能用返回 True。"""
    from openai import OpenAI
    try:
        client = OpenAI(api_key=key, base_url=cfg["base_url"], timeout=60)
        resp = client.chat.completions.create(
            model=name, messages=[{"role": "user", "content": '只输出 JSON：{"ok": true}'}],
            response_format={"type": "json_object"}, max_tokens=50)
        return '"ok"' in (resp.choices[0].message.content or "")
    except Exception as ex:
        log("试用模型 {} 失败：{}".format(name, ex))
        return False


def maybe_upgrade_model(cfg, key, reg):
    """每天问一次 DeepSeek 有哪些模型；有比现在更好的，试用通过就换上（桌面会弹卡片告诉你）。"""
    st = reg.setdefault("model", {})
    if not key or st.get("checked") == today_str():
        return
    st["checked"] = today_str()
    from openai import OpenAI
    try:
        ids = sorted(m.id for m in OpenAI(api_key=key, base_url=cfg["base_url"], timeout=30).models.list().data)
    except Exception as ex:
        log("查 DeepSeek 模型列表失败：{}".format(ex))
        return
    st["available"] = ids
    cur = cfg["model"]
    better = sorted((i for i in ids if not any(w in i.lower() for w in SKIP_MODEL_WORDS) and i != st.get("reverted")
                     and model_rank(i) > model_rank(cur)), key=model_rank, reverse=True)
    for cand in better:
        if try_model(cfg, key, cand):
            st.update({"previous": cur, "current": cand, "since": time.time()})
            cfg["model"] = cand
            log("换上了更好的模型：{} → {}".format(cur, cand))
            return
    log("DeepSeek 现有模型：{}；现在用的 {} 已经是最好的".format("、".join(ids), cur))


def maybe_revert_model(cfg, reg, err):
    """刚换上的模型（3 天内）挑新闻出错，就退回原来的。"""
    st = reg.get("model") or {}
    if st.get("previous") and time.time() - st.get("since", 0) < 3 * 86400:
        log("新模型 {} 出错（{}），退回 {}".format(st.get("current"), str(err)[:60], st["previous"]))
        st.update({"current": st["previous"], "previous": None, "reverted": cfg["model"], "since": time.time()})
        cfg["model"] = st["current"]


# ------------------------------------------------------------------ 主流程
def main():
    core.LOG_FILE = Path(tempfile.mkdtemp()) / "log.txt"   # 日志只看 Actions 页面，不存进新闻文件
    cfg = core.load_config()
    CFG_NOW[0] = cfg
    key = core.get_api_key()
    days = max(1, min(int(cfg.get("history_days", 3)), 7))
    news = keep_recent(load_news(), days)
    reg = evolve.load_registry(cfg)
    st = reg.get("model") or {}
    if st.get("current") and model_rank(st["current"]) >= model_rank(cfg["model"]):
        cfg["model"] = st["current"]       # 云端自己换上的模型比 config 里写的好，就用它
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
    cands = [x for x in new if (x["ts"] and x["ts"] >= since)
             or (x["ts"] is None and not first_run and not x.get("baseline"))]   # 新加的源第一次抓到的、没有日期的，当旧闻
    cands.sort(key=lambda x: x["ts"] or time.time(), reverse=True)
    cands = cands[:40]
    log("抓到 {} 条，新的 {} 条，候选 {} 条".format(len(items), len(new), len(cands)))

    def mark_seen():
        seen_list.extend(x["id"] for x in new)
        save_json(SEEN_FILE, seen_list[-5000:])

    # 2) 先看看有没有更好的模型（每天一次），再让 DeepSeek 挑选、打分（失败就不记「看过」，下次重试）
    maybe_upgrade_model(cfg, key, reg)
    if key:
        ALERT[0] = core.money_alert(bal=core.balance_amount(key, cfg["base_url"]))   # 余额快用完就提前告诉你
    room = MAX_PER_DAY - sum(1 for n in news if n.get("date") == today_str())
    max_n = max(0, min(MAX_PER_RUN, room))       # 普通新闻的名额；盯的公司的动向不受它限制
    if cands:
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
                gone = {l for n in picks for l in n.pop("_replaces", [])}     # 风声变成正式发布：把之前那条风声撤掉
                if gone:
                    log("新的取代旧的：撤掉 {} 条（{}）".format(len(gone), "；".join(n["title"] for n in news if n["link"] in gone)))
                news = picks + [n for n in news if n["link"] not in gone]
                evolve.record_picks(reg, picks)
                mark_seen()
                log("本轮收录 {} 条：{}".format(len(picks), "；".join(
                    "[{}分] {}".format(n["score"], n["title"]) for n in picks) or "没有值得推的"))
            except Exception as ex:
                log("挑新闻失败（下次重试）：{}".format(ex))
                ALERT[0] = core.money_alert(err=ex) or ALERT[0]
                if not (ALERT[0] and ALERT[0]["kind"] == "no_money"):    # 没钱不是模型的错，不退回模型
                    maybe_revert_model(cfg, reg, ex)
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
