from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
import uvicorn
import uuid
import json
import sqlite3
from pathlib import Path
import fitz  # PyMuPDF
import base64
import datetime

app = FastAPI(title="Signature Tool")

DATA_DIR = Path("data")
UPLOADS_DIR = DATA_DIR / "uploads"
SIGNED_DIR = DATA_DIR / "signed"
DB_PATH = DATA_DIR / "db.sqlite"

for d in [UPLOADS_DIR, SIGNED_DIR]:
    d.mkdir(parents=True, exist_ok=True)

HEBREW_FONT = "/usr/share/fonts/truetype/freefont/FreeSans.ttf"


def get_db():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS templates (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                filename TEXT NOT NULL,
                fields TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                template_id TEXT NOT NULL,
                field_values TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                signed_at TEXT,
                signed_filename TEXT,
                signer_name TEXT
            );
        """)


init_db()


def font_kwargs():
    if Path(HEBREW_FONT).exists():
        return {"fontfile": HEBREW_FONT}
    return {"fontname": "helv"}


# --- Templates ---

@app.post("/api/templates")
async def create_template(name: str = Form(...), file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "יש להעלות קובץ PDF")
    template_id = str(uuid.uuid4())
    filename = f"{template_id}.pdf"
    (UPLOADS_DIR / filename).write_bytes(await file.read())
    with get_db() as conn:
        conn.execute(
            "INSERT INTO templates VALUES (?, ?, ?, ?, ?)",
            (template_id, name, filename, "[]", datetime.datetime.now().isoformat()),
        )
    return {"id": template_id, "name": name}


@app.get("/api/templates")
def list_templates():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM templates ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


@app.get("/api/templates/{template_id}/pdf")
def get_template_pdf(template_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT filename FROM templates WHERE id=?", (template_id,)).fetchone()
    if not row:
        raise HTTPException(404)
    return FileResponse(str(UPLOADS_DIR / row["filename"]), media_type="application/pdf")


@app.put("/api/templates/{template_id}/fields")
async def update_fields(template_id: str, request: Request):
    body = await request.json()
    with get_db() as conn:
        conn.execute(
            "UPDATE templates SET fields=? WHERE id=?",
            (json.dumps(body.get("fields", [])), template_id),
        )
    return {"ok": True}


@app.delete("/api/templates/{template_id}")
def delete_template(template_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT filename FROM templates WHERE id=?", (template_id,)).fetchone()
        if not row:
            raise HTTPException(404)
        conn.execute("DELETE FROM templates WHERE id=?", (template_id,))
    pdf = UPLOADS_DIR / row["filename"]
    if pdf.exists():
        pdf.unlink()
    return {"ok": True}


# --- Sessions ---

@app.post("/api/sessions")
async def create_session(request: Request):
    body = await request.json()
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM templates WHERE id=?", (body["template_id"],)).fetchone():
            raise HTTPException(404, "תבנית לא נמצאה")
    session_id = str(uuid.uuid4())
    with get_db() as conn:
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                body["template_id"],
                json.dumps(body.get("field_values", {})),
                "pending",
                datetime.datetime.now().isoformat(),
                None, None, None,
            ),
        )
    return {"session_id": session_id}


@app.get("/api/sessions")
def list_sessions():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM sessions ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str):
    with get_db() as conn:
        session = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not session:
            raise HTTPException(404)
        template = conn.execute(
            "SELECT * FROM templates WHERE id=?", (session["template_id"],)
        ).fetchone()
    return {"session": dict(session), "template": dict(template)}


@app.post("/api/sessions/{session_id}/sign")
async def sign_session(session_id: str, request: Request):
    body = await request.json()
    signature_data = body.get("signature")
    signer_name = body.get("signer_name", "")

    if not signature_data:
        raise HTTPException(400, "חסרת חתימה")

    with get_db() as conn:
        session = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not session:
            raise HTTPException(404)
        if session["status"] == "signed":
            raise HTTPException(400, "מסמך כבר נחתם")
        template = conn.execute(
            "SELECT * FROM templates WHERE id=?", (session["template_id"],)
        ).fetchone()

    doc = fitz.open(str(UPLOADS_DIR / template["filename"]))
    fields = json.loads(template["fields"])
    field_values = json.loads(session["field_values"])
    fk = font_kwargs()

    for field in fields:
        page = doc[field.get("page", 0)]
        x, y = field["x_pdf"], field["y_pdf"]

        if field["type"] == "text":
            value = field_values.get(field["name"], "")
            if value:
                page.insert_text(
                    fitz.Point(x, y),
                    value,
                    fontsize=field.get("fontsize", 11),
                    color=(0, 0, 0),
                    **fk,
                )

        elif field["type"] == "signature":
            raw = signature_data.split(",")[1] if "," in signature_data else signature_data
            img_bytes = base64.b64decode(raw)
            w = field.get("width_pdf", 150)
            h = field.get("height_pdf", 60)
            page.insert_image(
                fitz.Rect(x, y, x + w, y + h),
                stream=img_bytes,
                keep_proportion=True,
            )

    # Timestamp footer
    last_page = doc[-1]
    ts = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
    last_page.insert_text(
        fitz.Point(30, last_page.rect.height - 20),
        f'Signed by: {signer_name} | {ts}',
        fontsize=8,
        color=(0.5, 0.5, 0.5),
        **fk,
    )

    signed_filename = f"signed_{session_id}.pdf"
    doc.save(str(SIGNED_DIR / signed_filename))
    doc.close()

    with get_db() as conn:
        conn.execute(
            "UPDATE sessions SET status='signed', signed_at=?, signed_filename=?, signer_name=? WHERE id=?",
            (datetime.datetime.now().isoformat(), signed_filename, signer_name, session_id),
        )

    return {"ok": True}


@app.get("/api/sessions/{session_id}/download")
def download_signed(session_id: str):
    with get_db() as conn:
        session = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    if not session or not session["signed_filename"]:
        raise HTTPException(404)
    return FileResponse(
        str(SIGNED_DIR / session["signed_filename"]),
        media_type="application/pdf",
        filename=f"signed_{session_id[:8]}.pdf",
    )


# --- Static ---

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def admin():
    return FileResponse("static/admin.html")


@app.get("/sign/{session_id}")
def sign_page(session_id: str):
    return FileResponse("static/sign.html")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
