import io
import zipfile
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
EXT_DIR = BASE_DIR / "chrome_extension"

app = FastAPI()


class ExtensionCookieSync(BaseModel):
    web_cookie: str
    web_authuser: int | None = None
    captured_at: int | None = None
    extension_id: str | None = None


@app.get("/api/extension/status")
async def get_extension_status():
    return {
        "ok": True,
        "extension_dir": str(EXT_DIR),
        "download_url": "/api/extension/download.zip",
    }


@app.get("/api/extension/download.zip")
async def download_extension_zip():
    if not EXT_DIR.exists() or not EXT_DIR.is_dir():
        raise HTTPException(status_code=404, detail="Extension directory not found")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(EXT_DIR.rglob("*")):
            if file_path.is_file():
                arcname = Path("chrome_extension") / file_path.relative_to(EXT_DIR)
                zf.write(file_path, arcname.as_posix())
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="antigravity-cookie-sync-extension.zip"'},
    )
