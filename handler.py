import math
import json
import hashlib
import hmac
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN, InvalidOperation
from statistics import mean
from urllib.parse import urlparse, parse_qs

# --- Mercado Pago Domain Constants ---

FEE_RATES = {
    "pix": {
        "D+0": Decimal("0.0149"),
        "D+14": Decimal("0.0099"),
        "D+30": Decimal("0.0079"),
    },
    "qr_point": {
        "D+0": Decimal("0.0229"),
        "D+14": Decimal("0.0199"),
        "D+30": Decimal("0.0179"),
    },
    "checkout_transparente": {
        "D+0": Decimal("0.0399"),
        "D+14": Decimal("0.0349"),
        "D+30": Decimal("0.0299"),
    },
}

PIX_BR_CODE_POLYNOMIAL = 0x1021
PIX_BR_CODE_INIT = 0xFFFF

# --- Helper Functions ---

def to_decimal(val) -> Decimal:
    """Convert input to Decimal safely."""
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val))
    except (InvalidOperation, TypeError):
        return Decimal("0.00")

def validate_cpf(cpf: str) -> bool:
    """Validate Brazilian CPF using mod-11."""
    cpf = re.sub(r'\D', '', cpf)
    if len(cpf) != 11 or cpf == cpf[0] * 11:
        return False
    for i in range(9, 11):
        val = sum(int(cpf[num]) * ((i+1) - num) for num in range(0, i))
        check = ((val * 10) % 11) % 10
        if check != int(cpf[i]):
            return False
    return True

def validate_cnpj(cnpj: str) -> bool:
    """Validate Brazilian CNPJ using mod-11."""
    cnpj = re.sub(r'\D', '', cnpj)
    if len(cnpj) != 14 or cnpj == cnpj[0] * 14:
        return False
    def calc_digit(cnpj, digit):
        if digit == 1:
            weights = [5,4,3,2,9,8,7,6,5,4,3,2]
            idx = 12
        else:
            weights = [6,5,4,3,2,9,8,7,6,5,4,3,2]
            idx = 13
        val = sum(int(cnpj[i]) * weights[i] for i in range(idx))
        check = val % 11
        return 0 if check < 2 else 11 - check
    return int(cnpj[12]) == calc_digit(cnpj, 1) and int(cnpj[13]) == calc_digit(cnpj, 2)

def validate_cpf_cnpj(cpf_cnpj: str) -> bool:
    """Validate CPF or CNPJ."""
    cpf_cnpj = re.sub(r'\D', '', cpf_cnpj or "")
    if len(cpf_cnpj) == 11:
        return validate_cpf(cpf_cnpj)
    elif len(cpf_cnpj) == 14:
        return validate_cnpj(cpf_cnpj)
    return False

def crc16_ccitt(data: str) -> str:
    """Calculate CRC16-CCITT for PIX BRCode."""
    crc = PIX_BR_CODE_INIT
    for c in data:
        crc ^= ord(c) << 8
        for _ in range(8):
            if (crc & 0x8000):
                crc = ((crc << 1) ^ PIX_BR_CODE_POLYNOMIAL) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return format(crc, '04X')

def hmac_verify(data: str, secret: str, signature: str) -> bool:
    """Verify HMAC SHA256 signature."""
    computed = hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, signature)

def calculate_compound_interest(principal: Decimal, rate: Decimal, periods: int) -> Decimal:
    """Compound interest calculation."""
    return (principal * ((Decimal("1.0") + rate) ** periods)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def calculate_fines(amount: Decimal, days_late: int, fine_rate: Decimal) -> Decimal:
    """Calculate fines for late payment."""
    return (amount * fine_rate * days_late).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def prepare_api_sync(tenant_ctx: dict) -> dict:
    """Prepare Mercado Pago API sync context if access_token is present."""
    if tenant_ctx.get("access_token"):
        return {"access_token": tenant_ctx["access_token"]}
    return {}

def _get_fee_rate(payment_method: str, settlement_type: str) -> Decimal:
    """Get fee rate for payment method and settlement type."""
    pm = payment_method.lower()
    st = settlement_type.upper()
    if pm not in FEE_RATES or st not in FEE_RATES[pm]:
        raise ValueError(f"Unsupported payment method or settlement type: {payment_method}, {settlement_type}")
    return FEE_RATES[pm][st]

def _chargeback_evidence_score(risk_score: float) -> str:
    """Classify chargeback risk."""
    if risk_score < 0.2:
        return "low"
    elif risk_score < 0.5:
        return "medium"
    elif risk_score < 0.8:
        return "high"
    return "critical"

def _subscription_pix_fallback(status: str, payment_method: str) -> bool:
    """Detect if subscription dunning via PIX fallback is needed."""
    return status in ("overdue", "failed") and payment_method != "pix"

def _reconcile_net_settlement(gross: Decimal, fee: Decimal, split: Decimal, fines: Decimal) -> Decimal:
    """Reconcile net settlement amount."""
    return (gross - fee - split + fines).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

# --- Domain Logic Actions ---

def compute_settlement_fee(
    gross_amount: Decimal,
    payment_method: str,
    settlement_type: str,
    is_split: bool,
    split_percentage: Decimal,
    chargeback_risk_score: float = 0.0,
    currency: str = "BRL"
) -> dict:
    """Compute Mercado Pago fee, split, and net settlement."""
    fee_rate = _get_fee_rate(payment_method, settlement_type)
    fee = (gross_amount * fee_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    net_after_fee = gross_amount - fee

    split_amount = Decimal("0.00")
    if is_split and split_percentage > 0:
        split_amount = (net_after_fee * (split_percentage / Decimal("100"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        net_after_fee -= split_amount

    evidence_score = _chargeback_evidence_score(chargeback_risk_score)
    breakdown = {
        "gross_amount": float(gross_amount),
        "fee_rate": float(fee_rate),
        "fee": float(fee),
        "split_amount": float(split_amount),
        "net_amount": float(net_after_fee),
        "settlement_type": settlement_type,
        "currency": currency,
        "chargeback_risk_score": chargeback_risk_score,
        "chargeback_evidence_score": evidence_score,
        "status": "ok" if evidence_score in ("low", "medium") else "attention"
    }
    return breakdown

def project_cash_flow(
    gross_amount: Decimal,
    settlement_type: str,
    payment_method: str = "pix",
    is_split: bool = False,
    split_percentage: Decimal = Decimal("0.00"),
    chargeback_risk_score: float = 0.0,
    currency: str = "BRL"
) -> dict:
    """Project cash flow and settlement date."""
    days_map = {"D+0": 0, "D+14": 14, "D+30": 30}
    st = settlement_type.upper()
    if st not in days_map:
        raise ValueError("Invalid settlement type")
    settlement_date = (datetime.now() + timedelta(days=days_map[st])).replace(microsecond=0)
    fee_info = compute_settlement_fee(
        gross_amount, payment_method, settlement_type, is_split, split_percentage, chargeback_risk_score, currency
    )
    return {
        "gross_amount": float(gross_amount),
        "projected_settlement_date": settlement_date.isoformat(),
        "net_amount": fee_info["net_amount"],
        "currency": currency,
        "breakdown": fee_info,
        "status": "projected"
    }

def detect_fee_leakage(
    gross_amount: Decimal,
    payment_method: str,
    settlement_type: str,
    is_split: bool,
    split_percentage: Decimal,
    actual_fee: Decimal,
    chargeback_risk_score: float = 0.0,
    currency: str = "BRL"
) -> dict:
    """Detect fee leakage by comparing computed and actual fee."""
    computed = compute_settlement_fee(
        gross_amount, payment_method, settlement_type, is_split, split_percentage, chargeback_risk_score, currency
    )
    computed_fee = to_decimal(computed["fee"])
    actual_fee = to_decimal(actual_fee)
    leakage = (actual_fee - computed_fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    status = "leakage_detected" if leakage > Decimal("0.01") else "ok"
    return {
        "gross_amount": float(gross_amount),
        "computed_fee": float(computed_fee),
        "actual_fee": float(actual_fee),
        "leakage": float(leakage),
        "currency": currency,
        "breakdown": computed,
        "status": status
    }

# --- Main Action Dispatcher ---

def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    """Dispatch supported actions with validation and domain logic."""
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a dictionary")
    action = (action or "").lower()
    try:
        gross_amount = to_decimal(payload.get("gross_amount", 0))
        payment_method = str(payload.get("payment_method", "pix")).lower()
        settlement_type = str(payload.get("settlement_type", "D+14")).upper()
        is_split = bool(payload.get("is_split", False))
        split_percentage = to_decimal(payload.get("split_percentage", 0))
        chargeback_risk_score = float(payload.get("chargeback_risk_score", 0.0))
        currency = str(payload.get("currency", "BRL"))
    except Exception as e:
        raise ValueError(f"Invalid payload values: {e}")

    if action == "compute_settlement_fee":
        return compute_settlement_fee(
            gross_amount, payment_method, settlement_type, is_split, split_percentage, chargeback_risk_score, currency
        )
    elif action == "project_cash_flow":
        return project_cash_flow(
            gross_amount, settlement_type, payment_method, is_split, split_percentage, chargeback_risk_score, currency
        )
    elif action == "detect_fee_leakage":
        actual_fee = to_decimal(payload.get("actual_fee", 0))
        return detect_fee_leakage(
            gross_amount, payment_method, settlement_type, is_split, split_percentage, actual_fee, chargeback_risk_score, currency
        )
    else:
        return {"error": f"Unknown action: {action}", "status": "error"}

# --- Webhook Handler ---

def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    """Classify and handle Mercado Pago webhook events."""
    event_type = (event_type or "").lower()
    handled = True
    result = {}
    if event_type in ("invoice.payment_failed", "payment_overdue"):
        result = execute_action("detect_fee_leakage", payload, tenant_ctx)
    elif event_type in ("orders/paid", "order.created", "payment_approved", "payment.created"):
        result = execute_action("project_cash_flow", payload, tenant_ctx)
    elif event_type == "subscription.dunning":
        status = payload.get("status", "")
        payment_method = payload.get("payment_method", "")
        fallback = _subscription_pix_fallback(status, payment_method)
        result = {
            "handled": True,
            "event_type": event_type,
            "pix_fallback_recommended": fallback,
            "status": "dunning" if fallback else "ok"
        }
    else:
        result = {"handled": True, "event_type": event_type, "status": "ignored"}
    result.update({"handled": handled, "event_type": event_type})
    return result