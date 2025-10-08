import streamlit as st
import pandas as pd
import sqlite3
import uuid
import time
import threading
import smtplib
import email.utils
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from subprocess import Popen, PIPE
from datetime import datetime, timedelta, timezone

import shutil
import json
import io
import logging

# ---------------- CONFIG ----------------
DB_PATH = "crm.sqlite3"
# Default sendmail path for Unix-like systems; we'll detect if present.
SENDMAIL_PATH = "/usr/sbin/sendmail"
if not shutil.which(SENDMAIL_PATH):
    SENDMAIL_PATH = None
# ----------------------------------------

# Basic logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

st.set_page_config("E-Mailer", layout="wide")
st.title("📧 E-Mailer")
st.caption("A simple app for campaign-based email sending.")


# ---------------- Helpers ----------------
def now_iso():
    return datetime.now(timezone.utc).isoformat()


def safe_rerun():
    """
    Try to call Streamlit's rerun. If unavailable in this Streamlit version,
    fall back to setting a session token and showing an info message.
    """
    try:
        if hasattr(st, "experimental_rerun"):
            st.experimental_rerun()
            return
        # Some Streamlit installs might still support it under a different import; try anyway.
        st.experimental_rerun()
    except Exception:
        try:
            st.session_state["_rerun_token"] = str(uuid.uuid4())
        except Exception:
            pass
        st.info("Changes saved — please refresh the page to see updates.")


# ---------------- DB ----------------
def get_conn():
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c

def init_db(conn):
    cur = conn.cursor()
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS campaigns (
        id TEXT PRIMARY KEY,
        name TEXT,
        subject_template TEXT,
        body_template TEXT,
        is_html INTEGER,
        sender_name TEXT,
        sender_email TEXT,
        method TEXT,
        smtp_host TEXT,
        smtp_port INTEGER,
        smtp_user TEXT,
        smtp_password TEXT,
        max_per_campaign INTEGER,
        rate_per_minute INTEGER,
        status TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS campaign_recipients (
        id TEXT PRIMARY KEY,
        campaign_id TEXT,
        email TEXT,
        data TEXT,
        status TEXT,
        last_error TEXT,
        sent_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    conn.commit()

conn = get_conn()
init_db(conn)


# ---------------- UTILS ----------------
def render_template(template: str, data: dict):
    out = template or ""
    # naive template replacement ({{col}})
    for k, v in data.items():
        out = out.replace("{{" + k + "}}", str(v))
    return out

def enqueue_campaign(campaign_id, df: pd.DataFrame):
    cur = conn.cursor()
    created_at = now_iso()
    inserted = 0
    for _, row in df.iterrows():
        email_addr = str(row.get("email") or row.get("Email") or "").strip()
        if not email_addr:
            continue
        rid = str(uuid.uuid4())
        # store row as JSON string
        try:
            row_json = row.dropna().to_dict()
            row_json_str = json.dumps(row_json, default=str)
        except Exception:
            row_json_str = json.dumps({"email": email_addr})
        cur.execute("""INSERT INTO campaign_recipients
            (id,campaign_id,email,data,status,created_at)
            VALUES (?,?,?,?,?,?)""",
            (rid, campaign_id, email_addr, row_json_str, "queued", created_at))
        inserted += 1
    conn.commit()
    return inserted

def get_sent_count_last_minute(campaign_id=None):
    minute_ago = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    cur = conn.cursor()
    if campaign_id:
        row = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE sent_at > ? AND campaign_id = ?", (minute_ago, campaign_id)).fetchone()
    else:
        row = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE sent_at > ?", (minute_ago,)).fetchone()
    return row["cnt"] if row else 0

def get_campaign_sent_count(campaign_id):
    cur = conn.cursor()
    row = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='sent'", (campaign_id,)).fetchone()
    return row["cnt"] if row else 0


# ---------------- EMAIL SENDER ----------------
def try_send(method, smtp_conf, sender_name, sender_email, to_email, subject, body, is_html):
    """Send using sendmail or SMTP. Returns (ok: bool, message: str)."""
    if method == "sendmail":
        if not SENDMAIL_PATH:
            return False, "sendmail binary not found on this system"
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = email.utils.formataddr((sender_name, sender_email))
            msg["To"] = to_email
            msg.attach(MIMEText(body, "html" if is_html else "plain"))
            p = Popen([SENDMAIL_PATH, "-t", "-i"], stdin=PIPE)
            p.communicate(msg.as_bytes())
            return p.returncode == 0, f"sendmail code {p.returncode}"
        except Exception as e:
            logging.exception("sendmail failed")
            return False, str(e)
    else:
        try:
            host = smtp_conf.get("host") or ""
            port = int(smtp_conf.get("port") or 587)
            s = smtplib.SMTP(host, port, timeout=30)
            s.ehlo()
            if port == 587:
                try:
                    s.starttls()
                    s.ehlo()
                except Exception:
                    logging.warning("starttls failed or not supported by server")
            if smtp_conf.get("user"):
                s.login(smtp_conf.get("user"), smtp_conf.get("password"))
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = email.utils.formataddr((sender_name, sender_email))
            msg["To"] = to_email
            msg.attach(MIMEText(body, "html" if is_html else "plain"))
            s.sendmail(sender_email, [to_email], msg.as_string())
            s.quit()
            return True, "ok"
        except Exception as e:
            logging.exception("smtp send failed")
            return False, str(e)


def send_loop(campaign_id):
    """
    Runs in a separate thread. Creates its own DB connection (SQLite is not safe
    to share a single connection object across threads).
    """
    thread_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    thread_conn.row_factory = sqlite3.Row
    cur = thread_conn.cursor()

    cam = cur.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    if not cam:
        thread_conn.close()
        return

    # Use per-campaign values but keep them local to the thread
    rate_per_minute = int(cam["rate_per_minute"] or 60)
    max_per_campaign = int(cam["max_per_campaign"] or 0)

    smtp_conf = {
        "host": cam["smtp_host"] or "",
        "port": int(cam["smtp_port"] or 587),
        "user": cam["smtp_user"] or "",
        "password": cam["smtp_password"] or ""
    }

    cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("running", campaign_id))
    thread_conn.commit()

    try:
        # simple per-campaign limiter: timestamps of last sends for this campaign
        send_timestamps = []

        while True:
            status_row = cur.execute("SELECT status FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
            if not status_row or status_row["status"] != "running":
                logging.info("Campaign not running anymore; exiting thread for %s", campaign_id)
                break

            # enforce max per campaign
            sent_total = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='sent'", (campaign_id,)).fetchone()["cnt"]
            if max_per_campaign > 0 and sent_total >= max_per_campaign:
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("paused", campaign_id))
                thread_conn.commit()
                logging.info("Max per campaign reached; pausing campaign %s", campaign_id)
                break

            # prune timestamps older than 60 seconds
            now_ts = datetime.now(timezone.utc).timestamp()
            send_timestamps = [t for t in send_timestamps if now_ts - t < 60.0]
            if len(send_timestamps) >= rate_per_minute:
                time.sleep(0.5)
                continue

            # fetch next queued recipient for this campaign
            row = cur.execute("SELECT * FROM campaign_recipients WHERE campaign_id=? AND status='queued' ORDER BY created_at LIMIT 1", (campaign_id,)).fetchone()
            if not row:
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("completed", campaign_id))
                thread_conn.commit()
                logging.info("No queued recipients; completing campaign %s", campaign_id)
                break

            # parse recipient data (row["data"] may be a JSON string)
            try:
                if row["data"]:
                    if isinstance(row["data"], str):
                        parsed = json.loads(row["data"])
                    else:
                        parsed = row["data"]
                    if isinstance(parsed, dict):
                        data = parsed
                    else:
                        data = pd.read_json(io.StringIO(json.dumps(parsed)), typ="series").to_dict()
                else:
                    data = {}
            except Exception:
                logging.exception("failed to parse row data; falling back")
                data = {"email": row["email"]}

            data.setdefault("email", row["email"])

            subject = render_template(cam["subject_template"], data)
            body = render_template(cam["body_template"], data)

            ok, err = try_send(cam["method"], smtp_conf, cam["sender_name"], cam["sender_email"], row["email"], subject, body, bool(cam["is_html"]))

            cur.execute("UPDATE campaign_recipients SET status=?, last_error=?, sent_at=? WHERE id=?",
                        ("sent" if ok else "failed", "" if ok else str(err), now_iso(), row["id"]))
            thread_conn.commit()

            if ok:
                send_timestamps.append(now_ts)
            else:
                # small sleep on failure to avoid tight-looping on SMTP errors
                time.sleep(1.0)

            # pacing — keep rate roughly under rate_per_minute
            time.sleep(max(0.05, 60.0 / max(1, rate_per_minute)))

    finally:
        # On exit, if campaign still marked running, set to paused
        s = cur.execute("SELECT status FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        if s and s["status"] == "running":
            cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("paused", campaign_id))
            thread_conn.commit()
        thread_conn.close()
        logging.info("Send loop exited for campaign %s", campaign_id)


# ---------------- UI ----------------
def render_create_form():
    """Renders the form for creating a new campaign."""
    with st.form("campform"):
        st.subheader("Campaign Details")
        c1, c2 = st.columns(2)
        name = c1.text_input("Campaign Name", value=f"Campaign {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}")
        sender_name = c2.text_input("Sender Name", value="Your Name")
        sender_email = c1.text_input("Sender Email", value="no-reply@yourdomain.com")

        # If sendmail not available, only show SMTP as option
        if SENDMAIL_PATH is None:
            method = c2.selectbox("Sending Method", ["smtp"], help="sendmail not available on this system")
        else:
            method = c2.selectbox("Sending Method", ["smtp", "sendmail"])

        st.subheader("Email Template")
        subject_tmpl = st.text_input(
            "Subject",
            value="Hello {{first_name}} 👋",
            help="Use {{column_name}} to insert data from your file."
        )
        body_tmpl = st.text_area(
            "Body",
            value="<p>Hi {{first_name}},</p><p>This is a test email from E-digital.</p>",
            height=200,
            help="Use {{column_name}} to insert data from your file."
        )
        is_html = st.checkbox("This email body is HTML", value=True)

        st.subheader("Sending Configuration")
        c1, c2 = st.columns(2)
        max_per_campaign = c1.number_input("Max emails to send (0 for unlimited)", min_value=0, value=0)
        rate_per_minute = c2.number_input("Rate (emails per minute)", min_value=1, value=60)

        # SMTP settings grouped in an expander
        if method == "smtp":
            with st.expander("⚙️ Advanced SMTP Settings", expanded=True):
                c1, c2 = st.columns(2)
                smtp_host = c1.text_input("SMTP Host", value="smtp.gmail.com")
                smtp_port = c2.number_input("SMTP Port", value=587)
                smtp_user = c1.text_input("SMTP Username")
                smtp_password = c2.text_input("SMTP Password", type="password")
        else:
            smtp_host, smtp_port, smtp_user, smtp_password = "", 0, "", ""

        st.subheader("Recipients")
        uploaded_file = st.file_uploader(
            "Upload recipients CSV/Excel file",
            type=["csv", "xlsx", "xls"],
            help="Your file must include an 'email' column. Other columns can be used in the template."
        )

        st.markdown("---")
        create = st.form_submit_button("✅ Create & Enqueue Campaign")

    if create:
        if not uploaded_file:
            st.error("You must upload a recipients file.")
        else:
            try:
                if uploaded_file.name.endswith(".csv"):
                    df = pd.read_csv(uploaded_file)
                else:
                    df = pd.read_excel(uploaded_file)
                if "email" not in df.columns and "Email" not in df.columns:
                    st.error("The uploaded file must include an 'email' or 'Email' column.")
                else:
                    cam_id = str(uuid.uuid4())
                    cur = conn.cursor()
                    cur.execute("""INSERT INTO campaigns
                        (id,name,subject_template,body_template,is_html,sender_name,sender_email,method,
                         smtp_host,smtp_port,smtp_user,smtp_password,max_per_campaign,rate_per_minute,status,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (cam_id, name, subject_tmpl, body_tmpl, int(is_html), sender_name, sender_email, method,
                         smtp_host, int(smtp_port), smtp_user, smtp_password,
                         int(max_per_campaign), int(rate_per_minute), "created", now_iso()))
                    conn.commit()

                    inserted = enqueue_campaign(cam_id, df)
                    st.success(f"Campaign '{name}' created with {inserted} recipients. Go to the Dashboard to start it.")
                    st.balloons()
            except Exception as e:
                logging.exception("Failed creating campaign")
                st.error(f"An error occurred: {e}")


def render_dashboard():
    """Renders the main dashboard with all campaigns."""
    cur = conn.cursor()
    cams = cur.execute("SELECT id, name, status, created_at FROM campaigns ORDER BY created_at DESC").fetchall()

    if not cams:
        st.info("No campaigns found. Create one in the '➕ New Campaign' tab.")
        return

    # Status filters
    status_filter = st.radio(
        "Filter by status:",
        ["All", "running", "paused", "completed", "stopped", "created"],
        horizontal=True
    )

    for cam in cams:
        if status_filter != "All" and cam['status'] != status_filter:
            continue

        with st.expander(f"{cam['name']} (Status: {cam['status'].upper()})", expanded=True):
            sent = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='sent'", (cam["id"],)).fetchone()["cnt"]
            failed = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='failed'", (cam["id"],)).fetchone()["cnt"]
            queued = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='queued'", (cam["id"],)).fetchone()["cnt"]
            total = sent + failed + queued

            # Created timestamp
            st.write(f"Created on: {pd.to_datetime(cam['created_at']).strftime('%Y-%m-%d %H:%M:%S')}")
            processed = sent + failed
            progress_pct = int((processed / total) * 100) if total > 0 else 0
            st.progress(progress_pct)
            st.write(f"{processed} / {total} Processed ({progress_pct}%)")

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("📬 Queued", queued)
            m2.metric("✅ Sent", sent)
            m3.metric("❌ Failed", failed)
            m4.metric("✉️ Total", total)

            st.markdown("---")

            c1, c2, c3, c4 = st.columns([1, 1, 1, 3])
            if c1.button("▶️ Start", key=f"start_{cam['id']}", disabled=cam["status"] == "running"):
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("running", cam["id"]))
                conn.commit()
                t = threading.Thread(target=send_loop, args=(cam["id"],), daemon=True)
                t.start()
                st.success(f"Starting campaign '{cam['name']}'...")
                safe_rerun()

            if c2.button("⏸️ Pause", key=f"pause_{cam['id']}", disabled=cam["status"] != "running"):
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("paused", cam["id"]))
                conn.commit()
                st.info(f"Pausing campaign '{cam['name']}'.")
                safe_rerun()

            if c3.button("⏹️ Stop", key=f"stop_{cam['id']}", disabled=cam["status"] in ["stopped", "completed"]):
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("stopped", cam["id"]))
                # prefer 'canceled' over 'failed' when stopping intentionally
                cur.execute("UPDATE campaign_recipients SET status=? WHERE campaign_id=? AND status='queued'", ("canceled", cam["id"]))
                conn.commit()
                st.warning(f"Stopping campaign '{cam['name']}'.")
                safe_rerun()

            # Show recipient details checkbox (replaces non-existent st.toggle)
            if st.checkbox("Show recipient details", key=f"show_{cam['id']}"):
                recipients = cur.execute("SELECT email, status, last_error, sent_at FROM campaign_recipients WHERE campaign_id=?", (cam["id"],)).fetchall()
                if recipients:
                    df = pd.DataFrame([dict(x) for x in recipients])
                    # Use new width api
                    st.dataframe(df, width="stretch")
                else:
                    st.write("No recipients found for this campaign yet.")


# Tabs
tab1, tab2 = st.tabs(["📊 Dashboard", "➕ New Campaign"])

with tab1:
    render_dashboard()

with tab2:
    render_create_form()
