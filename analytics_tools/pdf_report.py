"""Locally generated, multi-section PDF business report."""
from io import BytesIO
from statistics import median, pstdev
from xml.sax.saxutils import escape
from reportlab.graphics.charts.linecharts import HorizontalLineChart
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle, KeepTogether)
from analytics_tools import report_summary


def _chart(history, period):
    drawing = Drawing(175 * mm, 65 * mm)
    if not history:
        return drawing
    chart = HorizontalLineChart(); chart.x=12*mm; chart.y=14*mm
    chart.width=150*mm; chart.height=42*mm
    chart.data=[ [float(v) for _,v in history] ]
    step=max(1, (len(history)+9)//10)
    chart.categoryAxis.categoryNames=[(str(k) if i % step == 0 or i == len(history)-1 else "") for i,(k,_) in enumerate(history)]
    chart.categoryAxis.labels.angle=35; chart.categoryAxis.labels.fontSize=7
    chart.categoryAxis.labels.boxAnchor="ne"
    chart.lines[0].strokeColor=colors.HexColor("#1f3a5f")
    drawing.add(chart); return drawing


def _bullets(items, styles):
    return [Paragraph("• " + escape(str(item)), styles["BodyText"]) for item in items] or [Paragraph("No items to report.", styles["BodyText"])]


def _table(rows):
    table = Table(rows, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1f3a5f")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
        ("GRID",(0,0),(-1,-1),.35,colors.grey),("FONTSIZE",(0,0),(-1,-1),8),("ALIGN",(1,1),(-1,-1),"RIGHT")]))
    return table


def _pct(now, before):
    return f"{(now - before) / abs(before) * 100:+.1f}%" if before else "n/a"


def _details(history, predicted, quality, styles):
    values = [float(v) for _, v in history]
    story = []
    def section(name, rows, note):
        story.extend([Paragraph(name, styles["Section"]), Paragraph(note, styles["BodyText"]), Spacer(1, 4), _table(rows)])
    if values:
        section("Statistics", [["Measure", "Value"], ["Median", f"{median(values):,.2f}"],
            ["Standard deviation", f"{pstdev(values):,.2f}"], ["Range", f"{max(values)-min(values):,.2f}"],
            ["First to latest change", _pct(values[-1], values[0])]],
            "The median is the middle period. A larger standard deviation means less steady totals.")
    if predicted:
        section("Forecast", [["Period", "Estimate"]] + [[str(k), f"{v:,.2f}"] for k, v in predicted],
            "A straight line through past totals. It ignores seasons and is not a guarantee.")
    checks = [["Check", "Rows affected"], ["Duplicate rows", f"{int(quality.get('duplicate_rows') or 0):,}"]]
    for key, label in (("missing_values", "Missing"), ("negative_values", "Negative")):
        checks += [[f"{label}: {col}", f"{n:,}"] for col, n in (quality.get(key) or {}).items()]
    checks += [[f"{i['column']}: {i['problem']}", f"{i['affected']:,}"] for i in quality.get("issues") or []]
    section("Data Quality", checks, f"Automatic checks over {int(quality.get('rows') or 0):,} source rows.")
    return story


def build(title, history, predicted, quality, period="monthly", breakdowns=None) -> bytes:
    predicted = predicted or report_summary.next_periods(history, period)
    summary=report_summary.summarize(history, predicted, quality, title, period, breakdowns)
    styles=getSampleStyleSheet()
    styles.add(ParagraphStyle(name="Section", parent=styles["Heading2"], textColor=colors.HexColor("#1f3a5f"), spaceBefore=10, spaceAfter=6, keepWithNext=True))
    styles.add(ParagraphStyle(name="Small", parent=styles["BodyText"], fontSize=8, leading=10))
    story=[Paragraph("DataMind Business Report", styles["Title"]),
           Paragraph(f"Source: {escape(title)} | Reporting period: {escape(period.title())}", styles["BodyText"]), Spacer(1,8),
           Paragraph("Executive Summary", styles["Section"]), *_bullets(summary["highlights"], styles),
           Paragraph("KPIs", styles["Section"])]
    kpi_rows=[[Paragraph(f"<b>{escape(str(k))}</b>", styles["Small"]), Paragraph(escape(str(v)), styles["Small"])] for k,v in summary["kpis"].items()]
    kpi=Table(kpi_rows, colWidths=[65*mm,100*mm], repeatRows=0, hAlign="LEFT")
    kpi.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,-1),colors.HexColor("#eef3f8")),("GRID",(0,0),(-1,-1),.35,colors.HexColor("#c7d1dc")),("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),7),("RIGHTPADDING",(0,0),(-1,-1),7),("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5)]))
    story += [kpi, Paragraph("Key Trends", styles["Section"]), *_bullets(summary["trends"], styles),
              Paragraph("Trend Chart", styles["Section"]), _chart(history, period),
              Paragraph("Observations", styles["Section"]), *_bullets(summary["observations"], styles),
              KeepTogether([Paragraph("Risks", styles["Section"]), *_bullets(summary["risks"], styles)]),
              KeepTogether([Paragraph("Recommendations", styles["Section"])] + [
                  Paragraph(f"<b>{escape(item['priority'].capitalize())}:</b> {escape(item['text'])}", styles["BodyText"])
                  for item in summary["recommendations"]])]
    for part in breakdowns or []:
        rows = [[part["column"], "Total", "Share of all rows"]] + [
            [Paragraph(escape(str(key)), styles["Small"]), f"{value:,.2f}", f"{share:.1%}"] for key, value, share in part["rows"]]
        story += [KeepTogether([Paragraph(escape(f"Top {part['column']}"), styles["Section"]), _table(rows)])]
    if breakdowns:
        story += [Paragraph("Breakdowns cover all rows, so they can differ from the period totals.", styles["Small"])]
    story += _details(history, predicted, quality, styles)
    story += [Paragraph("Period Data", styles["Section"])]
    total=sum(float(v) for _,v in history)
    rows=[["Period", "Actual", "Change", "Share of total"]]+[[str(k), f"{v:,.2f}", _pct(float(v), float(history[i-1][1])) if i else "n/a", f"{float(v)/total:.1%}" if total else "n/a"] for i,(k,v) in enumerate(history)]
    data=Table(rows, colWidths=[55*mm,45*mm,30*mm,30*mm], repeatRows=1, hAlign="LEFT")
    data.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1f3a5f")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),.35,colors.grey),("ALIGN",(1,1),(-1,-1),"RIGHT"),("VALIGN",(0,0),(-1,-1),"TOP"),("FONTSIZE",(0,0),(-1,-1),8)]))
    story.append(data)
    out=BytesIO()
    doc=SimpleDocTemplate(out,pagesize=A4,rightMargin=18*mm,leftMargin=18*mm,topMargin=17*mm,bottomMargin=17*mm,title="DataMind Business Report",author="DataMind")
    doc.build(story)
    return out.getvalue()
