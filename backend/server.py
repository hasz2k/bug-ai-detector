"""Bug AI Detector Engine - serwer FastAPI (CachyOS).

Uruchomienie z katalogu projektu:
    python backend/server.py
    # lub
    uvicorn backend.server:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import mss
import numpy as np
import torch
from fastapi import BackgroundTasks, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from ultralytics import YOLO

# Katalog główny projektu, niezależnie od miejsca uruchomienia.
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    # Pozwala na `python backend/server.py` (importy `backend.*` wymagają katalogu projektu w sys.path).
    sys.path.insert(0, str(BASE_DIR))

from backend.agent_playwright import LOGS_DIR, VIDEOS_DIR, run_autonomous_qa_agent  # noqa: E402
from backend.detection import BUG_CLASS_IDS, apply_mask, parse_classes, to_detections  # noqa: E402
from backend.integrations import (  # noqa: E402
    ConfigError,
    TrackerError,
    create_jira_issue,
    create_redmine_issue,
)
from backend.reports import REPORTS_DIR, generate_csv_report, generate_pdf_report  # noqa: E402
from backend.webhooks import notify_all  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("backend")

# --- Konfiguracja (można nadpisać zmiennymi środowiskowymi) -------------------
# Model v4 był trenowany na 1280px (dla ONNX z dynamic=False musi się zgadzać).
IMGSZ = int(os.environ.get("IMGSZ", 1280))
FRAME_INTERVAL = float(os.environ.get("FRAME_INTERVAL", 0.005))
WS_PAUSE = 0.001
CONF_THRESHOLD = float(os.environ.get("CONF", 0.25))
DEFAULT_TARGET_URL = "http://localhost:8085"

# Domyślny filtr klas: CLASSES="6,7,8" lub CLASSES=bugs (tylko defekty). Puste = wszystkie.
# Dashboard może go zmienić w locie dla swojego połączenia ({"filter": "bugs" | "all"}).
DEFAULT_CLASSES: list[int] | None = parse_classes(os.environ.get("CLASSES"))

# Stałe regiony do zamaskowania (współrzędne ekranu): MASK_REGIONS="l,t,w,h;l,t,w,h"
MASK_REGIONS: list[dict[str, int]] = [
    dict(zip(("left", "top", "width", "height"), map(int, part.split(","))))
    for part in os.environ.get("MASK_REGIONS", "").split(";")
    if part.strip()
]

# Numer monitora w mss (1 = główny, 2 = drugi ...)
CAPTURE_MONITOR = int(os.environ.get("CAPTURE_MONITOR", 1))

# Opcjonalny region przechwytywania: CAPTURE_REGION="left,top,width,height"
_region = os.environ.get("CAPTURE_REGION")
CAPTURE_REGION: dict[str, int] | None = (
    dict(zip(("left", "top", "width", "height"), map(int, _region.split(","))))
    if _region
    else None
)

# CORS: lista dozwolonych adresów dashboardu (CORS_ORIGINS w .env, rozdzielane przecinkami).
_DEFAULT_ORIGINS = "http://localhost:8085,http://127.0.0.1:8085"
CORS_ORIGINS: list[str] = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", _DEFAULT_ORIGINS).split(",")
    if origin.strip()
]

DEVICE: int | str = 0 if torch.cuda.is_available() else "cpu"

# Na GPU preferujemy .engine / .pt (PyTorch), na CPU — OpenVINO / ONNX / PyTorch.
if DEVICE == "cpu":
    MODEL_CANDIDATES = (
        BASE_DIR / "yolov8_ui_bugs_openvino_model",
        BASE_DIR / "yolov8_ui_bugs.onnx",
        BASE_DIR / "yolov8_ui_bugs.pt",
        BASE_DIR / "yolov8n.pt",
    )
else:
    MODEL_CANDIDATES = (
        BASE_DIR / "yolov8_ui_bugs.engine",
        BASE_DIR / "yolov8_ui_bugs.pt",
        BASE_DIR / "yolov8_ui_bugs.onnx",
        BASE_DIR / "yolov8n.pt",
    )


def _mtime(path: Path) -> float:
    """Czas modyfikacji pliku lub (dla katalogu OpenVINO) najnowszego pliku w środku."""
    if path.is_dir():
        return max((f.stat().st_mtime for f in path.rglob("*") if f.is_file()), default=path.stat().st_mtime)
    return path.stat().st_mtime


def load_detection_model() -> tuple[YOLO, Path | None, list[str]]:
    """Zwraca (model, ścieżka, ostrzeżenia). Ostrzega, gdy wybrany plik jest starszy
    od innego kandydata — typowy przypadek: stary .onnx wygrywa z nowymi wagami .pt."""
    existing = [c for c in MODEL_CANDIDATES if c.exists() and c.name != "yolov8n.pt"]
    warnings: list[str] = []
    for candidate in MODEL_CANDIDATES:
        if candidate.exists():
            newer = [c.name for c in existing if _mtime(c) > _mtime(candidate) + 1]
            if newer:
                msg = (f"Wczytano {candidate.name}, ale nowsze są: {', '.join(newer)}. "
                       f"Wyeksportuj model ponownie albo usuń {candidate.name}.")
                warnings.append(msg)
                log.warning(msg)
            if candidate.name == "yolov8n.pt":
                warnings.append("Używany jest bazowy yolov8n.pt (klasy COCO), nie model UI.")
            log.info("Znaleziono silnik modelu: %s", candidate.name)
            return YOLO(str(candidate), task="detect"), candidate, warnings
    log.warning("Brak wytrenowanego modelu UI w %s — używam fallbacku yolov8n.pt", BASE_DIR)
    warnings.append("Brak modelu UI — pobrano bazowy yolov8n.pt (klasy COCO).")
    return YOLO("yolov8n.pt"), None, warnings


class IssueReportRequest(BaseModel):
    title: str
    description: str
    system: str = "jira"


class ExportReportRequest(BaseModel):
    session_id: str
    target_url: str = DEFAULT_TARGET_URL
    detections: list[dict[str, Any]] = Field(default_factory=list)


class DetectorState:
    def __init__(self) -> None:
        self.model: YOLO | None = None
        self.model_path: Path | None = None
        self.model_warnings: list[str] = []
        self.capture_mode: str = "starting"
        self.origin: tuple[int, int] = (0, 0)  # lewy górny róg klatki na ekranie
        self.frame_size: tuple[int, int] | None = None
        self.last_fps: float = 0.0
        self.clients: int = 0
        self.latest: np.ndarray | None = None
        self.frame_id: int = 0
        self.frame_lock = threading.Lock()
        self.infer_lock = threading.Lock()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def capture_worker(self) -> None:
        """Przechwytywanie ekranu (Wayland/KDE przez spectacle w /dev/shm, X11 przez mss)."""
        is_wayland = os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"

        if is_wayland and shutil.which("spectacle"):
            shm_path = "/dev/shm/bug_ai_frame.png"
            self.capture_mode = "wayland-spectacle"
            if CAPTURE_REGION:
                self.origin = (CAPTURE_REGION["left"], CAPTURE_REGION["top"])
            log.info(
                "Wykryto Wayland — przechwytywanie natywne przez spectacle (%s), region=%s",
                shm_path,
                CAPTURE_REGION,
            )
            try:
                while not self.stop.is_set():
                    subprocess.run(
                        ["spectacle", "-b", "-n", "-f", "-o", shm_path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    img = cv2.imread(shm_path)
                    if img is not None:
                        if CAPTURE_REGION:
                            l, t = CAPTURE_REGION["left"], CAPTURE_REGION["top"]
                            w, h = CAPTURE_REGION["width"], CAPTURE_REGION["height"]
                            img = np.ascontiguousarray(img[t : t + h, l : l + w])
                        with self.frame_lock:
                            self.latest = img
                            self.frame_size = (img.shape[1], img.shape[0])
                            self.frame_id += 1
                    time.sleep(FRAME_INTERVAL)
            finally:
                if os.path.exists(shm_path):
                    os.remove(shm_path)
            return

        with mss.mss() as sct:
            monitor = CAPTURE_REGION or sct.monitors[CAPTURE_MONITOR]
            self.capture_mode = "x11-mss"
            self.origin = (int(monitor["left"]), int(monitor["top"]))
            log.info("Przechwytywanie X11 (mss): %s", monitor)
            while not self.stop.is_set():
                frame = np.ascontiguousarray(np.asarray(sct.grab(monitor))[:, :, :3])
                with self.frame_lock:
                    self.latest = frame
                    self.frame_size = (frame.shape[1], frame.shape[0])
                    self.frame_id += 1
                time.sleep(FRAME_INTERVAL)

    def get_frame(self) -> tuple[int, np.ndarray | None]:
        with self.frame_lock:
            return self.frame_id, self.latest

    def infer(self, frame: np.ndarray, classes: list[int] | None = None):
        assert self.model is not None, "Model nie został załadowany"
        with self.infer_lock:
            return self.model(
                frame, imgsz=IMGSZ, conf=CONF_THRESHOLD, device=DEVICE, classes=classes, verbose=False
            )[0]

    def detect(self, frame: np.ndarray, classes: list[int] | None = None) -> list[dict[str, Any]]:
        """Inferencja + konwersja do formatu dashboardu (używane też przez agenta)."""
        result = self.infer(frame, classes)
        h, w = frame.shape[:2]
        return to_detections(result, self.model.names, w, h)


state = DetectorState()


@asynccontextmanager
async def lifespan(_: FastAPI):
    log.info("Inicjalizacja Bug AI Detector Engine (IMGSZ=%d, CONF=%.2f)...", IMGSZ, CONF_THRESHOLD)
    log.info("Urządzenie inferencji: %s", DEVICE)
    state.model, state.model_path, state.model_warnings = load_detection_model()

    log.info("Rozgrzewanie silnika inferencyjnego...")
    dummy = np.zeros((IMGSZ, IMGSZ, 3), dtype=np.uint8)
    for _ in range(3):
        state.model(dummy, imgsz=IMGSZ, device=DEVICE, verbose=False)

    state.stop.clear()
    state.thread = threading.Thread(target=state.capture_worker, daemon=True)
    state.thread.start()
    try:
        yield
    finally:
        state.stop.set()
        if state.thread:
            state.thread.join(timeout=2)
        log.info("Zamykanie serwera Bug AI...")


app = FastAPI(title="Bug AI Detector API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=600,
)

# Pliki generowane przez agenta i raporty (linki zwracane przez API).
for route, directory in (("/logs", LOGS_DIR), ("/videos", VIDEOS_DIR), ("/reports", REPORTS_DIR)):
    directory.mkdir(parents=True, exist_ok=True)
    app.mount(route, StaticFiles(directory=directory), name=route.strip("/"))


# --- Integracje z systemami zgłoszeń -----------------------------------------
def _create_jira(report: IssueReportRequest) -> tuple[dict[str, Any], str]:
    key = create_jira_issue(summary=report.title, description=report.description).get("key")
    return {"issue_key": key}, str(key)


def _create_redmine(report: IssueReportRequest) -> tuple[dict[str, Any], str]:
    issue_id = (
        create_redmine_issue(subject=report.title, description=report.description)
        .get("issue", {})
        .get("id")
    )
    return {"issue_key": f"#{issue_id}", "issue_id": issue_id}, f"#{issue_id}"


ISSUE_BACKENDS = {
    "jira": ("Jira", _create_jira),
    "redmine": ("Redmine", _create_redmine),
}


# Sesje agenta w pamięci (ostatnie MAX_AGENT_SESSIONS).
AGENT_SESSIONS: dict[str, dict[str, Any]] = {}
MAX_AGENT_SESSIONS = 20


def _session_view(summary: dict[str, Any]) -> dict[str, Any]:
    """Podsumowanie sesji bez pełnych list detekcji (te są w raporcie)."""
    steps = [
        {k: v for k, v in step.items() if k != "detections"}
        | {"objects": len(step.get("detections", []))}
        for step in summary.get("steps", [])
    ]
    return {**summary, "steps": steps}


async def _run_agent_session(session_id: str, target_url: str) -> None:
    def on_progress(summary: dict[str, Any]) -> None:
        AGENT_SESSIONS[session_id] = _session_view(summary)

    summary = await run_autonomous_qa_agent(
        target_url, detect=state.detect if state.model else None,
        session_id=session_id, on_progress=on_progress,
    )
    reports = summary.get("reports") or {}
    msg = f"Sesja QA {session_id} zakończona dla {target_url}. Wykryte bugi: {summary['bugs']}."
    if reports.get("pdf"):
        msg += f" Raport: {reports['pdf']}"
    await asyncio.to_thread(notify_all, msg, "🏁 Playwright Audit Finished")


@app.post("/api/run-agent")
async def api_run_agent(background_tasks: BackgroundTasks, target_url: str = DEFAULT_TARGET_URL):
    log.info("Uruchamianie agenta Playwright dla URL: %s", target_url)
    session_id = f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}"
    AGENT_SESSIONS[session_id] = {"session_id": session_id, "target_url": target_url,
                                  "status": "queued", "steps": [], "bugs": 0}
    while len(AGENT_SESSIONS) > MAX_AGENT_SESSIONS:
        AGENT_SESSIONS.pop(next(iter(AGENT_SESSIONS)))

    background_tasks.add_task(_run_agent_session, session_id, target_url)
    background_tasks.add_task(
        notify_all,
        f"Rozpoczęto autonomiczną sesję testową QA dla URL: {target_url}",
        "🚀 Playwright Agent Triggered",
    )
    return {
        "status": "success",
        "session_id": session_id,
        "message": f"Agent Playwright został uruchomiony dla {target_url}",
    }


@app.get("/api/agent-sessions/{session_id}")
async def api_agent_session(session_id: str):
    session = AGENT_SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Nieznana sesja agenta")
    return session


@app.get("/api/status")
async def api_status():
    path = state.model_path
    return {
        "model": {
            "file": path.name if path else "yolov8n.pt",
            "format": (path.suffix.lstrip(".") or "openvino") if path else "pt",
            "modified": datetime.fromtimestamp(_mtime(path)).isoformat(timespec="seconds") if path else None,
            "classes": dict(state.model.names) if state.model else {},
            "warnings": state.model_warnings,
        },
        "imgsz": IMGSZ,
        "conf": CONF_THRESHOLD,
        "device": "cpu" if DEVICE == "cpu" else f"cuda:{DEVICE}",
        "capture": {
            "mode": state.capture_mode,
            "region": CAPTURE_REGION,
            "monitor": CAPTURE_MONITOR,
            "origin": state.origin,
            "frame_size": state.frame_size,
            "mask_regions": MASK_REGIONS,
        },
        "default_classes": DEFAULT_CLASSES,
        "bug_class_ids": list(BUG_CLASS_IDS),
        "fps": state.last_fps,
        "clients": state.clients,
    }


@app.post("/api/create-issue")
def api_create_issue(report: IssueReportRequest, background_tasks: BackgroundTasks):
    backend = ISSUE_BACKENDS.get(report.system.lower())
    if backend is None:
        raise HTTPException(
            status_code=422,
            detail="Nieobsługiwany system zgłoszeń. Wybierz 'jira' lub 'redmine'.",
        )

    name, create = backend
    log.info("Tworzenie ticketa w %s: %s", name, report.title)
    try:
        fields, reference = create(report)
    except ConfigError as err:
        raise HTTPException(status_code=503, detail=str(err)) from err
    except TrackerError as err:
        raise HTTPException(status_code=502, detail=str(err)) from err

    background_tasks.add_task(
        notify_all,
        f"Utworzono nowe zgłoszenie {name}: *{reference}*\nTytuł: {report.title}",
        f"📌 {name} Issue Created",
    )
    return {"status": "success", **fields}


@app.post("/api/export-report")
def api_export_report(req: ExportReportRequest):
    log.info("Generowanie raportów dla sesji %s", req.session_id)
    try:
        csv_file = generate_csv_report(req.session_id, req.detections)
        pdf_file = generate_pdf_report(req.session_id, req.target_url, req.detections)
    except ValueError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err

    return {
        "status": "success",
        "reports": {
            "csv": f"/reports/{csv_file.name}",
            "pdf": f"/reports/{pdf_file.name}",
        },
    }


# --- Telemetria WebSocket ----------------------------------------------------
def _apply_control(settings: dict[str, Any], message: dict[str, Any]) -> None:
    """Komunikaty sterujące od dashboardu:
    {"filter": "bugs" | "all" | [6, 7]}  — filtr klas dla tego połączenia,
    {"mask": [{"left", "top", "width", "height"}, ...]}  — regiony ekranu do zaczernienia.
    """
    if "filter" in message:
        value = message["filter"]
        if value == "bugs":
            settings["classes"] = list(BUG_CLASS_IDS)
        elif value in (None, "all"):
            settings["classes"] = None
        elif isinstance(value, list):
            settings["classes"] = [int(v) for v in value]
    if "mask" in message:
        rects = message["mask"] or []
        settings["mask"] = [
            {k: int(r[k]) for k in ("left", "top", "width", "height")}
            for r in rects
            if all(k in r for k in ("left", "top", "width", "height"))
        ]


async def _stream(websocket: WebSocket) -> None:
    await websocket.accept()
    state.clients += 1
    log.info("Klient UI podłączony do telemetrii: %s", websocket.client)
    settings: dict[str, Any] = {"classes": DEFAULT_CLASSES, "mask": []}

    async def receiver() -> None:
        while True:
            text = await websocket.receive_text()
            try:
                _apply_control(settings, json.loads(text))
                log.info("Ustawienia klienta %s: %s", websocket.client, settings)
            except (ValueError, TypeError, KeyError, AttributeError) as err:
                log.warning("Niepoprawny komunikat sterujący %r: %s", text[:200], err)

    recv_task = asyncio.create_task(receiver())
    prev_time = time.time()
    last_id = -1
    try:
        while not recv_task.done():
            frame_id, frame = state.get_frame()
            if frame is None or frame_id == last_id:
                await asyncio.sleep(0.005)
                continue
            last_id = frame_id

            frame = apply_mask(frame, [*MASK_REGIONS, *settings["mask"]], state.origin)
            detections = await asyncio.to_thread(state.detect, frame, settings["classes"])

            now = time.time()
            fps = 1.0 / (now - prev_time) if now > prev_time else 0.0
            prev_time = now
            state.last_fps = round(fps, 1)

            await websocket.send_text(json.dumps({
                "fps": round(fps, 1),
                "detections": detections,
                "filter": "bugs" if settings["classes"] == list(BUG_CLASS_IDS)
                          else ("all" if settings["classes"] is None else settings["classes"]),
            }))
            await asyncio.sleep(WS_PAUSE)
        log.info("UI rozłączone: %s", websocket.client)

    except WebSocketDisconnect:
        log.info("UI rozłączone: %s", websocket.client)
    except Exception as e:
        log.exception("Błąd strumienia wideo: %s", e)
        try:
            await websocket.close()
        except RuntimeError:
            pass
    finally:
        state.clients -= 1
        recv_task.cancel()
        # Odbiornik kończy się WebSocketDisconnect przy rozłączeniu — to normalne.
        with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
            await recv_task


@app.websocket("/ws/stream")
async def websocket_stream(websocket: WebSocket) -> None:
    await _stream(websocket)


@app.websocket("/stream")
async def websocket_stream_legacy(websocket: WebSocket) -> None:
    await _stream(websocket)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000, reload=False)
