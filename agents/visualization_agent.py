from pathlib import Path

import plotly.express as px

# Recolors the chart to match the app theme (sent in the URL hash or by message).
_THEME_SCRIPT = """
var chart = document.getElementById('{plot_id}');
function paint(t) {
  var d = t === 'dark', bg = d ? '#1E293B' : '#FFFFFF', line = d ? '#334155' : '#E2E8F0';
  document.body.style.background = bg;
  Plotly.relayout(chart, {paper_bgcolor: bg, plot_bgcolor: bg,
    'font.color': d ? '#FFFFFF' : '#0F172A',
    'xaxis.gridcolor': line, 'yaxis.gridcolor': line,
    'xaxis.zerolinecolor': line, 'yaxis.zerolinecolor': line});
}
paint(location.hash.slice(1));
addEventListener('message', function (e) {
  if (e.data && e.data.datamindTheme) paint(e.data.datamindTheme);
});
"""
import pandas as pd


class VisualizationAgent:

    def __init__(self):
        self.output_dir = Path(__file__).resolve().parents[1] / "output"
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def run(
        self,
        data,
        chart_type="bar",
        x=None,
        y=None,
        output_path=None,
        z=None,
        color=None,
        title=None,
        x_title=None,
        y_title=None,
        value_format=None,
    ):

        if not isinstance(data, pd.DataFrame):

            data = pd.DataFrame(data)

        if data.empty:

            return None

        if x not in data.columns:

            raise ValueError("Invalid x column")

        if chart_type == "comparative":
            if not isinstance(y, (list, tuple)) or any(value not in data.columns for value in y):
                raise ValueError("Invalid comparative y columns")
        elif y not in data.columns:
            raise ValueError("Invalid y column")

        color_field = color if isinstance(color, str) and color in data.columns else None
        if chart_type == "bar":

            fig = px.bar(
                data,
                x=x,
                y=y,
                color=color_field,
                title=title or f"{y} by {x}"
            )

        elif chart_type == "line":

            fig = px.line(
                data,
                x=x,
                y=y,
                color=color_field,
                title=title or f"{y} trend"
            )

        elif chart_type == "pie":

            fig = px.pie(
                data,
                names=x,
                values=y,
                title=title or f"{y} distribution"
            )

        elif chart_type == "donut":
            fig = px.pie(data, names=x, values=y, hole=0.5, title=title or f"{y} distribution")

        elif chart_type == "area":
            fig = px.area(data, x=x, y=y, color=color_field, title=title or f"{y} trend")

        elif chart_type == "scatter":
            fig = px.scatter(data, x=x, y=y, color=color_field, title=title or f"{y} against {x}")

        elif chart_type == "histogram":
            fig = px.histogram(data, x=y, title=title or f"Spread of {y}")

        elif chart_type == "hbar":
            fig = px.bar(data, x=y, y=x, orientation="h", color=color_field, title=title or f"{y} by {x}")

        else:

            raise ValueError(
                "Unsupported chart type"
            )

        fig.update_layout(
            template="plotly_white",
            colorway=["#2563EB", "#60A5FA", "#1E40AF", "#94A3B8", "#93C5FD"],
            autosize=True,
            margin={"l": 60, "r": 30, "t": 70, "b": 60},
            legend_title_text=color or "Series",
            hoverlabel={"namelength": -1},
        )
        if chart_type != "heatmap":
            fig.update_xaxes(title_text=x_title or str(x).replace("_", " ").title(), automargin=True)
        fig.update_yaxes(title_text=(y_title or (z if chart_type == "heatmap" else
                                     (", ".join(y) if isinstance(y, (list, tuple)) else str(y).replace("_", " ").title()))),
                         automargin=True)
        value_prefix = ""
        if value_format == "percentage":
            fig.update_yaxes(tickformat=",.2f", ticksuffix="%")
            value_suffix = "%"
        elif value_format and value_format.startswith("currency:"):
            code = value_format.split(":", 1)[1].upper()
            prefixes = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CAD": "CA$", "AUD": "A$"}
            value_prefix = prefixes.get(code) or f"{code} "
            value_suffix = ""
            fig.update_yaxes(tickformat=",.2f", tickprefix=value_prefix)
        elif value_format in {"currency", "number"}:
            value_suffix = ""
            fig.update_yaxes(tickformat=",.2f")
        else:
            value_suffix = ""

        # Keep labels and hover values consistent with axis formatting. Pie and
        # donut charts do not have a numeric y-axis, so format their hover text
        # explicitly rather than leaving raw, unlabelled currency/percentages.
        if chart_type in {"pie", "donut"}:
            fig.update_traces(
                hovertemplate=f"%{{label}}<br>{value_prefix}%{{value:,.2f}}{value_suffix}<extra></extra>"
            )
        elif chart_type == "bar":
            fig.update_traces(hovertemplate=f"%{{x}}<br>{value_prefix}%{{y:,.2f}}{value_suffix}<extra></extra>")
        elif chart_type == "hbar":
            fig.update_traces(hovertemplate=f"%{{y}}<br>{value_prefix}%{{x:,.2f}}{value_suffix}<extra></extra>")
        elif chart_type == "line":
            fig.update_traces(hovertemplate=f"%{{x}}<br>{value_prefix}%{{y:,.2f}}{value_suffix}<extra></extra>")
        elif chart_type in {"area", "scatter"}:
            fig.update_traces(hovertemplate=f"%{{x}} / %{{y}}<br>{value_prefix}%{{y:,.2f}}{value_suffix}<extra></extra>")

        output_path = Path(output_path or self.output_dir / "data_chart.html")
        output_path.parent.mkdir(parents=True, exist_ok=True)

        fig.write_html(
            str(output_path),
            include_plotlyjs=True,
            post_script=_THEME_SCRIPT
        )

        return str(output_path)