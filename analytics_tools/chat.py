"""Answers a few exact chat phrases locally. Anything unclear returns None,
so the existing workflow handles it as before."""
import re

from analytics_tools import analysis, insights
from analytics_tools.semantic_finance import is_outgoing, discover_financial_fields

def _financial_column(fields, role, table):
    """Use the shared semantic schema discovery; do not hardcode column names."""
    candidates = [item for item in fields.get(role, {}).get("candidates", [])
                  if item.get("table") == table]
    return candidates[0]["column"] if len(candidates) == 1 else None


def match(question: str, schema: dict):
    q = " ".join(re.sub(r"[^a-z0-9_ ]", "", question.lower()).split())
    lead = r"(?:(?:show|give)(?: me)? )?(?:my |the )?"
    sales = re.fullmatch(lead + r"(?:total )?(?:sales|revenue) by (\w+)", q)
    ahead = re.fullmatch(r"(?:forecast|predict)(?: my| the)?(?: next months)? (?:sales|revenue)(?: for next month)?", q)
    profit = re.fullmatch(lead + r"(?:gross )?profit", q)
    quality = re.fullmatch(r"(?:check )?(?:the )?data quality (?:of|for|in) (?:the )?(\w+)(?: table)?", q)

    inactive = re.fullmatch(lead + r"(?:inactive customers|customers who havent purchased(?: anything)?(?: in (?:the )?last (?:six|6) months)?)", q)
    stock = re.fullmatch(lead + r"(?:low stock(?: products)?|products with low (?:stock|inventory))", q)

    asked = {"headcount by department": "headcount", "delivery performance": "delivery",
             "churn risk": "churn", "forecast demand": "demand", "business insights": "business"}
    wanted = asked.get(re.sub(r"^(?:show|give)(?: me)? ", "", q))

    options = []
    financial_fields = discover_financial_fields(schema)
    for name, details in schema.items():
        revenue = None if is_outgoing(name) else _financial_column(financial_fields, "revenue", name)
        cost = None if is_outgoing(name) else _financial_column(financial_fields, "cogs", name)
        columns = {c["name"].lower(): c for c in details["columns"]}

        def pick(*names):
            return next((columns[n]["name"] for n in names if n in columns), None)

        if wanted:
            dates = [c["name"] for c in details["columns"] if re.match("DATE|TIMESTAMP", c["type"].upper())]
            only_date = dates[0] if len(dates) == 1 else None
            item = pick("product_name", "product", "product_id")
            if wanted == "headcount":
                args = (pick("department"), pick("employee_id", "employee_name", "salary"))
                args = args[:1] if all(args) else (None,)
            elif wanted == "delivery":
                due = pick("due_date", "promised_date", "expected_delivery_date")
                args = (pick("order_date", "ordered_on"), pick("delivered_on", "delivery_date", "delivered_date"))
                args = (*args, due) if all(args) else (None,)
            elif wanted == "churn":
                args = (pick("customer_id", "customer_name", "customer"), only_date if revenue else None)
            elif wanted == "demand":
                args = (item, pick("quantity", "qty", "units_sold"), only_date)
            else:
                args = (only_date, revenue)
                args = (*args, item or pick("region")) if all(args) else (None,)
            required = args[:-1] if wanted in ("delivery", "business") else args
            if required and all(required):
                options.append((wanted, (name, *args)))
        elif inactive:
            customer = pick("customer_id", "customer_name", "customer")
            dates = [c["name"] for c in details["columns"] if re.match("DATE|TIMESTAMP", c["type"].upper())]
            if customer and len(dates) == 1 and revenue:
                options.append(("inactive", (name, customer, dates[0])))
        elif stock:
            parts = (pick("product_name", "name", "product"), pick("stock", "stock_quantity", "quantity_in_stock"),
                     pick("reorder_level", "reorder_point"))
            if all(parts):
                options.append(("stock", (name, *parts)))
        elif quality and quality[1] == name.rsplit(".", 1)[-1].lower():
            options.append(("quality", (name,)))
        elif sales and revenue:
            word = sales[1]
            names = {word, word.rstrip("s"), word + "_name", word.rstrip("s") + "_name"}
            groups = [c["name"] for c in details["columns"] if c["name"].lower() in names]
            if len(groups) == 1:
                options.append(("sales", (name, revenue, groups[0])))
        elif ahead and revenue:
            dates = [c["name"] for c in details["columns"] if re.match("DATE|TIMESTAMP", c["type"].upper())]
            if len(dates) == 1:
                options.append(("forecast", (name, dates[0], revenue)))
        elif profit and revenue and cost:
            options.append(("profit", (name, revenue, cost)))
    return options[0] if len(options) == 1 else None


def answer(engine, schema: dict, found) -> str:
    kind, args = found
    name = args[0]
    try:
        if kind == "headcount":
            rows = analysis.employee_summary(engine, schema, *args)
            return f"Headcount by department ({name}):\n" + "\n".join(
                f"{r['group']}: {r['headcount']}" for r in rows)
        if kind == "delivery":
            data = analysis.operations_summary(engine, schema, *args)
            return f"Delivery performance ({name}):\n" + "\n".join(
                f"{k.replace('_', ' ')}: {v}" for k, v in data.items())
        if kind == "churn":
            data = analysis.churn_risk(engine, schema, *args)
            lines = [f"{who}: silent {s} days, usually every {g}" for who, s, g in data["top"]]
            return (f"{data['at_risk']} of {data['judged']} repeat customers look at risk "
                    "(silent over twice their usual gap; a rule, not a prediction).\n" + "\n".join(lines))
        if kind == "demand":
            rows = analysis.demand_forecast(engine, schema, *args)
            return "Estimated units next period (trend only, no seasons):\n" + "\n".join(
                f"{item}: {units:,.0f} ({month})" for item, (month, units) in rows)
        if kind == "business":
            return "\n".join(analysis.business_insights(engine, schema, *args))
        if kind == "sales":
            data = insights.sales_summary(engine, schema, *args)
            lines = [f"{key}: {value:,.2f}" for key, value in data["best"]]
            total = (f"{data['total_sales']:,.2f}" if data["total_sales"] is not None
                     else "unavailable because one or more sales amounts are missing")
            return (f"Total {args[1]} in {name} (all dates): {total}\n"
                    f"Top by {args[2]} (complete groups only):\n" + "\n".join(lines))
        if kind == "profit":
            data = insights.finance_summary(engine, schema, *args)
            margin = data.get("gross_margin_percent")
            profit = data.get("gross_profit")
            if profit is None:
                detail = " ".join(data.get("warnings", []))
                return "Gross profit is unavailable because complete revenue and COGS values are required. " + detail
            return (f"Gross profit from {name} (all dates, {args[1]} minus {args[2]}): "
                    f"{profit:,.2f}" + (f", margin {margin}%" if margin is not None else ""))
        if kind == "forecast":
            history = insights.monthly_totals(engine, schema, *args)
            lines = [f"{month}: {value:,.2f}" for month, value in insights.forecast(history)]
            return (f"Estimate from {name}.{args[2]}, not a guarantee. It follows the past trend "
                    "and ignores seasons:\n" + "\n".join(lines))
        if kind == "inactive":
            total, rows = insights.inactive_customers(engine, schema, *args)
            lines = [f"{who}: last purchase {when}" for who, when in rows]
            return f"{total:,} customers in {name} with no purchase in 180 days (oldest 20 shown):\n" + "\n".join(lines)
        if kind == "stock":
            total, rows = insights.low_stock(engine, schema, *args)
            lines = [f"{item}: {have} in stock, reorder level {level}" for item, have, level in rows]
            return f"{total:,} items in {name} at or below reorder level (lowest 20 shown):\n" + "\n".join(lines)
        data = insights.quality_report(engine, schema, name)
        return (f"{name}: {data['rows']:,} rows, {data['duplicate_rows']:,} duplicates. "
                f"Missing values: {data['missing_values'] or 'none'}. "
                f"Negative values: {data['negative_values'] or 'none'}."
                + "".join(f"\n- {i['column']}: {i['affected']:,} {i['problem']}. {i['suggestion']}"
                          for i in data.get("issues", []))
                + "\nNothing was changed; DataMind never edits records without your approval.")
    except ValueError as error:
        return str(error)
