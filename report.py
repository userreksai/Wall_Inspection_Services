"""每周检测报告：从 MySQL 读取每天的检测数据 -> 按天统计 -> 生成 PDF -> 邮件发送。

统计口径（每个工作表单独统计）：
  * 以“天”为单位。同一个域名一天内检测多次时，取当天**最后一次拿到结果**的检测；
    当天全部没拿到结果（超时等）才算“未取得结果”。
  * “之前已判定异常、本轮未复测”的域名（skip_known_bad）也会每轮记一行（source=carried），
    状态沿用表格里的结果，所以每天的被墙/被污染数量包含这些域名，反映当天真实的异常总数。
  * 被墙 = 状态“被墙”；疑似被墙单独统计；被墙+被污染 = 被墙或疑似被墙且被污染；
    异常域名 = 被墙 / 疑似被墙 / 被污染 任一；异常率 = 异常域名 / 当天检测域名。
  * 本周新增异常 = 本周出现异常、且统计区间开始前数据库里从未异常过的域名。
"""
from __future__ import annotations

import datetime as dt
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

log = logging.getLogger("report")

WEEKDAY_CN = "一二三四五六日"
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/System/Library/Fonts/STHeiti Medium.ttc",
]


# ======================= 统计 =======================
def status_of(r: Dict[str, Any]) -> str:
    if r.get("is_failed") and not r.get("is_abnormal"):
        return "未取得结果"
    words = []
    if r.get("is_walled"):
        words.append("被墙")
    if r.get("is_suspected"):
        words.append("疑似被墙")
    if r.get("is_polluted"):
        words.append("被污染")
    return "+".join(words) or "正常"


@dataclass
class DayStat:
    date: dt.date
    domains: int = 0        # 当天有记录的域名数
    checks: int = 0         # 当天实测次数（不含 carried）
    walled: int = 0
    suspected: int = 0
    polluted: int = 0
    both: int = 0           # 被墙或疑似被墙 且 被污染
    abnormal: int = 0
    failed: int = 0
    carried: int = 0        # 沿用上次异常结果、未复测的域名

    @property
    def rate(self) -> str:
        return f"{self.abnormal / self.domains * 100:.1f}%" if self.domains else "-"


@dataclass
class BadDomain:
    domain: str
    raw: str
    status: str
    first_bad: dt.date
    last_check: dt.datetime
    new: bool
    extras: str = ""


@dataclass
class SheetSummary:
    name: str
    days: List[DayStat]
    domains: int = 0
    checks: int = 0
    abnormal_domains: int = 0
    walled_domains: int = 0
    polluted_domains: int = 0
    new_abnormal: int = 0
    bad_list: List[BadDomain] = field(default_factory=list)
    walled_list: List[str] = field(default_factory=list)     # 本周出现过被墙/疑似被墙的域名，仅疑似的带“(疑似)”
    polluted_list: List[str] = field(default_factory=list)   # 本周出现过被污染的域名
    error: str = ""


def _extras_text(v: Any) -> str:
    import json
    if not v:
        return ""
    try:
        pairs = json.loads(v) if isinstance(v, str) else v
        return " | ".join(f"{a}: {b}" for a, b in pairs)
    except Exception:  # noqa: BLE001
        return str(v)


def summarize(name: str, rows: Sequence[Dict[str, Any]], before_bad: Set[str],
              start: dt.date, end: dt.date) -> SheetSummary:
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    by_day: Dict[dt.date, Dict[str, Dict[str, Any]]] = {d: {} for d in days}
    checks: Dict[dt.date, int] = {d: 0 for d in days}
    first_bad: Dict[str, dt.date] = {}
    latest: Dict[str, Dict[str, Any]] = {}
    for r in rows:  # 已按 check_time 升序
        d = r["check_date"]
        if isinstance(d, dt.datetime):
            d = d.date()
        if d not in by_day:
            continue
        dom = r["domain"]
        if r.get("source", "checked") == "checked":
            checks[d] += 1
        prev = by_day[d].get(dom)
        # 当天取最后一次拿到结果的记录；都没拿到才算失败
        if prev is None or not r.get("is_failed") or prev.get("is_failed"):
            by_day[d][dom] = r
        if r.get("is_abnormal") and dom not in first_bad:
            first_bad[dom] = d
        if not r.get("is_failed") or dom not in latest:
            latest[dom] = r

    stats: List[DayStat] = []
    for d in days:
        s = DayStat(d, checks=checks[d])
        for r in by_day[d].values():
            s.domains += 1
            w, sus, p = bool(r.get("is_walled")), bool(r.get("is_suspected")), bool(r.get("is_polluted"))
            s.walled += w
            s.suspected += sus
            s.polluted += p
            s.both += (w or sus) and p
            s.abnormal += bool(r.get("is_abnormal"))
            s.failed += bool(r.get("is_failed")) and not r.get("is_abnormal")
            s.carried += r.get("source") == "carried"
        stats.append(s)

    bad = []
    for dom, fd in first_bad.items():
        r = latest[dom]
        bad.append(BadDomain(dom, r.get("raw_value") or dom, status_of(r), fd, r["check_time"],
                             dom not in before_bad, _extras_text(r.get("extras"))))
    order = {"被墙+被污染": 0, "疑似被墙+被污染": 1, "被墙": 2, "疑似被墙": 3, "被污染": 4}
    bad.sort(key=lambda b: (not b.new, order.get(b.status, 9), b.domain))

    confirmed = {r["domain"] for r in rows if r.get("is_walled")}
    walled = confirmed | {r["domain"] for r in rows if r.get("is_suspected")}
    polluted = {r["domain"] for r in rows if r.get("is_polluted")}
    return SheetSummary(
        name=name, days=stats, domains=len({r["domain"] for r in rows}),
        checks=sum(checks.values()), abnormal_domains=len(first_bad),
        walled_domains=len(walled), polluted_domains=len(polluted),
        new_abnormal=sum(1 for b in bad if b.new), bad_list=bad,
        walled_list=[d if d in confirmed else f"{d}(疑似)" for d in sorted(walled)],
        polluted_list=sorted(polluted))


def period_for(today: dt.date, days: int = 7, start: Optional[dt.date] = None):
    """默认统计“今天之前的 days 天”（不含今天）。"""
    days = max(1, int(days))
    if start is None:
        start = today - dt.timedelta(days=days)
    return start, start + dt.timedelta(days=days - 1)


def text_summary(title: str, start: dt.date, end: dt.date, sums: List[SheetSummary]) -> str:
    """周报邮件正文：每个工作表一行汇总 + 本周被墙、被污染的域名；每天的明细只在 PDF 里。"""
    lines = [f"{title}", f"统计区间：{start:%Y-%m-%d} ~ {end:%Y-%m-%d}", ""]
    for s in sums:
        if s.error:
            lines.append(f"【{s.name}】读取数据失败：{s.error}")
            lines.append("")
            continue
        lines.append(f"【{s.name}】检测域名 {s.domains} 个，异常域名 {s.abnormal_domains} 个"
                     f"（被墙/疑似 {s.walled_domains}，被污染 {s.polluted_domains}，本周新增 {s.new_abnormal}）")
        lines.append(f"被墙 [{','.join(s.walled_list) or '空'}]")
        lines.append(f"污染 [{','.join(s.polluted_list) or '空'}]")
        lines.append("")
    return "\n".join(lines).rstrip()


# ======================= PDF =======================
def register_font(font_path: str = "") -> str:
    """注册中文字体，返回字体名。优先用配置的 TTF/TTC，其次系统常见字体，最后用 reportlab 内置 STSong-Light。"""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    paths = [font_path] if font_path else []
    paths += FONT_CANDIDATES
    for p in paths:
        if p and os.path.exists(p):
            try:
                if "CNFont" not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont("CNFont", p, subfontIndex=0) if p.lower().endswith(".ttc")
                                            else TTFont("CNFont", p))
                return "CNFont"
            except Exception as e:  # noqa: BLE001
                log.warning("字体 %s 加载失败：%s", p, e)
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    log.warning("未找到中文 TTF 字体，使用内置 STSong-Light（建议 apt install fonts-wqy-microhei）")
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return "STSong-Light"


def _chart(s: SheetSummary, font: str, width: float):
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.graphics.charts.legends import Legend
    from reportlab.graphics.shapes import Drawing, String
    from reportlab.lib import colors

    h = 190
    dr = Drawing(width, h)
    bc = VerticalBarChart()
    bc.x, bc.y, bc.width, bc.height = 36, 40, width - 150, h - 60
    series = [("被墙", [d.walled for d in s.days], colors.HexColor("#d9534f")),
              ("疑似被墙", [d.suspected for d in s.days], colors.HexColor("#f0ad4e")),
              ("被污染", [d.polluted for d in s.days], colors.HexColor("#6f42c1")),
              ("异常合计", [d.abnormal for d in s.days], colors.HexColor("#337ab7"))]
    bc.data = [v for _, v, _ in series]
    for i, (_, _, c) in enumerate(series):
        bc.bars[i].fillColor = c
        bc.bars[i].strokeColor = None
    top = max([1] + [x for _, v, _ in series for x in v])
    bc.valueAxis.valueMin = 0
    bc.valueAxis.valueMax = top + max(1, top // 5)
    bc.valueAxis.valueStep = max(1, (top + 4) // 5)
    bc.valueAxis.labels.fontName = font
    bc.valueAxis.labels.fontSize = 7
    bc.categoryAxis.categoryNames = [f"{d.date:%m-%d}\n周{WEEKDAY_CN[d.date.weekday()]}" for d in s.days]
    bc.categoryAxis.labels.fontName = font
    bc.categoryAxis.labels.fontSize = 7
    bc.categoryAxis.labels.dy = -4
    bc.barLabels.fontName = font
    bc.barLabels.fontSize = 6
    bc.barLabelFormat = lambda v: str(int(v)) if v else ""
    bc.barLabels.nudge = 5
    bc.groupSpacing = 6
    dr.add(bc)
    lg = Legend()
    lg.x, lg.y = width - 100, h - 30
    lg.fontName, lg.fontSize = font, 8
    lg.alignment = "right"
    lg.columnMaximum = 4
    lg.dy = 8
    lg.colorNamePairs = [(c, n) for n, _, c in series]
    dr.add(lg)
    dr.add(String(36, h - 12, "每日异常域名数", fontName=font, fontSize=9))
    return dr


def build_pdf(path: str, title: str, start: dt.date, end: dt.date, sums: List[SheetSummary],
              generated: dt.datetime, font_path: str = "", max_list: int = 300) -> str:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    font = register_font(font_path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    st = {
        "h1": ParagraphStyle("h1", fontName=font, fontSize=18, leading=24, spaceAfter=4),
        "h2": ParagraphStyle("h2", fontName=font, fontSize=13, leading=18, spaceBefore=6, spaceAfter=6,
                             textColor=colors.HexColor("#1f3b5c")),
        "p": ParagraphStyle("p", fontName=font, fontSize=9, leading=13),
        "small": ParagraphStyle("small", fontName=font, fontSize=7.5, leading=10,
                                textColor=colors.HexColor("#666666")),
        "cell": ParagraphStyle("cell", fontName=font, fontSize=7.5, leading=9.5),
    }
    width = A4[0] - 30 * mm

    def table(data, widths, zebra=True, header_bg="#1f3b5c"):
        t = Table(data, colWidths=widths, repeatRows=1)
        style = [
            ("FONTNAME", (0, 0), (-1, -1), font),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_bg)),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#bbbbbb")),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        if zebra:
            for i in range(1, len(data)):
                if i % 2 == 0:
                    style.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f3f6fa")))
        t.setStyle(TableStyle(style))
        return t

    story: List[Any] = [
        Paragraph(title, st["h1"]),
        Paragraph(f"统计区间：{start:%Y-%m-%d}（周{WEEKDAY_CN[start.weekday()]}）至 "
                  f"{end:%Y-%m-%d}（周{WEEKDAY_CN[end.weekday()]}）　生成时间：{generated:%Y-%m-%d %H:%M}",
                  st["p"]),
        Spacer(1, 6),
        Paragraph("一、总览", st["h2"]),
    ]
    head = ["工作表", "检测域名", "检测次数", "被墙/疑似", "被污染", "异常域名", "本周新增异常"]
    data = [head] + [[s.name, s.domains, s.checks, s.walled_domains, s.polluted_domains,
                      s.abnormal_domains, s.new_abnormal] if not s.error else
                     [s.name, "读取失败", "", "", "", "", ""] for s in sums]
    story.append(table(data, [width * x for x in (.25, .12, .12, .13, .12, .13, .13)]))
    story.append(Spacer(1, 4))
    story.append(Paragraph(
        "说明：同一域名一天内多次检测取当天最后一次有结果的检测；“之前已判定异常、未复测”的域名沿用上次结果计入当天统计；"
        "异常 = 被墙 / 疑似被墙 / 被污染 任一；本周新增 = 统计区间之前从未异常过。", st["small"]))

    for i, s in enumerate(sums, 1):
        story.append(PageBreak())
        story.append(Paragraph(f"{'二三四五六七八九十'[i - 1] if i <= 9 else i}、{s.name}", st["h2"]))
        if s.error:
            story.append(Paragraph(f"读取数据失败：{s.error}", st["p"]))
            continue
        if not s.domains:
            story.append(Paragraph("本统计区间没有检测数据（该工作表可能未到检测时间或刚加入监控）。", st["p"]))
            continue
        story.append(Paragraph(
            f"本周共检测域名 {s.domains} 个、检测 {s.checks} 次；出现异常的域名 {s.abnormal_domains} 个"
            f"（被墙/疑似被墙 {s.walled_domains} 个，被污染 {s.polluted_domains} 个），其中本周新增 {s.new_abnormal} 个。",
            st["p"]))
        story.append(Spacer(1, 6))
        head = ["日期", "检测域名", "检测次数", "被墙", "疑似被墙", "被污染", "墙+污染", "异常域名", "异常率",
                "未取得结果"]
        rows = [[f"{d.date:%m-%d} 周{WEEKDAY_CN[d.date.weekday()]}", d.domains, d.checks, d.walled, d.suspected,
                 d.polluted, d.both, d.abnormal, d.rate, d.failed] if d.domains else
                [f"{d.date:%m-%d} 周{WEEKDAY_CN[d.date.weekday()]}", "未检测", "", "", "", "", "", "", "", ""]
                for d in s.days]
        story.append(table([head] + rows, [width * x for x in (.12, .1, .1, .08, .1, .09, .1, .1, .09, .12)]))
        story.append(Spacer(1, 8))
        story.append(KeepTogether([_chart(s, font, width)]))
        story.append(Spacer(1, 6))
        if s.bad_list:
            shown = s.bad_list[:max_list]
            story.append(Paragraph(f"异常域名明细（{len(s.bad_list)} 个"
                                   f"{'，仅列前 %d 个' % max_list if len(s.bad_list) > max_list else ''}；"
                                   f"状态为本周最后一次检测结果）", st["p"]))
            story.append(Spacer(1, 4))
            head = ["域名", "最新状态", "首次发现(本周)", "最近检测", "本周新增", "备注列"]
            data = [head] + [[Paragraph(b.raw, st["cell"]), b.status, f"{b.first_bad:%m-%d}",
                              f"{b.last_check:%m-%d %H:%M}", "是" if b.new else "",
                              Paragraph(b.extras, st["cell"])] for b in shown]
            story.append(table(data, [width * x for x in (.3, .15, .12, .13, .08, .22)]))
        else:
            story.append(Paragraph("本周没有被墙 / 被污染的域名。", st["p"]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont(font, 7)
        canvas.setFillColor(colors.HexColor("#888888"))
        canvas.drawString(15 * mm, 10 * mm, title)
        canvas.drawRightString(A4[0] - 15 * mm, 10 * mm, f"第 {doc.page} 页")
        canvas.restoreState()

    doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=16 * mm, title=title)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return path
