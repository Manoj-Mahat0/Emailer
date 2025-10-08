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

# ---------------- CONFIG ----------------
DB_PATH = "crm.sqlite3"
SENDMAIL_PATH = "/usr/sbin/sendmail"
# ----------------------------------------

st.set_page_config("E-Mailer", layout="wide")
st.title("📧 E-Mailer")
st.caption("A simple app for campaign-based email sending.")


# ---------------- DB (No Changes) ----------------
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

def now_iso():
    return datetime.now(timezone.utc).isoformat()

# ---------------- UTILS (No Changes) ----------------
def render_template(template: str, data: dict):
    out = template or ""
    for k, v in data.items():
        out = out.replace("{{" + k + "}}", str(v))
    return out

def enqueue_campaign(campaign_id, df: pd.DataFrame):
    cur = conn.cursor()
    created_at = now_iso()
    for _, row in df.iterrows():
        email_addr = str(row.get("email") or row.get("Email") or "").strip()
        if not email_addr:
            continue
        rid = str(uuid.uuid4())
        cur.execute("""INSERT INTO campaign_recipients
            (id,campaign_id,email,data,status,created_at)
            VALUES (?,?,?,?,?,?)""",
            (rid, campaign_id, email_addr, row.to_json(), "queued", created_at))
    conn.commit()

def get_sent_count_last_minute():
    minute_ago = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    cur = conn.cursor()
    row = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE sent_at > ?", (minute_ago,)).fetchone()
    return row["cnt"] if row else 0

def get_campaign_sent_count(campaign_id):
    cur = conn.cursor()
    row = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='sent'", (campaign_id,)).fetchone()
    return row["cnt"] if row else 0

# ---------------- EMAIL SENDER (No Changes) ----------------
def try_send(method, smtp_conf, sender_name, sender_email, to_email, subject, body, is_html):
    if method == "sendmail":
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = email.utils.formataddr((sender_name, sender_email))
        msg["To"] = to_email
        msg.attach(MIMEText(body, "html" if is_html else "plain"))
        p = Popen([SENDMAIL_PATH, "-t", "-i"], stdin=PIPE)
        p.communicate(msg.as_bytes())
        return p.returncode == 0, f"sendmail code {p.returncode}"
    else:
        try:
            s = smtplib.SMTP(smtp_conf["host"], smtp_conf["port"], timeout=30)
            s.ehlo()
            if smtp_conf["port"] == 587:
                s.starttls()
                s.ehlo()
            if smtp_conf["user"]:
                s.login(smtp_conf["user"], smtp_conf["password"])
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = email.utils.formataddr((sender_name, sender_email))
            msg["To"] = to_email
            msg.attach(MIMEText(body, "html" if is_html else "plain"))
            s.sendmail(sender_email, [to_email], msg.as_string())
            s.quit()
            return True, "ok"
        except Exception as e:
            return False, str(e)

def send_loop(campaign_id):
    cur = conn.cursor()
    cam = cur.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    if not cam:
        return

    rate_per_minute = int(cam["rate_per_minute"] or 60)
    max_per_campaign = int(cam["max_per_campaign"] or 0)

    smtp_conf = {
        "host": cam["smtp_host"],
        "port": int(cam["smtp_port"] or 587),
        "user": cam["smtp_user"],
        "password": cam["smtp_password"]
    }

    cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("running", campaign_id))
    conn.commit()

    try:
        while True:
            status_row = cur.execute("SELECT status FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
            if not status_row or status_row["status"] != "running":
                break

            sent_total = get_campaign_sent_count(campaign_id)
            if max_per_campaign > 0 and sent_total >= max_per_campaign:
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("paused", campaign_id))
                conn.commit()
                break

            sent_last_min = get_sent_count_last_minute()
            if sent_last_min >= rate_per_minute:
                time.sleep(2)
                continue

            row = cur.execute("SELECT * FROM campaign_recipients WHERE campaign_id=? AND status='queued' ORDER BY created_at LIMIT 1", (campaign_id,)).fetchone()
            if not row:
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("completed", campaign_id))
                conn.commit()
                break

            data = pd.read_json(row["data"], typ='series').to_dict() if row["data"] else {}
            data.setdefault("email", row["email"])
            subject = render_template(cam["subject_template"], data)
            body = render_template(cam["body_template"], data)
            ok, err = try_send(cam["method"], smtp_conf, cam["sender_name"], cam["sender_email"], row["email"], subject, body, bool(cam["is_html"]))

            cur.execute("UPDATE campaign_recipients SET status=?, last_error=?, sent_at=? WHERE id=?",
                        ("sent" if ok else "failed", "" if ok else err, now_iso(), row["id"]))
            conn.commit()
            time.sleep(max(0.1, 60.0 / rate_per_minute))
    finally:
        cur.execute("SELECT status FROM campaigns WHERE id=?", (campaign_id,))
        s = cur.fetchone()
        if s and s["status"] == "running":
            cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("paused", campaign_id))
            conn.commit()

# ---------------- UI (Improved) ----------------
def render_create_form():
    """Renders the form for creating a new campaign."""
    with st.form("campform"):
        st.subheader("Campaign Details")
        c1, c2 = st.columns(2)
        name = c1.text_input("Campaign Name", value=f"Campaign {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}")
        sender_name = c2.text_input("Sender Name", value="Your Name")
        sender_email = c1.text_input("Sender Email", value="no-reply@yourdomain.com")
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
        
        # --- UI IMPROVEMENT: Group SMTP settings in an expander ---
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
                df = pd.read_csv(uploaded_file) if uploaded_file.name.endswith(".csv") else pd.read_excel(uploaded_file)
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
                    enqueue_campaign(cam_id, df)
                    st.success(f"Campaign '{name}' created with {len(df)} recipients. Go to the Dashboard to start it.")
                    st.balloons()
            except Exception as e:
                st.error(f"An error occurred: {e}")

def render_dashboard():
    """Renders the main dashboard with all campaigns."""
    cur = conn.cursor()
    cams = cur.execute("SELECT id, name, status, created_at FROM campaigns ORDER BY created_at DESC").fetchall()

    if not cams:
        st.info("No campaigns found. Create one in the '➕ New Campaign' tab.")
        return

    # --- UI IMPROVEMENT: Status filters ---
    status_filter = st.radio(
        "Filter by status:",
        ["All", "running", "paused", "completed", "stopped", "created"],
        horizontal=True
    )
    
    for cam in cams:
        if status_filter != "All" and cam['status'] != status_filter:
            continue

        # --- UI IMPROVEMENT: Use expander for each campaign ---
        with st.expander(f"{cam['name']} (Status: {cam['status'].upper()})", expanded=True):
            sent = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='sent'", (cam["id"],)).fetchone()["cnt"]
            failed = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='failed'", (cam["id"],)).fetchone()["cnt"]
            queued = cur.execute("SELECT COUNT(*) as cnt FROM campaign_recipients WHERE campaign_id=? AND status='queued'", (cam["id"],)).fetchone()["cnt"]
            total = sent + failed + queued
            
            # --- UI IMPROVEMENT: Visual progress bar and metrics ---
            st.write(f"Created on: {pd.to_datetime(cam['created_at']).strftime('%Y-%m-%d %H:%M:%S')}")
            progress_value = (sent + failed) / total if total > 0 else 0
            st.progress(progress_value, text=f"{sent + failed} / {total} Processed")

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("📬 Queued", queued)
            m2.metric("✅ Sent", sent)
            m3.metric("❌ Failed", failed)
            m4.metric("✉️ Total", total)

            st.markdown("---")

            # --- UI IMPROVEMENT: Action buttons in columns ---
            c1, c2, c3, c4 = st.columns([1, 1, 1, 3])
            if c1.button("▶️ Start", key=f"start_{cam['id']}", disabled=cam["status"] == "running"):
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("running", cam["id"]))
                conn.commit()
                t = threading.Thread(target=send_loop, args=(cam["id"],), daemon=True)
                t.start()
                st.toast(f"Starting campaign '{cam['name']}'...")
                st.rerun()

            if c2.button("⏸️ Pause", key=f"pause_{cam['id']}", disabled=cam["status"] != "running"):
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("paused", cam["id"]))
                conn.commit()
                st.toast(f"Pausing campaign '{cam['name']}'.")
                st.rerun()

            if c3.button("⏹️ Stop", key=f"stop_{cam['id']}", disabled=cam["status"] in ["stopped", "completed"]):
                cur.execute("UPDATE campaigns SET status=? WHERE id=?", ("stopped", cam["id"]))
                # Mark remaining queued items as 'failed' to stop them from being picked up
                cur.execute("UPDATE campaign_recipients SET status=? WHERE campaign_id=? AND status='queued'", ("failed", cam["id"]))
                conn.commit()
                st.toast(f"Stopping campaign '{cam['name']}'.", icon="🛑")
                st.rerun()

            with st.container():
                if st.toggle("Show recipient details", key=f"show_{cam['id']}"):
                    recipients = cur.execute("SELECT email, status, last_error, sent_at FROM campaign_recipients WHERE campaign_id=?", (cam["id"],)).fetchall()
                    if recipients:
                        df = pd.DataFrame([dict(x) for x in recipients])
                        st.dataframe(df, use_container_width=True)
                    else:
                        st.write("No recipients found for this campaign yet.")


# --- UI IMPROVEMENT: Use tabs for navigation ---
tab1, tab2 = st.tabs(["📊 Dashboard", "➕ New Campaign"])

with tab1:
    render_dashboard()

with tab2:
    render_create_form()

