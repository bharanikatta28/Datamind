"""Schema-semantic financial field discovery and PostgreSQL aggregation SQL.

This module deliberately returns schema metadata and SQL only. It never fetches
or forwards source rows to an LLM. Ambiguous mappings are surfaced for user
confirmation rather than guessed.
"""
from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

PERIODS = {"monthly": "month", "quarterly": "quarter", "yearly": "year"}
NUMERIC = re.compile(r"(int|numeric|decimal|float|double|real|money)", re.I)
DATE = re.compile(r"(date|timestamp)", re.I)
OUTGOING = {"purchase", "purchases", "expense", "expenses", "vendor", "vendors", "supplier",
            "suppliers", "bill", "bills", "payable", "payables", "refund", "refunds", "payroll",
            "procurement", "cost", "costs", "disbursement", "disbursements"}
INCOMING = {"sale", "sales", "order", "orders", "invoice", "invoices"}
UNIT_COST = ("unit_cost", "cost_price", "purchase_price", "cost_per_unit")
UNIT_PRICE = ("unit_price", "selling_price", "sale_price", "price")
QUANTITY = ("quantity", "qty", "units", "units_sold", "quantity_sold")
REVENUE_TOTALS = ("revenue", "sales", "sales_amount", "sale_amount", "gross_sales", "net_sales",
                  "turnover", "total_sales", "line_total")
CONTEXT_TOTALS = ("total_amount", "order_total", "invoice_total", "total", "total_price")
NOT_MONEY = re.compile(r"(^|_)(id|count|tax|vat|gst|discount|target|budget|forecast|rate|pct|percent|quota)(_|$)")
OTHER = {
    "cogs": ("cogs", "cost_of_goods", "cost_of_goods_sold", "cost_of_sales", "direct_cost", "line_cost"),
    "operating_expenses": ("operating_expense", "operating_expenses", "operating_cost", "opex",
                           "monthly_overhead", "overhead", "admin_expense", "rent", "payroll_cost"),
    "tax": ("tax", "tax_amount", "vat", "gst", "sales_tax"),
    "receivables": ("accounts_receivable", "receivable", "ar_balance", "amount_due"),
    "payables": ("accounts_payable", "payable", "ap_balance", "supplier_due"),
    "cash_in": ("cash_in", "cash_received", "cash_receipt", "inflow"),
    "cash_out": ("cash_out", "cash_paid", "cash_payment", "outflow"),
}
ROLES = ("revenue", *OTHER, "date")


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")


def _words(table: str) -> set:
    return set(re.findall(r"[a-z0-9]+", table.rsplit(".", 1)[-1].casefold()))


def is_outgoing(table: str) -> bool:
    """Purchases, expenses, refunds and the like: money going out, never revenue."""
    return bool(_words(table) & OUTGOING)


def _columns(meta, names, pattern=NUMERIC):
    return [c["name"] for c in meta.get("columns", [])
            if _norm(c["name"]) in names and pattern.search(c.get("type", ""))]


def _link(schema, child, parent):
    """(child_column, parent_column) of a single-column foreign key, if any."""
    for fk in schema[child].get("foreign_keys", []):
        if fk.get("references") == parent and len(fk.get("columns", [])) == 1:
            return fk["columns"][0], fk["referred_columns"][0]
    return None


def _candidate(table, column, multiply=None, join=None):
    """multiply=(table, column) is the quantity; join=(child, col, parent, col)."""
    label = f"{table}.{column}" + (f" x {multiply[0]}.{multiply[1]}" if multiply else "")
    return {"table": table, "column": column, "multiply": multiply, "join": join, "label": label}


def discover_financial_fields(schema: dict[str, dict[str, Any]], confirmed: dict | None = None) -> dict[str, Any]:
    """Candidate mappings per role. A mapping is automatic only when there is exactly one."""
    found: dict[str, list] = {role: [] for role in ROLES}
    totals_tables = set()
    for table, meta in schema.items():
        words, outgoing = _words(table), is_outgoing(table)
        for column in meta.get("columns", []):
            name, kind = column.get("name", ""), column.get("type", "")
            key = _norm(name)
            if DATE.search(kind):
                found["date"].append(_candidate(table, name))
            if not NUMERIC.search(kind):
                continue
            if not outgoing and not NOT_MONEY.search(key) and (
                key in REVENUE_TOTALS or key.endswith(("_revenue", "_sales"))
                or (key in CONTEXT_TOTALS + ("amount",) and words & INCOMING)
            ):
                found["revenue"].append(_candidate(table, name))
                totals_tables.add(table)
            for role, names in OTHER.items():
                if key in names or (role == "operating_expenses" and key == "amount"
                                    and words & {"expense", "expenses", "overheads"}):
                    found[role].append(_candidate(table, name))

    # Derived amounts: price or cost per unit times the quantity actually sold.
    cogs_tables = {c["table"] for c in found["cogs"]}
    for table, meta in schema.items():
        quantities = _columns(meta, QUANTITY)
        if not quantities or is_outgoing(table):
            continue
        for role, names, have in (("revenue", UNIT_PRICE, totals_tables), ("cogs", UNIT_COST, cogs_tables)):
            if table in have:
                continue
            own = _columns(meta, names)
            for quantity in quantities:
                for column in own:
                    found[role].append(_candidate(table, column, multiply=(table, quantity)))
                if own:
                    continue
                for parent, parent_meta in schema.items():
                    link = parent != table and _link(schema, table, parent)
                    if link:
                        for column in _columns(parent_meta, names):
                            found[role].append(_candidate(
                                parent, column, multiply=(table, quantity),
                                join=(table, link[0], parent, link[1])))

    result = {}
    for role, items in found.items():
        chosen = (confirmed or {}).get(role)
        picked = [c for c in items if c["label"] == chosen]
        if picked:
            selected = picked[0]
        else:
            # A denormalized Sales_Data reporting table may intentionally repeat
            # the same line items exposed by Order_Items. Prefer that canonical
            # reporting table when it exists; never aggregate both copies.
            reporting = [c for c in items if _norm(c["table"].rsplit(".", 1)[-1]) == "sales_data"]
            if len(reporting) == 1:
                selected = reporting[0]
            elif len(items) == 1:
                selected = items[0]
            else:
                selected = None
        result[role] = {"selected": selected, "needs_confirmation": bool(items) and not selected,
                        "candidates": items}
    return result


def financial_metric_gaps(fields: dict[str, Any]) -> dict[str, list[str]]:
    """Return explicit prerequisites for each requested financial metric."""
    have = {k for k, v in fields.items() if v.get("selected")}
    return {
        "revenue": [] if "revenue" in have else ["revenue amount or unit price × quantity"],
        "cogs": [] if "cogs" in have else ["cost-of-goods amount or unit cost × quantity"],
        "gross_profit": [x for x in ("revenue", "cogs") if x not in have],
        "gross_margin": [x for x in ("revenue", "cogs") if x not in have],
        "operating_expenses": [] if "operating_expenses" in have else ["operating-expense amount"],
        "net_profit": [x for x in ("revenue", "cogs", "operating_expenses") if x not in have],
        "net_margin": [x for x in ("revenue", "cogs", "operating_expenses") if x not in have],
        "tax": [] if "tax" in have else ["tax amount"],
        "receivables": [] if "receivables" in have else ["accounts-receivable balance or transactions"],
        "payables": [] if "payables" in have else ["accounts-payable balance or transactions"],
        "cash_flow": [x for x in ("cash_in", "cash_out") if x not in have],
    }


def _quote(identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier or "\x00" in identifier:
        raise ValueError("Invalid SQL identifier")
    return '"' + identifier.replace('"', '""') + '"'


def _table(name: str) -> str:
    return ".".join(map(_quote, name.split(".", 1)))


def _date_column(schema, table):
    dates = [c["name"] for c in schema[table].get("columns", []) if DATE.search(c.get("type", ""))]
    preferred = [d for d in dates if _norm(d) in ("order_date", "sale_date", "invoice_date",
                                                  "transaction_date", "expense_date")]
    for choice in (preferred, dates):
        if len(choice) == 1:
            return choice[0]
    return None


def measure_sql(schema, item, period=None) -> str:
    """One aggregate per measure, so joining measures can never double count."""
    table, column = item["table"], item["column"]
    base = item["multiply"][0] if item.get("multiply") else table
    joins, value = [], f"{_table(table)}.{_quote(column)}"
    if item.get("multiply"):
        value += f" * {_table(base)}.{_quote(item['multiply'][1])}"
    if item.get("join"):
        child, child_col, parent, parent_col = item["join"]
        joins.append((parent, f"{_table(child)}.{_quote(child_col)} = {_table(parent)}.{_quote(parent_col)}"))
    select = f"SUM({value}) AS v"
    if period:
        owner, date = base, _date_column(schema, base)
        if not date:  # line tables usually take their date from the header row
            for parent in schema:
                link = parent != base and _link(schema, base, parent)
                if link and _date_column(schema, parent):
                    owner, date = parent, _date_column(schema, parent)
                    if parent not in [j[0] for j in joins]:
                        joins.append((parent, f"{_table(base)}.{_quote(link[0])} = {_table(parent)}.{_quote(link[1])}"))
                    break
        if not date:
            raise ValueError(f"I can't tell which date column to use for {base}.")
        select = f"date_trunc('{PERIODS[period]}', {_table(owner)}.{_quote(date)}) AS period_start, " + select
    sql = f"SELECT {select} FROM {_table(base)}"
    sql += "".join(f" LEFT JOIN {_table(t)} ON {on}" for t, on in joins)
    return sql + (" GROUP BY 1" if period else "")


def build_financial_sql(schema, measures: dict, metric: str, period=None) -> str:
    """measures maps revenue / cogs / operating_expenses to chosen candidates."""
    ctes = ", ".join(f"{role} AS ({measure_sql(schema, item, period)})" for role, item in measures.items())
    value = {role: f"COALESCE({role}.v, 0)" for role in measures}
    columns = [f"{value[role]} AS {role}" for role in measures]
    if metric in ("gross_profit", "gross_margin", "net_profit"):
        profit = " - ".join(value[r] for r in ("revenue", "cogs", "operating_expenses") if r in measures)
        columns.append(f"{profit} AS {'net_profit' if metric == 'net_profit' else 'gross_profit'}")
        if metric == "gross_margin":
            columns.append(f"100.0 * ({profit}) / NULLIF({value['revenue']}, 0) AS gross_margin_pct")
    names = list(measures)
    if not period:
        return f"WITH {ctes} SELECT {', '.join(columns)} FROM {' CROSS JOIN '.join(names)}"
    periods = " UNION ".join(f"SELECT period_start FROM {n}" for n in names)
    joins = "".join(f" LEFT JOIN {n} ON {n}.period_start = p.period_start" for n in names)
    return (f"WITH {ctes}, p AS ({periods}) SELECT p.period_start, {', '.join(columns)} "
            f"FROM p{joins} WHERE p.period_start IS NOT NULL ORDER BY 1")


def build_financial_overview_sql(schema: dict, measures: dict[str, dict]) -> str:
    """Build one independent PostgreSQL aggregate per available measure.

    Missing measures stay NULL (not zero); each measure is aggregated before
    it is combined, preventing row multiplication across unrelated tables.
    """
    if not measures:
        raise ValueError("No financial measures could be identified in the schema.")
    ctes = []
    for role, item in measures.items():
        ctes.append(f"{role} AS ({measure_sql(schema, item)})")
    from_sql = " CROSS JOIN ".join(measures)
    revenue = "revenue.v" if "revenue" in measures else "NULL::numeric"
    cogs = "cogs.v" if "cogs" in measures else "NULL::numeric"
    opex = "operating_expenses.v" if "operating_expenses" in measures else "NULL::numeric"
    gross = f"({revenue}) - ({cogs})" if {"revenue", "cogs"}.issubset(measures) else "NULL::numeric"
    net = (f"({gross}) - ({opex})" if {"revenue", "cogs", "operating_expenses"}.issubset(measures)
           else "NULL::numeric")
    total_expenses = (f"({cogs}) + ({opex})" if {"cogs", "operating_expenses"}.issubset(measures)
                      else "NULL::numeric")
    return (
        f"WITH {', '.join(ctes)} SELECT "
        f"{revenue} AS total_revenue, {cogs} AS total_cogs, "
        f"{opex} AS total_operating_expenses, {total_expenses} AS total_expenses, "
        f"{gross} AS gross_profit, "
        f"100.0 * ({gross}) / NULLIF(({revenue}), 0) AS gross_margin_pct, "
        f"{net} AS net_profit, "
        f"100.0 * ({net}) / NULLIF(({revenue}), 0) AS net_margin_pct "
        f"FROM {from_sql}"
    )


def _financial_overview_requested(question: str) -> bool:
    text = " ".join(re.findall(r"[a-z0-9]+", str(question).casefold()))
    words = set(text.split())
    has_overview = ("overall" in words or "business performance" in text
                    or "financial performance" in text or "company performance" in text)
    requested_metrics = words & {"revenue", "sales", "expenses", "expense", "profit", "loss", "margin", "cogs"}
    return has_overview and len(requested_metrics) >= 2


def sql_violations(sql: str, question: str) -> str:
    """Why generated SQL would report wrong money figures, or ""."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return ""
    words = set(re.findall(r"[a-z]+", question.casefold()))
    revenue_only = bool(words & {"revenue", "sales", "income"}) and not words & {
        "cost", "costs", "expense", "expenses", "spend", "purchase", "purchases", "profit", "margin", "refunds"}
    for total in tree.find_all(exp.Sum):
        select = total.find_ancestor(exp.Select)
        tables = list(select.find_all(exp.Table)) if select else []
        aliases = {t.alias_or_name: t.name for t in tables}
        names = {_norm(c.name) for c in total.find_all(exp.Column)}
        if not total.find(exp.Mul) and names & set(UNIT_COST + UNIT_PRICE):
            return "Never SUM a per-unit cost or price. Multiply it by the quantity first."
        alias = total.find_ancestor(exp.Alias)
        labelled = bool(alias and re.search(r"revenue|sales|income", alias.alias.casefold()))
        if not (labelled or revenue_only):
            continue
        for column in total.find_all(exp.Column):
            source = aliases.get(column.table) if column.table else (tables[0].name if len(tables) == 1 else None)
            if source and is_outgoing(source):
                return f"{source} records money going out and must not be counted as revenue."
    return ""


_SIMPLE = re.compile(
    r"(?:(?:show|give|calculate|get|what is|whats|what are)(?: me)? )?(?:my |the |our )?(?:total )?"
    r"(revenue|sales|cogs|cost of goods sold|gross profit|gross margin|net profit|profit)"
    r"(?: (by month|monthly|per month|by quarter|quarterly|per quarter|by year|yearly|per year))?")


def plan_financial_query(question: str, schema: dict, confirmed: dict | None = None) -> dict:
    """Returns {} or one of: unsupported, clarify (with role and options), sql, hint."""
    words = set(re.findall(r"[a-z]+", question.casefold()))
    profit = words & {"profit", "profitability", "margin", "margins", "loss", "losses", "unprofitable"}
    revenue = words & {"revenue", "sales", "income", "earnings"}
    cogs = words & {"cogs"} or "cost of goods" in question.casefold()
    expenses = words & {"expense", "expenses", "cost", "costs", "spend", "spending", "expenditure"}
    if not (profit or revenue or cogs or expenses):
        return {}
    fields = discover_financial_fields(schema, confirmed)
    if _financial_overview_requested(question):
        roles = ("revenue", "cogs", "operating_expenses")
        measures = {role: fields[role]["selected"] for role in roles if fields[role]["selected"]}
        gaps = {}
        for role in roles:
            info = fields[role]
            if info["selected"]:
                continue
            if info["needs_confirmation"]:
                gaps[role] = "Ambiguous mapping; confirmation required: " + "; ".join(
                    item["label"] for item in info["candidates"]
                )
            else:
                gaps[role] = "Insufficient data: no reliable " + role.replace("_", " ") + " measure was found."
        if not measures:
            return {"unsupported": "I couldn't identify any reliable financial measures. " + " ".join(gaps.values())}
        try:
            return {
                "sql": build_financial_overview_sql(schema, measures),
                "explanation": "; ".join(f"{role}: {item['label']}" for role, item in measures.items()),
                "financial_gaps": gaps,
                "financial_sources": {role: item["label"] for role, item in measures.items()},
                "financial_overview": True,
            }
        except ValueError as error:
            return {"unsupported": str(error)}
    needed = (["revenue"] if profit or revenue else []) + (["cogs"] if profit or cogs else [])
    if words & {"net"} and profit:
        needed.append("operating_expenses")
    elif profit and not words & {"gross"} and fields["operating_expenses"]["candidates"]:
        needed.append("operating_expenses")
    for role in needed:
        label = role.replace("_", " ")
        if not fields[role]["candidates"]:
            return {"unsupported": f"I can't calculate this reliably because I found no {label} measure "
                                   "in the connected tables. Purchases are never counted as revenue."}
        if fields[role]["needs_confirmation"]:
            options = [c["label"] for c in fields[role]["candidates"]]
            return {"role": role, "options": options,
                    "clarify": f"Which of these is your {label}? Reply with one: " + "; ".join(options)}
    if expenses and not (profit or revenue or cogs):
        money = re.compile(r"(amount|cost|expense|total|spend)")
        if not any(NUMERIC.search(c.get("type", "")) and money.search(_norm(c["name"]))
                   for meta in schema.values() for c in meta.get("columns", [])):
            return {"unsupported": "I found no cost or expense amounts in the connected tables."}
    measures = {role: fields[role]["selected"] for role in needed}
    plain = " ".join(re.findall(r"[a-z]+", question.casefold()))
    simple = _SIMPLE.fullmatch(plain)
    if not simple or not measures:
        hint = "; ".join(f"{role} = {item['label']}" for role, item in measures.items())
        return {"hint": f"Use these confirmed financial columns: {hint}."} if hint else {}
    asked = simple[1]
    metric = {"sales": "revenue", "cost of goods sold": "cogs", "gross profit": "gross_profit",
              "gross margin": "gross_margin", "net profit": "net_profit"}.get(asked, asked)
    if metric == "profit":
        metric = "net_profit" if "operating_expenses" in measures else "gross_profit"
    period = next((v for k, v in (("month", "monthly"), ("quarter", "quarterly"), ("year", "yearly"))
                   if simple[2] and k in simple[2]), None)
    try:
        return {"sql": build_financial_sql(schema, measures, metric, period),
                "explanation": "; ".join(f"{r}: {c['label']}" for r, c in measures.items())}
    except ValueError as error:
        return {"unsupported": str(error)}


def build_period_financial_sql(
    *, schema_name: str, table_name: str, date_column: str,
    revenue_expression: str, cogs_expression: str,
    operating_expense_expression: str, period: str = "monthly",
) -> str:
    """Build a single PostgreSQL aggregate query; expressions must be trusted
    compiler output, never raw user text. Identifiers are quoted here.
    """
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    table = f"{_quote(schema_name)}.{_quote(table_name)}"
    day = f"{_quote(date_column)}"
    bucket = f"date_trunc('{PERIODS[period]}', {day})"
    revenue = f"SUM({revenue_expression})"
    cogs = f"SUM({cogs_expression})"
    opex = f"SUM({operating_expense_expression})"
    return f"""
SELECT {bucket} AS period_start,
       {revenue} AS revenue,
       {cogs} AS cogs,
       ({revenue}) - ({cogs}) AS gross_profit,
       100.0 * (({revenue}) - ({cogs})) / NULLIF(({revenue}), 0) AS gross_margin_pct,
       {opex} AS operating_expenses,
       (({revenue}) - ({cogs}) - ({opex})) AS net_profit,
       100.0 * (({revenue}) - ({cogs}) - ({opex})) / NULLIF(({revenue}), 0) AS net_margin_pct
FROM {table}
WHERE {day} IS NOT NULL
GROUP BY 1
ORDER BY 1
""".strip()
