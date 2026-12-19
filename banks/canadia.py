import pdfplumber
import pypdfium2 as pdfium
import pandas as pd
import re
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from banks.khmer_utils import clean_khmer_text
from banks.ocr_utils import process_desc_words, is_ocr_available
from banks.full_ocr_utils import extract_pages_words_ocr
from banks.validator import run_with_smart_ocr_fallback

_CANADIA_DATE_RE = re.compile(r'^(\d{2})\s*([A-Za-z]{3})\s*(\d{4})$')


def _extract_canadia_df(pdf_path, progress_callback=None, include_summary=False, use_ocr=True, full_page_ocr=False):
    mode_label = "Smart Local OCR" if full_page_ocr else "Fast Parser"
    print(f"Reading CANADIA PDF [{mode_label}]: {pdf_path}")

    rows = []
    current_row = None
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
                pdf_path, page_specs, use_khmer_ocr=use_ocr, progress_callback=progress_callback
            )

        for i, page in enumerate(pdf.pages):
            if progress_callback and not full_page_ocr:
                try:
                    progress_callback(i + 1, total_pages, "Fast Parser")
                except TypeError:
                    progress_callback(i + 1, total_pages)
            print(f"Extracting page {i + 1} [{mode_label}]...")

            page_img_holder = [None]
            def get_page_img():
                if page_img_holder[0] is None and pdfium_doc:
                    try:
                        page_img_holder[0] = pdfium_doc[i].render(scale=6.0).to_pil()
                    except Exception:
                        pass
                return page_img_holder[0]

            words = (ocr_words_by_page or {}).get(i, []) if full_page_ocr else page.extract_words()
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

                if 'ACCOUNT STATEMENT' in line_text or 'Statement Period:' in line_text or 'Generated Date:' in line_text or 'DETAILS SUMMARY' in line_text or 'Account Holder:' in line_text or 'Customer ID:' in line_text or 'Account Number:' in line_text or 'Account Type:' in line_text or 'Account Currency:' in line_text or 'Date Trans. Ref Description Credit Debit Balance' in line_text or 'Disclaimer:' in line_text or 'ensuring the accuracy of all information' in line_text or 'amounts, and beneficiary details' in line_text or 'Canadia Bank Plc.' in line_text or 'Email: contact@canadiabank.com.kh' in line_text or 'LAK2, Phum11, Tuek' in line_text or 'Kouk, Phnom Penh, Cambodia' in line_text or 'NO.286;ST.146;PHUM11;SK.TUEK' in line_text:
                    continue

                is_summary_row = False
                if include_summary:
                    if 'Beginning Balance:' in line_text or 'Ending Balance:' in line_text or 'Total Debit:' in line_text or 'Total Credit:' in line_text:
                        is_summary_row = True

                is_new_row = False
                matched_date = None
                for n in (1, 2, 3):
                    if len(line) >= n and line[0]['x0'] < 80:
                        cand = " ".join(w['text'] for w in line[:n]).strip()
                        m = _CANADIA_DATE_RE.match(cand)
                        if m:
                            is_new_row = True
                            matched_date = f"{m.group(1)} {m.group(2).title()} {m.group(3)}"
                            break

                if is_new_row or is_summary_row:
                    if current_row:
                        rows.append(current_row)

                    current_row = {
                        'Date': matched_date or '',
                        'Trans. Ref': '',
                        'Description': '',
                        'Credit': '',
                        'Debit': '',
                        'Balance': ''
                    }

                    if is_summary_row:
                        for w in line:
                            x = w['x0']
                            text = w['text']
                            if x < 420:
                                current_row['Description'] += text + ' '
                            elif x < 470:
                                current_row['Credit'] += text + ' '
                            elif x < 520:
                                current_row['Debit'] += text + ' '
                            else:
                                current_row['Balance'] += text + ' '
                    else:
                        desc_words = [w for w in line if w['x0'] >= 230 and w['x0'] < 420]
                        if full_page_ocr:
                            current_row['Description'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['Description'] += process_desc_words(desc_words, get_page_img, use_ocr)

                        for w in line:
                            x = w['x0']
                            text = w['text']
                            if x < 80:
                                pass
                            elif x < 230:
                                current_row['Trans. Ref'] += text + ' '
                            elif x < 420:
                                pass
                            elif x < 470:
                                current_row['Credit'] += text + ' '
                            elif x < 520:
                                current_row['Debit'] += text + ' '
                            else:
                                current_row['Balance'] += text + ' '
                else:
                    if current_row:
                        desc_words = [w for w in line if w['x0'] >= 230 and w['x0'] < 420]
                        if full_page_ocr:
                            current_row['Description'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['Description'] += process_desc_words(desc_words, get_page_img, use_ocr)

                        for w in line:
                            x = w['x0']
                            text = w['text']
                            if x < 80:
                                current_row['Date'] += ' ' + text
                            elif x < 230:
                                current_row['Trans. Ref'] += text + ' '
                            elif x < 420:
                                pass
                            elif x < 470:
                                current_row['Credit'] += text + ' '
                            elif x < 520:
                                current_row['Debit'] += text + ' '
                            else:
                                current_row['Balance'] += text + ' '

    if current_row:
        rows.append(current_row)

    if not rows:
        return None

    df = pd.DataFrame(rows)

    def clean_cell_value(val):
        if not isinstance(val, str):
            return val
        cleaned = clean_khmer_text(val)
        return ILLEGAL_CHARACTERS_RE.sub('', cleaned)

    for col in df.columns:
        df[col] = df[col].astype(str).str.strip()
        df[col] = df[col].apply(clean_cell_value)

    if 'Date' in df.columns:
        df['Date'] = df['Date'].str.replace(r' \d{2}:\d{2} (AM|PM)', '', regex=True)
        df['Date'] = pd.to_datetime(df['Date'], format='%d %b %Y', errors='coerce')

    for col in ['Credit', 'Debit', 'Balance']:
        if col in df.columns:
            df[col] = df[col].astype(str).str.replace(r'[^\d.-]', '', regex=True)
            df[col] = pd.to_numeric(df[col], errors='coerce')

    if 'Credit' in df.columns and 'Debit' in df.columns:
        df['Statement Amount'] = df['Credit'].fillna(0) - df['Debit'].fillna(0)

    return df


def extract_canadia_statement(pdf_path, output_path, progress_callback=None, include_summary=False, use_ocr=True, smart_mode=False, force_smart_ocr=False, **kwargs):
    df, validation, engine_used = run_with_smart_ocr_fallback(
        lambda full_page_ocr=False: _extract_canadia_df(
            pdf_path,
            progress_callback=progress_callback,
            include_summary=include_summary,
            use_ocr=use_ocr,
            full_page_ocr=full_page_ocr,
        ),
        "CANADIA",
        smart_mode=smart_mode,
        force_smart_ocr=force_smart_ocr,
    )

    if df is None or len(df) == 0:
        print("No transactions found in the PDF. Generating empty statement.")
        df = pd.DataFrame(columns=['Date', 'Trans. Ref', 'Description', 'Credit', 'Debit', 'Balance', 'Statement Amount'])

    df.to_csv(output_path, index=False, encoding='utf-8-sig', float_format='%.2f', lineterminator='\r\n')

    excel_path = output_path.replace('.csv', '.xlsx')
    with pd.ExcelWriter(excel_path, engine='openpyxl', datetime_format='DD MMM YYYY') as writer:
        df.to_excel(writer, index=False)

    print(f"Successfully converted CANADIA via {engine_used}! Total transactions extracted: {len(df)} | Discrepancies: {validation['discrepancy_count']}")
    return True
