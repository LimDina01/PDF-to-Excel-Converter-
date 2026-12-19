import pdfplumber
import pypdfium2 as pdfium
import pandas as pd
import re
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from banks.khmer_utils import clean_khmer_text
from banks.ocr_utils import process_desc_words, is_ocr_available
from banks.full_ocr_utils import extract_pages_words_ocr
from banks.validator import run_with_smart_ocr_fallback


def _extract_ftb_df(pdf_path, progress_callback=None, include_summary=False, use_ocr=True, full_page_ocr=False):
    mode_label = "Smart Local OCR" if full_page_ocr else "Fast Parser"
    print(f"Reading FTB PDF [{mode_label}]: {pdf_path}")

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

        page0_words = (ocr_words_by_page or {}).get(0, []) if full_page_ocr else pdf.pages[0].extract_words()
        first_page_text = " ".join(w['text'] for w in page0_words) if full_page_ocr else (pdf.pages[0].extract_text() or "")
        is_overdraft_layout = 'OVERDRAFT ACCOUNT STATEMENT' in first_page_text.upper()

        col_bounds = {
            'desc_end': 190 if is_overdraft_layout else 250,
            'ref_end': 300 if is_overdraft_layout else 355,
            'out_end': 400 if is_overdraft_layout else 430,
            'in_end': 500 if is_overdraft_layout else 500
        }

        # Dynamic Header Anchoring (read from page 1)
        words_p0 = list(page0_words)
        words_p0.sort(key=lambda w: (w['top'], w['x0']))
        lines_p0 = []
        current_line = []
        if words_p0:
            current_top = words_p0[0]['top']
            for w in words_p0:
                if abs(w['top'] - current_top) > line_tol:
                    current_line.sort(key=lambda x: x['x0'])
                    lines_p0.append(current_line)
                    current_line = [w]
                    current_top = w['top']
                else:
                    current_line.append(w)
            if current_line:
                current_line.sort(key=lambda x: x['x0'])
                lines_p0.append(current_line)

            for line in lines_p0:
                line_text = " ".join([w['text'] for w in line])
                if 'Description' in line_text and 'Reference' in line_text and 'Balance' in line_text:
                    desc_word = next((w for w in line if 'description' in w['text'].lower()), None)
                    ref_word = next((w for w in line if 'reference' in w['text'].lower()), None)
                    out_word = next((w for w in line if 'out' in w['text'].lower()), None)
                    in_word = next((w for w in line if 'in' == w['text'].lower()), None)

                    if ref_word and out_word:
                        col_bounds['desc_end'] = (desc_word['x1'] + ref_word['x0']) / 2 if desc_word else ref_word['x0'] - 20
                        col_bounds['ref_end'] = (ref_word['x1'] + out_word['x0']) / 2
                    if out_word and in_word:
                        col_bounds['out_end'] = (out_word['x1'] + in_word['x0']) / 2
                    if in_word:
                        balance_word = next((w for w in line if 'balance' in w['text'].lower()), None)
                        if balance_word:
                            col_bounds['in_end'] = (in_word['x1'] + balance_word['x0']) / 2
                    break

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

                if 'Page ' in line_text or 'OVERDRAFT ACCOUNT STATEMENT' in line_text or 'ACCOUNT STATEMENT' in line_text or 'From Date' in line_text or 'Printed On' in line_text or 'User :' in line_text or 'Account Detail' in line_text or 'Customer ID' in line_text or 'Customer Name' in line_text or 'Account Number' in line_text or 'Customer Number' in line_text or 'Overdraft Loan ID' in line_text or 'Currency ' in line_text or 'Address ' in line_text or 'Account Activities' in line_text or 'Trn Date Description' in line_text or 'Detailed Account Credit' in line_text or 'Charge Debit Detailed Account' in line_text or ('Credit' in line_text and len(line) == 1) or 'This statement is computer generated' in line_text or 'not require signature' in line_text or 'Building No.' in line_text or 'Vong, Khan' in line_text or 'of receipt' in line_text or 'receipt,' in line_text or 'considered as correct' in line_text or 'Email : customercare' in line_text or 'Cambodia Tel' in line_text or 'Total ' in line_text or 'Website:' in line_text:
                    continue

                if not include_summary and ('Closing Balance' in line_text or 'Ending Balance' in line_text or 'Opening Balance' in line_text):
                    continue

                is_summary_row = False
                if include_summary:
                    if 'Opening Balance' in line_text or 'Closing Balance' in line_text or 'Ending Balance' in line_text:
                        is_summary_row = True

                is_new_row = False
                if len(line) >= 1:
                    date_str = line[0]['text']
                    if re.match(r'^\d{2}-[a-zA-Z]{3}-\d{4}$', date_str):
                        is_new_row = True

                if is_new_row or is_summary_row:
                    if current_row:
                        rows.append(current_row)

                    current_row = {
                        'Trn Date': '',
                        'Description': '',
                        'Trn Reference': '',
                        'Cash Out': '',
                        'Cash In': '',
                        'Balance': ''
                    }

                    if is_summary_row:
                        for w in line:
                            x1 = w['x1']
                            text = w['text']
                            if x1 < col_bounds['ref_end']:
                                current_row['Description'] += text + ' '
                            elif x1 < col_bounds['out_end']:
                                current_row['Cash Out'] += text + ' '
                            elif x1 < col_bounds['in_end']:
                                current_row['Cash In'] += text + ' '
                            else:
                                current_row['Balance'] += text + ' '
                    else:
                        desc_words = [w for w in line if w['x1'] >= 80 and w['x1'] < col_bounds['ref_end'] and w['x0'] < col_bounds['desc_end']]
                        if full_page_ocr:
                            current_row['Description'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['Description'] += process_desc_words(desc_words, get_page_img, use_ocr)

                        for w in line:
                            x0 = w['x0']
                            x1 = w['x1']
                            text = w['text']

                            if x1 < 80:
                                current_row['Trn Date'] += text + ' '
                            else:
                                if x1 < col_bounds['ref_end']:
                                    if x0 < col_bounds['desc_end']:
                                        pass
                                    else:
                                        current_row['Trn Reference'] += text + ' '
                                elif x1 < col_bounds['out_end']:
                                    current_row['Cash Out'] += text + ' '
                                elif x1 < col_bounds['in_end']:
                                    current_row['Cash In'] += text + ' '
                                else:
                                    current_row['Balance'] += text + ' '
                else:
                    if current_row:
                        desc_words = [w for w in line if w['x1'] < col_bounds['ref_end'] and w['x0'] < col_bounds['desc_end']]
                        if full_page_ocr:
                            current_row['Description'] += " ".join(w['text'] for w in desc_words) + " "
                        else:
                            current_row['Description'] += process_desc_words(desc_words, get_page_img, use_ocr)

                        for w in line:
                            x0 = w['x0']
                            x1 = w['x1']
                            text = w['text']
                            if x1 < col_bounds['ref_end']:
                                if x0 < col_bounds['desc_end']:
                                    pass
                                else:
                                    current_row['Trn Reference'] += text + ' '
                            elif x1 < col_bounds['out_end']:
                                current_row['Cash Out'] += text + ' '
                            elif x1 < col_bounds['in_end']:
                                current_row['Cash In'] += text + ' '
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

    if 'Trn Date' in df.columns:
        df['Trn Date'] = pd.to_datetime(df['Trn Date'], format='%d-%b-%Y', errors='coerce')

    for col in ['Cash Out', 'Cash In', 'Balance']:
        if col in df.columns:
            df[col] = df[col].astype(str).str.replace(r'[^\d.-]', '', regex=True)
            df[col] = pd.to_numeric(df[col], errors='coerce')

    if 'Cash In' in df.columns and 'Cash Out' in df.columns:
        df['Statement Amount'] = df['Cash In'].fillna(0) - df['Cash Out'].fillna(0)

    return df


def extract_ftb_statement(pdf_path, output_path, progress_callback=None, include_summary=False, use_ocr=True, smart_mode=False, force_smart_ocr=False, **kwargs):
    df, validation, engine_used = run_with_smart_ocr_fallback(
        lambda full_page_ocr=False: _extract_ftb_df(
            pdf_path,
            progress_callback=progress_callback,
            include_summary=include_summary,
            use_ocr=use_ocr,
            full_page_ocr=full_page_ocr,
        ),
        "FTB",
        smart_mode=smart_mode,
        force_smart_ocr=force_smart_ocr,
    )

    if df is None or len(df) == 0:
        print("No transactions found in the PDF. Generating empty statement.")
        df = pd.DataFrame(columns=['Trn Date', 'Description', 'Trn Reference', 'Cash Out', 'Cash In', 'Balance', 'Statement Amount'])

    df.to_csv(output_path, index=False, encoding='utf-8-sig', float_format='%.2f', lineterminator='\r\n')

    excel_path = output_path.replace('.csv', '.xlsx')
    with pd.ExcelWriter(excel_path, engine='openpyxl', datetime_format='DD MMM YYYY') as writer:
        df.to_excel(writer, index=False)

    print(f"Successfully converted FTB via {engine_used}! Total transactions extracted: {len(df)} | Discrepancies: {validation['discrepancy_count']}")
    return True
