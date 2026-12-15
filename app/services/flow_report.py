"""Self-contained, read-only AXIS comparison reports."""

from html import escape
from math import isfinite

_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#09111d;color:#eaf1fc;font:15px/1.55 system-ui,"PingFang SC",sans-serif}
main{max-width:1240px;margin:auto;padding:36px 4% 54px;overflow-wrap:anywhere}
header{border-top:3px solid #61e1c6;padding-top:20px}
header b{color:#61e1c6;letter-spacing:.15em;font-size:13px}
h1{font-size:clamp(24px,4vw,36px);line-height:1.3;margin:10px 0}
p,small,thead{color:#a7b9d2}
p{margin:6px 0;max-width:80ch;white-space:pre-line}
h2{font-size:19px;margin:32px 0 12px}
table{width:100%;border-spacing:0;background:#111e30;border:1px solid #273952;
 border-radius:12px;overflow:hidden;font-variant-numeric:tabular-nums}
td,th{text-align:right;padding:14px 10px}
th{font-weight:600}
th:first-child{text-align:left}
thead{background:#192a40;font-size:13px}
tbody th{max-width:160px}
td{white-space:nowrap}
tbody tr+tr>*{border-top:1px solid #273952}
small{font-size:13px;display:block;font-weight:400}
.gain{color:#68e3c5}.loss{color:#ff9b9e}.warn{color:#ffcf82}
footer{border-top:1px solid #273952;margin-top:30px;padding-top:12px;font-size:14px}
@media(max-width:1050px){
 main{padding:22px 4%}
 table,tbody{display:block;background:none;border:0}
 thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
 tbody tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px 8px;
  border:1px solid #273952;background:#111e30;padding:16px;border-radius:12px;margin-bottom:10px}
 tbody tr+tr>*{border:0}
 td,th{padding:0;text-align:left;white-space:normal}
 tbody th{grid-column:1/-1;max-width:none;font-size:17px}
 td:before{content:attr(data-label);display:block;color:#a7b9d2;font-size:12px}
}
"""


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _amount(value, *, signed=False):
    if not _number(value):
        return "—"
    sign = "-" if value < 0 else "+" if signed and value > 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _metric(row, key):
    value = row.get(key)
    if not _number(value):
        return "—"
    text = _amount(value, signed=key == "net")
    if key == "net":
        color = "gain" if value > 0 else "loss" if value < 0 else ""
        text = f'<strong class="{color}">{text}</strong>'
    pct = row.get("return_pct" if key == "net" else key + "_pct")
    if _number(pct):
        text += f"<small>{pct:,.2f}%</small>"
    return text


def _section(heading, results, labels):
    rows = [(key, results[key]) for key in labels if key in results]
    if not rows:
        return f"<h2>{escape(heading)}</h2><p>暂无记录</p>"
    marked = any(_number(row.get("marked_drawdown")) and row.get("n") for _, row in rows)
    heads = ["持仓方案", "扣费净收益", "净收益差额", "手续费", "已平仓最大回撤", "回撤差额"]
    if marked:
        heads.append("分钟最大回撤（含浮盈亏）")
    heads += ["第二笔开仓", "已定价 / 未定价"]
    out = [f"<section><h2>{escape(heading)}</h2><table><thead><tr>"]
    out.extend(f'<th scope="col">{name}</th>' for name in heads)
    out.append("</tr></thead><tbody>")
    base = results.get("single", {})
    for key, info in rows:
        label = escape(labels[key])
        if info.get("missing"):
            held = info.get("unresolved")
            cost = f" · 累计未定价权利金 {_amount(held)}" if _number(held) else ""
            label += f'<small class="warn">有未定价记录{cost}</small>'
        elif info.get("delayed"):
            label += f'<small class="warn">{int(info["delayed"])} 笔延后离场</small>'
        elif info.get("n") == 0:
            label += "<small>无入场记录</small>"
        row = info if info.get("n") else {}
        delta = {}
        if key != "single" and base.get("n") and row.get("comparable"):
            delta = row
        cells = [
            _metric(row, "net"),
            _amount(delta.get("net_delta"), signed=True),
            _amount(row.get("fees")),
            _metric(row, "drawdown"),
            _amount(delta.get("drawdown_delta"), signed=True),
        ]
        if marked:
            cells.append(_metric(row, "marked_drawdown"))
        extra, priced, missing = (
            str(info[k]) if _number(info.get(k)) else "—" for k in ("overlaps", "n", "missing")
        )
        if info.get("missing"):
            missing = f'<span class="warn">{missing}</span>'
        cells.extend([extra, f"{priced} / {missing}"])
        out.append(f'<tr><th scope="row">{label}</th>')
        out.extend(
            f'<td data-label="{name}">{value}</td>'
            for name, value in zip(heads[1:], cells, strict=True)
        )
        out.append("</tr>")
    return "".join(out) + "</tbody></table></section>"


def html_report(title: str, note: str, sections: list[tuple[str, dict]]) -> str:
    """Render the provided comparisons without filling gaps or recomputing results."""
    from app.services.flow_portfolio import LABELS

    title = escape(title)
    content = "".join(_section(heading, results, LABELS) for heading, results in sections)
    marks_note = (
        "分钟最大回撤包含浮动盈亏与预计平仓费用。"
        if any(
            _number(r.get("marked_drawdown")) and r.get("n")
            for _, data in sections
            for r in data.values()
        )
        else ""
    )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · AXIS</title><style>{_STYLE}</style></head>
<body><main><header><b>AXIS / FLOW</b><h1>{title}</h1><p>{escape(note)}</p></header>
{content}
<footer>
<p>金额以美元计，均为研究估算，不代表实际成交。净收益已扣除估计手续费。</p>
<p>差额均相对同组单持仓。回撤差额为正表示已平仓最大回撤更大。</p>
<p>{marks_note}已平仓回撤按整笔结束时的账户余额计算。</p>
<p>未定价记录不计入盈亏和回撤。缺价时仅列已定价小计，暂停比较差额。横线表示无可用数据或不适用。</p>
</footer></main></body></html>"""
