import pdfplumber
import pypdfium2 as pdfium
import pandas as pd
import re
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from banks.khmer_utils import clean_khmer_text
from banks.ocr_utils import process_desc_words, is_ocr_available
from banks.full_ocr_utils import extract_pages_words_ocr, is_full_ocr_available
from banks.validator import validate_statement_df

AMOUNT_RE = re.compile(r'^-?[\d,]+(?:\.\d{1,2})?$')
DATE_DMY_RE = re.compile(r'^(\d{2})\s*([A-Za-z]{3})\s*(\d{4})$')
DATE_MDY_RE = re.compile(r'^([A-Za-z]{3})\s*(\d{2}),?\s*(\d{4})$')


def _default_column_bounds(page_width):
    """Fallback proportional column boundaries for ABA A4 statements."""
    return {
        'date_max': page_width * 0.14,
        'details_max': page_width * 0.59,
        'money_in_out_mid': page_width * 0.70,
        'money_out_bal_mid': page_width * 0.83,
    }


def _detect_column_bounds(header_line, page_width):
    """
    Detect column boundaries dynamically from either ABA table header format:
    - Classic: VALUE DATE | TRANSACTION TYPE | TRANSACTION DETAILS | MONEY IN | MONEY OUT | BALANCE
    - Modern:  Date | Transaction Details | Money In | Money Out | Balance
    """
    bounds = _default_column_bounds(page_width)
    texts = [w['text'].upper() for w in header_line]

    first_non_date_x0 = None
    money_in_mid = None
    money_out_mid = None
    balance_mid = None

    for idx, word in enumerate(header_line):
        t = texts[idx]
        next_t = texts[idx + 1] if idx + 1 < len(texts) else ''

        if first_non_date_x0 is None and (
            (t == 'TRANSACTION' and next_t in ('TYPE', 'DETAILS'))
            or t in ('TRANSACTIONTYPE', 'TRANSACTIONDETAILS')
        ):
            first_non_date_x0 = word['x0']

        if t == 'MONEY' and next_t == 'IN' and money_in_mid is None:
            money_in_mid = (word['x0'] + header_line[idx + 1]['x1']) / 2.0
        elif t == 'MONEYIN' and money_in_mid is None:
            money_in_mid = (word['x0'] + word['x1']) / 2.0
        elif t == 'MONEY' and next_t == 'OUT' and money_out_mid is None:
            money_out_mid = (word['x0'] + header_line[idx + 1]['x1']) / 2.0
        elif t == 'MONEYOUT' and money_out_mid is None:
            money_out_mid = (word['x0'] + word['x1']) / 2.0
        elif t == 'BALANCE' and balance_mid is None:
            balance_mid = (word['x0'] + word['x1']) / 2.0

    if first_non_date_x0 is not None:
        bounds['date_max'] = first_non_date_x0 - 3.0
    if money_in_mid is not None and money_out_mid is not None:
        col_gap = money_out_mid - money_in_mid
        bounds['details_max'] = money_in_mid - col_gap * 0.5
        bounds['money_in_out_mid'] = (money_in_mid + money_out_mid) / 2.0
    if money_out_mid is not None and balance_mid is not None:
        bounds['money_out_bal_mid'] = (money_out_mid + balance_mid) / 2.0

    return bounds


def _extract_leading_date(line, date_max):
    """
    Match ABA transaction dates in the Date column (classic '01 Feb 2026' or modern 'Sep 01, 2026'),
    even when OCR omits spaces (e.g. '01Feb2026').
    Returns (normalized_date_str, tokens_consumed) or (None, 0).
    """
    if not line or line[0]['x0'] >= max(date_max, 90):
        return None, 0

    for n in (1, 2, 3):
        if len(line) >= n:
            candidate = " ".join(w['text'] for w in line[:n]).strip()
            m1 = DATE_DMY_RE.match(candidate)
            if m1:
                return f"{m1.group(1)} {m1.group(2).title()} {m1.group(3)}", n
            m2 = DATE_MDY_RE.match(candidate)
            if m2:
                return f"{m2.group(1).title()} {m2.group(2)}, {m2.group(3)}", n
    return None, 0


def _extract_aba_dataframe(pdf_path, progress_callback=None, include_summary=False, use_ocr=True, full_page_ocr=False):
    mode_label = "Smart Local OCR" if full_page_ocr else "Fast Parser"
    print(f"Reading ABA PDF [{mode_label}]: {pdf_path}")

    rows = []
    current_row = None
    has_started_transactions = False
    seen_table_headers = False
    reached_end_of_transactions = False
    col_bounds = None
    line_tol = 5 if full_page_ocr else 3

    pdfium_doc = None
    if use_ocr and not full_page_ocr and is_ocr_available():
        try:
            pdfium_doc = pdfium.PdfDocument(pdf_path)
        except Exception:
            pdfium_doc = None

    with pdfplumber.open(pdf_path) as pdf:
        total_pages = len(pdf.pages)

        ocr_words_by_page = None
        if full_page_ocr:
            page_specs = [(idx, p.width, p.height) for idx, p in enumerate(pdf.pages)]
            ocr_words_by_page = extract_pages_words_ocr(
                pdf_path,
                page_specs,
                use_khmer_ocr=use_ocr,
                progress_callback=progress_callback,
            )

        for i, page in enumerate(pdf.pages):
            if progress_callback and not full_page_ocr:
                try:
                    progress_callback(i + 1, total_pages, "Fast Parser")
                except TypeError:
                    progress_callback(i + 1, total_pages)
            print(f"Extracting page {i + 1} [{mode_label}]...")

            if col_bounds is None:
                col_bounds = _default_column_bounds(page.width)

            page_img_holder = [None]
            def get_page_img():
                if page_img_holder[0] is None and pdfium_doc:
                    try:
                        page_img_holder[0] = pdfium_doc[i].render(scale=6.0).to_pil()
                    except Exception:
                        pass
                return page_img_holder[0]

            if full_page_ocr:
                words = (ocr_words_by_page or {}).get(i, [])
            else:
                words = page.extract_words()

            if not words:
                continue

            words.sort(key=lambda w: (w['top'], w['x0']))

            lines = []
            current_line = []
            current_top = words[0]['top']

            for w in words:
                if abs(w['top'] - current_top) > line_tol:
                    current_line.sort(key=lambda x: x['x0'])
                    lines.append(current_line)
                    current_line = [w]
                    current_top = w['top']
                else:
                    current_line.append(w)

            if current_line:
                current_line.sort(key=lambda x: x['x0'])
                lines.append(current_line)

            for line in lines:
                line_text = " ".join([w['text'] for w in line])
                compact_upper = re.sub(r'\s+', '', line_text.upper())

                # Skip footers, watermarks, disclaimers
                if any(skip_word in line_text for skip_word in [
                    'Generated on:', 'DISCLAIMER:', 'Page ', 'Advanced Bank of Asia',
                    'ACCOUNT STATEMENT', 'ACCOUNT ACTIVITY', 'reliance', 'document is free',
                    'The authenticity verification', 'verify.ababank.com', 'contact ABA Bank directly'
                ]) or any(skip_c in compact_upper for skip_c in [
                    'GENERATEDON:', 'DISCLAIMER:', 'ADVANCEDBANKOFASIA', 'ACCOUNTSTATEMENT', 'ACCOUNTACTIVITY'
                ]) or line_text.startswith('Available Balance ='):
                    continue

                # Detect table headers and update dynamic column boundaries
                if (
                    'TRANSACTIONTYPE' in compact_upper
                    or ('DATE' in compact_upper and 'TRANSACTIONDETAILS' in compact_upper)
                ):
                    seen_table_headers = True
                    col_bounds = _detect_column_bounds(line, page.width)
                    continue

                # Check if line starts a new transaction
                matched_date, date_tokens = _extract_leading_date(line, col_bounds['date_max'])
                is_new_row = matched_date is not None
                if is_new_row:
                    has_started_transactions = True
                    reached_end_of_transactions = False

                has_right_amount = any(
                    ((w['x0'] + w['x1']) / 2.0) >= col_bounds['money_out_bal_mid'] and AMOUNT_RE.match(w['text'])
                    for w in line
                )
                is_closing_section = has_started_transactions and (
                    line_text.startswith("Closing Balance")
                    or line_text.startswith("Ending Balance")
                    or line_text.startswith("Total Money In")
                    or line_text.startswith("Total Money Out")
                    or line_text.startswith("Credit Balance")
                    or line_text.startswith("Total Blocked Amounts")
                    or line_text.startswith("No Blocked Amounts")
                    or line_text.startswith("Blocked Amounts")
                    or ((line_text.startswith("Balance ") or line_text == "Balance") and has_right_amount)
                )

                is_summary_row = False
                if include_summary:
                    if line_text.startswith("Opening Balance") and "Total" not in line_text and seen_table_headers:
                        is_summary_row = True
                    elif is_closing_section and not line_text.startswith("No Blocked Amounts"):
                        is_summary_row = True
                elif is_closing_section:
                    reached_end_of_transactions = True
                    continue

                if is_new_row or is_summary_row:
                    if current_row:
                        rows.append(current_row)

                    current_row = {
                        'VALUE DATE': '',
                        'TRANSACTION DETAILS': '',
                        'MONEY IN': '',
                        'MONEY OUT': '',
                        'BALANCE': ''
                    }

                    if is_summary_row:
                        if line_text.startswith("Blocked Amounts") and not line_text.startswith("Total"):
                            current_row['TRANSACTION DETAILS'] = "Blocked Amounts"
                        else:
                            for w in line:
                                x_mid = (w['x0'] + w['x1']) / 2.0
                                text = w['text']
                                if x_mid >= col_bounds['money_out_bal_mid'] and AMOUNT_RE.match(text):
                                    current_row['BALANCE'] += text + ' '
                                else:
                                    current_row['TRANSACTION DETAILS'] += text + ' '
                    else:
                        current_row['VALUE DATE'] = matched_date
                        rest_words = line[date_tokens:]

                        desc_words = []
                        for w in rest_words:
                            x_mid = (w['x0'] + w['x1']) / 2.0
                            text = w['text']
                            if x_mid >= col_bounds['details_max'] and AMOUNT_RE.match(text):
                                if x_mid < col_bounds['money_in_out_mid']:
                                    current_row['MONEY IN'] += text + ' '
                                elif x_mid < col_bounds['money_out_bal_mid']:
                                    current_row['MONEY OUT'] += text + ' '
                                else:
                                    current_row['BALANCE'] += text + ' '
                            elif x_mid >= col_bounds['details_max'] and text.upper() in ('USD', 'KHR'):
                                continue
                            else:
                                desc_words.append(w)

                        if full_page_ocr:
                            current_row['TRANSACTION DETAILS'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['TRANSACTION DETAILS'] += process_desc_words(desc_words, get_page_img, use_ocr)
                else:
                    if current_row and not reached_end_of_transactions:
                        desc_words = []
                        row_has_amounts = bool(
                            current_row['MONEY IN'].strip()
                            or current_row['MONEY OUT'].strip()
                            or current_row['BALANCE'].strip()
                        )
                        for w in line:
                            x_mid = (w['x0'] + w['x1']) / 2.0
                            text = w['text']
                            if not row_has_amounts and x_mid >= col_bounds['details_max'] and AMOUNT_RE.match(text):
                                if x_mid < col_bounds['money_in_out_mid']:
                                    current_row['MONEY IN'] += text + ' '
                                elif x_mid < col_bounds['money_out_bal_mid']:
                                    current_row['MONEY OUT'] += text + ' '
                                else:
                                    current_row['BALANCE'] += text + ' '
                            elif x_mid < col_bounds['details_max']:
                                desc_words.append(w)

                        if desc_words:
                            if full_page_ocr:
                                current_row['TRANSACTION DETAILS'] += " ".join(w['text'] for w in desc_words) + " "
                            else:
                                current_row['TRANSACTION DETAILS'] += process_desc_words(desc_words, get_page_img, use_ocr)

    if current_row:
        rows.append(current_row)

    if not rows:
        return None

    df = pd.DataFrame(rows)

    for col in df.columns:
        df[col] = df[col].str.strip()

    if 'VALUE DATE' in df.columns:
        df['VALUE DATE'] = pd.to_datetime(df['VALUE DATE'], errors='coerce')

    for col in ['MONEY IN', 'MONEY OUT', 'BALANCE']:
        if col in df.columns:
            df[col] = df[col].astype(str).str.replace(r'[^\d.-]', '', regex=True)
            df[col] = df[col].replace('', '0.00')
            df[col] = pd.to_numeric(df[col], errors='coerce')

    if 'MONEY IN' in df.columns and 'MONEY OUT' in df.columns:
        money_in = df['MONEY IN'].fillna(0)
        money_out = df['MONEY OUT'].fillna(0)
        df['Statement Amount'] = money_in - money_out

    def clean_cell_value(val):
        if not isinstance(val, str):
            return val
        cleaned = clean_khmer_text(val)
        return ILLEGAL_CHARACTERS_RE.sub('', cleaned)

    for col in df.columns:
        df[col] = df[col].apply(clean_cell_value)

    return df


def _is_better_result(v_new, v_old):
    if v_new['total_rows'] == 0:
        return False
    if v_old['total_rows'] == 0:
        return True
    if v_new['discrepancy_count'] < v_old['discrepancy_count']:
        return True
    if v_new['discrepancy_count'] == v_old['discrepancy_count'] and v_new['total_rows'] > v_old['total_rows']:
        return True
    return False


def extract_aba_statement(pdf_path, output_path, progress_callback=None, include_summary=False, use_ocr=True, smart_mode=False, force_smart_ocr=False):
    if force_smart_ocr and is_full_ocr_available():
        # User explicitly chose to start directly with Smart Local OCR
        df = _extract_aba_dataframe(
            pdf_path,
            progress_callback=progress_callback,
            include_summary=include_summary,
            use_ocr=use_ocr,
            full_page_ocr=True,
        )
        validation = validate_statement_df(df)
        engine_used = "Smart Local OCR (Direct)"

        # Safety net: if direct OCR still has discrepancies, compare with Fast Parser and keep best
        if not validation['valid']:
            df_fast = _extract_aba_dataframe(
                pdf_path,
                progress_callback=progress_callback,
                include_summary=include_summary,
                use_ocr=use_ocr,
                full_page_ocr=False,
            )
            v_fast = validate_statement_df(df_fast)
            if _is_better_result(v_fast, validation):
                df = df_fast
                validation = v_fast
                engine_used = "Fast Parser"
    else:
        # Tier 1: Fast Parser with dynamic column bounds
        df = _extract_aba_dataframe(
            pdf_path,
            progress_callback=progress_callback,
            include_summary=include_summary,
            use_ocr=use_ocr,
            full_page_ocr=False,
        )
        validation = validate_statement_df(df)
        engine_used = "Fast Parser"

        # Tier 2: Auto-escalate to Smart Local OCR only if enabled and Tier 1 had 0 rows or discrepancies
        if not validation['valid'] and smart_mode and is_full_ocr_available():
            reason = (
                "0 rows extracted (possible scanned PDF)"
                if validation['total_rows'] == 0
                else f"{validation['discrepancy_count']} balance discrepancies"
            )
            print(f"Tier 1 check failed ({reason}). Escalating to Smart Local OCR...")
            df_ocr = _extract_aba_dataframe(
                pdf_path,
                progress_callback=progress_callback,
                include_summary=include_summary,
                use_ocr=use_ocr,
                full_page_ocr=True,
            )
            v_ocr = validate_statement_df(df_ocr)
            if _is_better_result(v_ocr, validation):
                df = df_ocr
                validation = v_ocr
                engine_used = "Smart Local OCR (Auto)"

    if df is None or len(df) == 0:
        print("No transactions found in the PDF. Generating empty statement.")
        df = pd.DataFrame(columns=['VALUE DATE', 'TRANSACTION DETAILS', 'MONEY IN', 'MONEY OUT', 'BALANCE', 'Statement Amount'])

    print(f"Exporting data to: {output_path}")
    df.to_csv(output_path, index=False, encoding='utf-8-sig', float_format='%.2f', lineterminator='\r\n')

    excel_path = output_path.replace('.csv', '.xlsx')
    with pd.ExcelWriter(excel_path, engine='openpyxl', datetime_format='DD MMM YYYY') as writer:
        df.to_excel(writer, index=False)
    print(f"Also exported to Excel: {excel_path}")

    print(f"Successfully converted ABA via {engine_used}! Total transactions extracted: {len(df)} | Discrepancies: {validation['discrepancy_count']}")
    return True
