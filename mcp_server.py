"""MCP-сервер для аналізу продажів брокерських послуг."""
import csv
import json
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from dashboard_export import write_csv, write_pdf, write_png

ROOT = Path(__file__).resolve().parent
DATA_PATH = ROOT / "data" / "broker_sales.csv"
EXPORT_DIR = ROOT / "exports"

METRICS = {
    "revenue": "комісійний дохід платформи, USD",
    "orders": "кількість ордерів клієнтів («замовлення»)",
    "avg_ticket": "середній розмір ордера, USD («середній чек»)",
    "conversion_rate": "частка активних клієнтів, що зробили хоча б одну угоду («конверсія»)",
    "cancel_rate": "частка скасованих ордерів",
}
GROUP_BY = {"region", "channel", "ticker"}
FORMATS = {"pdf", "png", "csv"}
PERIOD_RE = re.compile(r"^\d{4}-Q[1-4]$")
# Мінімальне відхилення для аномалії (%)
MIN_CHANGE_PCT = 10

mcp = FastMCP(name="sales_dashboard", instructions="Агреговані продажі брокерських послуг (синтетичні дані).",
              log_level="WARNING")


def load_rows() -> list[dict]:
    with DATA_PATH.open(encoding="utf-8") as f:
        return [{**r, **{k: int(r[k]) for k in ("active_clients", "traders", "orders", "volume_usd", "revenue_usd",
                                                 "cancelled_orders")}}
                for r in csv.DictReader(f)]


ROWS = load_rows()
PERIODS = sorted({r["period"] for r in ROWS})


def metric_value(rows: list[dict], metric: str) -> float:
    """Агрегує метрику по набору рядків. Частки рахуємо через суми, а не середнє часток."""
    orders = sum(r["orders"] for r in rows)
    if metric == "revenue":
        return float(sum(r["revenue_usd"] for r in rows))
    if metric == "orders":
        return float(orders)
    if metric == "avg_ticket":
        return sum(r["volume_usd"] for r in rows) / orders if orders else 0.0
    if metric == "conversion_rate":
        active = sum(r["active_clients"] for r in rows)
        return sum(r["traders"] for r in rows) / active if active else 0.0
    if metric == "cancel_rate":
        return sum(r["cancelled_orders"] for r in rows) / orders if orders else 0.0
    raise ValueError(metric)


def _check(period: str | None = None, metric: str | None = None, group_by: str | None = None) -> str:
    """Валідація аргументів на сервері (незалежно від guardrails агента). Повертає текст помилки або ''."""
    if period is not None and (not PERIOD_RE.match(period) or period not in PERIODS):
        return f"Некоректний період {period!r}. Доступні: {PERIODS}"
    if metric is not None and metric not in METRICS:
        return f"Невідома метрика {metric!r}. Дозволені: {sorted(METRICS)}"
    if group_by is not None and group_by not in GROUP_BY:
        return f"group_by має бути одним із {sorted(GROUP_BY)}"
    return ""


def _round(metric: str, value: float) -> float:
    return round(value, 4) if metric.endswith("_rate") else round(value, 2)


def _groups(period: str, group_by: str) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for r in ROWS:
        if r["period"] == period:
            groups.setdefault(r[group_by], []).append(r)
    return groups


# --- Чиста бізнес-логіка ---
def load_sales_data_payload(period: str, group_by: str = "region") -> dict:
    error = _check(period=period, group_by=group_by)
    if error:
        return {"error": error}
    groups = _groups(period, group_by)
    return {
        "period": period, "group_by": group_by,
        "segments_in_period": sum(len(v) for v in groups.values()),
        "groups": {g: {"active_clients": sum(r["active_clients"] for r in rows), "orders": sum(r["orders"] for r in rows),
                       "revenue_usd": sum(r["revenue_usd"] for r in rows)} for g, rows in groups.items()},
        "available_periods": PERIODS,
    }


def calculate_kpis_payload(period: str, metric: str, group_by: str = "region") -> dict:
    error = _check(period=period, metric=metric, group_by=group_by)
    if error:
        return {"error": error}
    rows = [r for r in ROWS if r["period"] == period]
    total = metric_value(rows, metric)
    result = {"period": period, "metric": metric, "description": METRICS[metric], "total": _round(metric, total),
              "by_" + group_by: {g: _round(metric, metric_value(rs, metric)) for g, rs in _groups(period, group_by).items()}}
    idx = PERIODS.index(period)
    if idx > 0:                       # зміна до попереднього кварталу
        prev = metric_value([r for r in ROWS if r["period"] == PERIODS[idx - 1]], metric)
        result["qoq_change_pct"] = round((total - prev) / prev * 100, 1) if prev else None
    return result


def detect_sales_anomalies_payload(period: str, metric: str, group_by: str = "region", method: str = "zscore") -> dict:
    """Порівнює значення кожної групи в періоді з її ж історією за попередні квартали."""
    error = _check(period=period, metric=metric, group_by=group_by)
    if error:
        return {"error": error}
    if method not in ("zscore", "iqr"):
        return {"error": "method має бути zscore або iqr"}
    history_periods = PERIODS[:PERIODS.index(period)]
    if len(history_periods) < 4:
        return {"error": "Для пошуку аномалій потрібно щонайменше 4 попередні квартали."}
    anomalies, checked = [], 0
    for group, rows in _groups(period, group_by).items():
        current = metric_value(rows, metric)
        history = [metric_value([r for r in ROWS if r["period"] == p and r[group_by] == group], metric)
                   for p in history_periods]
        checked += 1
        base = statistics.mean(history)
        if method == "zscore":
            std = statistics.stdev(history)
            # історія без коливань: будь-яке відхилення — аномалія (score умовно ±99)
            score = (current - base) / std if std else (0.0 if current == base else 99.0 * (1 if current > base else -1))
            flagged = abs(score) >= 3
        else:
            q1, _, q3 = statistics.quantiles(history, n=4)
            iqr = q3 - q1
            low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
            flagged = current < low or current > high
            score = 0.0 if not flagged else ((current - (high if current > high else low)) / iqr if iqr else 99.0)
        # від нульової бази зміну у % порахувати не можна — вважаємо її максимальною
        change = (current - base) / base * 100 if base else (0.0 if current == 0 else 100.0)
        if flagged and abs(change) >= MIN_CHANGE_PCT:
            anomalies.append({group_by: group, "value": _round(metric, current), "history_mean": _round(metric, base),
                              "change_pct": round(change, 1),
                              "score": round(score, 2), "direction": "spike" if current > base else "drop"})
    return {"period": period, "metric": metric, "group_by": group_by, "method": method,
            "groups_checked": checked, "anomalies": anomalies}


def export_dashboard_payload(period: str, format: str) -> dict:
    """РИЗИКОВА ДІЯ: формує файл дашборда. Виклик лише після підтвердження людини."""
    error = _check(period=period)
    if error:
        return {"error": error}
    if format not in FORMATS:
        return {"error": f"format має бути одним із {sorted(FORMATS)}"}
    regions = _groups(period, "region")
    rows = [{"region": g, **{m: _round(m, metric_value(rs, m)) for m in METRICS}} for g, rs in regions.items()]
    EXPORT_DIR.mkdir(exist_ok=True)
    path = EXPORT_DIR / f"dashboard_{period}.{format}"
    if format == "csv":
        write_csv(path, rows)
    elif format == "pdf":
        write_pdf(path, [f"Sales dashboard {period} (synthetic data)"] +
                  [f"{i + 1}. revenue={r['revenue']:.0f} orders={r['orders']:.0f} conversion={r['conversion_rate']:.2%} "
                   f"cancel={r['cancel_rate']:.2%}" for i, r in enumerate(rows)])
    else:
        write_png(path, [r["revenue"] for r in rows])
    return {"status": "exported", "file": path.name, "format": format, "regions": len(rows),
            "exported_at": datetime.now(timezone.utc).isoformat()}


# --- MCP tools ---
def _safe(fn, *args) -> str:
    try:
        return json.dumps(fn(*args), ensure_ascii=False)
    except Exception as e:       # сервер не падає через один кривий виклик
        return json.dumps({"error": f"Внутрішня помилка: {type(e).__name__}"}, ensure_ascii=False)


@mcp.tool()
def load_sales_data(period: str, group_by: str = "region") -> str:
    """Завантажує агреговані продажі за квартал: активні клієнти, ордери, дохід по групах.

    Args:
        period: Квартал у форматі YYYY-Qn, наприклад 2026-Q3.
        group_by: region | channel | ticker.
    """
    return _safe(load_sales_data_payload, period, group_by)


@mcp.tool()
def calculate_kpis(period: str, metric: str, group_by: str = "region") -> str:
    """Рахує KPI за квартал: загальне значення, розріз по групах і зміну до попереднього кварталу.

    Args:
        period: Квартал YYYY-Qn.
        metric: revenue | orders | avg_ticket | conversion_rate | cancel_rate.
        group_by: region | channel | ticker.
    """
    return _safe(calculate_kpis_payload, period, metric, group_by)


@mcp.tool()
def detect_sales_anomalies(period: str, metric: str, group_by: str = "region", method: str = "zscore") -> str:
    """Шукає аномалії: значення групи в кварталі порівнюється з її історією (z-score ≥ 3 або поза IQR).

    Args:
        period: Квартал YYYY-Qn (потрібно ≥ 4 попередні квартали).
        metric: revenue | orders | avg_ticket | conversion_rate | cancel_rate.
        group_by: region | channel | ticker.
        method: zscore | iqr.
    """
    return _safe(detect_sales_anomalies_payload, period, metric, group_by, method)


@mcp.tool()
def export_dashboard(period: str, format: str) -> str:
    """РИЗИКОВА ДІЯ: експортує дашборд кварталу у файл. Потребує підтвердження людини (HITL).

    Args:
        period: Квартал YYYY-Qn.
        format: pdf | png | csv.
    """
    return _safe(export_dashboard_payload, period, format)


@mcp.resource("sales://schema")
def schema_resource() -> str:
    """Довідник метрик, дозволених розрізів і форматів експорту."""
    return json.dumps({"metrics": METRICS, "group_by": sorted(GROUP_BY), "formats": sorted(FORMATS),
                       "periods": PERIODS}, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="stdio")
