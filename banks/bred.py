import pdfplumber
import pypdfium2 as pdfium
import pandas as pd
import re
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from banks.khmer_utils import clean_khmer_text
from banks.ocr_utils import process_desc_words, is_ocr_available
from banks.full_ocr_utils import extract_pages_words_ocr
from banks.validator import run_with_smart_ocr_fallback


def _extract_bred_df(pdf_path, progress_callback=None, include_summary=False, use_ocr=True, full_page_ocr=False):
    mode_label = "Smart Local OCR" if full_page_ocr else "Fast Parser"
    print(f"Reading BRED PDF [{mode_label}]: {pdf_path}")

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

                if 'Page ' in line_text or 'Txn Date' in line_text or 'End of Statement' in line_text or 'No. 30, Preah' in line_text or 'Statement Period' in line_text or 'Name :' in line_text or 'Address :' in line_text or 'Customer No.' in line_text or 'Account No.' in line_text or 'Account Currency' in line_text or 'Account Title' in line_text or 'Account Type' in line_text or 'Start Date' in line_text or 'End Date' in line_text:
                    continue

                is_summary_row = False
                if include_summary:
                    if 'Opening Balance :' in line_text or 'Closing Balance :' in line_text:
                        is_summary_row = True

                is_new_row = False
                if len(line) >= 2:
                    date_str = line[0]['text']
                    if re.match(r'^\d{2}-\d{2}-\d{4}$', date_str):
                        is_new_row = True

                if is_new_row or is_summary_row:
                    if current_row:
                        rows.append(current_row)

                    current_row = {
                        'Txn Date': '',
                        'Value Date': '',
                        'Transaction Description': '',
                        'Debit': '',
                        'Credit': '',
                        'Balance': ''
                    }

                    if is_summary_row:
                        current_row['Transaction Description'] = line_text
                    else:
                        desc_words = [w for w in line if w['x0'] >= 130 and w['x0'] < 340]
                        if full_page_ocr:
                            current_row['Transaction Description'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['Transaction Description'] += process_desc_words(desc_words, get_page_img, use_ocr)

                        for w in line:
                            x = w['x0']
                            text = w['text']

                            if x < 85:
                                current_row['Txn Date'] += text + ' '
                            elif x < 130:
                                current_row['Value Date'] += text + ' '
                            elif x < 340:
                                pass
                            elif x < 420:
                                current_row['Debit'] += text + ' '
                            elif x < 510:
                                current_row['Credit'] += text + ' '
                            else:
                                current_row['Balance'] += text + ' '
                else:
                    if current_row and not is_summary_row:
                        desc_words = [w for w in line if w['x0'] < 340]
                        if full_page_ocr:
                            current_row['Transaction Description'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['Transaction Description'] += process_desc_words(desc_words, get_page_img, use_ocr)

                        for w in line:
                            x = w['x0']
                            text = w['text']

                            if x < 340:
                                pass
                            elif x < 420:
                                current_row['Debit'] += text + ' '
                            elif x < 510:
                                current_row['Credit'] += text + ' '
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

    for date_col in ['Txn Date', 'Value Date']:
        if date_col in df.columns:
            df[date_col] = pd.to_datetime(df[date_col], format='%d-%m-%Y', errors='coerce')

    for col in ['Debit', 'Credit', 'Balance']:
        if col in df.columns:
            df[col] = df[col].astype(str).str.replace(r'[^\d.-]', '', regex=True)
            df[col] = pd.to_numeric(df[col], errors='coerce')

    if 'Credit' in df.columns and 'Debit' in df.columns:
        df['Statement Amount'] = df['Credit'].fillna(0) - df['Debit'].fillna(0)

    return df


def extract_bred_statement(pdf_path, output_path, progress_callback=None, include_summary=False, use_ocr=True, smart_mode=False, force_smart_ocr=False, **kwargs):
    df, validation, engine_used = run_with_smart_ocr_fallback(
        lambda full_page_ocr=False: _extract_bred_df(
            pdf_path,
            progress_callback=progress_callback,
            include_summary=include_summary,
            use_ocr=use_ocr,
            full_page_ocr=full_page_ocr,
        ),
        "BRED",
        smart_mode=smart_mode,
        force_smart_ocr=force_smart_ocr,
    )

    if df is None or len(df) == 0:
        print("No transactions found in the PDF. Generating empty statement.")
        df = pd.DataFrame(columns=['Txn Date', 'Value Date', 'Transaction Description', 'Debit', 'Credit', 'Balance', 'Statement Amount'])

    df.to_csv(output_path, index=False, encoding='utf-8-sig', float_format='%.2f', lineterminator='\r\n')

    excel_path = output_path.replace('.csv', '.xlsx')
    with pd.ExcelWriter(excel_path, engine='openpyxl', datetime_format='DD-MM-YYYY') as writer:
        df.to_excel(writer, index=False)

    print(f"Successfully converted BRED via {engine_used}! Total transactions extracted: {len(df)} | Discrepancies: {validation['discrepancy_count']}")
    return True
