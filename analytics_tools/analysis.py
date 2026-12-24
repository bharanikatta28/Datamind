"""Employee, operations, churn, demand and insight summaries. All local; no LLM."""
from datetime import date

import pandas as pd
from sqlalchemy import extract, func, select

from analytics_tools import insights


def employee_summary(engine, schema, name, group, salary=None):
    """Headcount per group. Average salary is hidden for groups under 3 people."""
    t = insights._table(schema, name)
    cols = [t.c[group], func.count()] + ([func.avg(t.c[salary])] if salary else [])
    with engine.connect() as conn:
        rows = conn.execute(select(*cols).group_by(t.c[group]).order_by(func.count().desc())).all()
    return [{"group": str(r[0]), "headcount": r[1],
             **({"average_salary": round(float(r[2]), 2) if r[1] >= 3 and r[2] is not None else None}
                if salary else {})} for r in rows]


def operations_summary(engine, schema, name, ordered, delivered, due=None):
    t = insights._table(schema, name)
    with engine.connect() as conn:
        frame = pd.DataFrame(conn.execute(select(*[t.c[c] for c in (ordered, delivered, due) if c])).all())
    if frame.empty:
        raise ValueError("No orders found")
    frame = frame.apply(pd.to_datetime, errors="coerce")
    days = (frame[delivered] - frame[ordered]).dt.days.dropna()
    result = {"orders": len(frame), "delivered": len(days),
              "average_delivery_days": round(float(days.mean()), 1) if len(days) else None}
    if due:
        done = frame.dropna(subset=[delivered, due])
        result["delivered_late"] = int((done[delivered] > done[due]).sum())
    return result


def churn_risk(engine, schema, name, customer, date_column):
    """Rule, not a trained model: silent for over twice the customer's usual gap."""
    t = insights._table(schema, name)
    day = t.c[date_column]
    query = (select(t.c[customer], func.min(day), func.max(day), func.count(func.distinct(day)))
             .where(t.c[customer].is_not(None), day.is_not(None)).group_by(t.c[customer]))
    risky, judged, today = [], 0, pd.Timestamp(date.today())
    with engine.connect() as conn:
        for who, first, last, visits in conn.execute(query):
            if visits < 3:
                continue
            judged += 1
            first, last = pd.Timestamp(first), pd.Timestamp(last)
            gap = (last - first).days / (visits - 1)
            silent = (today - last).days
            if gap and silent > 2 * gap:
                risky.append((str(who), silent, round(gap)))
    risky.sort(key=lambda r: r[1] / max(r[2], 1), reverse=True)
    return {"judged": judged, "at_risk": len(risky), "top": risky[:20]}


def demand_forecast(engine, schema, name, product, quantity, date_column, top=10):
    t = insights._table(schema, name)
    day = t.c[date_column]
    year, month = extract("year", day), extract("month", day)
    query = (select(t.c[product], year, month, func.sum(t.c[quantity]))
             .where(day.is_not(None), t.c[product].is_not(None)).group_by(t.c[product], year, month))
    today, sold = date.today(), {}
    with engine.connect() as conn:
        for item, y, m, units in conn.execute(query):
            if (int(y), int(m)) < (today.year, today.month):
                sold.setdefault(str(item), {})[f"{int(y)}-{int(m):02d}"] = float(units or 0)
    if not sold:
        raise ValueError("No complete months of sales found")
    end = max(max(months) for months in sold.values())
    result = []
    for item, months in sorted(sold.items(), key=lambda kv: -sum(kv[1].values()))[:top]:
        span = [str(p) for p in pd.period_range(min(months), end, freq="M")]
        if len(span) >= insights.MIN_MONTHS:
            result.append((item, insights.forecast([(p, months.get(p, 0.0)) for p in span], 1)[0]))
    if not result:
        raise ValueError(f"Need at least {insights.MIN_MONTHS} months of history per product")
    return result


def business_insights(engine, schema, name, date_column, amount, group=None):
    history = insights.monthly_totals(engine, schema, name, date_column, amount)
    if len(history) < 2:
        raise ValueError("Need at least 2 complete months")
    (month, now), (_, before) = history[-1], history[-2]
    found = []
    if before:
        change = (now - before) / abs(before) * 100
        found.append(f"{month}: {amount} {'rose' if change >= 0 else 'fell'} {abs(change):.1f}% "
                     "from the month before.")
    best_month, best = max(history, key=lambda r: r[1])
    found.append(f"Best month: {best_month} ({best:,.2f}).")
    if group:
        data = insights.sales_summary(engine, schema, name, amount, group, 1)
        if data["total_sales"] > 0:
            top, value = data["best"][0]
            found.append(f"Top {group}: {top}, {value / data['total_sales']:.0%} of all-time {amount}.")
    return found
