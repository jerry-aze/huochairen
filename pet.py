#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火柴人 · AI 新闻桌宠（桌面这一半）
- 抓新闻、挑新闻都在云端做（见 cloud_push.py），桌面只下载结果，不花 token
- 你有空的时候，在它旁边弹出新闻卡片，双击打开原文
- 右键新闻可以「深入浅出」
"""

import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime

import requests
from PyQt6.QtCore import QObject, QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QCursor, QFont, QGuiApplication, QPainter, QPainterPath, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMenu, QPushButton, QTextBrowser, QVBoxLayout, QWidget,
)

import core
from core import (
    APP_DIR, DATA_DIR, EXPLAIN_DIR, UA, cleanup, day_str, explain_cache_path, explain_news,
    fetch_balance, get_api_key, load_config,
    load_json, log, migrate_old_explains, save_api_key, save_json,
    today_str, track, usage_summary, user_idle_seconds,
)

NEWS_CACHE = DATA_DIR / "news_cache.json"   # 上次从云端下载的新闻（断网时先用它）
SHOWN_FILE = DATA_DIR / "shown.json"        # 已经弹给你看过的新闻链接
REPORT_SEEN = DATA_DIR / "report_seen.txt"  # 看过的最近一份周报
MODEL_SEEN = DATA_DIR / "model_seen.txt"    # 上次知道的云端模型（换了就告诉你）
ALERT_SEEN = DATA_DIR / "alert_seen.txt"    # 云端的提醒今天说过了没有（同一件事一天只说一次）
READ_POS = DATA_DIR / "read_pos.txt"        # 「最近的新闻」看到哪一条了（记的是那条的链接）
GH_TOKEN_FILE = DATA_DIR / "github_token.txt"   # 叫醒云端用的 GitHub 钥匙（只能运行本仓库的 Actions），只存在这台电脑上
WAKE_AFTER = 60 * 60        # 云端超过 1 小时没更新，就叫醒它
WAKE_EVERY = 60 * 60        # 叫醒之后至少隔 1 小时再叫，别催太勤
FORMAT_VERSION = 1                          # 能读懂的 news.json 格式版本


# ------------------------------------------------------------------ 从云端拿新闻
def download_news(cfg):
    """下载云端写好的 news.json。成功返回 (新闻列表, 云端更新时间, 云端的账)，失败抛异常。"""
    url = cfg.get("news_url", "")
    if not url:
        raise RuntimeError("config.json 里没有 news_url")
    r = requests.get(url, headers=UA, timeout=20, params={"t": int(time.time() // 60)})   # 加个参数，少吃缓存
    if r.status_code == 404:
        raise RuntimeError("云端还没有新闻文件（云端大脑可能还没跑过）")
    r.raise_for_status()
    data = r.json()
    if int(data.get("version", 0)) > FORMAT_VERSION:
        raise RuntimeError("云端的新闻格式更新了，桌面火柴人也需要更新")
    news = [n for n in data.get("news", []) if n.get("link") and n.get("title")]
    save_json(NEWS_CACHE, data)
    return news, data.get("updated", 0), data.get("usage") or {}, data.get("report")


def cached_news():
    data = load_json(NEWS_CACHE, {})
    if not isinstance(data, dict):
        return [], 0, {}, None
    return data.get("news", []), data.get("updated", 0), data.get("usage") or {}, data.get("report")


def cloud_today(usage):
    """云端今天花了多少（云端的「今天」和桌面一样按洛杉矶时间算）。"""
    t = usage.get("today") or {}
    return float(t.get("cost", 0)) if usage.get("date") == today_str() else 0.0


def pick_display(news, days=3):
    """点小人时看什么：今天的全部（新的在前）+ 之前每天最重要的那 1 条。永远不会空着。"""
    today = [n for n in news if n.get("date") == today_str()]
    today.sort(key=lambda n: (not n.get("for_you"), -n.get("added", 0)))   # 你在用的工具出了新功能，排第一
    out = list(today)
    for d, name in ((1, "昨天"), (2, "前天"))[:max(0, days - 1)]:
        day = [n for n in news if n.get("date") == day_str(d)]
        if day:
            best = dict(max(day, key=lambda n: (n.get("score", 0), n.get("major", False))))
            best["_label"] = name + "最重要"
            out.append(best)
    return out


def friendly(err):
    """把出错信息翻译成一句大白话，告诉你能做什么。"""
    e = err or ""
    low = e.lower()
    if "每日上限" in e:
        return e
    if "api key" in low and "还没设置" in e:
        return "还没设置 DeepSeek API Key：右键小人 →「设置 DeepSeek API Key」"
    if "401" in e or "authentication" in low or "invalid api key" in low:
        return "DeepSeek 的 Key 好像失效了：右键小人 →「设置 DeepSeek API Key」重新填一下"
    if "402" in e or "insufficient" in low or "balance" in low:
        return "DeepSeek 余额不够了，去 platform.deepseek.com 充值后再试"
    if "timed out" in low or "timeout" in low or "connection" in low:
        return "网络有点慢，没弄完。过一会儿再试一次就好"
    return "没弄成，过一会儿再试一次；一直不行就截图给 Claude（{}）".format(e[:60])


def github_repo(cfg):
    """从 news_url 里看出仓库是哪个（比如 jerry-aze/huochairen）。"""
    m = re.search(r"raw\.githubusercontent\.com/([^/]+)/([^/]+)/", cfg.get("news_url", ""))
    return "{}/{}".format(m.group(1), m.group(2)) if m else ""


def load_gh_token():
    try:
        return GH_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_gh_token(token):
    GH_TOKEN_FILE.write_text(token.strip(), encoding="utf-8")
    try:
        os.chmod(GH_TOKEN_FILE, 0o600)
    except Exception:
        pass


def wake_cloud(cfg, token):
    """替你在 GitHub 上点一下「Run workflow」。返回 (成功没有, 一句话说明)。"""
    repo = github_repo(cfg)
    if not repo:
        return False, "config.json 里的 news_url 看不出是哪个仓库"
    try:
        r = requests.post(
            "https://api.github.com/repos/{}/actions/workflows/daily-feishu.yml/dispatches".format(repo),
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "huochairen"},
            json={"ref": "main"}, timeout=20)
    except Exception as ex:
        return False, "网络不通（{}）".format(str(ex)[:60])
    if r.status_code == 204:
        return True, "已经叫醒云端"
    if r.status_code == 401:
        return False, "GitHub 钥匙不对或者过期了"
    if r.status_code in (403, 404):
        return False, "GitHub 钥匙没有「运行 Actions」的权限，或者没选对仓库"
    return False, "GitHub 返回 {}：{}".format(r.status_code, r.text[:80])


class Waker(QObject):
    done = pyqtSignal(bool, str, bool)    # 成功没有, 说明, 是不是刚设置钥匙时的测试

    def start(self, cfg, token, test=False):
        threading.Thread(target=lambda: self.done.emit(*wake_cloud(cfg, token), test), daemon=True).start()


class Fetcher(QObject):
    done = pyqtSignal(object, float, object, object, str)   # 新闻列表（失败为 None）, 云端更新时间, 云端的账, 周报, 错误信息

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            news, updated, usage, report = download_news(self.cfg)
            self.done.emit(news, float(updated or 0), usage, report, "")
        except Exception as ex:
            log("下载云端新闻失败：{}".format(ex))
            self.done.emit(None, 0.0, {}, None, str(ex))


# ------------------------------------------------------------------ 深入浅出（后台写，写完开阅读窗口）
class Explainer(QObject):
    done = pyqtSignal(object, str, str)   # item, 文章, 错误信息
    progress = pyqtSignal(str)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg

    def start(self, item):
        threading.Thread(target=self._run, args=(item,), daemon=True).start()

    def _run(self, item):
        try:
            key = get_api_key()
            if not key:
                raise RuntimeError("还没设置 DeepSeek API Key")
            with track("深入浅出", item["title"]) as t:
                text, cost = explain_news(self.cfg, item, key, progress=self.progress.emit)
            if not text:
                raise RuntimeError("DeepSeek 没有返回内容")
            item["_usage"] = ("这篇" + t.text()) if t.calls else "以前讲过的，直接打开，没花钱"
            log("深入浅出完成：{}（{}）".format(item["title"], item["_usage"]))
            self.done.emit(item, text, "")
        except Exception as ex:
            log("深入浅出失败：{}".format(ex))
            self.done.emit(item, "", str(ex))


# ------------------------------------------------------------------ 电子书排版
# 深入浅出阅读窗口的配色：米黄纸张 + 深棕正文，重点用荧光笔、标题用赭红
BOOK = {
    "paper": "#f6efdf", "ink": "#3d3328", "muted": "#8b7d6b", "rule": "#e3d6bb",
    "h1": "#7c2d12", "h2": "#9a4a1c", "h3": "#5b6b3a",
    "em": "#8a5a2b", "strong": "#7a1f12", "mark": "#f3dc95",
    "quote_bg": "#efe4c9", "quote_bar": "#c9a86a", "key_bg": "#f1e2bf", "key_bar": "#b4541f",
    "link": "#2f5d7c", "code_bg": "#ece2cb",
}
BOOK_FONTS = "'Songti SC', 'STSong', 'Noto Serif CJK SC', 'Source Han Serif SC', serif"


def _inline_md(t):
    """一行文字里的 Markdown：加粗 = 荧光笔重点，斜体 = 换色，链接、行内代码。"""
    import html as _h
    codes = []
    t = re.sub(r"`([^`]+)`", lambda m: codes.append(m.group(1)) or "\x00{}\x00".format(len(codes) - 1), t)
    links = []
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
               lambda m: links.append((m.group(1), m.group(2))) or "\x01{}\x01".format(len(links) - 1), t)
    t = _h.escape(t, quote=False)
    t = re.sub(r"(?<![\"'=])(https?://[^\s<，。；）)]+)",
               lambda m: "<a href='{0}' style='color:{1};text-decoration:none;'>{0}</a>".format(m.group(1), BOOK["link"]), t)
    t = re.sub(r"\*\*(.+?)\*\*|__(.+?)__",
               lambda m: "<span style='color:{};font-weight:700;background-color:{};'>{}</span>".format(
                   BOOK["strong"], BOOK["mark"], m.group(1) or m.group(2)), t)
    t = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?!\*)",
               lambda m: "<i style='color:{};'>{}</i>".format(BOOK["em"], m.group(1)), t)
    t = re.sub(r"\x01(\d+)\x01", lambda m: "<a href='{1}' style='color:{2};text-decoration:none;'>{0}</a>".format(
        _h.escape(links[int(m.group(1))][0]), links[int(m.group(1))][1], BOOK["link"]), t)
    t = re.sub(r"\x00(\d+)\x00", lambda m: "<span style='font-family:Menlo,monospace;font-size:13px;"
               "background-color:{};'>&nbsp;{}&nbsp;</span>".format(BOOK["code_bg"], _h.escape(codes[int(m.group(1))])), t)
    return t


def _box(inner, bg, bar, pad=12):
    """带左侧色条的卡片（Qt 富文本不支持单边框，用两格表格模拟）。"""
    return ("<table width='100%' cellspacing='0' cellpadding='0' style='margin:6px 0 16px 0;'><tr>"
            "<td width='4' style='background-color:{bar};'></td>"
            "<td style='background-color:{bg};padding:{p}px {p2}px;'>{inner}</td></tr></table>"
            .format(bar=bar, bg=bg, p=pad, p2=pad + 4, inner=inner))


def md_to_book_html(md, fs=16):
    """把深入浅出的 Markdown 排成电子书样式的 HTML。"""
    lines = md.replace("\r\n", "\n").split("\n")
    out, para, i = [], [], 0
    P = "<p style='margin:0 0 14px 0;line-height:150%;text-indent:" + str(fs * 2) + "px;'>{}</p>"

    def flush():
        if para:
            text = " ".join(x.strip() for x in para).strip()
            if re.fullmatch(r"\*\*[^*]+\*\*", text):      # 整段加粗 = 核心一句话，做成重点卡片
                inner = "<p style='margin:0;line-height:150%;color:{};font-weight:700;'>{}</p>".format(
                    BOOK["strong"], _inline_md(text[2:-2]))
                out.append(_box(inner, BOOK["key_bg"], BOOK["key_bar"], 14))
            else:
                out.append(P.format(_inline_md(text)))
            para.clear()

    while i < len(lines):
        ln = lines[i]
        st = ln.strip()
        if not st:
            flush(); i += 1; continue
        m = re.match(r"^(#{1,4})\s+(.*)$", st)
        if m:
            flush()
            lv, txt = len(m.group(1)), _inline_md(m.group(2).strip())
            if lv == 1:
                out.append("<h1 style='color:{};font-size:{}px;font-weight:700;margin:6px 0 4px 0;line-height:125%;'>{}</h1>"
                           "<hr style='background-color:{};height:1px;border:none;margin:4px 0 18px 0;'/>".format(BOOK["h1"], fs + 8, txt, BOOK["rule"]))
            elif lv == 2:
                out.append("<h2 style='color:{};font-size:{}px;font-weight:700;margin:22px 0 10px 0;'>"
                           "<span style='color:{};'>❖</span>&nbsp;{}</h2>".format(BOOK["h2"], fs + 3, BOOK["key_bar"], txt))
            else:
                out.append("<h3 style='color:{};font-size:{}px;font-weight:700;margin:16px 0 8px 0;'>{}</h3>".format(BOOK["h3"], fs + 1, txt))
            i += 1; continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", st):
            flush()
            out.append("<p align='center' style='color:{};margin:10px 0 16px 0;'>· · ·</p>".format(BOOK["muted"]))
            i += 1; continue
        if st.startswith(">"):
            flush()
            q = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q.append(lines[i].strip()[1:].strip()); i += 1
            inner = "".join("<p style='margin:0 0 4px 0;line-height:150%;color:{};'>{}</p>".format(BOOK["em"], _inline_md(x))
                            for x in " ".join(q).split("  ") if x.strip()) or ""
            out.append(_box(inner, BOOK["quote_bg"], BOOK["quote_bar"]))
            continue
        if st.startswith("|") and i + 1 < len(lines) and re.match(r"^\|?\s*:?-{2,}", lines[i + 1].strip()):
            flush()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                if not re.match(r"^\|?\s*:?-{2,}", lines[i].strip()):
                    rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            h = "<table width='100%' cellspacing='0' cellpadding='7' style='margin:4px 0 16px 0;border-collapse:collapse;'>"
            for k, r in enumerate(rows):
                bg = BOOK["quote_bg"] if k == 0 else (BOOK["paper"] if k % 2 else "#f1e8d4")
                h += "<tr>" + "".join("<td style='background-color:{};border:1px solid {};{}'>{}</td>".format(
                    bg, BOOK["rule"], "font-weight:700;color:{};".format(BOOK["h2"]) if k == 0 else "", _inline_md(c)) for c in r) + "</tr>"
            out.append(h + "</table>")
            continue
        m = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", ln)
        if m:
            flush()
            items, ordered = [], bool(re.match(r"\d", m.group(2)))
            while i < len(lines):
                mm = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", lines[i])
                if mm:
                    items.append(mm.group(3)); i += 1
                elif lines[i].startswith("  ") and lines[i].strip() and items:
                    items[-1] += " " + lines[i].strip(); i += 1
                else:
                    break
            h = "<table cellspacing='0' cellpadding='0' style='margin:0 0 14px 0;'>"
            for k, it in enumerate(items, 1):
                mark = "{}.".format(k) if ordered else "•"
                h += ("<tr><td width='30' align='right' valign='top' style='color:{};font-weight:700;padding:0 8px 6px 0;'>{}</td>"
                      "<td valign='top' style='line-height:150%;padding:0 0 8px 0;'>{}</td></tr>").format(BOOK["key_bar"], mark, _inline_md(it))
            out.append(h + "</table>")
            continue
        para.append(ln); i += 1
    flush()
    return ("<html><body style='color:{ink};font-family:{font};font-size:{fs}px;'>{body}"
            "<p align='center' style='color:{muted};margin:28px 0 8px 0;'>— 完 —</p></body></html>"
            .format(ink=BOOK["ink"], font=BOOK_FONTS, fs=fs, body="".join(out), muted=BOOK["muted"]))


class ReaderWindow(QWidget):
    """深入浅出的阅读窗口：电子书风格（米黄纸张、宋体、重点荧光笔），可以拖动、缩放、调字号。"""

    def __init__(self, item, text):
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle("深入浅出 · " + item["title"])
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(660, 820)
        self.md = text
        self.zoom = 0
        self.setStyleSheet("QWidget{{background:{};}}".format(BOOK["paper"]))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("bar")
        bar.setStyleSheet("#bar{{background:#efe5cf;border-bottom:1px solid {};}}"
                          "QLabel{{background:transparent;border:none;}}"
                          "QPushButton{{background:transparent;border:1px solid {};border-radius:6px;"
                          "color:{};font-size:12px;padding:2px 8px;}}"
                          "QPushButton:hover{{background:#e6d9bb;}}".format(BOOK["rule"], BOOK["rule"], BOOK["muted"]))
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(22, 10, 16, 10)
        src = QLabel("📖 深入浅出 · {}　<a href='{}' style='color:{};text-decoration:none;'>打开原文 →</a>{}"
                     .format(item["source"], item["link"], BOOK["link"],
                             "<br><span style='font-size:11px;'>🪙 {}</span>".format(item["_usage"])
                             if item.get("_usage") else ""))
        src.setOpenExternalLinks(True)
        src.setStyleSheet("color:{};font-size:12px;".format(BOOK["muted"]))
        bl.addWidget(src, 1)
        for label, d in (("A−", -1), ("A+", 1)):
            b = QPushButton(label)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, d=d: self.set_zoom(self.zoom + d))
            bl.addWidget(b)
        lay.addWidget(bar)

        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.document().setDocumentMargin(40)
        self.view.setStyleSheet(
            "QTextBrowser{{background:{};border:none;selection-background-color:{};}}"
            "QScrollBar:vertical{{background:transparent;width:8px;margin:4px;}}"
            "QScrollBar::handle:vertical{{background:#d8c9a8;border-radius:4px;min-height:40px;}}"
            "QScrollBar::add-line,QScrollBar::sub-line{{height:0;}}".format(BOOK["paper"], BOOK["mark"]))
        self.view.setHtml(md_to_book_html(text, 17))
        lay.addWidget(self.view)

        scr = QGuiApplication.primaryScreen().availableGeometry()
        self.move(scr.center().x() - self.width() // 2, scr.top() + 50)

    def set_zoom(self, z):
        """A−/A+：按新字号重新排版，并停在原来读到的位置。"""
        self.zoom = max(-3, min(8, z))
        sb = self.view.verticalScrollBar()
        ratio = sb.value() / max(1, sb.maximum())
        self.view.setHtml(md_to_book_html(self.md, 17 + self.zoom * 2))
        QTimer.singleShot(0, lambda: sb.setValue(int(ratio * sb.maximum())))


class UsageWindow(QWidget):
    """右键「用量明细」：今天云端、桌面各花了多少，最近每件事用了多少 token、多少钱。"""
    balance_ready = pyqtSignal(str)

    def __init__(self, pet):
        super().__init__(None, Qt.WindowType.Window)
        self.pet = pet
        self.setWindowTitle("火柴人 · 用量明细")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(560, 560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.document().setDocumentMargin(22)
        self.view.setStyleSheet("QTextBrowser{background:#fbfaf7;border:none;}")
        lay.addWidget(self.view)
        self.balance = "查询中…"
        self.balance_ready.connect(self.on_balance)
        self.render()
        key = get_api_key()
        if key:
            threading.Thread(target=lambda: self.balance_ready.emit(
                fetch_balance(key, pet.cfg["base_url"]) or "查询失败"), daemon=True).start()
        else:
            self.balance = "还没设置 API Key"
            self.render()
        scr = QGuiApplication.primaryScreen().availableGeometry()
        self.move(scr.center().x() - self.width() // 2, scr.top() + 80)

    def on_balance(self, text):
        self.balance = text
        try:
            self.render()
        except RuntimeError:
            pass

    def render(self):
        import html as _h
        cfg, cu = self.pet.cfg, self.pet.cloud_usage or {}
        local_today, local_month, _ = usage_summary()
        cloud_t = cloud_today(cu)
        cloud_m = float((cu.get("month") or {}).get("cost", 0)) if (cu.get("date") or "")[:7] == today_str()[:7] else 0.0
        desk_t, desk_m = local_today["cost"], local_month["cost"]
        cap = core.budget_cap(cfg)
        total = cloud_t + desk_t
        pct = min(100, int(total / cap * 100)) if cap > 0 else 0
        bar_c = "#3f9b5c" if pct < 80 else ("#d97706" if pct < 100 else "#e5484d")
        h = ["<div style='color:#1f2430;font-size:13px;'>"]
        h.append("<p style='font-size:12px;color:#6b7280;margin:0;'>今天合计</p>"
                 "<p style='font-size:26px;font-weight:700;margin:2px 0 6px 0;'>¥{:.3f}"
                 "<span style='font-size:13px;color:#6b7280;font-weight:400;'>　/ 每日上限 ¥{:.2f}</span></p>".format(total, cap))
        h.append("<table width='100%' cellspacing='0' cellpadding='0' style='margin:0 0 6px 0;'><tr>"
                 "<td width='{}%' style='background:{};height:6px;'></td><td style='background:#ebe8e1;'></td></tr></table>"
                 .format(max(pct, 1), bar_c))
        h.append("<p style='color:#6b7280;margin:0 0 14px 0;'>☁️ 云端 ¥{:.3f}（挑新闻、周报）　·　🖥 桌面 ¥{:.3f}（深入浅出）</p>"
                 .format(cloud_t, desk_t))
        items = list((cu.get("ledger") or [])) + core.ledger_recent(50)
        items.sort(key=lambda x: x.get("t", 0), reverse=True)
        h.append("<p style='font-weight:700;margin:6px 0 6px 0;'>最近做的事</p>")
        if not items:
            h.append("<p style='color:#9ca3af;'>还没有记录。以后每件花钱的事都会记在这里。</p>")
        else:
            h.append("<table width='100%' cellspacing='0' cellpadding='5' style='border-collapse:collapse;'>")
            for k, x in enumerate(items[:20]):
                when = datetime.fromtimestamp(x.get("t", 0))
                when_s = when.strftime("%H:%M") if when.strftime("%Y-%m-%d") == today_str() else when.strftime("%m-%d %H:%M")
                what = _h.escape(x.get("what", ""))
                title = _h.escape(x.get("title", ""))
                extra = "　查了 {} 次资料".format(x["tools"]) if x.get("tools") else ""
                bg = "#ffffff" if k % 2 == 0 else "#f6f4ef"
                h.append("<tr style='background:{bg};'><td style='color:#9ca3af;white-space:nowrap;'>{w}</td>"
                         "<td style='white-space:nowrap;'>{icon} <b>{what}</b></td>"
                         "<td style='color:#4b5563;'>{title}<span style='color:#9ca3af;'>{extra}</span></td>"
                         "<td align='right' style='white-space:nowrap;'>{tok} token</td>"
                         "<td align='right' style='white-space:nowrap;font-weight:700;'>¥{c:.3f}</td></tr>".format(
                             bg=bg, w=when_s, icon="☁️" if x.get("where") == "云端" else "🖥", what=what, title=title,
                             extra=extra, tok=core.fmt_tokens(int(x.get("tokens", 0))), c=float(x.get("cost", 0))))
            h.append("</table>")
        h.append("<p style='color:#6b7280;margin:16px 0 0 0;'>本月：¥{:.2f}（云端 ¥{:.2f} · 桌面 ¥{:.2f}）　·　DeepSeek 余额：{}</p>"
                 .format(cloud_m + desk_m, cloud_m, desk_m, _h.escape(self.balance)))
        h.append("<p style='color:#9ca3af;font-size:11px;margin:6px 0 0 0;'>按 deepseek-flash 价格估算，北京时间工作日高峰时段按 2 倍算。"
                 "每日上限在 config.json 的 daily_budget_yuan 里改。</p></div>")
        self.view.setHtml("".join(h))


class StatusBus(QObject):
    """后台线程通知小人改状态用（Qt 界面只能在主线程改）。"""
    busy = pyqtSignal(str)          # 开始忙：小人去黑板写、亮黄灯
    step = pyqtSignal(str)          # 进度（鼠标停在小人上能看到）
    done = pyqtSignal(bool, str)    # 结束：成功亮绿灯呼吸；失败用一句话告诉你


# ------------------------------------------------------------------ 气泡卡片
TEXT_DARK = "#1f2430"
TEXT_GRAY = "#6b7280"


def reason_line(it):
    """推荐理由：你盯的公司有新动作（开头写公司名，排第一）/ ⭐ 重大新闻 / 💡 其他；前几天留下来的那条标「📌 昨天最重要」。"""
    parts = []
    if it.get("_label"):
        parts.append("📌 " + it["_label"])
    if it.get("for_you"):
        who = re.split(r"[（(/]", it.get("who") or "")[0].strip() or "你盯的公司"   # 名字带括号的只显示前面
        text = it.get("reason", "")
        if it.get("how_to"):
            text = (text + "。" if text else "") + "怎么用：" + it["how_to"]
        parts.append(who + "　" + text)
    elif it.get("reason"):
        parts.append(("⭐ " if it.get("major") else "💡 ") + it["reason"])
    return "　".join(parts)


def _mouse_down():
    """鼠标左/右键现在是不是按着（整个屏幕范围，点别的 App 也算）。"""
    try:
        from AppKit import NSEvent
        return NSEvent.pressedMouseButtons() != 0
    except Exception as ex:
        if not getattr(_mouse_down, "warned", False):
            _mouse_down.warned = True
            log("看不到鼠标点击（点别处收卡片用不了）：{}".format(ex))
        return False


class Bubble(QWidget):
    def __init__(self, pet):
        super().__init__(None)
        self.pet = pet
        self.items, self.idx = [], 0
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setFixedWidth(330)

        card = QFrame(self)
        self.card = card
        card.setObjectName("card")
        card.setStyleSheet(
            "#card{background:rgba(255,255,255,248);border-radius:14px;"
            "border:1px solid rgba(0,0,0,35);}"
            "QLabel{background:transparent;}"
            "QPushButton{background:#eef2ff;color:#3949ab;border:none;border-radius:8px;"
            "padding:4px 10px;font-size:12px;}"
            "QPushButton:hover{background:#dfe6ff;}"
            "QPushButton:disabled{background:#f3f4f6;color:#c0c4cc;}"
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 10)
        lay.setSpacing(6)

        self.header = QLabel()
        self.header.setStyleSheet("color:{};font-size:11px;".format(TEXT_GRAY))
        self.title = QLabel()
        self.title.setWordWrap(True)
        self.title.setStyleSheet("color:{};font-size:15px;font-weight:600;".format(TEXT_DARK))
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet("color:{};font-size:13px;".format(TEXT_DARK))
        self.meta = QLabel()
        self.meta.setStyleSheet("color:#3949ab;font-size:11px;")
        # 推荐理由（为什么推这条），让你看得见它在怎么挑
        self.reason = QLabel()
        self.reason.setWordWrap(True)
        self.reason.setStyleSheet("color:#8a6d1f;font-size:11px;")
        # 顶部一行：标题 + 右上角小叉
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.header)
        top.addStretch(1)
        self.x_btn = QPushButton("✕")
        self.x_btn.setFixedSize(22, 22)
        self.x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.x_btn.setToolTip("收起")
        self.x_btn.setStyleSheet(
            "QPushButton{background:transparent;color:#9ca3af;border:none;border-radius:11px;"
            "padding:0;font-size:13px;}"
            "QPushButton:hover{background:#f1f2f4;color:#374151;}")
        self.x_btn.clicked.connect(self.hide)
        top.addWidget(self.x_btn)
        lay.addLayout(top)
        for w in (self.title, self.summary, self.reason, self.meta):
            lay.addWidget(w)

        btns = QHBoxLayout()
        btns.setSpacing(6)
        self.prev_btn = QPushButton("上一条")
        self.next_btn = QPushButton("下一条")
        self.prev_btn.clicked.connect(lambda: self.step(-1))
        self.next_btn.clicked.connect(lambda: self.step(1))
        btns.addWidget(self.prev_btn)
        btns.addStretch(1)
        btns.addWidget(self.next_btn)
        lay.addLayout(btns)

        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.auto_hide)

    # 显示一组新闻
    def show_items(self, items, header, start=0):
        self.stop_watch()
        self.items, self.header_text = list(items), header
        self.idx = max(0, min(start, len(self.items) - 1))
        self.render()

    # ---------- 你自己点开的卡片：点了别处就收起 ----------
    def watch_outside(self, auto=False):
        """点了别处就收起（你点开的、火柴人自己弹的都一样）。点别处说明你在忙，忙完点小人还能看到今天的全部新闻。"""
        if not hasattr(self, "outside_timer"):
            self.outside_timer = QTimer(self)
            self.outside_timer.setInterval(120)
            self.outside_timer.timeout.connect(self._check_outside)
        self._was_down = _mouse_down()
        self.outside_timer.start()
        log("卡片打开（{}），点别处会收起".format("自己弹的" if auto else "你点的"))

    def stop_watch(self):
        if hasattr(self, "outside_timer"):
            self.outside_timer.stop()

    def _check_outside(self):
        if not self.isVisible():
            self.stop_watch()
            return
        down = _mouse_down()
        if down and not self._was_down and QApplication.activePopupWidget() is None:   # 刚按下鼠标，且不是在右键菜单里
            pos = QCursor.pos()
            if not self.frameGeometry().contains(pos) and not self.pet.frameGeometry().contains(pos):
                self.stop_watch()
                self.hide()
                log("点了别处，卡片收起")
        self._was_down = down

    # 显示一句话（没有新闻时）
    def show_message(self, text, header="火柴人", small=False, ms=8000):
        """small=True：用小字显示多行内容（比如用量统计）。"""
        self.stop_watch()
        self.items, self.idx = [], 0
        self.header.setText(header)
        if small:
            self.title.hide()
            self.summary.setText(text)
            self.summary.show()
        else:
            self.title.setText(text)
            self.title.show()
            self.summary.hide()
        self.meta.hide()
        self.reason.hide()
        self.prev_btn.hide()
        self.next_btn.hide()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.pop(ms)

    def render(self):
        it = self.items[self.idx]
        n = len(self.items)
        if self.header_text == "最近的新闻":       # 记住看到哪一条：下次打开接着看
            try:
                READ_POS.write_text(it["link"], encoding="utf-8")
            except Exception:
                pass
        self.header.setText("📰 {}  {}/{}".format(self.header_text, self.idx + 1, n))
        self.title.setText(it["title"])
        self.title.show()
        self.summary.setText(it.get("summary", ""))
        self.summary.setVisible(bool(it.get("summary")))
        src = re.split(r"[（(]", it["source"])[0].strip() or it["source"]    # 来源只显示短名字，括号里的说明不显示，免得把这行挤掉
        self.meta.setText("{} · {}　双击卡片看原文 →".format(src, it.get("time", "")))
        self.meta.show()
        self.reason.setText(reason_line(it))
        self.reason.setVisible(bool(self.reason.text()))
        self.prev_btn.setVisible(n > 1)
        self.next_btn.setVisible(n > 1)
        self.prev_btn.setEnabled(self.idx > 0)
        self.next_btn.setEnabled(self.idx < n - 1)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pop(int(self.pet.cfg.get("bubble_seconds", 40)) * 1000)

    def step(self, d):
        if self.items:
            self.idx = max(0, min(len(self.items) - 1, self.idx + d))
            self.render()

    def fit(self):
        """按文字实际换行后的高度，重新算卡片高度，保证字全部显示。"""
        inner = self.card.layout()
        self.ensurePolished()
        for w in self.card.findChildren(QWidget):     # 先让样式表里的字号生效，否则按默认小字算，标题折行后会算矮
            w.ensurePolished()
        m = inner.contentsMargins()
        text_w = self.width() - m.left() - m.right()
        h = m.top() + m.bottom()
        shown = 0
        for i in range(inner.count()):
            item = inner.itemAt(i)
            w = item.widget()
            if w is not None:
                if w.isHidden():
                    continue
                if isinstance(w, QLabel) and w.wordWrap():
                    h += w.heightForWidth(text_w)
                else:
                    h += w.sizeHint().height()
            else:  # 子布局（顶部一行 / 按钮行）：里面的东西全隐藏了就不算高度
                sub = item.layout()
                kids = [sub.itemAt(j).widget() for j in range(sub.count())]
                vis = [k for k in kids if k is not None and not k.isHidden()]
                if not vis:
                    continue
                h += max(k.sizeHint().height() for k in vis)
            shown += 1
        h += inner.spacing() * max(shown - 1, 0)
        inner.invalidate()
        qt_h = self.layout().totalHeightForWidth(self.width())   # 再用 Qt 自己的排版复核一遍，取大的
        self.setFixedHeight(max(h + 8, qt_h + 4))

    def refit(self):
        """显示出来以后，按每行字实际拿到的宽度再量一遍：哪段字放不下，就把卡片撑高（最多撑 4 次）。"""
        for _ in range(4):
            self.card.layout().activate()
            short = 0
            for w in (self.title, self.summary, self.reason):
                if w.isVisible():
                    short += max(0, w.heightForWidth(w.width()) - w.height())
            if not short:
                break
            self.setFixedHeight(self.height() + short)
        self.reposition()

    def pop(self, ms):
        self.fit()
        self.reposition()
        self.show()
        self.refit()
        self.raise_()
        self.hide_timer.start(ms)

    def auto_hide(self):
        if self.underMouse():
            self.hide_timer.start(5000)
        else:
            self.hide()

    def reposition(self):
        p = self.pet
        scr = (p.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        x = p.x() - self.width() - 4
        if x < scr.left():
            x = p.x() + p.width() + 4
        y = p.y() + p.height() - self.height() - 10
        y = max(scr.top(), min(y, scr.bottom() - self.height()))
        self.move(x, y)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.items:
            webbrowser.open(self.items[self.idx]["link"])

    def contextMenuEvent(self, e):
        if not self.items:
            return
        m = QMenu(self)
        ex = QAction("深入浅出", self)
        ex.triggered.connect(lambda: self.pet.explain(dict(self.items[self.idx])))
        m.addAction(ex)
        o = QAction("打开原文", self)
        o.triggered.connect(lambda: webbrowser.open(self.items[self.idx]["link"]))
        m.addAction(o)
        self.hide_timer.stop()
        m.exec(e.globalPos())
        self.hide_timer.start(15000)

    def flash_header(self, text, keep=False, hold=3000):
        """在卡片左上角临时显示一句提示，过几秒后恢复。"""
        self.header.setText(text)
        if not keep and self.items:
            idx_items = (self.idx, len(self.items))

            def back():
                if self.items and (self.idx, len(self.items)) == idx_items:
                    self.header.setText("📰 {}  {}/{}".format(self.header_text, self.idx + 1, len(self.items)))
            QTimer.singleShot(hold, back)


# ------------------------------------------------------------------ 桌宠本体
class Pet(QWidget):
    W, H = 110, 120

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.resize(self.W, self.H)
        scr = QGuiApplication.primaryScreen().availableGeometry()
        self.move(scr.right() - self.W - 40, scr.bottom() - self.H - 40)

        self.phase = 0.0
        self.blink = 0
        self.fetching = False       # 正在播「掏报纸」动画
        self.loading = False        # 正在下载云端新闻
        self.last_fetch = 0.0
        self.last_ok = time.time()  # 上次成功拿到新闻的时间
        self.queue = []
        self.flash_until = 0
        self.flash_color = QColor("#5aa9ff")
        self.last_msg = ""
        self.news, self.updated, self.cloud_usage, self.report = cached_news()
        core.EXTRA_SPENT_TODAY = lambda: cloud_today(self.cloud_usage)   # 每日上限管云端 + 桌面合计
        self.budget_warned = ""
        self.shown = load_json(SHOWN_FILE, None)
        self.first_sync = self.shown is None        # 第一次用新版：第一次拿到的新闻都算看过，免得一下弹一大堆
        self.shown = self.shown or []
        self.press_pos = None
        self.moved = False

        self.bubble = Bubble(self)
        self.fetcher = Fetcher(cfg)
        self.fetcher.done.connect(self.on_fetched)
        self.waker = Waker()
        self.waker.done.connect(self.on_woke)
        self.last_wake = 0.0
        self.wake_warned = False
        self.explaining = None      # 正在讲解的新闻标题
        self.readers = []
        self.explainer = Explainer(cfg)
        self.explainer.done.connect(self.on_explained)
        self.explain_step = ""
        self.explainer.progress.connect(self.on_explain_progress)
        self.bus = StatusBus()
        self.bus.busy.connect(self.on_busy)
        self.bus.step.connect(self.on_explain_progress)
        self.bus.done.connect(self.on_busy_done)

        self.anim = QTimer(self)
        self.anim.timeout.connect(self.tick)
        self.anim.start(33)
        self.brain = QTimer(self)
        self.brain.timeout.connect(self.think)
        self.brain.start(30 * 1000)
        QTimer.singleShot(2500, self.fetch_now)
        self.update_tip()

    # ---------- 决策 ----------
    def think(self):
        cleanup(self.cfg)          # 每周一才会真正执行
        now = time.time()
        self.queue = [n for n in self.queue if now - n.get("added", now) < 24 * 3600]
        interval = float(self.cfg.get("check_every_minutes", 10)) * 60
        # 下载云端新闻不花钱，到点就悄悄看一眼
        if not self.loading and now - self.last_fetch >= interval:
            self.fetch_now()
        # 有攒着的新闻，且你在电脑前（刚动过鼠标键盘），就推给你
        if self.queue and not self.bubble.isVisible() and user_idle_seconds() < 60:
            self.push_queue()
        self.check_budget()
        # 云端两天都没更新：这是大问题，每天提醒一次（不用你修，截图给 Claude）
        if (self.updated and now - self.updated > 48 * 3600 and getattr(self, "stale_warned", "") != today_str()
                and not self.bubble.isVisible() and user_idle_seconds() < 60):
            self.stale_warned = today_str()
            self.tell("云端已经 {} 天没更新新闻了（上次：{}）。不用你修，把这张卡片截图发给 Claude 就行。".format(
                int((now - self.updated) // 86400), datetime.fromtimestamp(self.updated).strftime("%m-%d %H:%M")))
        # 有新的信息源周报，等你在电脑前、没有别的卡片时弹一次
        r = self.report
        if (r and r.get("id") and not self.queue and not self.bubble.isVisible() and user_idle_seconds() < 60
                and self.report_seen() != r["id"]):
            self.show_report()

    def cloud_alert(self):
        """云端碰到要你处理的事（DeepSeek 没钱了、快没钱了），一天提醒一次；问题没了就不再说。"""
        a = (load_json(NEWS_CACHE, {}) or {}).get("alert")
        if not a:
            return
        tag = "{}|{}".format(a.get("kind"), today_str())
        try:
            if ALERT_SEEN.read_text(encoding="utf-8").strip() == tag:
                return
        except Exception:
            pass
        ALERT_SEEN.write_text(tag, encoding="utf-8")
        log("云端提醒：" + a.get("text", ""))
        self.bubble.show_message(a.get("text", ""), header="⚠️ 要你处理一下", ms=60000)

    def follow_cloud_model(self):
        """云端换上了更好的模型，桌面（深入浅出）也跟着用，并告诉你一声。"""
        m = (load_json(NEWS_CACHE, {}) or {}).get("model")
        if not m:
            return
        self.cfg["model"] = m
        try:
            old = MODEL_SEEN.read_text(encoding="utf-8").strip()
        except Exception:
            old = ""
        if old != m:
            MODEL_SEEN.write_text(m, encoding="utf-8")
            if old:
                log("模型换了：{} → {}".format(old, m))
                self.bubble.show_message("火柴人换上了更好的模型：{}（原来是 {}）。挑新闻和深入浅出都用它，不用你做什么。"
                                         .format(m, old), header="🧠 换模型了", ms=20000)

    def report_seen(self):
        try:
            return REPORT_SEEN.read_text(encoding="utf-8").strip()
        except Exception:
            return ""

    def show_report(self):
        r = self.report
        if not r:
            self.bubble.show_message("还没有周报。每周一早上云端会体检信息源、找新源，然后在这里给你一份周报。")
            return
        cost, top = core.week_cost_local()
        lines = core.report_lines(r, desk_cost=cost, desk_top=top)
        self.bubble.show_message("\n".join(lines), header="🧬 信息源周报 · {}".format(r.get("period", "")),
                                 small=True, ms=45000)
        try:
            REPORT_SEEN.write_text(r.get("id", ""), encoding="utf-8")
        except Exception:
            pass

    def check_budget(self):
        """今天花到上限的 80% 时提醒一次（云端 + 桌面合计）。"""
        cap = core.budget_cap(self.cfg)
        spent = core.spent_today()
        if cap > 0 and spent >= cap * 0.8 and self.budget_warned != today_str() and not self.bubble.isVisible():
            self.budget_warned = today_str()
            self.bubble.show_message("今天已经花了 ¥{:.2f}，每日上限是 ¥{:.2f}。到了上限，深入浅出就停到明天。"
                                     "右键「用量明细」能看钱花在哪了。".format(spent, cap), header="🪙 提醒", ms=15000)

    FISH_MIN = 2.2      # 掏报纸动画至少播多久（秒），太短看起来像抽搐

    def start_fish(self):
        if not self.fetching:
            self.fetching = True
            self.flash_until = 0
            self.fish_since = time.time()           # 动画：从黑洞里掏报纸

    def fetch_now(self):
        if self.loading:
            return
        self.loading = True                         # 悄悄下载；拿到新新闻才演「掏报纸」
        self.fetcher.start()

    def on_fetched(self, news, updated, usage, report, err):
        self.loading = False
        self.last_fetch = time.time()
        new = []
        if news is not None:
            self.last_ok = time.time()
            self.news, self.updated, self.cloud_usage = news, updated, usage
            self.report = report or self.report
            self.follow_cloud_model()
            self.cloud_alert()
            self.maybe_wake()
            if self.first_sync:
                self.first_sync = False
                self.mark_shown(news)
            shown = set(self.shown) | {n["link"] for n in self.queue}   # 已在「待看」里的不算新的，免得反复掏同一份报纸
            new = [n for n in news if n["link"] not in shown
                   and time.time() - n.get("added", 0) < 24 * 3600]
            new.sort(key=lambda n: (not n.get("for_you"), -n.get("added", 0)))
            self.last_msg = ""
            if new:
                self.start_fish()
                log("云端有 {} 条新新闻".format(len(new)))
        else:
            self.last_msg = "拿不到云端新闻：" + err
        if self.fetching:
            wait = self.FISH_MIN - (time.time() - self.fish_since)
            QTimer.singleShot(int(max(0.0, wait) * 1000), lambda: self.finish_fetch(new, err))
        else:
            self.finish_fetch(new, err)

    def finish_fetch(self, new, err):
        if self.fetching:
            self.fetching = False
            self.fish_end = time.time()             # 动画：把报纸摔飞
        if new:
            links = {n["link"] for n in self.queue}
            self.queue = [n for n in new if n["link"] not in links] + self.queue
            self.queue.sort(key=lambda n: not n.get("for_you"))      # 稳定排序：你盯的公司的动向挪到最前，其余顺序不变
            if user_idle_seconds() < 60:
                self.push_queue()
        self.update_tip()

    def maybe_wake(self):
        """GitHub 的定时经常偷懒（说好半小时一次，实际一天两三次）。云端超过 1 小时没更新，就叫醒它。"""
        token = load_gh_token()
        now = time.time()
        if token and self.updated and now - self.updated > WAKE_AFTER and now - self.last_wake > WAKE_EVERY:
            self.last_wake = now
            log("云端 {} 分钟没更新了，叫醒它".format(int((now - self.updated) // 60)))
            self.waker.start(self.cfg, token)

    def on_woke(self, ok, msg, test):
        log("叫醒云端：" + msg)
        if test:
            self.tell("✅ 钥匙好用！已经叫醒云端，几分钟后就有新新闻。以后你开着电脑时，新闻最多晚一个小时左右。"
                      if ok else "钥匙没设置成功：{}。截图给 Claude 就行".format(msg))
        elif ok:
            self.wake_warned = False
        elif not self.wake_warned and ("钥匙" in msg):     # 钥匙失效这种你能处理的事，才告诉你一次
            self.wake_warned = True
            self.tell("叫不醒云端了：{}。截图给 Claude，我带你重新弄一把".format(msg))

    def mark_shown(self, items):
        shown = set(self.shown)
        self.shown += [n["link"] for n in items if n["link"] not in shown]
        self.shown = self.shown[-1000:]
        save_json(SHOWN_FILE, self.shown)

    def push_queue(self):
        items, self.queue = self.queue, []
        self.mark_shown(items)
        self.bubble.show_items(items, "新的 AI 新闻")
        self.bubble.watch_outside(auto=True)
        self.update_tip()

    def update_tip(self):
        if self.queue:
            self.setToolTip("有 {} 条新闻，点我看".format(len(self.queue)))
        else:
            tip = "点我看最近的新闻，右键有更多选项"
            if self.updated:
                tip = "云端上次更新：{}\n{}".format(datetime.fromtimestamp(self.updated).strftime("%m-%d %H:%M"), tip)
            if getattr(self, "explaining", None):
                tip = "正在深入浅出：{}\n当前：{}\n{}".format(self.explaining, getattr(self, "explain_step", ""), tip)
            if self.last_msg:
                tip = "{}\n{}".format(self.last_msg, tip)
            self.setToolTip(tip)

    # ---------- 交互 ----------
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.press_pos = e.globalPosition().toPoint() - self.pos()
            self.moved = False

    def mouseMoveEvent(self, e):
        if self.press_pos is not None and e.buttons() & Qt.MouseButton.LeftButton:
            new = e.globalPosition().toPoint() - self.press_pos
            if (new - self.pos()).manhattanLength() > 3:
                self.moved = True
            self.move(new)
            if self.bubble.isVisible():
                self.bubble.reposition()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            if not self.moved:
                self.on_click()
            self.press_pos = None

    def on_click(self):
        if self.bubble.isVisible():
            self.bubble.hide()
        else:
            if self.queue:
                self.push_queue()
            else:
                self.show_recent()
            self.bubble.watch_outside()          # 你自己点开的：点了别处就收起

    def show_recent(self):
        items = pick_display(self.news, max(1, min(int(self.cfg.get("history_days", 3)), 3)))
        if items:
            self.mark_shown(items)
            items = items[:30]
            try:
                last = READ_POS.read_text(encoding="utf-8").strip()
            except Exception:
                last = ""
            links = [n["link"] for n in items]
            start = links.index(last) if last in links else 0
            if start == len(items) - 1:          # 上次已经翻到最后一条：这次从头看
                start = 0
            self.bubble.show_items(items, "最近的新闻", start=start)
        else:
            self.bubble.show_message("还没拿到新闻～可能云端还没跑过，或者网络有问题。鼠标停在我身上能看到原因。")

    def contextMenuEvent(self, e):
        m = QMenu(self)
        arp = QAction("信息源周报", self)
        arp.triggered.connect(self.show_report)
        au = QAction("用量明细", self)
        au.triggered.connect(self.show_usage)
        a4 = QAction("设置 DeepSeek API Key", self)
        a4.triggered.connect(self.ask_key)
        ag = QAction("设置云端钥匙", self)
        ag.triggered.connect(self.ask_gh_token)
        ae = QAction("打开「深入浅出」文件夹", self)
        ae.triggered.connect(lambda: (EXPLAIN_DIR.mkdir(exist_ok=True), subprocess.Popen(["open", str(EXPLAIN_DIR)])))
        a5 = QAction("打开配置文件夹", self)
        a5.triggered.connect(lambda: subprocess.Popen(["open", str(APP_DIR)]))
        ar = QAction("重启火柴人", self)
        ar.triggered.connect(self.restart)
        a6 = QAction("退出", self)
        a6.triggered.connect(QApplication.quit)
        for a in (au, arp, a4, ag, ae, a5):
            m.addAction(a)
        m.addSeparator()
        m.addAction(ar)
        m.addAction(a6)
        m.exec(self.menu_pos(m))

    def menu_pos(self, m):
        """右键菜单固定在小人头顶上方（上面放不下就放到脚底下），左右和小人居中对齐，不挡住他。"""
        scr = (self.screen() or QGuiApplication.primaryScreen()).availableGeometry()
        size = m.sizeHint()
        g = self.frameGeometry()
        x = g.center().x() - size.width() // 2
        x = max(scr.left(), min(x, scr.right() - size.width()))
        y = g.top() - size.height() - 2                 # 头顶上方
        if y < scr.top():
            y = g.bottom() + 2                          # 上面放不下：脚底下
        return QPoint(x, y)

    def explain(self, item):
        if self.explaining:
            self.bubble.flash_header("⏳ 还在讲上一条，稍等一下")
            return
        cached = explain_cache_path(item).exists()
        self.explaining = item["title"]
        self.bubble.flash_header("📖 打开讲解…" if cached else "📖 正在读原文、写讲解（约 1 分钟）…")
        self.update_tip()
        self.explainer.start(item)

    def on_busy(self, label):
        self.explaining = label
        self.explain_step = ""
        self.flash_until = 0
        self.update_tip()

    def on_busy_done(self, ok, msg):
        self.explaining = None
        self.explain_step = ""
        if ok:                                   # 成功：绿灯呼吸几秒；失败会用一句话告诉你，不亮灯
            self.flash_color = QColor("#4cd17a")
            self.flash_until = time.time() + 8
        self.last_msg = msg
        self.update_tip()

    def tell(self, text):
        """用一句大白话告诉你发生了什么（只在你正在等结果的时候用）。"""
        self.bubble.show_message(text, ms=15000)

    def on_explain_progress(self, step):
        self.explain_step = step
        self.update_tip()

    def on_explained(self, item, text, err):
        self.explaining = None
        self.update_tip()
        if err:
            self.last_msg = "深入浅出失败：" + err
            self.update_tip()
            self.tell("深入浅出没写成：" + friendly(err))
            return
        alive = []
        for r in self.readers:                 # 关掉的窗口已经被销毁了，跳过它们
            try:
                if r.isVisible():
                    alive.append(r)
            except RuntimeError:
                pass
        self.last_msg = "深入浅出：" + item.get("_usage", "")
        self.update_tip()
        w = ReaderWindow(item, text)
        self.readers = alive + [w]
        w.show()
        w.raise_()
        w.activateWindow()

    def restart(self):
        """启动一个新的自己，然后退出当前这个（用来加载改过的代码）。"""
        try:
            log_path = APP_DIR / "运行日志.txt"
            out = open(log_path, "a", encoding="utf-8")
            out.write("==== {} 右键重启 ====\n".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            out.flush()
            py = APP_DIR / ".venv" / "bin" / "python"      # 文件夹改过名也能找到
            subprocess.Popen([str(py) if py.exists() else sys.executable, str(APP_DIR / "pet.py")], cwd=str(APP_DIR),
                             stdout=out, stderr=out, start_new_session=True)
        except Exception as ex:
            self.bubble.show_message("重启失败：{}".format(ex))
            return
        QApplication.quit()

    def show_usage(self):
        w = getattr(self, "usage_win", None)
        try:
            if w is not None and w.isVisible():
                w.close()
        except RuntimeError:
            pass
        self.usage_win = UsageWindow(self)
        self.usage_win.show()
        self.usage_win.raise_()
        self.usage_win.activateWindow()

    def ask_key(self):
        key, ok = QInputDialog.getText(
            None, "设置 DeepSeek API Key",
            "粘贴你的 DeepSeek API Key（sk- 开头）\n只保存在你这台电脑上：",
            QLineEdit.EchoMode.Password)
        if ok and key.strip():
            save_api_key(key)
            self.bubble.show_message("Key 存好了！以后深入浅出就能用了")

    def ask_gh_token(self):
        token, ok = QInputDialog.getText(
            None, "设置云端钥匙",
            "粘贴 GitHub 钥匙（github_pat_ 开头，只能运行这个仓库的 Actions）\n"
            "火柴人发现云端超过 1 小时没更新，就用它叫醒云端。只保存在你这台电脑上：",
            QLineEdit.EchoMode.Password)
        if ok and token.strip():
            save_gh_token(token)
            self.bubble.show_message("钥匙存好了，正在试着叫醒云端…")
            self.last_wake = time.time()
            self.waker.start(self.cfg, token.strip(), test=True)

    # ---------- 画画 ----------
    def tick(self):
        busy = bool(self.explaining) and not self.fetching
        if busy and not getattr(self, "_was_teach", False):
            self.teach_since = time.time()            # 开始：掏黑板
        elif not busy and getattr(self, "_was_teach", False):
            self.teach_end = time.time()              # 结束：收黑板
        self._was_teach = busy
        self.phase += 0.06
        if self.blink > 0:
            self.blink -= 1
        elif random.random() < 0.008:
            self.blink = 5
        self.update()

    CATCH_LEN = 1.2      # 抓完后摔报纸的动画时长（秒）

    def draw_fetch(self, p, t, ground, mode, ink):
        """抓新闻：小黑洞 → 手伸进去掏出一份报纸 → 拿着看 → 抓完了把报纸摔飞 → 回到平时。返回头的位置。"""
        W = self.W
        now = time.time()
        pen = QPen(ink, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)

        def limb(origin, length, angle_deg):
            a = math.radians(angle_deg)
            return QPointF(origin.x() + length * math.sin(a), origin.y() + length * math.cos(a))

        def ease(x):
            x = max(0.0, min(1.0, x))
            return 1 - (1 - x) ** 2

        def lerp(a, b, f):
            return QPointF(a.x() + (b.x() - a.x()) * f, a.y() + (b.y() - a.y()) * f)

        # ---- 阶段 ----
        if mode == "fish":
            el = now - getattr(self, "fish_since", now)
            if el < 0.3:
                stage, k = "open", el / 0.3
            elif el < 0.6:
                stage, k = "reach", (el - 0.3) / 0.3
            elif el < 0.95:
                stage, k = "pull", (el - 0.6) / 0.35
            else:
                stage, k = "read", 1.0
            w = ease(el / 0.3)
        else:
            c = min(1.0, (now - self.fish_end) / self.CATCH_LEN)
            stage, k = "slam", c
            w = 1 - ease((c - 0.45) / 0.5) if c > 0.45 else 1.0

        # ---- 就是桌面上那个小人：同一个位置、同样的起伏和站姿 ----
        cx = W / 2
        bob = math.sin(t) * 1.5
        hip = QPointF(cx, ground - 34 + bob)
        neck = QPointF(cx, hip.y() - 30)
        head_c = QPointF(cx, neck.y() - 14)
        shoulder = QPointF(cx, neck.y() + 5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 35))
        sw_ = 34 + bob
        p.drawEllipse(QRectF(cx - sw_ / 2, ground - 3, sw_, 7))
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        swing = 12 + math.sin(t) * 2
        for sgn in (1, -1):
            knee = limb(hip, 17, swing * sgn)
            p.drawLine(hip, knee)
            p.drawLine(knee, limb(knee, 17, swing * sgn))
        p.drawLine(neck, hip)
        sway = math.sin(t) * 6
        idle_arms = []
        for up_, lo_ in ((25 + sway, 15 + sway), (-25 - sway, -15 - sway)):
            e_ = limb(shoulder, 14, up_)
            idle_arms.append((shoulder, e_, limb(e_, 14, lo_)))

        # ---- 小黑洞（右边，手的高度） ----
        hole = QRectF(shoulder.x() + 23, shoulder.y() - 9, 15, 24)
        hole_open = mode == "fish" and not (stage == "read")
        if mode == "fish":
            el = now - getattr(self, "fish_since", now)
            h_ripple, h_frame, h_fade = min(1.0, el / 0.2), ease((el - 0.05) / 0.25), 1 - ease((el - 0.78) / 0.17)

        def outside(r):
            pth = QPainterPath()
            pth.setFillRule(Qt.FillRule.OddEvenFill)
            pth.addRect(QRectF(-50, -50, W + 100, self.H + 100))
            pth.addEllipse(r)
            return pth

        # ---- 右手 ----
        a0 = idle_arms[0][2]
        reach = QPointF(hole.center().x() + 3, hole.center().y())
        read = QPointF(shoulder.x() + 11, shoulder.y() + 8 + math.sin(t * 1.3) * 0.8)   # 拿着报纸在身前看
        paper_off = QPointF(-9, -3)                                   # 报纸中心相对手的位置
        released, paper = False, None
        if stage == "open":
            hand = a0
        elif stage == "reach":
            hand = lerp(a0, reach, ease(k))
        elif stage == "pull":
            hand = lerp(reach, read, ease(k))
        elif stage == "read":
            hand = read
        else:   # slam：往右上一抬 → 往左狠狠一甩，报纸飞出去
            wind = QPointF(read.x() + 7, read.y() - 2)
            throw_end = QPointF(shoulder.x() - 15, shoulder.y() + 3)
            if k < 0.18:
                hand = lerp(read, wind, ease(k / 0.18))
            else:
                hand = lerp(wind, throw_end, ease((k - 0.18) / 0.14))
            released = k >= 0.27

        # ---- 两只手臂：动作姿势和平时的姿势按 w 混合 ----
        mid = lerp(shoulder, hand, 0.5)
        elbow = QPointF(mid.x() + 3, mid.y() + 6)
        arms = [(shoulder, elbow, hand), idle_arms[1]]
        in_hole = stage in ("reach", "pull") and hole_open
        for i, (s_, e_, h_) in enumerate(arms):
            s0, e0, h0 = idle_arms[i]
            a_, b_, c_ = lerp(s0, s_, w), lerp(e0, e_, w), lerp(h0, h_, w)
            p.save()
            if i == 0 and in_hole:
                p.setClipPath(outside(hole))                          # 伸进黑洞的部分看不见
            p.drawLine(a_, b_)
            p.drawLine(b_, c_)
            p.restore()
            if i == 0:
                hand = c_

        # ---- 报纸 ----
        if stage in ("pull", "read") or (stage == "slam" and not released):
            paper, rot, sc = QPointF(hand.x() + paper_off.x(), hand.y() + paper_off.y()), 0.0, 1.0
            if stage == "pull":
                sc = 0.6 + 0.4 * ease(k)
        elif stage == "slam":
            f = (k - 0.27) / 0.4                                    # 摔出去之后飞走
            start = QPointF(shoulder.x() - 15 + paper_off.x(), shoulder.y() + 3 + paper_off.y())
            paper = QPointF(start.x() - 150 * f, start.y() - 18 * math.sin(min(1.0, f) * math.pi) + 10 * f)
            rot, sc = -600 * f, 1.0
            if f > 1:
                paper = None
        if paper is not None:
            p.save()
            if stage == "pull" and hole_open:
                p.setClipPath(outside(hole))                          # 从黑洞里被拽出来
            p.translate(paper)
            p.rotate(rot + (math.sin(t * 1.7) * 2 if stage == "read" else 0))
            p.scale(1.55 * sc, 1.55 * sc)
            p.setPen(QPen(QColor("#9ca3af"), 0.7))
            p.setBrush(QColor("#fafaf7"))
            p.drawRect(QRectF(-7, -5, 14, 10))
            p.setPen(QPen(QColor("#6b7280"), 0.8))
            p.drawLine(QPointF(-5, -2.6), QPointF(1, -2.6))
            for yy in (0, 2.4):
                p.drawLine(QPointF(-5, yy), QPointF(5, yy))
            p.restore()

        # ---- 黑洞画在手和报纸上面，盖住被吞掉的边缘 ----
        if hole_open and h_fade > 0:
            self.draw_door(p, hole, ink, ripple=h_ripple, frame=h_frame, fade=h_fade, wobble=stage == "reach")

        # ---- 头和脸：看黑洞 / 看报纸 ----
        p.setPen(pen)
        p.setBrush(QColor("white"))
        p.drawEllipse(head_c, 12, 12)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ink)
        if stage in ("open", "reach", "pull"):
            look, lookdown = 2.5 * w, 0.0
        elif stage == "read":
            look, lookdown = 1.0, 1.5
        else:
            look, lookdown = -2.0 * w * (1 if k < 0.6 else 0), 0.0
        for ex in (head_c.x() - 4.5 + look, head_c.x() + 4.5 + look):
            if self.blink:
                p.drawRect(QRectF(ex - 2.5, head_c.y() - 1.5 + lookdown, 5, 1.6))
            else:
                p.drawEllipse(QPointF(ex, head_c.y() - 1.5 + lookdown), 1.8, 2.4)
        p.setPen(QPen(ink, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(QRectF(head_c.x() - 4 + look, head_c.y() + 1 + lookdown * 0.5, 8, 6), 200 * 16, 140 * 16)
        return head_c

    def draw_door(self, p, r, ink, ripple, frame, fade, wobble=False):
        """虚空黑洞：空气先泛起透明波纹，然后撕开一个等人高的大黑洞，里面缓缓打旋；用完收拢消失。"""
        if fade <= 0:
            return
        from PyQt6.QtGui import QRadialGradient
        p.save()
        c = r.center()
        now = time.time()
        # 透明波纹（像空气被搅动）
        if ripple < 1 or wobble:
            for j in range(3):
                ph = ((ripple if not wobble else (now * 2.5) % 1) + j / 3) % 1
                a = int(110 * (1 - ph) * fade)
                p.setPen(QPen(QColor(110, 130, 160, a), 1.2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(c, r.width() / 2 * (0.3 + 0.9 * ph), r.height() / 2 * (0.3 + 0.8 * ph))
        # 黑洞：先竖着撕开一道缝，再张开；结束时收拢成一个点
        if frame > 0:
            hh = r.height() / 2 * min(1.0, frame * 1.6) * (0.25 + 0.75 * fade)
            ww = r.width() / 2 * frame * fade
            if ww > 0.3 and hh > 0.3:
                g = QRadialGradient(c, 1.0)
                g.setCoordinateMode(QRadialGradient.CoordinateMode.ObjectBoundingMode)
                g.setCenter(0.5, 0.5)
                g.setFocalPoint(0.5, 0.5)
                g.setRadius(0.5)
                g.setColorAt(0.0, QColor(0, 0, 0, 255))
                g.setColorAt(0.62, QColor(8, 8, 14, 250))
                g.setColorAt(0.85, QColor(40, 30, 60, 170))
                g.setColorAt(1.0, QColor(90, 80, 120, 0))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(g)
                p.drawEllipse(c, ww * 1.15, hh * 1.08)
                # 里面缓缓打旋的暗纹
                p.setBrush(Qt.BrushStyle.NoBrush)
                for j in range(3):
                    sc = 0.35 + 0.22 * j
                    p.setPen(QPen(QColor(120, 110, 160, int(70 * fade)), 1))
                    start = int(((now * (60 + 25 * j)) + j * 120) % 360 * 16)
                    p.drawArc(QRectF(c.x() - ww * sc, c.y() - hh * sc, 2 * ww * sc, 2 * hh * sc), start, 110 * 16)
        p.restore()

    def draw_bang(self, p, c, k):
        """踢中时的黄色爆炸星 + 「砰」。"""
        p.save()
        r = 6 + 9 * k
        pts = []
        for i in range(16):
            rr = r if i % 2 == 0 else r * 0.5
            ang = i * math.pi / 8
            pts.append(QPointF(c.x() + math.cos(ang) * rr, c.y() + math.sin(ang) * rr))
        p.setOpacity(max(0.0, 1 - k * 0.8))
        p.setPen(QPen(QColor("#f59e0b"), 1.5))
        p.setBrush(QColor("#fde047"))
        p.drawPolygon(QPolygonF(pts))
        f = QFont()
        f.setBold(True)
        f.setPixelSize(int(7 + 4 * k))
        p.setFont(f)
        p.setPen(QColor("#b45309"))
        p.drawText(QRectF(c.x() - 12, c.y() - 7, 24, 14), Qt.AlignmentFlag.AlignCenter, "砰")
        p.restore()

    def draw_blackboard(self, p, t, ground, k=1.0, write=True, full=False, fly=0.0):
        """小黑板：木框 + 墨绿板面 + 支架，粉笔字一笔一笔出现，写满了擦掉重来。
        k：0→1 表示从虚空里被拉出来的进度（会缩放、移动、淡入）；write：要不要写字；full：直接显示写满的样子。"""
        board = QRectF(5, ground - 76, 46, 34)
        p.save()
        # 左边窗口外就是虚空：黑板整块从那里被拽出来 / 被踹回去，大小不变
        if k < 1.0:
            p.translate(-(1 - k) * 62, 0)
        if fly > 0:
            f = 1 - (1 - fly) ** 2                       # 被踹：一开始最快
            p.translate(-f * 62, 0)
        # 支架
        p.setPen(QPen(QColor("#8b5a2b"), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(board.left() + 8, board.bottom()), QPointF(board.left() + 3, ground))
        p.drawLine(QPointF(board.right() - 8, board.bottom()), QPointF(board.right() - 3, ground))
        # 木框 + 板面
        p.setPen(QPen(QColor("#8b5a2b"), 3))
        p.setBrush(QColor("#2f5d4a"))
        p.drawRoundedRect(board, 3, 3)
        # 粉笔字：按时间一笔一笔出现，约 8 秒写满一板
        strokes = [
            [(9, 7), (13, 4), (17, 8), (21, 4), (25, 8)],          # 波浪字
            [(28, 6), (36, 6)],
            [(9, 14), (19, 14)], [(22, 14), (34, 14)],              # 两行"字"
            [(9, 20), (15, 20)], [(18, 20), (30, 20)],
            [(9, 28), (14, 24), (19, 26), (24, 21), (29, 23)],     # 小折线图
            [(31, 22), (34, 21), (33, 24)],                          # 箭头
            [(36, 14), (38, 11), (40, 14), (38, 17), (36, 14)],    # 小圈
        ]
        cycle = 9.0
        if full:
            prog = len(strokes)
        elif not write:
            prog = 0
        else:
            tt = max(0.0, time.time() - getattr(self, "teach_since", 0) - 1.3) * 1.8   # 掏出黑板后才开始写
            prog = tt % cycle / (cycle - 1.0) * len(strokes)      # 最后一秒写满停一下
        p.setPen(QPen(QColor(255, 255, 240, 220), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        for i, st in enumerate(strokes):
            if i >= prog:
                break
            frac = min(1.0, prog - i)
            pts = [QPointF(board.left() + x, board.top() + y) for x, y in st]
            n = max(1, int((len(pts) - 1) * frac + 0.999))
            for a, b in zip(pts[:n], pts[1:n + 1]):
                p.drawLine(a, b)
        # 粉笔槽
        p.setPen(QPen(QColor("#8b5a2b"), 2))
        p.drawLine(QPointF(board.left() + 2, board.bottom() + 2), QPointF(board.right() - 2, board.bottom() + 2))
        p.restore()

    def paintEvent(self, _):
        """画一个小火柴人。待命：轻轻晃；抓新闻：原地小跑；有新闻：举手挥舞；深入浅出：在小黑板上写写画画。"""
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = QColor("#1f2430")
        t = self.phase
        cx, ground = self.W / 2, self.H - 12

        if self.fetching:
            mode, speed = "fish", 1.0
        elif self.explaining:
            el = time.time() - getattr(self, "teach_since", 0)
            if el < 1.3:                       # 从虚空里掏黑板
                mode, speed = "pull", 1.0
                kk = el / 1.3
                kb = max(0.0, min(1.0, (kk - 0.15) / 0.85))
                kb = 1 - (1 - kb) ** 3          # 缓出：先快后慢
                cx = self.W * (0.5 + 0.19 * min(1.0, kk / 0.3))   # 先往右让一步
            else:
                mode, speed = "teach", 1.0
                cx = self.W * 0.69          # 人往右站，左边放小黑板
        elif time.time() - getattr(self, "teach_end", 0) < 1.1:   # 写完：一脚把黑板踹飞
            mode, speed = "stow", 1.0
            a = (time.time() - self.teach_end) / 1.1        # 0→1
            # 腿：0~0.3 往后蓄力，0.3~0.42 猛踢，0.42~0.6 停住，之后收回
            if a < 0.3:
                kick = 11 + 30 * (a / 0.3)
            elif a < 0.42:
                kick = 41 - 128 * ((a - 0.3) / 0.12)
            elif a < 0.6:
                kick = -87
            else:
                kick = -87 + 76 * ((a - 0.6) / 0.4)
            fly = min(1.0, max(0.0, (a - 0.38) / 0.35))     # 黑板被踢中后飞进虚空的进度
            back = max(0.0, (a - 0.6) / 0.4)
            cx = self.W * (0.69 - 0.19 * back)
        elif time.time() - getattr(self, "fish_end", 0) < self.CATCH_LEN:   # 抓完：把报纸摔飞
            mode, speed = "catch", 1.0
        elif self.queue:
            mode, speed = "wave", 2.2
        else:
            mode, speed = "idle", 1.0

        if mode in ("fish", "catch"):
            head_c = self.draw_fetch(p, t, ground, mode, ink)
        else:
            # 身体上下起伏
            if mode == "run":
                bob = -abs(math.sin(t * speed)) * 5
            elif mode == "wave":
                bob = -abs(math.sin(t * 1.6)) * 7   # 小跳
            else:
                bob = math.sin(t) * 1.5             # 讲解时也和平时一样轻轻起伏，不会像换了个人

            if mode == "teach":
                self.draw_blackboard(p, t, ground)
            elif mode == "pull":
                if kb > 0:
                    self.draw_blackboard(p, t, ground, k=kb, write=False)
            elif mode == "stow":
                if fly < 1.0:
                    self.draw_blackboard(p, t, ground, full=True, fly=fly)
                if 0.38 <= a < 0.55:                               # 踢中的一瞬间：砰！
                    self.draw_bang(p, QPointF(46, ground - 30), (a - 0.38) / 0.17)

            hip = QPointF(cx, ground - 34 + bob)
            neck = QPointF(cx, hip.y() - 30)
            head_c = QPointF(cx, neck.y() - 14)

            # 影子（跳起来时变小）
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 35))
            sw = 34 + bob
            p.drawEllipse(QRectF(cx - sw / 2, ground - 3, sw, 7))

            pen = QPen(ink, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)

            def limb(origin, length, angle_deg):
                a = math.radians(angle_deg)
                return QPointF(origin.x() + length * math.sin(a), origin.y() + length * math.cos(a))

            # 腿
            if mode == "run":
                swing = math.sin(t * speed) * 35
            elif mode == "wave":
                swing = 8
            else:
                swing = 12 + math.sin(t) * 2
            for sgn in (1, -1):
                ang = swing * sgn
                if mode == "stow" and sgn == -1:
                    ang = kick + (-swing + 11) * back           # 踢腿的那条腿，收回时回到平时站姿
                knee = limb(hip, 17, ang)
                foot = limb(knee, 17, ang - (abs(ang) * 0.6 if mode == "run" else 0))
                p.drawLine(hip, knee)
                p.drawLine(knee, foot)

            # 身体
            p.drawLine(neck, hip)

            # 手臂
            shoulder = QPointF(cx, neck.y() + 5)
            if mode == "run":
                a1 = math.sin(t * speed) * 50          # 两只手前后反着摆
                a2 = -a1
                arms = [(a1, a1 + 70), (a2, a2 + 70)]
            elif mode == "wave":
                wave = math.sin(t * 6) * 25
                arms = [(112 + wave * 0.2, 165 + wave), (-20, -10)]   # 右手高举挥动，左手放下
            elif mode == "pull":
                # 左手伸向旁边的虚空，把黑板拽出来
                arms = [(-100 + 15 * (1 - kb), -95 + 10 * math.sin(t * 8) * (1 - kb)), (35, -40)]
            elif mode == "stow":
                # 踢腿时两手张开保持平衡，收腿后慢慢放下
                spread = 1 - back
                arms = [(-25 - 70 * spread, -15 - 90 * spread), (25 + 80 * spread, 15 + 100 * spread)]
            elif mode == "teach":
                # 左手拿粉笔在黑板上写：小幅来回 + 上下移动；右手叉腰
                wx = math.sin(t * 7) * 9 + math.sin(t * 1.3) * 6
                wy = math.sin(t * 4.3) * 10
                arms = [(-112 + wy, -75 + wx), (35, -40)]
            else:
                arms = None
            sway = math.sin(t) * 6
            idle_r, idle_l = (25 + sway, 15 + sway), (-25 - sway, -15 - sway)
            if arms is None:
                arms = [idle_r, idle_l]
            else:
                # wb：动作的力度。掏黑板开始时从平时垂手的姿势慢慢抬起来；踹完收腿时慢慢放回平时的样子
                if mode == "pull":
                    wb = min(1.0, kk / 0.25)
                    wb = 1 - (1 - wb) ** 2
                elif mode == "stow":
                    wb = 1 - back
                    if a < 0.12:                       # 刚从写字切到踢：手先从写字的姿势张开
                        wx = math.sin(t * 7) * 9 + math.sin(t * 1.3) * 6
                        wy = math.sin(t * 4.3) * 10
                        f0 = a / 0.12
                        tw = [(-112 + wy, -75 + wx), (35, -40)]
                        arms = [(tw[i][0] + (arms[i][0] - tw[i][0]) * f0, tw[i][1] + (arms[i][1] - tw[i][1]) * f0)
                                for i in range(2)]
                else:
                    wb = 1.0
                mixed = []
                for upper, lower in arms:
                    bu, bl = idle_r if upper >= 0 else idle_l
                    mixed.append((bu + (upper - bu) * wb, bl + (lower - bl) * wb))
                arms = mixed
            for k, (upper, lower) in enumerate(arms):
                elbow = limb(shoulder, 14, upper)
                hand = limb(elbow, 14, lower)
                p.drawLine(shoulder, elbow)
                p.drawLine(elbow, hand)
                if mode == "teach" and k == 0:
                    # 手里的小粉笔
                    p.setPen(QPen(QColor("#fff7d6"), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(hand, QPointF(hand.x() - 4, hand.y() - 2))
                    p.setPen(pen)

            # 头
            p.setBrush(QColor("white"))
            p.drawEllipse(head_c, 12, 12)
            # 眼睛（会眨）
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ink)
            look = -2.5 if mode in ("teach", "pull", "stow") else 0      # 看向黑板
            if mode == "pull":
                look *= min(1.0, kk / 0.25)
            elif mode == "stow":
                look *= 1 - back
            for ex in (head_c.x() - 4.5 + look, head_c.x() + 4.5 + look):
                if self.blink:
                    p.drawRect(QRectF(ex - 2.5, head_c.y() - 1.5, 5, 1.6))
                else:
                    p.drawEllipse(QPointF(ex, head_c.y() - 1.5), 1.8, 2.4)
            # 嘴
            p.setPen(QPen(ink, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            if mode == "wave" or (mode == "pull" and kk > 0.15) or (mode == "stow" and 0.3 <= a < 0.7):
                p.setBrush(ink)
                p.drawEllipse(QPointF(head_c.x() + (look if mode == "pull" else 0), head_c.y() + 5), 2.2, 2.6)
            else:
                p.drawArc(QRectF(head_c.x() - 4, head_c.y() + 1, 8, 6), 200 * 16, 140 * 16)

        # 头顶的状态小灯
        p.setPen(Qt.PenStyle.NoPen)
        if self.fetching or self.explaining:
            glow = QColor(255, 190, 40, 150 + int(100 * abs(math.sin(t * 3))))
        elif self.queue:
            glow = QColor("#ff5a5f")
        elif time.time() < self.flash_until:
            glow = QColor(self.flash_color)
            glow.setAlpha(110 + int(145 * abs(math.sin(t * 2))))   # 呼吸
        else:
            glow = QColor("#4cd17a")
        p.setBrush(glow)
        p.drawEllipse(QPointF(head_c.x() - 16, head_c.y() - 14), 4.5, 4.5)

        # 有新闻：红色数字角标
        if self.queue:
            r = QRectF(head_c.x() + 11, max(head_c.y() - 22, 1), 22, 22)
            p.setBrush(QColor("#ff5a5f"))
            p.drawEllipse(r)
            p.setPen(QColor("white"))
            f = QFont()
            f.setBold(True)
            f.setPointSize(11)
            p.setFont(f)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, str(min(len(self.queue), 9)))
        p.end()


def hide_dock_icon():
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    except Exception:
        pass


def main():
    cfg = load_config()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    hide_dock_icon()
    migrate_old_explains()
    cleanup(cfg)
    pet = Pet(cfg)
    pet.show()
    if not get_api_key():
        QTimer.singleShot(800, pet.ask_key)
    log("火柴人启动了，数据保存在 {}".format(DATA_DIR))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
