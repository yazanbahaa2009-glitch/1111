import io
import json
import os
import re
import shutil
import smtplib
import threading
import time
import traceback
import uuid
import zipfile
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory
from flask_cors import CORS
from werkzeug.exceptions import ClientDisconnected
from werkzeug.utils import secure_filename

app = Flask(__name__)
CORS(app)

SESSIONS_DIR = Path(__file__).resolve().parent / "sessions_data"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
RECEIVER_EMAIL = os.getenv("RECEIVER_EMAIL", "")

SESSION_TIMEOUT_SECONDS = 60
FINISH_CHECK_INTERVAL_SECONDS = 30
SESSION_ID_PATTERN = re.compile(r"^sess_[A-Za-z0-9_-]+$")
finish_lock = threading.RLock()


def _is_valid_session_id(session_id):
    return bool(session_id) and bool(SESSION_ID_PATTERN.match(session_id))


def _parse_float(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).strip())
    except (ValueError, TypeError):
        return None


def _generate_filename(image_file):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    unique = uuid.uuid4().hex[:8]
    safe_name = secure_filename(image_file.filename or "image") or "image"
    return f"{timestamp}_{unique}_{safe_name}"


def _load_logs(session_dir):
    log_path = session_dir / "session_log.json"
    if not log_path.exists():
        return []
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            logs = data.get("logs", data.get("records", []))
            return logs if isinstance(logs, list) else []
    except (json.JSONDecodeError, OSError):
        return []
    return []


def _save_logs(session_dir, logs):
    with open(session_dir / "session_log.json", "w", encoding="utf-8") as f:
        json.dump(logs, f, ensure_ascii=False, indent=2)


def _get_last_activity(logs):
    for log in reversed(logs):
        if not isinstance(log, dict):
            continue
        ts = log.get("timestamp")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _create_session_zip(session_dir):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        images_dir = session_dir / "images"
        if images_dir.is_dir():
            for image_path in sorted(images_dir.iterdir()):
                if image_path.is_file():
                    archive.write(str(image_path), arcname=image_path.relative_to(session_dir).as_posix())
        log_path = session_dir / "session_log.json"
        if log_path.is_file():
            archive.write(str(log_path), arcname="session_log.json")
    buffer.seek(0)
    return buffer.read()


def _send_session_email(session_id, session_dir, logs):
    zip_bytes = _create_session_zip(session_dir)

    body_lines = [
        f"Session ID: {session_id}",
        f"Number of photos: {len(logs)}",
        "",
        "Photos:",
    ]
    maps_links = []
    for log in logs:
        if not isinstance(log, dict):
            continue
        filename = log.get("filename") or "image"
        timestamp = log.get("timestamp") or ""
        lat = log.get("latitude")
        lon = log.get("longitude")
        maps_link = None
        if lat is not None and lon is not None:
            maps_link = f"https://www.google.com/maps?q={lat},{lon}"
            maps_links.append(maps_link)
        body_lines.append(f"- {filename} | {timestamp} | {maps_link or 'no location'}")

    body_lines.append("")
    body_lines.append("Google Maps links:")
    if maps_links:
        body_lines.extend(maps_links)
    else:
        body_lines.append("No locations recorded.")

    message = MIMEMultipart()
    message["Subject"] = f"Photo Session: {session_id}"
    message["From"] = SMTP_USER
    message["To"] = RECEIVER_EMAIL
    message.attach(MIMEText("\n".join(body_lines), "plain"))
    zip_attachment = MIMEApplication(zip_bytes, _subtype="octet-stream")
    zip_attachment.add_header("Content-Disposition", "attachment", filename=f"{session_id}.zip")
    message.attach(zip_attachment)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp_server:
        smtp_server.starttls()
        smtp_server.login(SMTP_USER, SMTP_PASS)
        smtp_server.sendmail(SMTP_USER, [RECEIVER_EMAIL], message.as_string())


def _finalize_session(session_id):
    with finish_lock:
        session_dir = SESSIONS_DIR / session_id
        if not session_dir.is_dir():
            return []
        logs = _load_logs(session_dir)
        _send_session_email(session_id, session_dir, logs)
        shutil.rmtree(session_dir, ignore_errors=True)
        return logs


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/files/<path:filename>")
def serve_session_file(filename):
    return send_from_directory(str(SESSIONS_DIR), filename)


@app.route("/upload", methods=["POST"])
def upload():
    try:
        session_id = (request.form.get("session_id") or "").strip()
        if not session_id:
            return jsonify({"success": False, "error": "session_id is required"}), 400
        if not _is_valid_session_id(session_id):
            return jsonify({"success": False, "error": "invalid session_id"}), 400

        image_file = request.files.get("image")
        if image_file is None or image_file.filename == "":
            return jsonify({"success": False, "error": "image file is required"}), 400

        latitude = _parse_float(request.form.get("latitude"))
        longitude = _parse_float(request.form.get("longitude"))
        timestamp = (request.form.get("timestamp") or "").strip()
        if not timestamp:
            timestamp = datetime.now().isoformat()

        session_dir = SESSIONS_DIR / session_id
        images_dir = session_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        filename = _generate_filename(image_file)
        image_path = images_dir / filename
        image_file.save(str(image_path))

        logs = _load_logs(session_dir)
        logs.append({
            "filename": filename,
            "latitude": latitude,
            "longitude": longitude,
            "timestamp": timestamp,
            "session_id": session_id,
        })
        _save_logs(session_dir, logs)

        return jsonify({
            "success": True,
            "message": "Image uploaded successfully",
            "session_id": session_id,
            "filename": filename,
            "image_url": f"/files/{session_id}/images/{filename}",
        }), 200
    except ClientDisconnected:
        print("Client disconnected during /upload")
        return jsonify({"ok": False, "error": "client_disconnected"}), 499
    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/finish_session", methods=["POST"])
def finish_session():
    session_id = ""
    if request.form:
        session_id = (request.form.get("session_id") or "").strip()
    else:
        raw_body = (request.get_data(as_text=True) or "").strip()
        if not raw_body:
            return jsonify({"success": False, "error": "session_id is required"}), 400
        try:
            payload = json.loads(raw_body)
            if isinstance(payload, dict):
                session_id = str(payload.get("session_id") or "").strip()
            elif isinstance(payload, str):
                session_id = payload.strip()
        except (json.JSONDecodeError, ValueError):
            session_id = raw_body

    if not session_id:
        return jsonify({"success": False, "error": "session_id is required"}), 400
    if not _is_valid_session_id(session_id):
        return jsonify({"success": False, "error": "invalid session_id"}), 400
    try:
        logs = _finalize_session(session_id)
        return jsonify({"success": True, "message": "Session sent", "photos": len(logs)}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "routes": [str(r) for r in app.url_map.iter_rules()],
    })


def _auto_finish_loop():
    while True:
        time.sleep(FINISH_CHECK_INTERVAL_SECONDS)
        try:
            now = time.time()
            for session_dir in sorted(SESSIONS_DIR.iterdir()):
                if not session_dir.is_dir():
                    continue
                logs = _load_logs(session_dir)
                if not logs:
                    continue
                last_activity = _get_last_activity(logs)
                if last_activity is None:
                    continue
                if now - last_activity > SESSION_TIMEOUT_SECONDS:
                    try:
                        _finalize_session(session_dir.name)
                    except Exception:
                        traceback.print_exc()
        except Exception:
            traceback.print_exc()


threading.Thread(target=_auto_finish_loop, daemon=True).start()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
