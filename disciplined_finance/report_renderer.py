from __future__ import annotations

import html
from pathlib import Path
from typing import Any


def render_html(report: dict[str, Any], output_path: str | Path) -> Path:
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    bars = []
    maximum = max((int(item["amount_minor"]) for item in report["categories"]), default=1)
    for item in report["categories"][:10]:
        width = max(2, int(int(item["amount_minor"]) / maximum * 100))
        bars.append(
            f"<div><span>{html.escape(item['name'])}</span><b style='width:{width}%'>{item['amount_minor']}</b></div>"
        )
    body = "\n".join(bars) or "<p>本周期暂无支出分类。</p>"
    output.write_text(
        f"""<!doctype html><meta charset="utf-8"><title>账本报告</title>
        <style>body{{font-family:system-ui;margin:24px;color:#223}} b{{display:inline-block;background:#4f8cff;color:white;margin:4px;padding:4px;border-radius:4px}} span{{display:inline-block;width:5em}}</style>
        <h1>账本报告｜{html.escape(str(report['label']))}</h1><p>收入 {report['income_minor']} · 支出 {report['expense_minor']} · 净现金流 {report['net_cashflow_minor']}</p>
        <h2>支出分类</h2>{body}""",
        encoding="utf-8",
    )
    return output

