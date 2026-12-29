"""The rep performance report as a PDF, drawn on the server (fpdf2 + HarfBuzz shaping) so it is the same on
iPad, phone and desktop. Arabic, right to left, IBM Plex Sans Arabic embedded (OFL, assets/fonts).
Every page: rep name, period and export date on top, the page number at the bottom. A card or a table row
never splits across pages (a table's header repeats). No motion, no map (the visit list stands in for it)."""
from __future__ import annotations

import os
from datetime import date, datetime
from typing import Dict, List, Optional, Sequence

from fpdf import FPDF
from fpdf.enums import TableCellFillMode, XPos, YPos
from fpdf.fonts import FontFace

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
INK = (31, 41, 55)
MUTED = (100, 116, 139)
LINE = (226, 232, 240)
STATUS = {  # (strong, soft background) - the screen's palette
    "green": ((21, 128, 61), (220, 252, 231)),
    "yellow": ((180, 83, 9), (254, 243, 199)),
    "red": ((185, 28, 28), (254, 226, 226)),
    "none": ((100, 116, 139), (241, 245, 249)),
    "insufficient": ((100, 116, 139), (241, 245, 249)),
    "excluded": ((100, 116, 139), (241, 245, 249)),
}
STATUS_TEXT = {"green": "ممتاز", "yellow": "متوسط", "red": "ضعيف", "none": "ماكو بيانات", "insufficient": "بيانات قليلة", "excluded": "—"}
DAY_KIND = {"leave": "إجازة", "holiday": "عطلة", "friday": "جمعة"}


def file_name(rep_name: str, first: date, last: date) -> str:
    safe = "".join(ch for ch in (rep_name or "").strip() if ch not in '\\/:*?"<>|').replace(" ", "-")
    return f"أداء-المندوب_{safe}_{first.isoformat()}_{last.isoformat()}.pdf"


def money(v) -> str:
    if v is None:
        return "—"
    return f"{float(v):,.0f}"


def num(v, suffix: str = "") -> str:
    if v is None:
        return "—"
    f = float(v)
    return (f"{f:,.0f}" if f.is_integer() else f"{f:,.1f}") + suffix


class ReportPDF(FPDF):
    def __init__(self, rep_name: str, period: str, exported: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.rep_name, self.period, self.exported = rep_name, period, exported
        self.add_font("plex", "", os.path.join(FONT_DIR, "IBMPlexSansArabic-Regular.ttf"))
        self.add_font("plex", "B", os.path.join(FONT_DIR, "IBMPlexSansArabic-Bold.ttf"))
        self.set_text_shaping(use_shaping_engine=True, direction="rtl", script="arab", language="ara")
        self.set_margins(12, 22, 12)
        self.set_auto_page_break(True, margin=16)
        self.alias_nb_pages()

    def header(self):
        self.set_y(8)
        self.set_font("plex", "B", 11)
        self.set_text_color(*INK)
        self.cell(0, 6, f"أداء المندوب — {self.rep_name}", align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_font("plex", "", 8.5)
        self.set_text_color(*MUTED)
        self.cell(0, 5, f"الفترة: {self.period}    ·    تاريخ التصدير: {self.exported}", align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_draw_color(*LINE)
        self.line(self.l_margin, 20, self.w - self.r_margin, 20)
        self.set_y(23)

    def footer(self):
        self.set_y(-12)
        self.set_font("plex", "", 8)
        self.set_text_color(*MUTED)
        self.cell(0, 6, f"صفحة {self.page_no()} من {{nb}}", align="C")

    # ------------------------------------------------------------ building blocks
    def ensure(self, height: float) -> None:
        """Keep the next block whole: start a new page when it would not fit."""
        if self.will_page_break(height):
            self.add_page()

    def chip(self, x: float, y: float, status: str) -> None:
        strong, soft = STATUS.get(status, STATUS["none"])
        text = STATUS_TEXT.get(status, "")
        self.set_font("plex", "B", 8)
        w = self.get_string_width(text) + 6
        self.set_fill_color(*soft)
        self.set_text_color(*strong)
        self.set_xy(x, y)
        self.cell(w, 5.5, text, align="C", fill=True)

    def measure(self, text: str, width: float, size: float, bold: bool = False) -> int:
        self.set_font("plex", "B" if bold else "", size)
        return max(1, len(self.multi_cell(width, 5.2, text, align="R", dry_run=True, output="LINES")))

    def card(self, title: str, value: str, status: str, lines: Sequence[str], tips: Sequence[str]) -> None:
        line_h = 5.2
        x, w = self.l_margin, self.w - self.l_margin - self.r_margin
        body_w, tip_w = w - 6, w - 10
        body_n = sum(self.measure(ln, body_w, 9) for ln in lines)
        tips_text = [f"نصيحة للمدير: {t}" for t in tips]
        tip_n = sum(self.measure(t, tip_w, 8.5, True) for t in tips_text)
        height = 21 + body_n * line_h + (tip_n * line_h + 5 if tips else 0) + 3
        self.ensure(height)
        y = self.get_y()
        strong, soft = STATUS.get(status, STATUS["none"])
        self.set_draw_color(*LINE)
        self.rect(x, y, w, height, style="D")
        self.set_fill_color(*strong)
        self.rect(x + w - 1.6, y, 1.6, height, style="F")  # the status stripe on the right edge
        self.set_xy(x, y + 2)
        self.set_font("plex", "B", 11)
        self.set_text_color(*INK)
        self.cell(w - 5, 7, title, align="R")
        self.chip(x + 3, y + 2.6, status)
        self.set_xy(x, y + 9)
        self.set_font("plex", "B", 17)
        self.set_text_color(*strong)
        self.cell(w - 5, 10, value, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_font("plex", "", 9)
        self.set_text_color(*INK)
        for ln in lines:
            self.set_x(x + 2)
            self.multi_cell(body_w, line_h, ln, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        if tips:
            ty = self.get_y() + 1.5
            self.set_fill_color(*soft)
            self.rect(x + 3, ty, w - 8, tip_n * line_h + 2, style="F")
            self.set_xy(x, ty + 1)
            self.set_font("plex", "B", 8.5)
            self.set_text_color(*strong)
            for t in tips_text:
                self.set_x(x + 4)
                self.multi_cell(tip_w, line_h, t, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_y(y + height + 3)

    def table(self, headings: List[str], rows: List[List[str]], widths: List[float], fills: Optional[List[Optional[tuple]]] = None,
              size: float = 8.0) -> None:
        """RTL table: the first column is drawn on the right. Rows never split; the header repeats."""
        self.ensure(14)
        self.set_font("plex", "", size)
        self.set_text_color(*INK)
        self.set_draw_color(*LINE)
        rev = list(reversed(range(len(headings))))
        head_style = FontFace(emphasis="BOLD", fill_color=(241, 245, 249), color=INK)
        with super().table(col_widths=[widths[i] for i in rev], text_align="CENTER", line_height=5.2,
                           headings_style=head_style, cell_fill_mode=TableCellFillMode.ALL, first_row_as_headings=True,
                           repeat_headings=1) as t:
            r = t.row()
            for i in rev:
                r.cell(headings[i])
            for k, row in enumerate(rows):
                fill = (fills[k] if fills else None) or (255, 255, 255)
                style = FontFace(fill_color=fill)
                r = t.row()
                for i in rev:
                    r.cell(row[i], style=style)
        self.ln(3)

    def h2(self, text: str) -> None:
        self.ensure(12)
        self.set_font("plex", "B", 12)
        self.set_text_color(*INK)
        self.cell(0, 8, text, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)


# ---------------------------------------------------------------- what each section prints

def _lines(key: str, d: Dict) -> List[str]:
    if key == "plan":
        return [f"ضمن الخطة: {num(d.get('planned_done'))} من {num(d.get('planned'))} مخطط (+{num(d.get('backup_done'))} احتياط)",
                f"الطارئة (برا الخطة): {num(d.get('unplanned'))}",
                f"الزبائن اللي انزاروا: {num(d.get('accounts_visited'))} من {num(d.get('accounts'))}",
                f"كل الزيارات بالفترة: {num(d.get('visits'))}"]
    if key == "attendance":
        hol = "، ".join(h["name"] for h in d.get("holidays") or []) or "ماكو"
        return [f"أيام الدوام المفروضة: {num(d.get('expected_days'))} (لحد اليوم {num(d.get('expected_so_far'))})",
                f"أيام الشغل الفعلية: {num(d.get('worked_days'))}",
                f"الإجازات الموافق عليها: {num(d.get('leave_days'))} يوم",
                f"العطل الرسمية: {len(d.get('holidays') or [])} ({hol})",
                f"غياب بدون إجازة: {num(d.get('absent_days'))} يوم"]
    if key == "time":
        return [f"معدل الساعات من أول لآخر زيارة: {num(d.get('mean_hours'))} من {num(d.get('market_hours'))}",
                f"معدل وقت «بدأ اليوم»: {d.get('mean_start') or '—'} ({num(d.get('started_days'))} يوم)",
                f"«بدأ اليوم» قبل أول زيارة بساعتين أو أكثر: {num(d.get('early_start_days'))} يوم"]
    if key == "integrity":
        br = d.get("burst_rule") or {}
        return [f"الموثوقة: {num(d.get('trusted'))} من {num(d.get('checked'))} (حد المسافة {num(d.get('radius_m'))} م)",
                f"قبل بدء قواعد الفحص (16-12): {num(d.get('pre_rules_visits'))} زيارة ما تنفحص",
                f"بعيدة: {num(d.get('out_of_range'))} · بدون موقع: {num(d.get('no_location'))} · متلاحقة (أكثر من {num(br.get('count'))} خلال {num((br.get('window_s') or 0) / 60)} دقايق): {num(d.get('burst'))}",
                f"بفرق 3 دقايق أو أقل: {num(d.get('gap_3min'))} · بعد 10 بالليل: {num(d.get('after_10pm'))}",
                f"زيارات استحصال بدون قبض: {num(d.get('collection_no_money'))} من {num(d.get('collection_visits'))}",
                f"جرد الرف: {num(d.get('shelf_visits'))} من {num(d.get('pharmacy_visits'))} زيارة صيدلية"]
    if key == "collection":
        return [f"المنقبض: {money(d.get('collected'))} من المستحق {money(d.get('due'))} ({num(d.get('collected_pct'), '%')})",
                f"الخصومات: {money(d.get('discount'))} · مرتجعات مخصومة: {money(d.get('returns_used'))}",
                f"الالتزام بمواعيد الاستحصال: {num(d.get('appointments_kept'))} من {num(d.get('appointments_due'))} ({num(d.get('appointments_pct'), '%')})"]
    if key == "owed":
        top = "، ".join(f"{t['name']} ({money(t['amount'])})" for t in (d.get("top") or [])[:3])
        return [f"المتأخر (أقدم من {num(d.get('credit_days'))} يوم): {money(d.get('overdue'))} ({num(d.get('overdue_pct'), '%')})",
                f"عدد المدينين: {num(d.get('debtors'))} · القوائم غير المسددة: {num(d.get('unpaid_invoices'))}",
                f"أكبر الديون: {top or '—'}"]
    if key == "sales":
        tp = "تاركت الفترة (من تاركت الشهر حسب أيام الدوام)" if d.get("target_prorated") else "التاركت"
        focus = "، ".join(f"{f['name']} {num(f.get('pct'), '%')}" for f in (d.get("focus") or [])[:4])
        return [f"المبيع قبل المرتجع: {money(d.get('gross'))}",
                f"المرتجع: {money(d.get('returns'))} ({num(d.get('returns_pct'), '%')} من المبيع)",
                f"الصافي {money(d.get('net'))} مقابل {tp} {money(d.get('target'))} ({num(d.get('target_pct'), '%')})",
                f"الطلبيات: {num(d.get('orders'))}" + (f" · مواد التركيز: {focus}" if focus else "")]
    if key == "followup":
        return [f"مواعيد الاستحصال اللي التزم بيها: {num(d.get('appointments_kept'))} من {num(d.get('appointments_due'))}",
                f"زيارات استحصال جابت فلوس أو موعد دفع: {num(d.get('collection_productive'))} من {num(d.get('collection_visits'))}",
                f"انضافوا للخطة وما انزاروا: {num(d.get('planned_not_visited'))}",
                f"المتأخرين A و B اللي لحگهم: {num(d.get('overdue_ab_caught'))} من {num(d.get('overdue_ab'))}"]
    if key == "coverage":
        by = d.get("by_tier") or {}
        out = [f"{t}: {num(by.get(t, {}).get('accounts'))} زبون · تغطية {num(by.get(t, {}).get('coverage_pct'), '%')} · "
               f"زيارات {num(by.get(t, {}).get('visits'))} (المطلوب {num(by.get(t, {}).get('required_per_month'))} بالشهر)" for t in ("A", "B", "C")]
        if d.get("a_not_visited"):
            out.append("زبائن A ما انزاروا: " + "، ".join(d["a_not_visited"][:6]))
        return out
    return []


def _value(key: str, sec: Dict) -> str:
    v, unit = sec.get("value"), sec.get("unit") or ""
    if v is None:
        return "—"
    if unit == "د.ع":
        return f"{money(v)} د.ع"
    if unit == "%":
        return num(v, "%")
    return f"{num(v)} {unit}".strip()


def render(report: Dict, exported_at: datetime) -> bytes:
    rep = report["rep"]
    per = report["period"]
    pdf = ReportPDF(rep["name"], f"من {per['from']} إلى {per['to']}", exported_at.strftime("%Y-%m-%d %H:%M"))
    pdf.add_page()
    secs = report["sections"]
    for key in report["order"]:
        sec = secs[key]
        tips = sec.get("tips") or []
        if key == "score":
            _score(pdf, sec, tips)
        elif key == "days":
            _days(pdf, sec)
        else:
            pdf.card(sec["label"], _value(key, sec), sec.get("status") or "none", _lines(key, sec.get("data") or {}), tips)
    return bytes(pdf.output())


def _score(pdf: ReportPDF, sec: Dict, tips: List[str]) -> None:
    d = sec.get("data") or {}
    lc = d.get("last_closed")
    lines = [f"العلامة الرسمية لشهر {d.get('month')} (نفس حساب تقييم المندوبين)"]
    if lc:
        lines.append(f"آخر شهر مقفول {lc['month']}: {num(lc.get('total'))}")
    pdf.card(sec["label"], num(sec.get("value")), sec.get("status") or "none", lines, tips)
    rows, fills = [], []
    for p in d.get("pillars") or []:
        rows.append([p["label"], num(p.get("weight"), "%"), num(p.get("score"))])
        fills.append(STATUS.get(p.get("status") or "none", STATUS["none"])[1])
    if rows:
        pdf.table(["الجزء", "الوزن", "العلامة"], rows, [90, 40, 46], fills)
    prop = d.get("proposed") or {}
    if prop.get("items"):
        pdf.h2(f"بنود مقترحة (ما تدخل بالعلامة الرسمية) — المجموع {num(prop.get('total'))}")
        rows = [[f"{i['label']} (مقترح)", num(i.get("weight"), "%"), num(i.get("value"), "%")] for i in prop["items"]]
        fills = [STATUS.get(i.get("status") or "none", STATUS["none"])[1] for i in prop["items"]]
        pdf.table(["البند", "الوزن", "القيمة"], rows, [90, 40, 46], fills)


def _days(pdf: ReportPDF, sec: Dict) -> None:
    rows_in = (sec.get("data") or {}).get("rows") or []
    pdf.h2(sec["label"])
    heads = ["اليوم", "منطقة الخطة", "ضمن الخطة", "الالتزام", "طارئة", "بدأ", "أول وآخر زيارة", "المدة", "المستحق", "المنقبض", "طلبيات", "ملاحظة"]
    rows, fills = [], []
    for r in rows_in:
        day = f"{r['date'][8:10]}/{r['date'][5:7]}"
        if r["kind"] in DAY_KIND:
            label = DAY_KIND[r["kind"]] + (f" ({r['holiday_name']})" if r.get("holiday_name") else "")
            rows.append([day, label, "—", "—", "—", "—", "—", "—", "—", "—", "—", ""])
            fills.append((241, 245, 249))
            continue
        area = (r.get("plan_area") or "—") + (" ⚑" if r.get("other_area") else "")
        span = f"{r['first_visit']} إلى {r['last_visit']}" if r.get("first_visit") else "—"
        rows.append([day, area, f"{r['planned_done']}/{r['planned']}", num(r.get("adherence_pct"), "%"), num(r.get("unplanned")),
                     r.get("started_at") or "—", span, num(r.get("hours"), " س"), money(r.get("due")), money(r.get("collected")), num(r.get("orders")),
                     "، ".join(r.get("odd_reasons") or [])])
        fills.append((254, 226, 226) if r.get("odd") else None)
    pdf.table(heads, rows, [11, 20, 13, 12, 9, 10, 22, 10, 17, 16, 9, 37], fills, size=6.8)
    for r in rows_in:
        visits = r.get("visit_list")
        if not visits:
            continue
        pdf.h2(f"زيارات يوم {r['date']}")
        vr, vf = [], []
        for v in visits:
            vr.append([str(v["n"]), v["time"], v["name"], v["visit_type"], money(v.get("collected")) if v.get("collected") else "—",
                       num(v.get("distance_m"), " م"), "، ".join(v.get("flag_labels") or [])])
            vf.append((254, 226, 226) if v.get("doubtful") else None)
        pdf.table(["#", "الوقت", "الزبون", "النوع", "القبض", "المسافة", "ملاحظة"], vr, [8, 13, 55, 18, 22, 18, 52], vf, size=7.5)
