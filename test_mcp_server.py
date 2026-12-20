"""Тести MCP-сервера: чисті функції *_payload() + реєстрація tools через API FastMCP."""
import json

from mcp_server import (EXPORT_DIR, calculate_kpis_payload, detect_sales_anomalies_payload, export_dashboard_payload,
                        load_sales_data_payload, mcp)


async def test_tools_and_resource_registered():
    assert {t.name for t in await mcp.list_tools()} == {"load_sales_data", "calculate_kpis", "detect_sales_anomalies",
                                                        "export_dashboard"}
    assert "sales://schema" in {str(r.uri) for r in await mcp.list_resources()}


def test_kpis_and_argument_validation():
    kpi = calculate_kpis_payload("2026-Q3", "revenue", "region")
    assert kpi["total"] == sum(kpi["by_region"].values()) and "qoq_change_pct" in kpi
    assert "error" in calculate_kpis_payload("2026-Q5", "revenue")                 # неіснуючий квартал
    assert "error" in calculate_kpis_payload("2026-Q3", "customer_emails")         # метрика поза allowlist
    assert "error" in load_sales_data_payload("2026-Q3", group_by="client_id")


def test_anomalies_found_only_where_planted():
    cancel = detect_sales_anomalies_payload("2026-Q3", "cancel_rate", "channel")["anomalies"]
    assert [a["channel"] for a in cancel] == ["mobile"] and cancel[0]["direction"] == "spike"
    conversion = detect_sales_anomalies_payload("2026-Q3", "conversion_rate", "channel", method="iqr")["anomalies"]
    assert [a["channel"] for a in conversion] == ["web"]
    assert detect_sales_anomalies_payload("2026-Q2", "revenue", "region")["anomalies"] == []   # спокійний квартал


async def test_export_only_aggregates_and_valid_format():
    assert "error" in export_dashboard_payload("2026-Q3", "xlsx")
    result = await mcp.call_tool("export_dashboard", {"period": "2026-Q3", "format": "csv"})
    blocks = result[0] if isinstance(result, tuple) else result
    data = json.loads(blocks[0].text)
    header = (EXPORT_DIR / data["file"]).read_text(encoding="utf-8").splitlines()[0]
    assert data["status"] == "exported"
    assert header == "region,revenue,orders,avg_ticket,conversion_rate,cancel_rate"   # лише агрегати по регіонах
