"""
Balance verification gate & shared Tier 1 -> Tier 2 (Smart Local OCR)
escalation helper for all supported bank statement parsers.
"""

import pandas as pd
from banks.full_ocr_utils import is_full_ocr_available


def validate_statement_df(df, tolerance=0.05):
    """
    Validate extracted statement DataFrame using running balance math:
        prev_balance + money_in - money_out == current_balance
    """
    if df is None or len(df) == 0:
        return {
            'valid': False,
            'total_rows': 0,
            'discrepancy_count': 0,
            'discrepancy_rows': [],
        }

    cols = {c.upper().strip(): c for c in df.columns}
    in_col = (
        cols.get('MONEY IN')
        or cols.get('CREDIT')
        or cols.get('CASH IN')
        or cols.get('CASH IN (CR)')
    )
    out_col = (
        cols.get('MONEY OUT')
        or cols.get('DEBIT')
        or cols.get('CASH OUT')
        or cols.get('CASH OUT (DR)')
    )
    bal_col = cols.get('BALANCE')
    date_col = (
        cols.get('VALUE DATE')
        or cols.get('DATE')
        or cols.get('TXN DATE')
        or cols.get('TRN DATE')
    )

    if not (in_col and out_col and bal_col):
        return {
            'valid': len(df) > 0,
            'total_rows': len(df),
            'discrepancy_count': 0,
            'discrepancy_rows': [],
        }

    discrepancy_rows = []
    prev_balance = None

    for idx, row in df.iterrows():
        bal = row[bal_col]
        money_in = row[in_col]
        money_out = row[out_col]

        is_summary = False
        if date_col is not None and pd.isna(row[date_col]):
            details = str(
                row.get('TRANSACTION DETAILS', row.get('Description', row.get('DESCRIPTIONS', '')))
            ).strip().lower()
            if any(k in details for k in ('opening balance', 'beginning balance', 'closing balance', 'ending balance', 'blocked amount', 'total money', 'credit balance')):
                is_summary = True
                if ('opening balance' in details or 'beginning balance' in details) and pd.notna(bal):
                    prev_balance = float(bal)
        if is_summary:
            continue

        if pd.isna(bal):
            discrepancy_rows.append(idx)
            prev_balance = 0.0
            continue

        bal_f = float(bal)
        in_f = 0.0 if pd.isna(money_in) else float(money_in)
        out_f = 0.0 if pd.isna(money_out) else float(money_out)

        if prev_balance is not None:
            expected = prev_balance + in_f - out_f
            if abs(expected - bal_f) > tolerance:
                discrepancy_rows.append(idx)

        prev_balance = bal_f

    return {
        'valid': len(df) > 0 and len(discrepancy_rows) == 0,
        'total_rows': len(df),
        'discrepancy_count': len(discrepancy_rows),
        'discrepancy_rows': discrepancy_rows,
    }


def is_better_result(v_new, v_old):
    """Return True if v_new is strictly better than v_old."""
    if v_new['total_rows'] == 0:
        return False
    if v_old['total_rows'] == 0:
        return True
    if v_new['discrepancy_count'] < v_old['discrepancy_count']:
        return True
    if v_new['discrepancy_count'] == v_old['discrepancy_count'] and v_new['total_rows'] > v_old['total_rows']:
        return True
    return False


def run_with_smart_ocr_fallback(extract_df_fn, bank_name, smart_mode=False, force_smart_ocr=False):
    """
    Shared Tier 1 -> Tier 2 (Smart Local OCR) orchestration for any bank parser.
    extract_df_fn(full_page_ocr: bool) -> pd.DataFrame | None
    Returns (df, validation_dict, engine_used_label).
    """
    if force_smart_ocr and is_full_ocr_available():
        df = extract_df_fn(full_page_ocr=True)
        validation = validate_statement_df(df)
        engine_used = "Smart Local OCR (Direct)"

        if not validation['valid']:
            df_fast = extract_df_fn(full_page_ocr=False)
            v_fast = validate_statement_df(df_fast)
            if is_better_result(v_fast, validation):
                df = df_fast
                validation = v_fast
                engine_used = "Fast Parser"
        return df, validation, engine_used

    df = extract_df_fn(full_page_ocr=False)
    validation = validate_statement_df(df)
    engine_used = "Fast Parser"

    if not validation['valid'] and smart_mode and is_full_ocr_available():
        reason = (
            "0 rows extracted (possible scanned PDF)"
            if validation['total_rows'] == 0
            else f"{validation['discrepancy_count']} balance discrepancies"
        )
        print(f"[{bank_name}] Tier 1 check failed ({reason}). Escalating to Smart Local OCR...")
        df_ocr = extract_df_fn(full_page_ocr=True)
        v_ocr = validate_statement_df(df_ocr)
        if is_better_result(v_ocr, validation):
            df = df_ocr
            validation = v_ocr
            engine_used = "Smart Local OCR (Auto)"

    return df, validation, engine_used
