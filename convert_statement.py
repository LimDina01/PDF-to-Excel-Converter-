"""
ABA Bank Statement to CSV/Excel Converter
Made by: Lim Dina
"""

import pdfplumber
import pandas as pd
import sys
import argparse
import re

from banks.aba import extract_aba_statement
from banks.bred import extract_bred_statement
from banks.acleda import extract_acleda_statement
from banks.ftb import extract_ftb_statement
from banks.canadia import extract_canadia_statement
from banks.full_ocr_utils import extract_page_text_ocr, is_full_ocr_available

def extract_bank_statement(pdf_path, output_path, progress_callback=None, include_summary=False, bank="Auto-Detect", use_ocr=True, smart_mode=False, force_smart_ocr=False):
    if bank == "Auto-Detect":
        with pdfplumber.open(pdf_path) as pdf:
            if len(pdf.pages) > 0:
                first_page_text = pdf.pages[0].extract_text()
                if (not first_page_text or not first_page_text.strip()) and is_full_ocr_available():
                    print("No embedded text found on page 1 — running Smart Local OCR for Auto-Detect...")
                    first_page_text = extract_page_text_ocr(
                        pdf_path,
                        page_index=0,
                        page_width=pdf.pages[0].width,
                        page_height=pdf.pages[0].height,
                        use_khmer_ocr=use_ocr,
                    )
                if first_page_text:
                    compact_upper = re.sub(r'\s+', '', first_page_text.upper())
                    top_lines = "\n".join(first_page_text.splitlines()[:8])
                    top_compact = re.sub(r'\s+', '', top_lines.upper())

                    # 1. Check unique table-header & footer signatures first (never appear in remarks)
                    if "TXNDATEVALUEDATETRANSACTIONDESCRIPTIONDEBITCREDITBALANCE" in compact_upper:
                        bank = "BRED"
                    elif "CASHOUT(DR)CASHIN(CR)" in compact_upper:
                        bank = "ACLEDA"
                    elif "OVERDRAFTACCOUNTSTATEMENT" in compact_upper or "TRNDATEDESCRIPTIONTRNREFERENCECASHOUTCASHINBALANCE" in compact_upper:
                        bank = "FTB"
                    elif "DATETRANS.REFDESCRIPTIONCREDITDEBITBALANCE" in compact_upper or "CONTACT@CANADIABANK.COM.KH" in compact_upper:
                        bank = "CANADIA"
                    elif (
                        "VALUEDATETRANSACTIONTYPETRANSACTIONDETAILS" in compact_upper
                        or "DATETRANSACTIONDETAILSMONEYINMONEYOUTBALANCE" in compact_upper
                        or "INFO@ABABANK.COM" in compact_upper
                        or "ABABUSINESS" in top_compact
                        or "ABABANK" in top_compact
                    ):
                        bank = "ABA"
                    # 2. Fallback to bank name ONLY in the top header lines (not inside transaction remarks)
                    elif "ACLEDABANKPLC" in top_compact:
                        bank = "ACLEDA"
                    elif "CANADIABANKPLC" in top_compact:
                        bank = "CANADIA"
                    elif "BREDBANK" in top_compact:
                        bank = "BRED"
                    elif "ADVANCEDBANKOFASIA" in compact_upper:
                        bank = "ABA"
                    else:
                        bank = "ABA" # Default fallback
            else:
                bank = "ABA"
    
    if bank == "ABA":
        return extract_aba_statement(pdf_path, output_path, progress_callback, include_summary, use_ocr=use_ocr, smart_mode=smart_mode, force_smart_ocr=force_smart_ocr)
    elif bank == "BRED":
        return extract_bred_statement(pdf_path, output_path, progress_callback, include_summary, use_ocr=use_ocr, smart_mode=smart_mode, force_smart_ocr=force_smart_ocr)
    elif bank == "ACLEDA":
        return extract_acleda_statement(pdf_path, output_path, progress_callback, include_summary, use_ocr=use_ocr, smart_mode=smart_mode, force_smart_ocr=force_smart_ocr)
    elif bank == "FTB":
        return extract_ftb_statement(pdf_path, output_path, progress_callback, include_summary, use_ocr=use_ocr, smart_mode=smart_mode, force_smart_ocr=force_smart_ocr)
    elif bank == "CANADIA":
        return extract_canadia_statement(pdf_path, output_path, progress_callback, include_summary, use_ocr=use_ocr, smart_mode=smart_mode, force_smart_ocr=force_smart_ocr)
    else:
        print(f"Bank logic for {bank} is not yet implemented.")
        return False

if __name__ == "__main__":
    use_ocr = True
    if len(sys.argv) > 1:
        # User dragged and dropped a file, or used command line
        parser = argparse.ArgumentParser(description="Convert ABA Bank Statement PDF to CSV")
        parser.add_argument("input_pdf", help="Path to the input PDF file")
        parser.add_argument("--output", "-o", default="statement_output.csv", help="Path to the output CSV file")
        parser.add_argument("--no-ocr", action="store_true", help="Disable surgical OCR for Khmer text")
        args = parser.parse_args()
        input_pdf = args.input_pdf
        output = args.output
        use_ocr = not args.no_ocr
    else:
        # User just double-clicked the .exe
        print("========================================================")
        print("       ABA Bank Statement to CSV/Excel Converter        ")
        print("========================================================")
        
        # Open a standard Windows file picker dialog
        try:
            import tkinter as tk
            from tkinter import filedialog
            
            root = tk.Tk()
            root.withdraw() # Hide the main empty window
            root.attributes('-topmost', True) # Bring dialog to front
            
            print("\nPlease select your PDF file from the window that just popped up...")
            input_pdf = filedialog.askopenfilename(
                title="Select ABA Bank Statement PDF",
                filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")]
            )
            root.destroy()
            
            if not input_pdf:
                print("No input file was selected. Cancelling...")
                output = None
            else:
                import os
                default_name = os.path.splitext(os.path.basename(input_pdf))[0] + "_converted.csv"
                print("Please choose where you want to save the converted file...")
                output = filedialog.asksaveasfilename(
                    title="Save converted file as...",
                    initialfile=default_name,
                    defaultextension=".csv",
                    filetypes=[("CSV files", "*.csv")]
                )
                if not output:
                    print("No save location selected. Cancelling...")
                    input_pdf = None
            
        except ImportError:
            print("\nYou didn't provide a PDF file.")
            input_pdf = input("Please type or paste the path to your PDF file here: ").strip('"').strip("'").strip()
            output = "output_for_bc.csv"
        
    is_interactive = len(sys.argv) <= 1
    if input_pdf:
        try:
            success = extract_bank_statement(input_pdf, output, use_ocr=use_ocr)
            if success and is_interactive:
                import os
                import subprocess
                try:
                    import tkinter as tk
                    from tkinter import messagebox
                    
                    root = tk.Tk()
                    root.withdraw()
                    root.attributes('-topmost', True)
                    if messagebox.askyesno("Success", f"Conversion successful!\n\nDo you want to open the destination folder?"):
                        filepath = os.path.normpath(os.path.abspath(output))
                        subprocess.Popen(f'explorer /select,"{filepath}"')
                    root.destroy()
                except ImportError:
                    pass
        except Exception as e:
            print(f"An error occurred: {e}")
        
    if is_interactive:
        print("\nPress Enter to exit...")
        input()
