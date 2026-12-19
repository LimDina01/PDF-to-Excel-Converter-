import os
import io
import json
import time
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
from django.shortcuts import render, redirect
from django.conf import settings
from django.db import close_old_connections
from django.http import FileResponse, JsonResponse, Http404
from django.core.files.storage import FileSystemStorage
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from convert_statement import extract_bank_statement
from banks.ocr_utils import is_ocr_available
from banks.full_ocr_utils import is_full_ocr_available
from .models import ConversionLog

# Background worker pool for async conversions (prevents HTTP timeouts on large/OCR PDFs)
_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=2)
_JOB_STATE_LOCK = threading.Lock()
_JOB_STATE_CACHE = {}


class JobCancelled(Exception):
    """Raised inside progress_callback when a user cancels a job."""


def _is_job_cancelled(job_id):
    state = _read_job_state(job_id)
    return bool(state and (state.get('cancelled') or state.get('status') == 'cancelled'))


def _jobs_dir():
    path = os.path.join(settings.MEDIA_ROOT, 'jobs')
    os.makedirs(path, exist_ok=True)
    return path


def _job_meta_path(job_id):
    safe_id = os.path.basename(job_id)
    return os.path.join(_jobs_dir(), f"{safe_id}.json")


def _write_job_state(job_id, data):
    snapshot = dict(data)
    snapshot['updated_at'] = time.time()
    with _JOB_STATE_LOCK:
        _JOB_STATE_CACHE[job_id] = snapshot
        meta_path = _job_meta_path(job_id)
        tmp_path = meta_path + ".tmp"
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(snapshot, f)
            for attempt in range(5):
                try:
                    os.replace(tmp_path, meta_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        with open(meta_path, 'w', encoding='utf-8') as f:
                            json.dump(snapshot, f)
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass
                    else:
                        time.sleep(0.02)
        except Exception:
            pass


def _read_job_state(job_id):
    with _JOB_STATE_LOCK:
        meta_path = _job_meta_path(job_id)
        if os.path.exists(meta_path):
            try:
                with open(meta_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    _JOB_STATE_CACHE[job_id] = data
                    return dict(data)
            except Exception:
                pass
        if job_id in _JOB_STATE_CACHE:
            return dict(_JOB_STATE_CACHE[job_id])
        return None


def _cleanup_stale_jobs(max_age_seconds=3600):
    """Remove abandoned job files older than max_age_seconds."""
    now = time.time()
    jdir = _jobs_dir()
    try:
        for fname in os.listdir(jdir):
            fpath = os.path.join(jdir, fname)
            if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > max_age_seconds:
                try:
                    os.remove(fpath)
                except Exception:
                    pass
    except Exception:
        pass


def check_reconciliation(df):
    """
    Checks if running balance equals prev_balance + money_in - money_out.
    Returns (status_text, is_balanced, discrepancy_details)
    """
    bal_col = next((c for c in df.columns if 'BALANCE' in c.upper()), None)
    if not bal_col:
        return f"{len(df)} transactions", True, []

    in_col = None
    out_col = None
    date_col = next((c for c in df.columns if 'DATE' in c.upper()), None)
    desc_col = next((c for c in df.columns if any(k in c.upper() for k in ['DETAIL', 'DESC', 'REMARK'])), None)
    for c in df.columns:
        cu = c.upper().strip()
        if any(cu == k or cu.startswith(k) or cu.endswith(k) for k in ['MONEY IN', 'CASH IN', 'CREDIT', 'DEPOSIT', 'INFLOW', 'PAID IN']) or cu in ['CR', 'CR.']:
            in_col = c
        if any(cu == k or cu.startswith(k) or cu.endswith(k) for k in ['MONEY OUT', 'CASH OUT', 'DEBIT', 'WITHDRAWAL', 'OUTFLOW', 'PAID OUT']) or cu in ['DR', 'DR.']:
            out_col = c

    def to_float(v):
        if pd.isna(v) or v == '':
            return 0.0
        s = str(v).replace(',', '').strip()
        try:
            return float(s)
        except Exception:
            return 0.0

    bals = [to_float(v) for v in df[bal_col]]
    ins = [to_float(v) for v in df[in_col]] if in_col else [0.0] * len(bals)
    outs = [to_float(v) for v in df[out_col]] if out_col else [0.0] * len(bals)

    discrepancy_details = []
    for idx in range(1, len(bals)):
        expected = round(bals[idx - 1] + ins[idx] - outs[idx], 2)
        actual = round(bals[idx], 2)
        diff = round(actual - expected, 2)
        if abs(diff) > 0.05:
            date_val = str(df.iloc[idx][date_col]) if date_col and pd.notna(df.iloc[idx][date_col]) else 'N/A'
            desc_val = str(df.iloc[idx][desc_col]) if desc_col and pd.notna(df.iloc[idx][desc_col]) else ''
            discrepancy_details.append({
                'excel_row': idx + 2,  # +1 for 1-based index, +1 for header row
                'date': date_val,
                'prev_balance': bals[idx - 1],
                'money_in': ins[idx],
                'money_out': outs[idx],
                'expected_balance': expected,
                'actual_balance': actual,
                'diff': diff,
                'details': desc_val[:120],
            })

    if not discrepancy_details:
        return f"Balanced ({len(df)} txns)", True, []
    else:
        return f"Discrepancies ({len(discrepancy_details)} rows)", False, discrepancy_details


def _write_discrepancy_report(report_path, original_filename, total_rows, discrepancy_details):
    lines = [
        "========================================================================",
        "                 BANK STATEMENT DISCREPANCY REPORT                      ",
        "========================================================================",
        f"Source File        : {original_filename}",
        f"Total Transactions : {total_rows}",
        f"Discrepancy Rows   : {len(discrepancy_details)}",
        "Note: Row numbers below match the exact row number in Excel / CSV",
        "      (Row 1 is the header row, Row 2 is the first transaction).",
        "========================================================================",
        "",
    ]
    for item in discrepancy_details:
        lines.append(
            f"Row {item['excel_row']:>4} | Date: {item['date']} | "
            f"Prev Bal: {item['prev_balance']:,.2f} | "
            f"In: {item['money_in']:,.2f} | Out: {item['money_out']:,.2f}"
        )
        lines.append(
            f"         | Expected Bal: {item['expected_balance']:,.2f} | "
            f"Actual Bal: {item['actual_balance']:,.2f} | "
            f"Diff: {item['diff']:+,.2f}"
        )
        if item['details']:
            lines.append(f"         | Details: {item['details']}")
        lines.append("-" * 72)

    with open(report_path, 'w', encoding='utf-8') as f:
        f.write("\r\n".join(lines) + "\r\n")


def _run_conversion_job(job_id, log_id, user_id, pdf_path, output_csv_path, original_filename, bank, include_summary, use_ocr, smart_mode, force_smart_ocr, export_format):
    """Runs inside a background worker thread and updates job JSON with live page progress."""
    close_old_connections()
    start_time = time.time()

    state = {
        'job_id': job_id,
        'user_id': user_id,
        'status': 'processing',
        'cancelled': False,
        'progress': 5,
        'stage': 'Starting conversion...',
        'transactions_count': 0,
        'reconciliation_status': '',
        'output_file': None,
        'download_filename': None,
        'error': None,
    }
    _write_job_state(job_id, state)

    def progress_callback(current_page, total_pages, stage_label="Extracting"):
        if _is_job_cancelled(job_id):
            raise JobCancelled("Cancelled by user")
        if total_pages and total_pages > 0:
            pct = min(95, max(5, int((current_page / float(total_pages)) * 90) + 5))
            state['progress'] = pct
            state['stage'] = f"{stage_label}: Page {current_page} / {total_pages}"
            _write_job_state(job_id, state)

    try:
        success = extract_bank_statement(
            pdf_path,
            output_csv_path,
            progress_callback=progress_callback,
            include_summary=include_summary,
            bank=bank,
            use_ocr=use_ocr,
            smart_mode=smart_mode,
            force_smart_ocr=force_smart_ocr,
        )

        # Delete original PDF immediately for privacy
        try:
            if os.path.exists(pdf_path):
                os.remove(pdf_path)
        except Exception:
            pass

        log = ConversionLog.objects.filter(id=log_id).first()

        if success:
            recon_text = "N/A"
            tx_count = 0
            report_path = None
            report_filename = None
            try:
                if os.path.exists(output_csv_path):
                    df_check = pd.read_csv(output_csv_path)
                    tx_count = len(df_check)
                    recon_text, _, disc_details = check_reconciliation(df_check)
                    if disc_details:
                        report_path = os.path.join(_jobs_dir(), f"{job_id}_discrepancies.txt")
                        report_filename = os.path.splitext(original_filename)[0] + "_discrepancies.txt"
                        _write_discrepancy_report(report_path, original_filename, tx_count, disc_details)
            except Exception:
                recon_text = "N/A"

            if log:
                log.is_successful = True
                log.transactions_count = tx_count
                log.reconciliation_status = recon_text
                log.duration_seconds = round(time.time() - start_time, 2)
                log.save()

            excel_path = output_csv_path.replace('.csv', '.xlsx')
            if export_format == 'excel' and os.path.exists(excel_path):
                final_path = excel_path
                dl_name = original_filename.replace('.pdf', '.xlsx')
                if os.path.exists(output_csv_path):
                    try:
                        os.remove(output_csv_path)
                    except Exception:
                        pass
            elif os.path.exists(output_csv_path):
                final_path = output_csv_path
                dl_name = original_filename.replace('.pdf', '.csv')
                if os.path.exists(excel_path):
                    try:
                        os.remove(excel_path)
                    except Exception:
                        pass
            else:
                if log:
                    log.is_successful = False
                    log.error_message = "Output file was not found after successful conversion."
                    log.save()
                state['status'] = 'error'
                state['error'] = 'Conversion succeeded but output file was not found.'
                _write_job_state(job_id, state)
                return

            state['status'] = 'done'
            state['progress'] = 100
            state['stage'] = 'Completed!'
            state['transactions_count'] = tx_count
            state['reconciliation_status'] = recon_text
            state['output_file'] = final_path
            state['download_filename'] = dl_name
            state['report_file'] = report_path
            state['report_filename'] = report_filename
            _write_job_state(job_id, state)
        else:
            if log:
                log.duration_seconds = round(time.time() - start_time, 2)
                log.error_message = "Bank logic returned false (Bank not supported or invalid statement)."
                log.save()
            state['status'] = 'error'
            state['error'] = 'Conversion failed or bank not supported. Please make sure it is a valid statement.'
            _write_job_state(job_id, state)
    except JobCancelled:
        for p in (pdf_path, output_csv_path, output_csv_path.replace('.csv', '.xlsx')):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        log = ConversionLog.objects.filter(id=log_id).first()
        if log:
            log.duration_seconds = round(time.time() - start_time, 2)
            log.error_message = "Cancelled by user"
            log.save()
        current = _read_job_state(job_id) or state
        if current.get('status') != 'error':
            state['cancelled'] = True
            state['status'] = 'cancelled'
            state['stage'] = 'Cancelled'
            _write_job_state(job_id, state)
    except Exception as e:
        try:
            if os.path.exists(pdf_path):
                os.remove(pdf_path)
        except Exception:
            pass
        log = ConversionLog.objects.filter(id=log_id).first()
        if log:
            log.duration_seconds = round(time.time() - start_time, 2)
            log.error_message = str(e)
            log.save()
        state['status'] = 'error'
        state['error'] = f'Error occurred: {str(e)}'
        _write_job_state(job_id, state)
    finally:
        close_old_connections()


@login_required
def job_status(request, job_id):
    state = _read_job_state(job_id)
    if not state or state.get('user_id') != request.user.id:
        return JsonResponse({'status': 'error', 'error': 'Job not found.'}, status=404)

    payload = {
        'job_id': job_id,
        'status': state.get('status'),
        'progress': state.get('progress', 0),
        'stage': state.get('stage', ''),
        'transactions_count': state.get('transactions_count', 0),
        'reconciliation_status': state.get('reconciliation_status', ''),
        'download_filename': state.get('download_filename'),
        'download_url': f"/job/{job_id}/download/" if state.get('status') == 'done' else None,
        'report_filename': state.get('report_filename'),
        'report_url': f"/job/{job_id}/report/" if (state.get('status') == 'done' and state.get('report_file')) else None,
        'error': state.get('error'),
    }
    return JsonResponse(payload)


@login_required
def job_report(request, job_id):
    state = _read_job_state(job_id)
    if not state or state.get('user_id') != request.user.id:
        raise Http404("Discrepancy report not found.")

    report_file = state.get('report_file')
    report_name = state.get('report_filename') or 'discrepancies.txt'
    if not report_file or not os.path.exists(report_file):
        raise Http404("Discrepancy report not found.")

    with open(report_file, 'rb') as f:
        report_data = f.read()

    return FileResponse(io.BytesIO(report_data), as_attachment=True, filename=report_name)


@login_required
def job_cancel(request, job_id):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    state = _read_job_state(job_id)
    if not state or state.get('user_id') != request.user.id:
        return JsonResponse({'status': 'error', 'error': 'Job not found.'}, status=404)

    if state.get('status') in ('queued', 'processing'):
        state['cancelled'] = True
        state['status'] = 'cancelled'
        state['stage'] = 'Cancelling...'
        _write_job_state(job_id, state)
    return JsonResponse({'status': state.get('status')})


@login_required
def job_download(request, job_id):
    state = _read_job_state(job_id)
    if not state or state.get('user_id') != request.user.id or state.get('status') != 'done':
        raise Http404("Converted file not found.")

    output_file = state.get('output_file')
    dl_name = state.get('download_filename') or 'converted_statement.csv'
    if not output_file or not os.path.exists(output_file):
        raise Http404("Converted file already cleaned up.")

    with open(output_file, 'rb') as f:
        file_data = f.read()

    # Clean up output file after reading into memory; keep job metadata briefly if a discrepancy report exists
    try:
        os.remove(output_file)
    except Exception:
        pass
    if not state.get('report_file'):
        try:
            os.remove(_job_meta_path(job_id))
        except Exception:
            pass
        with _JOB_STATE_LOCK:
            _JOB_STATE_CACHE.pop(job_id, None)

    resp = FileResponse(io.BytesIO(file_data), as_attachment=True, filename=dl_name)
    resp['X-Transactions-Count'] = str(state.get('transactions_count', 0))
    resp['X-Reconciliation-Status'] = str(state.get('reconciliation_status', ''))
    resp['Access-Control-Expose-Headers'] = 'Content-Disposition, X-Transactions-Count, X-Reconciliation-Status'
    return resp


@login_required
def index(request):
    ocr_supported = is_ocr_available()
    smart_ocr_supported = is_full_ocr_available()

    if request.method == 'POST' and request.FILES.get('pdf_file'):
        _cleanup_stale_jobs()

        pdf_file = request.FILES['pdf_file']
        bank = request.POST.get('bank', 'Auto-Detect')
        include_summary = request.POST.get('include_summary') in ['on', 'true', '1']
        use_ocr = request.POST.get('use_ocr') in ['on', 'true', '1'] if 'use_ocr' in request.POST else ocr_supported
        smart_mode = request.POST.get('smart_mode') in ['on', 'true', '1']
        force_smart_ocr = request.POST.get('force_smart_ocr') in ['on', 'true', '1']
        export_format = request.POST.get('export_format', 'csv')
        original_filename = pdf_file.name
        file_size_kb = round(pdf_file.size / 1024, 1) if hasattr(pdf_file, 'size') else 0.0

        log = ConversionLog.objects.create(
            user=request.user if request.user.is_authenticated else None,
            filename=original_filename,
            file_size_kb=file_size_kb,
            bank_selected=bank,
            include_summary=include_summary,
            export_format=export_format,
            is_successful=False,
        )

        job_id = uuid.uuid4().hex
        fs = FileSystemStorage(location=_jobs_dir())
        saved_name = fs.save(f"{job_id}_{pdf_file.name}", pdf_file)
        pdf_path = fs.path(saved_name)
        output_csv_path = os.path.join(_jobs_dir(), f"{job_id}_converted.csv")

        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest'
        if is_ajax:
            _write_job_state(job_id, {
                'job_id': job_id,
                'user_id': request.user.id,
                'status': 'queued',
                'progress': 2,
                'stage': 'Queued for conversion...',
                'transactions_count': 0,
                'reconciliation_status': '',
                'output_file': None,
                'download_filename': None,
                'error': None,
            })
            _JOB_EXECUTOR.submit(
                _run_conversion_job,
                job_id,
                log.id,
                request.user.id,
                pdf_path,
                output_csv_path,
                original_filename,
                bank,
                include_summary,
                use_ocr,
                smart_mode,
                force_smart_ocr,
                export_format,
            )
            return JsonResponse({'job_id': job_id, 'status': 'queued'})

        # Non-AJAX fallback (synchronous)
        _run_conversion_job(
            job_id,
            log.id,
            request.user.id,
            pdf_path,
            output_csv_path,
            original_filename,
            bank,
            include_summary,
            use_ocr,
            smart_mode,
            force_smart_ocr,
            export_format,
        )
        state = _read_job_state(job_id)
        if state and state.get('status') == 'done':
            return job_download(request, job_id)
        messages.error(request, (state or {}).get('error') or 'Conversion failed.')
        return redirect('/')

    return render(request, 'converter/index.html', {
        'ocr_available': ocr_supported,
        'smart_ocr_available': smart_ocr_supported,
    })
