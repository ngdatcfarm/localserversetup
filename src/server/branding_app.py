"""Public landing page for doihong.io.vn — deliberately does nothing else.

This module exists because app_8003 used to run `src.server.main:app`, the
same module as app_8002. That was disabled on 2026-09-26 and must stay that
way: `main.py` starts an MQTT subscriber and the whole BrooderController
loop, so a second copy meant two controllers driving the same heaters, two
writers into brooder_power_history, and two copies of every notification.
The visible symptom (a 502 on doihong.io.vn) was the harmless part.

So: this file imports nothing from `iot`, touches no database, opens no
MQTT connection and holds no state. If you ever need it to, the invariant
this module exists to protect is broken — start a separate service with its
own resource ownership instead of a second copy of the main app.
"""

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI(
    title="Đồi Hồng",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

MANAGER_URL = "https://quanly.doihong.io.vn"


@app.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """Liveness for the guardian supervisor.

    The supervisor queries /health on every service it manages, so this has
    to stay dependency-free — a check that can fail for reasons unrelated
    to the process is how a healthy tunnel ended up being restarted every
    five minutes.
    """
    return JSONResponse({"status": "ok", "service": "branding"})


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> HTMLResponse:
    return HTMLResponse(LANDING_HTML)


LANDING_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Đồi Hồng — Nông trại gà</title>
<meta name="description" content="Nông trại chăn nuôi gà công nghiệp Đồi Hồng.">
<style>
  :root {
    --ink: #1f2933;
    --muted: #6b7280;
    --line: #e5e7eb;
    --accent: #b45309;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    color: var(--ink);
    background: #fafaf9;
    padding: 2rem;
  }
  main { max-width: 34rem; width: 100%; }
  h1 {
    font-size: 2rem;
    font-weight: 600;
    letter-spacing: -0.01em;
    margin: 0 0 0.5rem;
  }
  p { color: var(--muted); line-height: 1.6; margin: 0 0 2rem; }
  a.cta {
    display: inline-block;
    padding: 0.7rem 1.4rem;
    border: 1px solid var(--line);
    border-radius: 0.5rem;
    text-decoration: none;
    color: var(--ink);
    font-weight: 500;
    background: #fff;
  }
  a.cta:hover { border-color: var(--accent); color: var(--accent); }
  footer {
    margin-top: 3rem;
    padding-top: 1rem;
    border-top: 1px solid var(--line);
    color: var(--muted);
    font-size: 0.85rem;
  }
</style>
</head>
<body>
<main>
  <h1>Đồi Hồng</h1>
  <p>
    Nông trại chăn nuôi gà công nghiệp. Hệ thống giám sát nhiệt độ, độ ẩm,
    khí độc và công suất sưởi tự động cho từng khu chăn nuôi.
  </p>
  <a class="cta" href="__MANAGER_URL__">Vào hệ thống quản lý</a>
  <footer>© Đồi Hồng</footer>
</main>
</body>
</html>
""".replace("__MANAGER_URL__", MANAGER_URL)
