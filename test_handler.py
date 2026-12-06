import pytest
from decimal import Decimal
from handler import execute_action, handle_webhook

def test_compute_settlement_fee_primary_sample():
    payload = {
        "gross_amount": 12500.75,
        "payment_method": "pix",
        "settlement_type": "D+14",
        "is_split": True,
        "split_percentage": 28,
        "chargeback_risk_score": 0.37,
        "currency": "BRL"
    }
    tenant_ctx = {}
    result = execute_action("compute_settlement_fee", payload, tenant_ctx)
    # Fee rate for pix/D+14 is 0.0099
    expected_fee_rate = 0.0099
    expected_fee = round(12500.75 * expected_fee_rate, 2)  # 123.26
    net_after_fee = 12500.75 - expected_fee                # 12377.49
    expected_split = round(net_after_fee * 0.28, 2)        # 3465.70
    expected_net = round(net_after_fee - expected_split, 2) # 8911.79
    assert isinstance(result, dict)
    assert result["gross_amount"] == 12500.75
    assert abs(result["fee_rate"] - expected_fee_rate) < 1e-8
    assert abs(result["fee"] - expected_fee) < 1e-2
    assert abs(result["split_amount"] - expected_split) < 1e-2
    assert abs(result["net_amount"] - expected_net) < 1e-2
    assert result["settlement_type"] == "D+14"
    assert result["currency"] == "BRL"
    assert result["chargeback_risk_score"] == 0.37
    assert result["chargeback_evidence_score"] == "medium"
    assert result["status"] == "ok"

def test_secondary_actions_edge_cases():
    # Edge case: B2B, checkout_transparente, D+30, high split, high risk
    payload = {
        "gross_amount": "999999.99",
        "payment_method": "checkout_transparente",
        "settlement_type": "D+30",
        "is_split": True,
        "split_percentage": Decimal("99.99"),
        "chargeback_risk_score": 0.82,
        "currency": "BRL"
    }
    tenant_ctx = {}
    # compute_settlement_fee
    result_fee = execute_action("compute_settlement_fee", payload, tenant_ctx)
    assert result_fee["gross_amount"] == 999999.99
    assert result_fee["fee_rate"] == 0.0299
    assert result_fee["chargeback_evidence_score"] == "critical"
    assert result_fee["status"] == "attention"
    # project_cash_flow
    result_flow = execute_action("project_cash_flow", payload, tenant_ctx)
    assert result_flow["gross_amount"] == 999999.99
    assert result_flow["currency"] == "BRL"
    assert result_flow["status"] == "projected"
    assert isinstance(result_flow["projected_settlement_date"], str)
    # detect_fee_leakage: actual_fee much higher than computed
    payload_leak = payload.copy()
    payload_leak["actual_fee"] = Decimal("50000.00")
    result_leak = execute_action("detect_fee_leakage", payload_leak, tenant_ctx)
    assert result_leak["gross_amount"] == 999999.99
    assert result_leak["actual_fee"] == 50000.00
    assert result_leak["leakage"] > 0
    assert result_leak["status"] == "leakage_detected"

def test_handle_webhook_realistic_event():
    # Simulate a webhook for order paid
    payload = {
        "gross_amount": 200.00,
        "payment_method": "qr_point",
        "settlement_type": "D+0",
        "is_split": False,
        "split_percentage": 0,
        "chargeback_risk_score": 0.12,
        "currency": "BRL"
    }
    tenant_ctx = {}
    event_type = "orders/paid"
    result = handle_webhook(event_type, payload, tenant_ctx)
    assert result["handled"] is True
    assert result["event_type"] == event_type
    assert result["status"] == "projected"
    assert "breakdown" in result
    assert result["gross_amount"] == 200.0
    # Now test a dunning event with fallback
    payload2 = {"status": "overdue", "payment_method": "qr_point"}
    result2 = handle_webhook("subscription.dunning", payload2, tenant_ctx)
    assert result2["handled"] is True
    assert result2["event_type"] == "subscription.dunning"
    assert result2["pix_fallback_recommended"] is True
    assert result2["status"] == "dunning"
    # Test ignored event
    result3 = handle_webhook("unknown.event", {}, tenant_ctx)
    assert result3["handled"] is True
    assert result3["event_type"] == "unknown.event"
    assert result3["status"] == "ignored"

def test_boundary_and_invalid_values():
    tenant_ctx = {}
    # Zero gross amount
    payload_zero = {
        "gross_amount": 0,
        "payment_method": "pix",
        "settlement_type": "D+0",
        "is_split": False,
        "split_percentage": 0,
        "chargeback_risk_score": 0.0,
        "currency": "BRL"
    }
    result_zero = execute_action("compute_settlement_fee", payload_zero, tenant_ctx)
    assert result_zero["gross_amount"] == 0
    assert result_zero["fee"] == 0
    assert result_zero["split_amount"] == 0
    assert result_zero["net_amount"] == 0
    # Negative gross amount (should still compute, but negative values)
    payload_neg = payload_zero.copy()
    payload_neg["gross_amount"] = -100
    result_neg = execute_action("compute_settlement_fee", payload_neg, tenant_ctx)
    assert result_neg["gross_amount"] == -100
    assert result_neg["fee"] < 0
    assert result_neg["net_amount"] < 0
    # Invalid settlement_type
    payload_bad = payload_zero.copy()
    payload_bad["settlement_type"] = "D+999"
    with pytest.raises(ValueError):
        execute_action("compute_settlement_fee", payload_bad, tenant_ctx)
    # Invalid payload type
    with pytest.raises(ValueError):
        execute_action("compute_settlement_fee", "not_a_dict", tenant_ctx)
    # Unknown action
    result_unknown = execute_action("unknown_action", payload_zero, tenant_ctx)
    assert result_unknown["status"] == "error"
    assert "Unknown action" in result_unknown["error"]
    # handle_webhook with missing event_type
    result_missing = handle_webhook(None, {}, tenant_ctx)
    assert result_missing["handled"] is True
    assert result_missing["status"] == "ignored"
    # handle_webhook with missing payload keys (should not crash)
    result_minimal = handle_webhook("orders/paid", {}, tenant_ctx)
    assert result_minimal["handled"] is True
    assert result_minimal["status"] == "projected"
    assert result_minimal["gross_amount"] == 0.0
    # handle_webhook with dunning but no status/payment_method
    result_dunning = handle_webhook("subscription.dunning", {}, tenant_ctx)
    assert result_dunning["handled"] is True
    assert result_dunning["pix_fallback_recommended"] is False
    assert result_dunning["status"] == "ok"