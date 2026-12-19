# Production Deployment Guide (`bank-converter.cbvh66.com`)

## Server Details
- **Ubuntu Server:** `ssh -p 2026 cbvh@192.168.11.246`
- **App Directory:** `/var/www/bank-statement-converter`
- **Systemd Service:** `bank-converter`
- **Git Remotes (from local `D:\Programming\web-converter`):**
  - `origin`: `https://github.com/LimDina01/PDF-to-Excel-Converter-.git`
  - `production`: `ssh://cbvh@192.168.11.246:2026/var/www/bank-statement-converter`

---

## Standard Update & Deploy Steps

### 1. Commit & Push from Local PC (PowerShell)
```powershell
cd D:\Programming\web-converter
git status
git add banks/ convert_statement.py converter/ requirements.txt
git commit -m "your commit message"
git push origin main
git push production main
```

> **If `git push production main` says `Working directory has unstaged changes`:**
> SSH into the server and stash local changes first:
> ```bash
> cd /var/www/bank-statement-converter
> git stash
> ```
> Then re-run `git push production main` from your local PC, and run `git stash pop` on the server if you need to restore any server-only edits.

### 2. Install Dependencies & Restart on Ubuntu Server (SSH)
```bash
ssh -p 2026 cbvh@192.168.11.246
cd /var/www/bank-statement-converter
source venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py collectstatic --noinput
sudo systemctl restart bank-converter
sudo systemctl status bank-converter
```

---

## Troubleshooting
- **View live app logs:**
  ```bash
  sudo journalctl -u bank-converter -n 50 --no-pager
  ```
- **If OpenCV / RapidOCR complains about missing `libGL.so.1`:**
  ```bash
  sudo apt install -y libgl1 libglib2.0-0
  sudo systemctl restart bank-converter
  ```
- **Check Nginx config & reload (if Nginx was edited):**
  ```bash
  sudo nginx -t && sudo systemctl reload nginx
  ```
