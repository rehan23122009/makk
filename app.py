from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response, FileResponse, PlainTextResponse
import hashlib
import html
import io
import os
import logging
import requests
import secrets
import time
from collections import defaultdict
from starlette.exceptions import HTTPException as StarletteHTTPException
from datetime import date
from fastapi import HTTPException
from fastapi import Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from sqlalchemy import (
    create_engine,
    text,
    MetaData,
    Table,
    Column,
    Integer,
    String,
    Text,
    DateTime,
    func,
)
import re

def valid_email(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[a-zA-Z]{2,}$", email.strip()))

def clean_text(value: str, max_len: int) -> str:
    return (value or "").strip()[:max_len]

MAX_FILE_SIZE = 10 * 1024 * 1024
def verify_turnstile(token: str) -> bool:
    if not token:
        return False
    try:
        r = requests.post(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={
                "secret": os.getenv("TURNSTILE_SECRET", ""),
                "response": token,
            },
            timeout=5,
        )
        return r.json().get("success", False)
    except Exception:
        return False
def error_page(msg: str):
    return base_page("Error", f"<h2>Something went wrong</h2><p>{msg}</p><a href='/'>Go back</a>")
app = FastAPI()
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        return HTMLResponse(
            base_page(
                title="Page not found — MAKK",
                content="""
                <div class="card">
                  <h1>404 — Page not found</h1>
                  <p>Sorry, we couldn't find that page. It may have moved, or the link is wrong.</p>
                  <a class="button" href="/">Back to home</a>
                  <a class="button" href="/pricing">See pricing</a>
                </div>
                """,
            ),
            status_code=404,
        )
    return HTMLResponse(
        base_page(
            title="Something went wrong — MAKK",
            content=f'<div class="card"><h1>{exc.status_code}</h1><p>{html.escape(str(exc.detail))}</p><a class="button" href="/">Back to home</a></div>',
        ),
        status_code=exc.status_code,
    )
logger = logging.getLogger("makk")
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./makk.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgresql://",
        "postgresql+psycopg2://",
        1
    )
@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
    pool_recycle=300,
    connect_args={"check_same_thread": False} if DATABASE_URL and DATABASE_URL.startswith("sqlite") else {}
) if DATABASE_URL else None

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("email", String(255), unique=True, nullable=False),
    Column("password_hash", String(255), nullable=False),
    Column("created_at", DateTime, server_default=func.now()),
)

sessions = Table(
    "sessions",
    metadata,
    Column("token", String(128), primary_key=True),
    Column("user_id", Integer, nullable=False),
    Column("created_at", DateTime, server_default=func.now()),
)

documents = Table(
    "documents",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", Integer, nullable=False),
    Column("name", String(500), nullable=False),
    Column("text", Text, nullable=False),
    Column("created_at", DateTime, server_default=func.now()),
)

questions = Table(
    "questions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", Integer, nullable=False),
    Column("question", Text, nullable=False),
    Column("answer", Text, nullable=False),
    Column("sources", Text, nullable=False),
    Column("created_at", DateTime, server_default=func.now()),
)

usage = Table(
    "usage",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("usage_date", String(20), primary_key=True),
    Column("question_count", Integer, default=0),
)


def init_db():
    metadata.create_all(engine)

    with engine.begin() as connection:
        existing = connection.execute(
            text("SELECT id FROM users WHERE email = :email"),
            {"email": "demo@makk.ai"}
        ).fetchone()

        if not existing:
            connection.execute(
                text("""
                    INSERT INTO users (email, password_hash)
                    VALUES (:email, :password_hash)
                """),
                {
                    "email": "demo@makk.ai",
                    "password_hash": hash_password("demo1234")
                }
            )


def hash_password(password):
    salt = secrets.token_hex(16)

    password_hash = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        100000
    ).hex()

    return f"{salt}:{password_hash}"


def verify_password(password, stored_password):
    try:
        salt, password_hash = stored_password.split(":")

        new_hash = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            100000
        ).hex()

        return secrets.compare_digest(new_hash, password_hash)

    except Exception:
        return False


def get_current_user(request):
    token = request.cookies.get("makk_session")

    if not token:
        return None

    with engine.connect() as connection:
        user = connection.execute(
            text("""
                SELECT users.id, users.email, users.is_admin
                FROM sessions
                JOIN users ON users.id = sessions.user_id
                WHERE sessions.token = :token
                                AND (expires_at IS NULL OR expires_at > NOW())
            """),
            {"token": token}
        ).fetchone()

    return user
def is_admin_user(request):
    user = get_current_user(request)
    return user is not None and user.is_admin

def get_question_count(user_id):
    with engine.connect() as connection:
        result = connection.execute(
            text("""
                SELECT question_count
                FROM usage
                WHERE user_id = :user_id
                AND usage_date = :usage_date
            """),
            {
                "user_id": user_id,
                "usage_date": date.today().isoformat()
            }
        ).fetchone()

    return result[0] if result else 0


def increase_question_count(user_id):
    with engine.begin() as connection:
        existing = connection.execute(
            text("""
                SELECT question_count
                FROM usage
                WHERE user_id = :user_id
                AND usage_date = :usage_date
            """),
            {
                "user_id": user_id,
                "usage_date": date.today().isoformat()
            }
        ).fetchone()

        if existing:
            connection.execute(
                text("""
                    UPDATE usage
                    SET question_count = question_count + 1
                    WHERE user_id = :user_id
                    AND usage_date = :usage_date
                """),
                {
                    "user_id": user_id,
                    "usage_date": date.today().isoformat()
                }
            )

        else:
            connection.execute(
                text("""
                    INSERT INTO usage (user_id, usage_date, question_count)
                    VALUES (:user_id, :usage_date, 1)
                """),
                {
                    "user_id": user_id,
                    "usage_date": date.today().isoformat()
                }
            )


def extract_pdf_text(content):
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def clean_text(text_value):
    return " ".join(text_value.split())

def split_into_chunks(text_value, chunk_size=900):
    paragraphs = [
        paragraph.strip()
        for paragraph in text_value.split("\n")
        if paragraph.strip()
    ]

    chunks = []
    current_chunk = ""

    for paragraph in paragraphs:
        if len(current_chunk) + len(paragraph) < chunk_size:
            current_chunk += "\n" + paragraph

        else:
            if current_chunk:
                chunks.append(current_chunk.strip())

            current_chunk = paragraph

    if current_chunk:
        chunks.append(current_chunk.strip())

    return chunks


def get_best_context(docs, question, max_chunks=12):
    question_words = [
        word for word in question.lower().split()
        if len(word) > 2
    ]

    all_chunks = []

    for doc in docs:
        chunks = split_into_chunks(doc.text)

        for index, chunk in enumerate(chunks):
            chunk_lower = chunk.lower()

            score = 0

            for word in question_words:
                if word in chunk_lower:
                    score += 1

            all_chunks.append(
                {
                    "document": doc.name,
                    "chunk": chunk,
                    "score": score,
                    "position": index
                }
            )

    all_chunks.sort(
        key=lambda item: (item["score"], -item["position"]),
        reverse=True
    )

    selected_chunks = all_chunks[:max_chunks]

    selected_chunks.sort(
        key=lambda item: item["position"]
    )

    context = ""
    used_documents = []

    for item in selected_chunks:
        context += f"""
Document: {item['document']}
Part {item['position'] + 1}

{item['chunk']}

"""

        if item["document"] not in used_documents:
            used_documents.append(item["document"])

    if not context:
        for doc in docs:
            chunks = split_into_chunks(doc.text)

            for chunk in chunks[:5]:
                context += f"""
Document: {doc.name}

{chunk}

"""

            if doc.name not in used_documents:
                used_documents.append(doc.name)

    return context, used_documents


def get_best_context(docs, question, max_chunks=12):
    question_words = [
        word for word in question.lower().split()
        if len(word) > 2
    ]

    all_chunks = []

    for doc in docs:
        chunks = split_into_chunks(doc.text)

        for index, chunk in enumerate(chunks):
            chunk_lower = chunk.lower()

            score = 0

            for word in question_words:
                if word in chunk_lower:
                    score += 1

            all_chunks.append(
                {
                    "document": doc.name,
                    "chunk": chunk,
                    "score": score,
                    "position": index
                }
            )

    all_chunks.sort(
        key=lambda item: (item["score"], -item["position"]),
        reverse=True
    )

    selected_chunks = all_chunks[:max_chunks]

    selected_chunks.sort(
        key=lambda item: item["position"]
    )

    context = ""
    used_documents = []

    for item in selected_chunks:
        context += f"""
Document: {item['document']}
Part {item['position'] + 1}

{item['chunk']}

"""

        if item["document"] not in used_documents:
            used_documents.append(item["document"])

    if not context:
        for doc in docs:
            chunks = split_into_chunks(doc.text)

            for chunk in chunks[:5]:
                context += f"""
Document: {doc.name}

{chunk}

"""

            if doc.name not in used_documents:
                used_documents.append(doc.name)

    return context, used_documents

def ask_ai(question, context):
    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        return "AI is not configured yet. Please add GROQ_API_KEY in Render Environment."

    context = context[:6000] + ("\n\n[Document context truncated for this answer.]" if len(context) > 6000 else "")

    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    data = {
        "model": "openai/gpt-oss-120b",
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are MAKK, an enterprise AI knowledge assistant. "
                    "Answer strictly using the provided document context. "
                    "Use only facts found in the context. "
                    "If the answer is not present, clearly say you cannot find it. "
                    "Do not invent information. "
                    "Detect the language of the user's question and reply in the same language. "
                    "If the question is in English, answer in simple English. "
                    "If the question is in Bengali, answer in simple Bengali. "
                    "If the question is in Hindi, answer in simple Hindi. "
                    "If the question is in Spanish, answer in simple Spanish. "
                    "If the question is in French, answer in simple French. "
                    "If the question is in German, answer in simple German. "
                    "If the question is in Portuguese, answer in simple Portuguese. "
                    "If the question is in Arabic, answer in simple Arabic. "
                    "If the question is in Chinese, answer in simple Chinese. "
                    "If the question is in Japanese, answer in simple Japanese. "
                    "If the question is in Russian, answer in simple Russian. "
                    "If the question is in another language, reply in that same language. "
                    "Use short, clear bullet points when helpful. "
                    "Keep the answer concise and easy to read. "
                    "At the end, mention which document parts support the answer."
                )
            },
            {
                "role": "user",
                "content": f"Document context:\n{context}\n\nQuestion: {question}"
            }
        ],
        "temperature": 0.2
    }

    try:
        response = requests.post(
            url,
            headers=headers,
            json=data,
            timeout=60
        )

        response.raise_for_status()

        return response.json()["choices"][0]["message"]["content"]

    except Exception as error:
        return f"AI answer failed: {error}"


def summarize_ai(document_text):
    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        lines = [
            line.strip()
            for line in document_text.split("\n")
            if line.strip()
        ]

        return "<br>".join(lines[:10])

    url = "https://api.groq.com/openai/v1/chat/completions"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    data = {
        "model": "openai/gpt-oss-120b",
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are MAKK. Summarize the provided document clearly "
                    "in simple English. Use short bullet points."
                )
            },
            {
                "role": "user",
                "content": document_text[:12000]
            }
        ],
        "temperature": 0.3
    }

    try:
        response = requests.post(
            url,
            headers=headers,
            json=data,
            timeout=45
        )

        response.raise_for_status()

        return response.json()["choices"][0]["message"]["content"]

    except Exception as error:
        return f"Summary failed: {error}"

QUESTION_TIMESTAMPS = defaultdict(list)
RATE_LIMIT_SECONDS = 60
RATE_LIMIT_MAX = 5


def is_rate_limited(user_id):
    now = time.time()
    timestamps = QUESTION_TIMESTAMPS[user_id]

    QUESTION_TIMESTAMPS[user_id] = [
        timestamp
        for timestamp in timestamps
        if now - timestamp < RATE_LIMIT_SECONDS
    ]

    if len(QUESTION_TIMESTAMPS[user_id]) >= RATE_LIMIT_MAX:
        return True

    QUESTION_TIMESTAMPS[user_id].append(now)
    return False
def safe(value):
    return html.escape(str(value))


def base_page(title, content, description="Upload a PDF and ask anything. MAKK answers in English, Bengali, Hindi and more, with a summary you can download."):
        css = """
    <style>
      * { box-sizing: border-box; }
      body {
        margin: 0;
        font-family: Arial, sans-serif;
        background: #f1f5f9;
        color: #0f172a;
      }
      .topbar {
        background: #0f172a;
        color: white;
        padding: 14px 20px;
      }
      .brand {
        font-size: 22px;
        font-weight: bold;
      }
      .brand span { color: #38bdf8; }
      .container {
        max-width: 900px;
        margin: 20px auto;
        padding: 0 16px;
      }
      .card {
        background: white;
        border: 1px solid #e2e8f0;
        border-radius: 14px;
        padding: 20px;
        margin-bottom: 16px;
      }
      .footer {
        text-align: center;
        padding: 20px;
        color: #64748b;
        font-size: 14px;
      }
      input, textarea, button {
        font-size: 16px;
        padding: 10px;
        border-radius: 8px;
        border: 1px solid #cbd5e1;
        width: 100%;
        margin-bottom: 10px;
      }
      button {
        background: #2563eb;
        color: white;
        border: none;
        cursor: pointer;
      }
      a { color: #2563eb; }
     .answer-box {
  background: #ffffff;
  border: 1px solid #d9e2ef;
  border-radius: 14px;
  padding: 18px;
  margin-top: 16px;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
   white-space: pre-wrap;
}

.answer-box h1,
.answer-box h2,
.answer-box h3 {
  color: #0f172a;
  margin-top: 14px;
  margin-bottom: 8px;
}

.answer-box ul,
.answer-box ol {
  padding-left: 22px;
  margin: 10px 0;
}

.answer-box li {
  margin-bottom: 6px;
  line-height: 1.6;
}

.answer-box strong {
  color: #1d4ed8;
}

.answer-box p {
  line-height: 1.65;
  margin-bottom: 10px;
}
.button {
  display: inline-block;
  background: #2563eb;
  color: white;
  padding: 10px 16px;
  border-radius: 8px;
  text-decoration: none;
  margin-top: 12px;
  margin-right: 10px;
}
    </style>
    """

        return f"""
    <html>
      <head>
      <meta name="google-site-verification" content="MbJGkEYfIHOXXRMTpqWroKUcQ8pfcasQPFyimsXESkQ" />
        <meta name="google-site-verification" content="MbJGkEYfIHOXXRMTpqWroKUcQ8pfcasQPFyimsXESkQ" />
<title>{html.escape(str(title))}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="MAKK plans: free for 3 documents and 10 questions a day, Team $9/user, Business $19/user. Start free, no card needed.">
<meta property="og:title" content="{html.escape(str(title))}">
<meta property="og:description" content="MAKK plans: free for 3 documents and 10 questions a day, Team $9/user, Business $19/user. Start free, no card needed.">
<meta property="og:image" content="https://makk.onrender.com/og.png">
<meta property="og:image:secure_url" content="https://makk.onrender.com/og.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:type" content="website">
<meta property="og:site_name" content="MAKK">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="https://makk.onrender.com/og.png">
<meta name="twitter:title" content="{html.escape(str(title))}">
<meta name="twitter:description" content="MAKK plans: free for 3 documents and 10 questions a day, Team $9/user, Business $19/user. Start free, no card needed.">
<meta name="viewport" content="width=device-width, initial-scale=1">
        {css}
        <script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
      </head>
      <body>
        <div class="topbar">
          <div class="brand">MAKK<span>.</span></div>
        </div>

        <div class="container">
          {content}

          <div class="footer">
            <a href="/search">Search</a> |
            <a href="/pricing">Pricing</a> |
            <a href="/privacy">Privacy</a> |
            <a href="/terms">Terms</a> |
            <a href="/security">Security</a>
          </div>
        </div>
        <div id="cookie-bar" style="display:none;position:fixed;bottom:0;left:0;right:0;background:#111827;color:#f9fafb;padding:16px 20px;font-size:14px;z-index:9999;box-shadow:0 -2px 12px rgba(0,0,0,.15);">
  <div style="max-width:900px;margin:0 auto;display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap;">
    <span style="flex:1;min-width:240px;">
      MAKK uses essential cookies to keep you signed in and remember your preferences.
      <a href="/privacy" style="color:#93c5fd;text-decoration:underline;">Learn more</a>
    </span>
    <button id="cookie-accept" style="background:#2563eb;color:#fff;border:none;padding:9px 22px;border-radius:6px;font-size:14px;font-weight:600;cursor:pointer;">Got it</button>
  </div>
</div>

<script>
(function () {{
  var bar = document.getElementById('cookie-bar');
  if (!bar) return;
  if (localStorage.getItem('makk_cookie_ok') === '1') return;
  bar.style.display = 'block';
  document.getElementById('cookie-accept').addEventListener('click', function () {{
    localStorage.setItem('makk_cookie_ok', '1');
        bar.style.display = 'none';
  }});
  }});
}})();
</script>
      </body>
    </html>
    """


@app.on_event("startup")
def startup():
    init_db()


@app.get("/", response_class=HTMLResponse)
def home():
    content = """
    <h1>MAKK</h1>
    <p>Your company AI knowledge assistant</p>

        <div class="card">
      <form action="/login" method="post">
        <p>Email</p>
        <input name="email" type="email" required>
        <p>Password</p>
        <input name="password" type="password" required>
        <div class="cf-turnstile" data-sitekey="0x4AAAAAAGyWGk_EzFI169j9"></div>
        <button type="submit">Login</button>
      </form>
    </div>

    

        <p><a href="/forgot-password">Forgot password?</a></p>

    <p><a href="/signup">Create account</a></p>
    <p>
      <a href="/privacy">Privacy</a> |
      <a href="/terms">Terms</a> |
      <a href="/security">Security</a>
    </p>
    """

    return base_page("MAKK Login", content)
@app.get("/robots.txt")
def robots_txt():
    content = """User-agent: *
Allow: /
Disallow: /workspace
Disallow: /document/
Disallow: /admin
Disallow: /login
Disallow: /logout

Sitemap: https://makk.onrender.com/sitemap.xml
"""
    return Response(content=content, media_type="text/plain")
@app.get("/og.png")
def og_image():
    return FileResponse("image.png")
@app.get("/sitemap.xml")
def sitemap_xml():
    pages = ["", "/pricing", "/privacy", "/terms", "/security"]
    urls = "".join(
        f"<url><loc>https://makk.onrender.com{p}</loc></url>"
        for p in pages
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + urls +
        "</urlset>"
    )
    return Response(content=content, media_type="application/xml")
@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return """User-agent: *
Allow: /

Sitemap: https://makk.onrender.com/sitemap.xml
"""
@app.get("/sitemap.xml")
def sitemap_xml():
    base = "https://makk.onrender.com"
    pages = ["", "/search", "/pricing", "/privacy", "/terms", "/security"]
    urls = "".join(f"<url><loc>{base}{p}</loc></url>" for p in pages)
    xml = '<?xml version="1.0" encoding="UTF-8"?>' \
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + urls + '</urlset>'
    return Response(content=xml, media_type="application/xml")
@app.post("/login")
@limiter.limit("5/minute")
def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    turnstile: str = Form("", alias="cf-turnstile-response"),
):
    email = clean_text(email).lower()


    if not valid_email(email):
        return error_page("Please enter a valid email address.")
    if len(password) > 200:
        return error_page("Invalid input.")

    if not verify_turnstile(turnstile):
        return error_page("Please complete the verification.")

    with engine.connect() as connection:
        user = connection.execute(
            text("""
                SELECT id, email, password_hash
                FROM users
                WHERE email = :email
            """),
            {"email": email}
        ).fetchone()

    if not user or not verify_password(password, user.password_hash):
            content = """
            <h2>Login failed</h2>
            <p>Wrong email or password.</p>
            <a href="/">Try again</a>
            """
            return HTMLResponse(base_page("Login failed", content), status_code=401)

    token = secrets.token_hex(32)

    token = secrets.token_hex(32)

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM sessions WHERE expires_at < NOW()"))
        connection.execute(
            text("""
                INSERT INTO sessions (token, user_id, expires_at)
                VALUES (:token, :user_id, NOW() + INTERVAL '7 days')
            """),
            {"token": token, "user_id": user.id}
        )

    response = RedirectResponse(url="/workspace", status_code=303)

    response = RedirectResponse(url="/workspace", status_code=303)

    response.set_cookie(
        key="makk_session",
        value=token,
        httponly=True,
        samesite="lax",
        secure=True,
        max_age=60 * 60 * 24 * 7
    )

    return response


@app.get("/forgot-password", response_class=HTMLResponse)
def forgot_password():
    content = """
    <div class="card">
        <h2>Forgot password</h2>
        <p>Enter your account email to get a password reset link.</p>

        <form action="/forgot-password" method="post">
            <p>Email</p>
            <input name="email" type="email" required>
            <button type="submit">Get reset link</button>
        </form>
    </div>

    <p><a href="/">Back to login</a></p>
    """

    return base_page("Forgot password", content)


@app.post("/forgot-password")
def create_password_reset(email: str = Form(...)):
    with engine.connect() as connection:
        user = connection.execute(
            text("""
                SELECT id
                FROM users
                WHERE email = :email
            """),
            {"email": email}
        ).fetchone()

    if not user:
        content = """
        <h2>Reset link</h2>
        <p>If this email belongs to an account, a reset link has been created.</p>
        <a href="/">Back to login</a>
        """

        return base_page("Password reset", content)

    reset_token = secrets.token_hex(32)

    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO password_resets (token, user_id)
                VALUES (:token, :user_id)
            """),
            {
                "token": reset_token,
                "user_id": user.id
            }
        )

    reset_link = f"https://makk.onrender.com/reset-password?token={reset_token}"

    content = f"""
    <h2>Reset link</h2>
    <p>Use this one-time link to set a new password:</p>

    <p><a href="{reset_link}">Open password reset link</a></p>

    <p>Copy this link if the button does not work:</p>
    <p><code>{reset_link}</code></p>

    <a href="/">Back to login</a>
    """

    return base_page("Password reset", content)


@app.get("/reset-password", response_class=HTMLResponse)
def reset_password_page(token: str):
    with engine.connect() as connection:
        reset = connection.execute(
            text("""
                SELECT id
                FROM password_resets
                WHERE token = :token
            """),
            {"token": token}
        ).fetchone()

    if not reset:
        content = """
        <h2>Invalid reset link</h2>
        <p>This password reset link is invalid or has already been used.</p>
        <a href="/forgot-password">Request a new link</a>
        """

        return base_page("Password reset", content)

    content = f"""
    <div class="card">
        <h2>Set new password</h2>

        <form action="/reset-password?token={token}" method="post">
            <p>New password</p>
            <input name="password" type="password" required>

            <p>Confirm new password</p>
            <input name="confirm_password" type="password" required>

            <button type="submit">Reset password</button>
        </form>
    </div>

    <p><a href="/">Back to login</a></p>
    """

    return base_page("Set new password", content)


@app.post("/reset-password")
def reset_password(token: str, password: str = Form(...), confirm_password: str = Form(...)):
    if password != confirm_password:
        content = """
        <h2>Password reset failed</h2>
        <p>Passwords do not match.</p>
        <a href="/">Back to login</a>
        """

        return base_page("Password reset", content)

    with engine.begin() as connection:
        reset = connection.execute(
            text("""
                SELECT id, user_id
                FROM password_resets
                WHERE token = :token
            """),
            {"token": token}
        ).fetchone()

        if not reset:
            content = """
            <h2>Invalid reset link</h2>
            <p>This password reset link is invalid or has already been used.</p>
            <a href="/forgot-password">Request a new link</a>
            """

            return base_page("Password reset", content)

        connection.execute(
            text("""
                UPDATE users
                SET password_hash = :password_hash
                WHERE id = :user_id
            """),
            {
                "password_hash": hash_password(password),
                "user_id": reset.user_id
            }
        )

        connection.execute(
            text("""
                DELETE FROM password_resets
                WHERE id = :reset_id
            """),
            {"reset_id": reset.id}
        )

    content = """
    <h2>Password updated</h2>
    <p>Your password has been reset successfully.</p>
    <a href="/">Log in</a>
    """

    return base_page("Password reset", content)




@app.get("/signup", response_class=HTMLResponse)
def signup_page():
    content = """
    <h1>Create MAKK account</h1>

        <div class="card">
      <form action="/signup" method="post">
        <p>Email</p>
        <input name="email" type="email" required>
        <p>Password</p>
        <input name="password" type="password" minlength="8" required>
        <div class="cf-turnstile" data-sitekey="0x4AAAAAAGyWGk_EzFI169j9"></div>
        <button type="submit">Create account</button>
      </form>
    </div>

    <a href="/">Back to login</a>
    """

    return base_page("MAKK Signup", content)



@app.post("/signup")
def signup(
    email: str = Form(...),
    password: str = Form(...),
    turnstile: str = Form("", alias="cf-turnstile-response"),
):
    email = clean_text(email, 254).lower()

    if not valid_email(email):
        return error_page("Please enter a valid email address.")
    if len(password) < 8:
        return error_page("Password must be at least 8 characters.")
    if len(password) > 200:
        return error_page("Password is too long.")

    if not verify_turnstile(turnstile):
        return error_page("Please complete the verification.")

    with engine.begin() as connection:
        existing = connection.execute(
            text("""
                SELECT id
                FROM users
                WHERE email = :email
            """),
            {"email": email}
        ).fetchone()

        if existing:
            content = """
            <h2>Account already exists</h2>
            <a href="/signup">Try another email</a>
            """

            return base_page("Signup failed", content)

        connection.execute(
            text("""
                INSERT INTO users (email, password_hash)
                VALUES (:email, :password_hash)
            """),
            {
                "email": email,
                "password_hash": hash_password(password)
            }
        )

    content = """
    <h2>Account created</h2>
    <p>You can now login.</p>
    <a href="/">Login</a>
    """

    return base_page("Account created", content)


@app.get("/workspace", response_class=HTMLResponse)
def workspace(request: Request):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        docs = connection.execute(
            text("""
                SELECT id, name, text, created_at
                FROM documents
                WHERE user_id = :user_id
                ORDER BY id DESC
            """),
            {"user_id": user.id}
        ).fetchall()

        history = connection.execute(
            text("""
                SELECT question, answer, sources, created_at
                FROM questions
                WHERE user_id = :user_id
                ORDER BY id DESC
                LIMIT 10
            """),
            {"user_id": user.id}
        ).fetchall()

    doc_list = ""

    for doc in docs:
        doc_list += f"""
        <div class="card">
          <b>{safe(doc.name)}</b><br>
          {len(doc.text.split())} words<br>
          <a href="/document/{doc.id}">Open</a> |
          <a href="/delete/{doc.id}" class="danger">Delete</a>
        </div>
        """

    history_html = ""

    if history:
        history_items = ""

        for item in history:
            history_items += f"""
            <div class="card">
              <b>{safe(item.question)}</b><br>
              {safe(item.answer[:250])}...
            </div>
            """

        history_html = f"""
        <h2>Recent questions</h2>
        {history_items}
        <form method="post" action="/clear-history" style="display:inline;">
  <button type="submit" class="danger">Clear history</button>
</form>
        """

    questions_used = get_question_count(user.id)

    content = f"""
    <h1>MAKK Enterprise Workspace</h1>
    <p>Welcome, {safe(user.email)}</p>

    <div class="card">
      <h2>Your plan</h2>
      <p>Documents: {len(docs)} / 3</p>
      <p>Questions used today: {questions_used} / 10</p>
    </div>

    <h2>Your documents</h2>
    {doc_list if doc_list else "<p>No documents uploaded yet.</p>"}

    <h2>Upload documents</h2>
    <div class="card">
      <form action="/upload" method="post" enctype="multipart/form-data">
        <input name="files" type="file" accept=".pdf,.txt" multiple required>
        <button type="submit">Upload</button>
      </form>
    </div>

    <h2>Ask MAKK</h2>
    <div class="card">
      <form action="/ask" method="post">
        <input name="question" type="text" placeholder="Ask about all documents" required>
        <button type="submit">Ask MAKK</button>
      </form>
    </div>

    {history_html}

    <p>
      <a href="/pricing">View pricing</a> |
      <a href="/privacy">Privacy</a> |
      <a href="/terms">Terms</a> |
      <a href="/security">Security</a> |
      <a href="/logout">Logout</a>
    </p>
    """

    return base_page("MAKK Workspace", content)


@app.post("/upload", response_class=HTMLResponse)
def upload(request: Request, files: list[UploadFile] = File(...)):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        current_count = connection.execute(
            text("""
                SELECT COUNT(*)
                FROM documents
                WHERE user_id = :user_id
            """),
            {"user_id": user.id}
        ).fetchone()[0]

    if current_count >= 3:
        content = """
        <h1>Free plan limit reached</h1>
        <p>You can upload up to 3 documents on the Free plan.</p>
        <a href="/pricing">View pricing</a>
        """

        return base_page("Limit reached", content)

    allowed = 3 - current_count
    added = 0

    for file in files:
        if added >= allowed:
            break

        content = file.file.read()                        
        filename = file.filename

        if not filename.lower().endswith(".pdf"):
            content = """
            <h1>Invalid file type</h1>
            <p>Please upload a PDF file.</p>
            <a href="/workspace">Back to workspace</a>
            """

            return base_page("Invalid file", content)

        if len(content) > 10 * 1024 * 1024:
            content = """
            <h1>File too large</h1>
            <p>Please upload a PDF file under 10 MB.</p>
            <a href="/workspace">Back to workspace</a>
            """

            return base_page("File too large", content)

        text_value = extract_pdf_text(content)
        with engine.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO documents (user_id, name, text)
                    VALUES (:user_id, :name, :text_value)
                """),
                {
                    "user_id": user.id,
                    "name": filename,
                    "text_value": text_value
                }
            )

        added += 1

    content = f"""
    <h1>{added} document(s) uploaded</h1>
    <p>MAKK can now answer questions from all your documents.</p>
    <a href="/workspace">Back to workspace</a>
    """

    return base_page("Upload complete", content)


@app.post("/ask", response_class=HTMLResponse)
@limiter.limit("10/minute")
def ask(request: Request, question: str = Form(...)):
    user = get_current_user(request)

    question = question.strip()
    if not question or len(question) > 1000:
        content = """
        <h1>Invalid question</h1>
        <p>Question must be between 1 and 1000 characters.</p>
        <a href="/workspace">Back to workspace</a>
        """
        return base_page("Invalid question", content)

    if get_question_count(user.id) >= 10:
        content = """
        <h1>Daily limit reached</h1>
        <p>You have used 10 questions today.</p>
        <a href="/pricing">View pricing</a>
        """

        return base_page("Limit reached", content)
    if is_rate_limited(user.id):
        content = """
        <h1>Too many requests</h1>
        <p>Please wait a minute before asking another question.</p>
        <a href="/workspace">Back to workspace</a>
        """

        return base_page("Rate limit", content)
    with engine.connect() as connection:
        docs = connection.execute(
            text("""
                SELECT id, name, text
                FROM documents
                WHERE user_id = :user_id
            """),
            {"user_id": user.id}
        ).fetchall()

    if not docs:
        answer = "Please upload documents first."
        sources = ""

    else:
        context, used_documents = get_best_context(docs, question)

        try:
            answer = ask_ai(question, context)
        except Exception:
            logger.exception("ask_ai failed")
            content = """
            <h1>AI is busy</h1>
            <p>We could not get an answer right now. Please try again in a minute.</p>
            <a href="/workspace">Back to workspace</a>
            """
            return base_page("AI unavailable", content)

        sources = "<br>".join(
            safe(document_name)
            for document_name in used_documents
        )

    increase_question_count(user.id)

    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO questions (user_id, question, answer, sources)
                VALUES (:user_id, :question, :answer, :sources)
            """),
            {
                "user_id": user.id,
                "question": question,
                "answer": answer,
                "sources": sources
            }
        )

    content = f"""
    <h1>MAKK Answer</h1>
    <div class="card">
      <b>Document:</b>
      <p>{sources if sources else "No document found."}</p>
    </div>
    <div class="card">
      <h2>Your question</h2>
      <p>{safe(question)}</p>
    </div>

        <div class="card">
      <b>MAKK says:</b>

      
      <div id="makk-answer" class="answer-box">{safe(answer).replace("**", "").replace("\n- ", "\n• ")}</div>
            <a class="button" href="#" onclick="...">Download answer</a>
      <a class="button" href="/workspace">Ask another question</a>
    </div>

    <a href="/workspace">Back to workspace</a>
    """

    return base_page("MAKK Answer", content)

@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request, q: str = ""):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    results_html = ""

    if q:
        search_word = q.strip()

        with engine.connect() as connection:
            docs = connection.execute(
                text("""
                    SELECT id, name, text
                    FROM documents
                    WHERE user_id = :user_id
                    AND text ILIKE :pattern
                    ORDER BY id DESC
                """),
                {
                    "user_id": user.id,
                    "pattern": f"%{search_word}%"
                }
            ).fetchall()

        if docs:
            for doc in docs:
                text_lower = doc.text.lower()
                search_lower = search_word.lower()

                position = text_lower.find(search_lower)

                if position == -1:
                    preview = doc.text[:300]

                else:
                    start = max(0, position - 120)
                    end = min(len(doc.text), position + 300)

                    preview = doc.text[start:end]

                results_html += f"""
                <div class="card">
                  <h2 class="card-title">{safe(doc.name)}</h2>
                  <div class="answer-box">{safe(preview)}</div>
                  <a class="button" href="/document/{doc.id}">Open document</a>
                </div>
                """

        else:
            results_html = """
            <div class="card">
              <p>No matching documents found.</p>
            </div>
            """

    content = f"""
    <h1>Search</h1>
    <p class="muted">Search inside all your documents</p>

    <div class="card">
      <form action="/search" method="get">
        <input name="q" type="text" placeholder="Search all documents" value="{html.escape(q)}" required>
        <button type="submit">Search</button>
      </form>
    </div>

        {results_html}
    """

    return base_page("MAKK Search", content)


@app.get("/pricing", response_class=HTMLResponse)
def pricing():
    content = """
    <h1>MAKK Pricing</h1>

    <div class="card">
      <h2>Free</h2>
      <p>$0 / month</p>
      <p>3 documents</p>
      <p>10 questions per day</p>
      <p><strong>Available now</strong></p>
    </div>

    <div class="card">
      <h2>Team</h2>
      <p>$9 / user / month</p>
      <p>Unlimited documents</p>
      <p>500 questions per user / month</p>
      <p><strong>Coming soon</strong></p>
    </div>

    <div class="card">
      <h2>Business</h2>
      <p>$19 / user / month</p>
      <p>Advanced AI</p>
      <p>Permissions and admin controls</p>
      <p><strong>Coming soon</strong></p>
    </div>

        <a href="/workspace">Back to workspace</a>

    <p class="muted">Need help? Email us at <a href="mailto:techofficialrehan@gmail.com">techofficialrehan@gmail.com</a></p>
    """

    return base_page(
        "MAKK Pricing — Free, Team and Business plans",
        content,
        "Compare MAKK plans: free for 3 documents and 10 questions a day, Team at $9/user and Business at $19/user. Start free, no card needed."
)

@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    content = """
    <h1>Privacy Policy</h1>

    <p>MAKK helps users upload documents and ask questions about them.</p>

    <h2>Information we collect</h2>
    <p>We may collect your email address, password hash, uploaded document text, questions, and question history.</p>

    <h2>How we use information</h2>
    <p>We use this information to provide MAKK services, answer questions, and improve the product.</p>

    <h2>Document data</h2>
    <p>Documents you upload are used to answer your questions. Do not upload confidential or sensitive information unless you understand how it will be stored and used.</p>

    <h2>Data storage</h2>
    <p>MAKK stores data in a managed cloud database.</p>

    <h2>Data deletion</h2>
    <p>You can delete uploaded documents from your workspace. You may also contact us to request account deletion.</p>
    <h2>Cookies</h2>
<p>MAKK uses only essential cookies. These keep you signed in, remember
your preferences, and help protect your account from unauthorized access.</p>
<p>We do not use advertising, analytics, or third-party tracking cookies.
We do not sell your data to anyone.</p>
<p>You can clear or block cookies in your browser settings at any time.
Blocking essential cookies may prevent you from staying signed in.</p>
    <h2>Contact</h2>
    <p>For privacy questions, contact: support@makk.ai</p>

    <a href="/workspace">Back to workspace</a>
    """

    return base_page("Privacy Policy", content)


@app.get("/terms", response_class=HTMLResponse)
def terms():
    content = """
    <h1>Terms of Service</h1>

    <p>By using MAKK, you agree to these terms.</p>

    <h2>Use of service</h2>
    <p>You may use MAKK only for lawful purposes. Do not upload content you do not have permission to use.</p>

    <h2>Account responsibility</h2>
    <p>You are responsible for keeping your account password safe and for all activity under your account.</p>

    <h2>Document ownership</h2>
    <p>You retain ownership of documents you upload. You give MAKK permission to process those documents to provide answers and summaries.</p>

    <h2>Accuracy</h2>
    <p>MAKK may provide incomplete or incorrect information. Always verify important information from the original document.</p>

    <h2>Service availability</h2>
    <p>MAKK may change, pause, or stop the service at any time.</p>

    <h2>Contact</h2>
    <p>For questions, contact: support@makk.ai</p>

    <a href="/workspace">Back to workspace</a>
    """

    return base_page("Terms of Service", content)


@app.get("/security", response_class=HTMLResponse)
def security():
    content = """
    <h1>Security</h1>

    <p>MAKK is designed to help teams work with their documents securely.</p>

    <h2>Current security practices</h2>
    <p>MAKK uses login accounts, password hashing, and session-based authentication to separate user workspaces.</p>

    <h2>Data handling</h2>
    <p>MAKK stores uploaded document text, user accounts, and question history in a managed cloud database.</p>

    <h2>Important notice</h2>
    <p>This is an early demo product. Do not upload highly confidential, financial, medical, legal, or other sensitive documents unless you understand the current limitations.</p>

    <h2>Security improvements</h2>
    <p>We plan to improve encryption, access controls, audit logging, backups, and enterprise security controls.</p>

    <h2>Contact</h2>
    <p>For security questions, contact: security@makk.ai</p>

    <a href="/workspace">Back to workspace</a>
    """

    return base_page("Security", content)


@app.get("/delete/{doc_id}", response_class=HTMLResponse)
def delete_document(request: Request, doc_id: int):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        document = connection.execute(
            text("""
                SELECT id, name
                FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        ).fetchone()

    if not document:
        return RedirectResponse(url="/workspace", status_code=303)

    content = f"""
    <h1>Delete document?</h1>
    <p>Are you sure you want to delete:</p>
    <p><b>{safe(document.name)}</b></p>

        <form method="post" action="/confirm-delete/{document.id}">
      <button type="submit" class="danger">Yes, delete</button>
    </form>
    <a href="/workspace">Cancel</a>
    """

    return base_page("Delete document", content)


@app.post("/confirm-delete/{doc_id}")
def confirm_delete(request: Request, doc_id: int):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        doc = connection.execute(
            text("""
                SELECT name
                FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        ).fetchone()

    if not doc:
        return RedirectResponse(url="/workspace", status_code=303)

    with engine.begin() as connection:
        connection.execute(
            text("""
                DELETE FROM questions
                WHERE user_id = :user_id
                AND sources = :sources
            """),
            {
                "user_id": user.id,
                "sources": safe(doc.name)
            }
        )
        connection.execute(
            text("""
                DELETE FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        )

    return RedirectResponse(url="/workspace", status_code=303)
@app.get("/document/{doc_id}", response_class=HTMLResponse)
def document_preview(request: Request, doc_id: int):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        doc = connection.execute(
            text("""
                SELECT id, name, text
                FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        ).fetchone()

    if not doc:
        return RedirectResponse(url="/workspace", status_code=303)

    lines = [
        line.strip()
        for line in doc.text.split("\n")
        if line.strip()
    ]

    preview = "<br>".join(
        safe(line)
        for line in lines[:15]
    )

    content = f"""
    <h1>Document preview</h1>

    <div class="card">
      <p><b>File:</b> {safe(doc.name)}</p>
      <p><b>Words:</b> {len(doc.text.split())}</p>
    </div>

    <div class="card">
      <h2>First 15 lines</h2>
      <p>{preview}</p>
    </div>

    

    <h2>Ask again</h2>
    <div class="card">
      <form method="post" action="/document/{doc.id}/ask">
        <input type="text" name="question" placeholder="Ask about this document" required>
        <button type="submit">Ask</button>
      </form>
    </div>

    <a href="/workspace">Back to workspace</a>
    <p><a href="/document/{doc.id}/summary">View document summary</a></p>
    """

    return base_page("MAKK Document", content)
      
@app.post("/document/{doc_id}/ask", response_class=HTMLResponse)
def ask_document(request: Request, doc_id: int, question: str = Form(...)):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    question = question.strip()
    if not question or len(question) > 1000:
        content = """
        <h1>Invalid question</h1>
        <p>Question must be between 1 and 1000 characters.</p>
        <a href="/workspace">Back to workspace</a>
        """
        return base_page("Invalid question", content)

    if is_rate_limited(user.id):
        content = """
        <h1>Too many requests</h1>
        <p>Please wait a minute before asking another question.</p>
        <a href="/workspace">Back to workspace</a>
        """
        return base_page("Rate limit", content)

    if get_question_count(user.id) >= 10:
        content = """
        <h1>Daily limit reached</h1>
        <p>You have used 10 questions today.</p>
        <a href="/pricing">View pricing</a>
        """
        return base_page("Limit reached", content)

    with engine.connect() as connection:
        doc = connection.execute(
            text("""
                SELECT id, name, text
                FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        ).fetchone()

    if not doc:
        return RedirectResponse(url="/workspace", status_code=303)

    context = f"Document: {doc.name}\n{doc.text[:12000]}"

    try:
        answer = ask_ai(question, context)
    except Exception:
        logger.exception("ask_ai failed")
        content = """
        <h1>AI is busy</h1>
        <p>We could not get an answer right now. Please try again in a minute.</p>
        <a href="/workspace">Back to workspace</a>
        """
        return base_page("AI unavailable", content)

    increase_question_count(user.id)

    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO questions (user_id, question, answer, sources)
                VALUES (:user_id, :question, :answer, :sources)
            """),
            {
                "user_id": user.id,
                "question": question,
                "answer": answer,
                "sources": safe(doc.name)
            }
        )

    lines = [
        line.strip()
        for line in doc.text.split("\n")
        if line.strip()
    ]

    preview = "<br>".join(
        safe(line)
        for line in lines[:15]
    )

    content = f"""
    <h1>Document preview</h1>

    <div class="card">
      <p><b>File:</b> {safe(doc.name)}</p>
      <p><b>Words:</b> {len(doc.text.split())}</p>
    </div>

    <div class="card">
      <h2>First 15 lines</h2>
      <p>{preview}</p>
    </div>

    <div class="card">
      <b>Answer:</b>
      <p>{safe(answer)}</p>
    </div>

    <h2>Ask again</h2>
    <div class="card">
      <form method="post" action="/document/{doc.id}/ask">
        <input type="text" name="question" placeholder="Ask about this document" required>
        <button type="submit">Ask</button>
      </form>
    </div>

    <a href="/workspace">Back to workspace</a>
    <p><a href="/document/{doc.id}/summary">View document summary</a></p>
    """

    return base_page("MAKK Document", content)
@app.get("/document/{doc_id}/summary", response_class=HTMLResponse)
def document_summary(request: Request, doc_id: int):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        doc = connection.execute(
            text("""
                SELECT id, name, text
                FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        ).fetchone()

    if not doc:
        return RedirectResponse(url="/workspace", status_code=303)
    if is_rate_limited(user.id):
        content = """
        <h1>Too many requests</h1>
        <p>Please wait a minute before requesting another summary.</p>
        <a href="/workspace">Back to workspace</a>
        """

        return base_page("Rate limit", content)
    summary = summarize_ai(doc.text)
    content = f"""
    <h1>Document summary</h1>

    <div class="card">
      <p><b>File:</b> {safe(doc.name)}</p>
    </div>

    <div class="card">
      <b>Summary:</b>
      <p>{safe(summary)}</p>
    </div>

    <a href="/document/{doc.id}/summary/download">Download summary</a>
    <a href="/document/{doc.id}">Back to document</a>
    """

    return base_page("MAKK Summary", content)


@app.get("/document/{doc_id}/summary/download")
def download_summary(request: Request, doc_id: int):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.connect() as connection:
        doc = connection.execute(
            text("""
                SELECT id, name, text
                FROM documents
                WHERE id = :doc_id
                AND user_id = :user_id
            """),
            {
                "doc_id": doc_id,
                "user_id": user.id
            }
        ).fetchone()

    if not doc:
        return RedirectResponse(url="/workspace", status_code=303)
    if is_rate_limited(user.id):
        return RedirectResponse(url="/workspace", status_code=303)
        if get_question_count(user.id) >= 10:
        return RedirectResponse(url="/pricing", status_code=303)

    try:
        summary = summarize_ai(doc.text)
    except Exception:
        logger.exception("summarize_ai failed")
        content = """
        <h1>AI is busy</h1>
        <p>We could not create the summary right now. Please try again in a minute.</p>
        <a href="/workspace">Back to workspace</a>
        """
        return base_page("AI unavailable", content)

    return Response(
        content=summary,
        media_type="text/plain",
        headers={
            "Content-Disposition": "attachment; filename=makk-summary.txt"
        }
)
        logger.exception("summarize_ai failed")
        content = """
        <h1>AI is busy</h1>
        <p>We could not create the summary right now. Please try again in a minute.</p>
        <a href="/workspace">Back to workspace</a>
        """
        return base_page("AI unavailable", content)

    return Response(
        content=summary,
        media_type="text/plain",
        headers={
            "Content-Disposition": "attachment; filename=makk-summary.txt"
        }
    )


@app.post("/clear-history")
def clear_history(request: Request):
    user = get_current_user(request)

    if not user:
        return RedirectResponse(url="/", status_code=303)

    with engine.begin() as connection:
        connection.execute(
            text("""
                DELETE FROM questions
                WHERE user_id = :user_id
            """),
            {"user_id": user.id}
        )

    return RedirectResponse(url="/workspace", status_code=303)


@app.get("/logout")
def logout(request: Request):
    token = request.cookies.get("makk_session")

    if token:
        with engine.begin() as connection:
            connection.execute(
                text("""
                    DELETE FROM sessions
                    WHERE token = :token
                """),
                {"token": token}
            )

    response = RedirectResponse(url="/", status_code=303)

    response.delete_cookie("makk_session")

    return response
    
@app.get("/admin")
def admin_page(request: Request):
    if not is_admin_user(request):
        raise HTTPException(status_code=404)
    with engine.connect() as connection:
        users = connection.execute(
            text("SELECT id, email, is_admin FROM users ORDER BY id")
        ).fetchall()
    rows = "".join(
                f"<tr><td>{u.id}</td><td>{safe(u.email)}</td><td>{u.is_admin}</td></tr>"
        for u in users
    )
    content = f"""
    <h2>Admin Panel</h2>
    <table>
      <tr><th>ID</th><th>Email</th><th>Admin</th></tr>
      {rows}
    </table>
    <a href="/workspace">Back to workspace</a>
    """
    return base_page("Admin", content)

