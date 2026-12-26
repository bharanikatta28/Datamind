"""Five profitability recommendations built from local aggregate figures."""
import re


def requested(question: str) -> bool:
    words = set(re.findall(r"[a-z]+", question.casefold()))
    return bool(words & {"recommendation", "recommendations", "recommend", "suggestions", "suggest"}
                and words & {"business", "profit", "profitability", "revenue", "sales", "performance"})


def _num(value):
    return None if value is None else float(value)


def build(fetch) -> str:
    """fetch(question) returns (rows, reason_if_unavailable)."""
    tips, missing = [], []

    rows, why = fetch("overall business performance: total revenue, expenses and profit")
    if rows:
        row = rows[0]
        revenue, cogs = _num(row.get("total_revenue")), _num(row.get("total_cogs"))
        opex, gross = _num(row.get("total_operating_expenses")), _num(row.get("gross_profit"))
        if revenue and gross is not None:
            tips.append(f"Protect gross margin, now {100 * gross / revenue:.1f}%: renegotiate supplier "
                        "costs and review prices on low-margin items.")
        if revenue and opex is not None:
            tips.append(f"Control operating expenses ({opex:,.2f}, {100 * opex / revenue:.1f}% of revenue): "
                        "review the largest cost categories every month.")
        if revenue and cogs is None:
            missing.append("cost of goods (no usable cost column), so margins are unknown")
    else:
        missing.append(f"overall figures: {why}")

    rows, why = fetch("top 3 products by gross profit")
    if rows:
        top = [str(r["performer"]) for r in rows]
        bottom, _ = fetch("bottom 3 products by gross profit")
        low = [str(r["performer"]) for r in bottom if str(r["performer"]) not in top]
        tips.append(f"Put stock and marketing behind your most profitable products: {', '.join(top)}.")
        if low:
            tips.append(f"Reprice, bundle or phase out the weakest earners: {', '.join(low)}.")
    else:
        missing.append(f"product profitability: {why}")

    rows, why = fetch("top 10 customers by revenue")
    total, _ = fetch("total revenue")
    if rows:
        names = ", ".join(str(r["performer"]) for r in rows[:3])
        share = ""
        if total and _num(total[0].get("revenue")):
            top_sum = sum(_num(r.get("revenue")) or 0 for r in rows[:3])
            share = f" ({100 * top_sum / _num(total[0]['revenue']):.1f}% of revenue)"
        tips.append(f"Retain your top customers {names}{share} with loyalty offers, "
                    "and widen the customer base to reduce dependence on them.")
    else:
        missing.append(f"customer contribution: {why}")

    rows, why = fetch("monthly revenue")
    months = [r for r in rows if r.get("period_start") is not None and r.get("revenue") is not None]
    if len(months) >= 2:
        low = min(months, key=lambda r: _num(r["revenue"]))
        high = max(months, key=lambda r: _num(r["revenue"]))
        tips.append(f"Plan promotions for weak months (lowest: {str(low['period_start'])[:7]}) and keep stock "
                    f"ready for strong ones (highest: {str(high['period_start'])[:7]}).")
    else:
        missing.append(f"monthly trend: {why or 'fewer than two months of data'}")

    if not tips:
        return "I couldn't base any recommendation on your data. " + "; ".join(missing)
    text = "Recommendations based on your data:\n" + "\n".join(
        f"{i}. {tip}" for i, tip in enumerate(tips[:5], 1))
    if missing:
        text += "\n\nNot available: " + "; ".join(missing) + "."
    return text
