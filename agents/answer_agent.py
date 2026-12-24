class AnswerAgent:
    """Writes a short, friendly reply for query results.

    The rows themselves are shown in the results table, so the text never
    repeats them. Everything is produced locally: no row values are sent to
    an LLM.
    """

    @staticmethod
    def _format_metrics(metrics):
        parts = []
        for name, value in metrics.items():
            label = str(name).replace("_", " ")
            if isinstance(value, bool):
                value_text = str(value)
            elif isinstance(value, float):
                value_text = f"{value:,.2f}"
            elif isinstance(value, int):
                value_text = f"{value:,}"
            else:
                value_text = str(value)
            parts.append(f"{label}: {value_text}")
        return "; ".join(parts)

    def run(self, row_count, rows, metrics=None, analytics_message="", question=""):
        metrics = metrics or {}
        if metrics:
            summary = self._format_metrics(metrics)
            if analytics_message:
                return f"Here is what I calculated. {analytics_message} {summary}"
            return f"Here is what I calculated. {summary}"

        if not rows:
            return (
                "I looked through the connected data, but I couldn't find "
                "a matching record."
            )

        if row_count == 1 and len(rows) == 1:
            return "Here is the record I found."

        if row_count > len(rows):
            return (
                f"Here are the first {len(rows):,} of {row_count:,} records."
            )
        return f"Here are the {row_count:,} records I found."
