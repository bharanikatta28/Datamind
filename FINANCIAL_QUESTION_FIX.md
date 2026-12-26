# Financial question handling fix

This release improves financial intent and source handling for product rankings, employee rankings, monthly performance and business-wide profit/expense questions.

- Customer-linked purchase/order records can be valid revenue sources when foreign-key relationships establish that customers are purchasing from the business. Supplier/procurement purchases remain money-out.
- Normalized transaction-line sources are selected using PK/FK evidence rather than hardcoded table names.
- Discount treatment is value-profiled to avoid deducting discounts twice.
- Ranking basis is separate from display metrics: “based on revenue, show profit” ranks by revenue while returning gross profit.
- Product results include quantity; employee results include a name, department and distinct order count.
- Monthly performance returns revenue, gross profit, margin and revenue growth.
- Department expense results are returned separately from one company-level financial summary.
- SQL validation receives schema context so it can distinguish customer purchases from supplier purchases.

See the accompanying `Datamind-financial-question-fix-report.md` for validation details and limitations. Live PostgreSQL and LLM-provider workflows still require testing in the target environment.
