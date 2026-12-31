# CIBIL File Desk - deployment (Render app + existing Render Postgres)

Web app = `server/` (FastAPI + plain HTML/JS) + `cibil_core/` (engine). Uploaded files are processed per request in
a temp folder on the server's disk (deleted when the request ends) and never stored; the database keeps only users, run metadata (counts, file fingerprints) and the audit log - no
customer data. All app tables live in their own schema (`DB_SCHEMA=cibil_desk`), so a database that already holds
other tables can be shared safely: the app only creates its schema and its missing tables, never drops or alters.

## Deploy
1. **Rotate the database password first** if it was ever shared (Render > database > Info > Credentials >
   + New default credential, then delete the old one; update other apps using it).
2. render.com > New > **Blueprint** > pick this repo (`render.yaml`: web service `starter`, region `virginia` = same
   as the database). Fill in:
   - `DATABASE_URL` = the database's **Internal** Database URL (Render > database > Connect)
   - `BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` = your login (12+ chars)
3. Apply. On first start the app creates schema `cibil_desk`, its tables and your admin. Open the URL, log in.
4. Delete `BOOTSTRAP_ADMIN_PASSWORD` (web service > Environment > Save). Add people from the Users page.

Alternative for the first admin, from a PC (External URL, password asked privately):
```
read -s -p "External Database URL: " DATABASE_URL; echo; export DATABASE_URL DB_SCHEMA=cibil_desk
python -m server.manage create-user --email you@company.com --name "Your Name" --role admin; unset DATABASE_URL
```
Changing `SECRET_KEY` logs everyone out.

## Settings (env)
| Name | Meaning |
|---|---|
| `ENV=prod` | production mode: secure cookies, refuses to start without `SECRET_KEY` |
| `DATABASE_URL` | Postgres (prod) / `sqlite:///./cibil_dev.db` (local) |
| `DB_SCHEMA` | Postgres schema for all app tables (`cibil_desk`); unset locally |
| `TRACK_FROM` | first month on the Home page, `YYYY-MM` |
| `DUE_DAYS` | days after the reporting date the upload is due (default 7) |
| `MAX_UPLOAD_MB` | upload limit for all files of one run together, in MB (default `0` = no limit; set a number to cap it). Uploads are kept in temp files on disk, not in memory, so this only protects the server's disk. Uploads from anyone not signed in are refused before the file is read <br>RAM: rows are read as a stream and kept in a temp SQLite file per request (`RUN_STORE`), so a run needs about 150-300 MB whatever the file size (1 GB of mixed exports: about 280 MB) - Starter (512 MB) is enough. Temp disk: up to about the size of the files (1 GB of mixed exports: about 1 GB), only while the request runs. Big Excel files are much slower than CSV |
| `RUN_STORE` | `1` (default): rows of the uploaded files are kept in a temp SQLite file per request, deleted when it ends (RAM stays flat for big files); `0`: keep them in RAM (old way) |
| `ALLOWED_ORIGINS` | extra allowed origins, comma separated (only for a custom domain setup) |

## Local run
```
pip install -r requirements-web.txt
python -m server.manage create-user --email you@company.com --name "You" --role admin   # asks for the password
python -m uvicorn server.main:app --port 8600
python -m pytest tests -q
```

## Never commit
Customer files (xlsx/csv/pdf), `outputs/`, `.env`, `*.db`. `.gitignore` / `.dockerignore` block them; the only
spreadsheet allowed is `cibil_core/assets/blank_template.xlsx` (empty official template).

## Products
Built-in payday brands live in `cibil_core/profiles.py`. New ones are added in the app (Home -> + Add product), or
automatically after the first finished run through "Other payday brand" / First upload.

Legacy Streamlit app (`app.py`, `Dockerfile`): local use only.
