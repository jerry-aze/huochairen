#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火柴人 · 公共部分（桌面火柴人 pet.py 和云端大脑 cloud_push.py 都用这里的代码）
- 读写设置、记录 DeepSeek 用量和花费
- 深入浅出（读原文、上网查资料、写讲解）
这里没有任何界面代码，云端不用装 PyQt6 也能直接用。
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("AI_NEWS_PET_DATA") or (Path.home() / ".ai_news_pet"))   # 云端推送时会换个位置
DATA_DIR.mkdir(parents=True, exist_ok=True)
SEEN_FILE = DATA_DIR / "seen.json"
KEY_FILE = DATA_DIR / "api_key.txt"
HISTORY_FILE = DATA_DIR / "history.json"
LOG_FILE = DATA_DIR / "log.txt"
USAGE_FILE = DATA_DIR / "usage.json"
EXPLAIN_DIR = APP_DIR / "深入浅出"              # 讲解文章存在项目文件夹里，方便找
EXPLAIN_INDEX = DATA_DIR / "explain_index.json"  # 记录 新闻链接 → 文件名
OLD_EXPLAIN_DIR = DATA_DIR / "explain"           # 旧版位置（会自动搬走）

UA = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}


# ------------------------------------------------------------------ 小工具
def log(msg):
    line = "[{}] {}".format(datetime.now().strftime("%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config():
    cfg = load_json(APP_DIR / "config.json", None)
    if cfg is None:
        raise SystemExit("找不到 config.json，或者它的格式写错了（注意逗号和引号）。")
    return cfg


def get_api_key():
    env = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env:
        return env
    if KEY_FILE.exists():
        return KEY_FILE.read_text(encoding="utf-8").strip()
    return ""


def save_api_key(key):
    KEY_FILE.write_text(key.strip(), encoding="utf-8")
    try:
        os.chmod(KEY_FILE, 0o600)
    except Exception:
        pass


def user_idle_seconds():
    """Mac 上：距离你上次动鼠标/键盘过了多少秒。"""
    if sys.platform != "darwin":
        return 0.0
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True,
                             text=True, timeout=3).stdout
        m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return int(m.group(1)) / 1e9 if m else 0.0
    except Exception:
        return 0.0


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def news_date(n):
    """新闻记录是哪天的。早期记录没有 date 字段，就从 time（如 "11-21 01:21"）推算。"""
    if n.get("date"):
        return n["date"]
    t = (n.get("time") or "")[:5]
    if re.match(r"\d\d-\d\d$", t):
        return "{}-{}".format(datetime.now().year, t)
    return ""


def day_str(days_ago):
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def clean_text(s, limit=400):
    s = BeautifulSoup(s or "", "html.parser").get_text(" ", strip=True)
    s = re.sub(r"\s+", " ", s)
    return s[:limit]


# ------------------------------------------------------------------ Token 用量统计
# 价格（元 / 百万 tokens，闲时），高峰时段 ×2。每个模型的价格在 config.json 的 model_prices 里
DEFAULT_PRICE = {"hit": 0.02, "miss": 1.0, "out": 4.0, "peak_multiplier": 2.0}


def model_price(cfg):
    """当前模型的价格。不认识的新模型（自动换上的）先按已知最贵的算：宁可多算，不会悄悄超支。"""
    table = cfg.get("model_prices") or {}
    p = table.get(cfg.get("model", ""))
    if not p and table:
        p = max(table.values(), key=lambda x: x.get("out", 0))
    price = dict(DEFAULT_PRICE)
    price.update(p or {})
    price.update(cfg.get("price") or {})
    return price


def is_peak_beijing():
    """DeepSeek 高峰时段：北京时间工作日 9-12 点、14-18 点。"""
    from datetime import timezone
    bj = datetime.now(timezone(timedelta(hours=8)))
    return bj.weekday() < 5 and (9 <= bj.hour < 12 or 14 <= bj.hour < 18)


def record_usage(cfg, usage):
    """记一次 DeepSeek 调用的 token 和费用，返回这次的费用（元）。"""
    if usage is None:
        return 0.0
    extra = getattr(usage, "model_extra", None) or {}
    prompt = getattr(usage, "prompt_tokens", 0) or 0
    out = getattr(usage, "completion_tokens", 0) or 0
    hit = getattr(usage, "prompt_cache_hit_tokens", None)
    if hit is None:
        hit = extra.get("prompt_cache_hit_tokens", 0) or 0
    miss = getattr(usage, "prompt_cache_miss_tokens", None)
    if miss is None:
        miss = extra.get("prompt_cache_miss_tokens", prompt - hit)
    price = model_price(cfg)
    mult = price["peak_multiplier"] if is_peak_beijing() else 1.0
    cost = (hit * price["hit"] + miss * price["miss"] + out * price["out"]) / 1e6 * mult

    for t in getattr(_TRACK, "stack", []):      # 记到正在进行的「这件事」的账上
        t.calls += 1
        t.tokens += prompt + out
        t.cost += cost

    data = load_json(USAGE_FILE, {})
    d = data.setdefault(today_str(), {"calls": 0, "in": 0, "hit": 0, "out": 0, "cost": 0.0})
    d["calls"] += 1
    d["in"] += prompt
    d["hit"] += hit
    d["out"] += out
    d["cost"] = round(d["cost"] + cost, 6)
    save_json(USAGE_FILE, data)
    log("DeepSeek 用量：输入 {}（缓存命中 {}），输出 {}，约 ¥{:.4f}{}".format(
        prompt, hit, out, cost, "（高峰价）" if mult > 1 else ""))
    return cost


def usage_summary():
    data = load_json(USAGE_FILE, {})
    today, month = today_str(), today_str()[:7]

    def agg(keys):
        t = {"calls": 0, "in": 0, "out": 0, "cost": 0.0}
        for k in keys:
            for f in t:
                t[f] += data[k].get(f, 0)
        return t

    return (agg([k for k in data if k == today]),
            agg([k for k in data if k.startswith(month)]),
            agg(list(data)))


def fetch_balance(key, base_url):
    """查询 DeepSeek 账户余额，失败返回 None。"""
    try:
        r = requests.get(base_url.rstrip("/") + "/user/balance",
                         headers={"Authorization": "Bearer " + key}, timeout=10)
        infos = r.json().get("balance_infos") or []
        if infos:                   # 可能有好几种货币（人民币、美元），有钱的都列出来；都是 0 就显示第一项
            shown = [b for b in infos if float(b.get("total_balance") or 0) > 0] or infos[:1]
            return "、".join("{} {}".format("¥" if b.get("currency") == "CNY" else b.get("currency", ""),
                                           b.get("total_balance")) for b in shown)
    except Exception as ex:
        log("查询余额失败：{}".format(ex))
    return None


def balance_amount(key, base_url):
    """DeepSeek 余额：(数字, 货币符号, 能不能用)，查不到返回 None。
    会返回好几种货币（人民币、美元），只看第一项会把「美元 0 元」当成没钱——取钱最多的那一项。"""
    try:
        r = requests.get(base_url.rstrip("/") + "/user/balance",
                         headers={"Authorization": "Bearer " + key}, timeout=10)
        data = r.json()
        infos = data.get("balance_infos") or []
        if infos:
            b = max(infos, key=lambda x: float(x.get("total_balance") or 0))
            return (float(b.get("total_balance") or 0), "¥" if b.get("currency") == "CNY" else "$",
                    data.get("is_available", True))
    except Exception as ex:
        log("查询余额失败：{}".format(ex))
    return None


def money_alert(err=None, bal=None, low=5.0):
    """要你处理的钱的问题：余额不足（已经停了）/ 快用完了。没问题返回 None。"""
    e = str(err or "")
    if "402" in e or "Insufficient Balance" in e or (bal and bal[2] is False):   # 真被拒绝了，或者官方说不能用了
        return {"kind": "no_money", "text": "DeepSeek 余额用完了，云端挑不了新闻，新闻已经停了。"
                "去 platform.deepseek.com 充值，充完会自动恢复。"}
    if bal and bal[2] is not False and bal[0] < low:
        return {"kind": "low_money", "text": "DeepSeek 余额只剩 {}{:.2f} 了，快用完了。"
                "用完新闻就会停，有空去 platform.deepseek.com 充一下。".format(bal[1], bal[0])}
    return None


# ------------------------------------------------------------------ 每件事单独记账
LEDGER_FILE = DATA_DIR / "ledger.json"   # 最近做过的事：做了什么、用了多少 token、花了多少钱
WHERE = "云端" if os.environ.get("GITHUB_ACTIONS") else "桌面"
_TRACK = threading.local()


class track:
    """把一件事里所有的 DeepSeek 调用记在一起：
        with track("深入浅出", 标题) as t:
            ...
        t.tokens / t.cost / t.calls / t.tools 就是这件事一共用了多少。没调用 DeepSeek 的不记账。"""

    def __init__(self, what, title=""):
        self.what, self.title = what, title
        self.tokens, self.cost, self.calls, self.tools = 0, 0.0, 0, 0

    def __enter__(self):
        if not hasattr(_TRACK, "stack"):
            _TRACK.stack = []
        _TRACK.stack.append(self)
        return self

    def __exit__(self, *exc):
        _TRACK.stack.remove(self)
        if self.calls:
            items = load_json(LEDGER_FILE, [])
            items.append({"t": time.time(), "where": WHERE, "what": self.what, "title": self.title[:40],
                          "tokens": self.tokens, "cost": round(self.cost, 6), "tools": self.tools})
            save_json(LEDGER_FILE, items[-300:])
        return False

    def text(self):
        """一句话：这件事用了多少。"""
        if not self.calls:
            return "没花钱"
        s = "用了 {} token · ¥{:.3f}".format(fmt_tokens(self.tokens), self.cost)
        if self.tools:
            s += " · 查了 {} 次资料".format(self.tools)
        return s


def current_track():
    st = getattr(_TRACK, "stack", [])
    return st[-1] if st else None


def fmt_tokens(n):
    return "{:.1f} 万".format(n / 10000) if n >= 10000 else "{:,}".format(n)


def ledger_recent(n=50):
    return load_json(LEDGER_FILE, [])[-n:]


# 桌面会把「云端今天花了多少」填进来，这样每日上限管的是两边合计
EXTRA_SPENT_TODAY = lambda: 0.0  # noqa: E731


def spent_today():
    return usage_summary()[0]["cost"] + EXTRA_SPENT_TODAY()


def budget_cap(cfg):
    return float(cfg.get("daily_budget_yuan", 2.0))


def check_daily_budget(cfg):
    """每天的 DeepSeek 总花费上限（云端 + 桌面合计，默认 2 元），超了就停到明天。"""
    cap = budget_cap(cfg)
    if cap > 0:
        spent = spent_today()
        if spent >= cap:
            raise RuntimeError("今天已花 ¥{:.2f}，到了每日上限 ¥{:.2f}，明天再继续".format(spent, cap))


# ------------------------------------------------------------------ 深入浅出
def load_explain_method():
    """读取项目文件夹里的「深入浅出.md」（写作方法，可以自己改）。"""
    try:
        return (APP_DIR / "深入浅出.md").read_text(encoding="utf-8")
    except Exception:
        return "像一个懂行又松弛的朋友聊天那样，用 1500 字左右的大白话把这条新闻讲清楚。不要编造数据。"


def fetch_article_text(url, limit=8000):
    """抓原文正文（尽力而为：慢网站多等一会儿，失败重试一次；还不行就返回空）。"""
    try:
        r = None
        for attempt in range(2):
            try:
                r = requests.get(url, headers=UA, timeout=30)
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                if attempt == 1:
                    raise
                time.sleep(2)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
            tag.decompose()
        node = soup.find("article") or soup.find("main") or soup.body or soup
        text = re.sub(r"\n\s*\n+", "\n", node.get_text("\n", strip=True))
        return text[:limit]
    except Exception as ex:
        log("抓原文失败（{}）：{}".format(url, ex))
        return ""


def safe_filename(title, limit=40):
    t = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", title).strip()
    t = re.sub(r"\s+", " ", t)
    return (t[:limit].rstrip() or "未命名")


def explain_cache_path(item):
    """这条新闻的讲解文件：深入浅出/日期 标题.md（讲过的从索引里找）。"""
    index = load_json(EXPLAIN_INDEX, {})
    name = index.get(item["link"])
    if name and (EXPLAIN_DIR / name).exists():
        return EXPLAIN_DIR / name
    date = item.get("date") or today_str()
    return EXPLAIN_DIR / "{} {}.md".format(date, safe_filename(item["title"]))


def remember_explain(item, path):
    index = load_json(EXPLAIN_INDEX, {})
    index[item["link"]] = path.name
    save_json(EXPLAIN_INDEX, index)


# ------------------------------------------------------------------ 信息源周报（云端生成，桌面卡片显示）
REPORT_ICON = {"retire": "➖ 停用", "trial": "➕ 试用", "promote": "✅ 转正"}


def week_cost_local():
    """本机（桌面或云端）最近 7 天花了多少，以及最贵的一件事。"""
    data = load_json(USAGE_FILE, {})
    days = {day_str(i) for i in range(7)}
    cost = sum(v.get("cost", 0) for k, v in data.items() if k in days)
    since = time.time() - 7 * 86400
    items = [x for x in ledger_recent(300) if x.get("t", 0) >= since]
    top = max(items, key=lambda x: x.get("cost", 0)) if items else None
    return round(cost, 6), top


def report_lines(r, desk_cost=None, desk_top=None):
    """周报写成几行字（桌面卡片显示）。desk_*：桌面这周的花费（只有桌面知道）。"""
    out = ["信息源变化："]
    if r["changes"]:
        out += ["{} {}：{}".format(REPORT_ICON.get(c["kind"], c["kind"]), c["name"], c["reason"]) for c in r["changes"]]
    else:
        out.append("本周没有变化")
    out.append("现在在用 {} 个源{}".format(r["using"], "（试用中：{}）".format("、".join(r["trials"])) if r["trials"] else ""))
    if r["top"]:
        out.append("贡献最多：" + "　".join("{} {} 条".format(n, k) for n, k in r["top"]))
    if r["zero"]:
        out.append("本周 0 条：" + "、".join(r["zero"]))
    probs = r.get("problems") or {}
    if probs:
        out.append("")
        out.append("本周云端出过的问题（不用你处理，截图给 Claude 就行）：")
        out += ["· {} {} 次（最近一次：{}）".format(k, v.get("n", 0), v.get("last", "")) for k, v in probs.items()]
    out.append("")
    if desk_cost is None:
        out.append("本周云端花费 ¥{:.3f}（桌面的花费在火柴人的周报卡片里）".format(r["cloud_cost"]))
    else:
        out.append("本周花费 ¥{:.3f}：云端 ¥{:.3f} · 桌面 ¥{:.3f}".format(r["cloud_cost"] + desk_cost, r["cloud_cost"], desk_cost))
    tops = [x for x in (r.get("cloud_top"), desk_top) if x]
    if tops:
        x = max(tops, key=lambda x: x.get("cost", 0))
        out.append("最贵的一件事：{}{} ¥{:.3f}".format(x.get("what", ""), "《{}》".format(x["title"]) if x.get("title") else "",
                                                 x.get("cost", 0)))
    return out


# ------------------------------------------------------------------ 定期清理
CLEAN_MARK = DATA_DIR / "last_cleanup.txt"


def trim_log(path, max_bytes=1_000_000, keep_bytes=300_000):
    """日志超过约 1MB，就只保留最后约 300KB。"""
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return False
        with open(path, "rb") as f:
            f.seek(-keep_bytes, 2)
            tail = f.read()
        tail = tail[tail.find(b"\n") + 1:]          # 从完整的一行开始
        with open(path, "wb") as f:
            f.write("==== {} 日志太长，已自动清理旧内容 ====\n".format(
                datetime.now().strftime("%Y-%m-%d %H:%M")).encode("utf-8"))
            f.write(tail)
        return True
    except Exception as ex:
        print("清理日志失败：", ex)
        return False


def cleanup_due():
    """每周一清理一次。周一电脑没开的话，之后第一次运行时补上（距上次满 7 天）。"""
    try:
        last = CLEAN_MARK.read_text().strip() if CLEAN_MARK.exists() else ""
    except Exception:
        last = ""
    today = today_str()
    if last == today:
        return False
    if not last:
        return datetime.now().weekday() == 0
    try:
        days = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(last, "%Y-%m-%d")).days
    except Exception:
        return True
    return datetime.now().weekday() == 0 or days >= 7


def cleanup(cfg, force=False):
    """每周一做一次：清理日志、过期的深入浅出、旧的用量记录。"""
    today = today_str()
    if not force and not cleanup_due():
        return
    done = []
    for path in (APP_DIR / "运行日志.txt", LOG_FILE):
        if trim_log(path):
            done.append(path.name)

    keep_days = int(cfg.get("explain_keep_days", 30))
    removed = 0
    if keep_days > 0 and EXPLAIN_DIR.exists():
        cutoff = time.time() - keep_days * 86400
        for f in EXPLAIN_DIR.glob("*.md"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except Exception:
                pass
    # 索引里去掉已经不存在的文件
    index = load_json(EXPLAIN_INDEX, {})
    alive = {k: v for k, v in index.items() if (EXPLAIN_DIR / v).exists()}
    if alive != index:
        save_json(EXPLAIN_INDEX, alive)

    # 用量记录只留最近 400 天
    usage = load_json(USAGE_FILE, {})
    if len(usage) > 400:
        save_json(USAGE_FILE, {k: usage[k] for k in sorted(usage)[-400:]})

    try:
        CLEAN_MARK.write_text(today)
    except Exception:
        pass
    if done or removed:
        log("定期清理：{}{}".format("精简了 " + "、".join(done) + "；" if done else "",
                                  "删除了 {} 篇超过 {} 天的深入浅出".format(removed, keep_days) if removed else ""))


def migrate_old_explains():
    """把旧版存在隐藏文件夹里的讲解，搬到项目的「深入浅出」文件夹并改成可读的名字。"""
    try:
        if not OLD_EXPLAIN_DIR.exists():
            return
        olds = list(OLD_EXPLAIN_DIR.glob("*.md"))
        if not olds:
            return
        EXPLAIN_DIR.mkdir(exist_ok=True)
        by_hash = {}
        for n in load_json(HISTORY_FILE, []):
            if n.get("link"):
                by_hash[hashlib.md5(n["link"].encode("utf-8")).hexdigest()] = n
        for f in olds:
            n = by_hash.get(f.stem)
            if n:
                item = dict(n)
                item.setdefault("date", news_date(n) or today_str())
                dest = explain_cache_path(item)
                remember_explain(item, dest)
            else:
                dest = EXPLAIN_DIR / "早期讲解 {}.md".format(f.stem[:8])
            if not dest.exists():
                dest.write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
            f.unlink()
        log("已把 {} 篇旧讲解搬到「深入浅出」文件夹".format(len(olds)))
    except Exception as ex:
        log("搬旧讲解失败：{}".format(ex))


def web_search(query, n=5):
    """用 DuckDuckGo 搜索（不需要 Key），返回前几条结果。"""
    from urllib.parse import parse_qs, unquote, urlparse
    r = requests.post("https://html.duckduckgo.com/html/", data={"q": query}, headers=UA, timeout=15)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for res in soup.select(".result"):
        a = res.select_one(".result__a")
        if not a or not a.get("href"):
            continue
        href = a["href"]
        if "uddg=" in href:   # DuckDuckGo 的跳转链接，取出真实地址
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        sn = res.select_one(".result__snippet")
        out.append({"title": a.get_text(" ", strip=True), "url": href,
                    "snippet": sn.get_text(" ", strip=True) if sn else ""})
        if len(out) >= n:
            break
    return out


EXPLAIN_TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "在网上搜索背景资料。只在原文信息不够、或有需要查证的概念/数据时使用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词，简短具体"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "open_url",
        "description": "打开一个网页，读取正文（最多约 4000 字）。用来细读搜索结果里最相关的一两条。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "网页地址"}}, "required": ["url"]}}},
]

AGENT_RULES = """

# 查资料（你可以自己决定要不要用）
你有两个工具：web_search（搜索）和 open_url（打开网页读正文）。
- 原文已经够讲清楚，就**不要查**，直接写。
- 只有原文信息不足、有不懂的概念、或需要查证某个数字时才查。
- **原文没抓到时，一定要查**：搜同一件事的其他报道（别家媒体、官方博客、论文、发布方公告），不要只盯着原文链接。某个网页打不开就换下一个，别在一处耗光次数。
- 搜索结果的摘要本身也是信息，可以先看摘要判断哪个最值得打开。
- 最多一共调用 {max_calls} 次工具，用完就必须直接写文章。先想清楚最想查什么再查。
- 查到的外部信息也要遵守诚实要求：只用你在搜索结果/网页里真实看到的内容。
- 如果用了查到的资料，在文章最后加一节「参考资料」，列出用到的网页标题和链接。"""


def run_tool(name, args, used_urls, left=0):
    try:
        if name == "web_search":
            res = web_search(args.get("query", ""))
            if not res:
                return "没有搜到结果。"
            return "\n".join("{}. {}\n   {}\n   {}".format(i + 1, r["title"], r["url"], r["snippet"][:200])
                             for i, r in enumerate(res))
        if name == "open_url":
            url = args.get("url", "")
            text = fetch_article_text(url, limit=4000)
            if text:
                used_urls.append(url)
            if text:
                return text
            return ("这个网页打不开（可能太慢或拒绝访问）。不要再打开它了。你还剩 {} 次工具调用："
                    "换个关键词搜索，或者打开搜索结果里其他媒体、官方网站对同一件事的报道。").format(left)
        return "没有这个工具。"
    except Exception as ex:
        return "工具出错：{}".format(ex)


# 保险丝（程序内部用，不用管）：深入浅出每篇最多查几次资料、最多用多少 token
EXPLAIN_MAX_TOOL_CALLS = 5
EXPLAIN_MAX_TOKENS = 60000


def explain_news(cfg, item, key, progress=None):
    """返回 (文章 markdown, 这次花费)。讲过的直接读缓存，不重复花钱。
    会自己决定要不要上网查资料，但有三道闸：每篇最多查几次、每篇 token 上限、每天花费上限。"""
    path = explain_cache_path(item)
    if path.exists():
        return path.read_text(encoding="utf-8"), 0.0
    from openai import OpenAI
    check_daily_budget(cfg)
    say = progress or (lambda t: None)
    say("读原文")
    article = fetch_article_text(item["link"])
    user = ("请把这条新闻给我讲清楚。\n\n标题：{}\n来源：{}\n摘要：{}\n链接：{}\n\n原文节选（可能不完整）：\n{}"
            .format(item["title"], item["source"], item.get("summary", ""), item["link"],
                    article or "（没能抓到原文，请只基于标题和摘要讲你能确定的部分，必要时可以查资料）"))
    use_agent = True
    max_calls, max_tokens = EXPLAIN_MAX_TOOL_CALLS, EXPLAIN_MAX_TOKENS
    system = load_explain_method() + (AGENT_RULES.format(max_calls=max_calls) if use_agent else "")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    client = OpenAI(api_key=key, base_url=cfg["base_url"], timeout=300)

    cost, tokens, calls, used_urls = 0.0, 0, 0, []
    resp = None
    for _round in range(max_calls + 2):            # 轮数也有上限，防止死循环
        allow_tools = use_agent and calls < max_calls and tokens < max_tokens
        kwargs = {"model": cfg["model"], "messages": messages}
        if use_agent:
            kwargs["tools"] = EXPLAIN_TOOLS
            kwargs["tool_choice"] = "auto" if allow_tools else "none"
        say("写讲解" if not allow_tools else "思考")
        resp = client.chat.completions.create(**kwargs)
        u = getattr(resp, "usage", None)
        try:
            cost += record_usage(cfg, u)
        except Exception as ex:
            log("记录用量失败：{}".format(ex))
        tokens += (getattr(u, "total_tokens", 0) or 0) if u else 0
        msg = resp.choices[0].message
        tcs = getattr(msg, "tool_calls", None) or []
        if not tcs:
            break
        # AI 想用工具：记下它的请求，执行（超额的直接拒绝）
        am = {"role": "assistant", "content": msg.content or "",
              "tool_calls": [{"id": t.id, "type": "function",
                              "function": {"name": t.function.name, "arguments": t.function.arguments}}
                             for t in tcs]}
        rc = getattr(msg, "reasoning_content", None)
        if rc:
            am["reasoning_content"] = rc
        messages.append(am)
        for t in tcs:
            try:
                args = json.loads(t.function.arguments or "{}")
            except Exception:
                args = {}
            if calls >= max_calls or tokens >= max_tokens:
                result = "已经达到查资料的上限，不能再查了，请直接用现有信息写文章。"
            else:
                calls += 1
                what = args.get("query") or args.get("url", "")
                say("{} {}/{}：{}".format("搜索" if t.function.name == "web_search" else "读网页",
                                         calls, max_calls, what[:30]))
                log("深入浅出查资料 {}/{}：{} {}".format(calls, max_calls, t.function.name, what))
                result = run_tool(t.function.name, args, used_urls, left=max_calls - calls)
            messages.append({"role": "tool", "tool_call_id": t.id, "content": result})
    log("深入浅出：查资料 {} 次，约 {} tokens，¥{:.4f}".format(calls, tokens, cost))
    if current_track():
        current_track().tools = calls
    text = ((resp.choices[0].message.content if resp else "") or "").strip()
    if text:
        text += "\n\n---\n\n*来源：{} · [原文链接]({}) · 讲解生成于 {}{}*\n".format(
            item["source"], item["link"], datetime.now().strftime("%Y-%m-%d %H:%M"),
            " · 查了 {} 次资料".format(calls) if calls else " · 没有额外查资料")
        EXPLAIN_DIR.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        remember_explain(item, path)
    return text, cost
