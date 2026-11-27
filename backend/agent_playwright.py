from __future__ import annotations

import argparse
import asyncio
import logging
import random
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import cv2
import numpy as np
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
LOGS_DIR = BASE_DIR / "logs"
VIDEOS_DIR = BASE_DIR / "videos"
REPORTS_DIR = BASE_DIR / "reports"

DEFAULT_URL = "http://localhost:8085"
# 1920x1080 — najczęstszy rozmiar w zbiorze uczącym modelu v4.
VIEWPORT = {"width": 1920, "height": 1080}
STEP_PAUSE_S = 1
CLICK_TIMEOUT_MS = 2000


@dataclass(frozen=True)
class Step:
    action: str
    value: int | str


TEST_STEPS = [
    Step("scroll", 400),
    Step("wait", 1500),
    Step("scroll", 800),
    Step("scroll", 1600),
    Step("click_random", "button, a"),
    Step("wait", 2000),
    Step("scroll", 600),
]

# Kroki, po których nie robimy detekcji (obraz się nie zmienia).
NO_ANALYSIS_ACTIONS = {"wait"}

DetectFn = Callable[[np.ndarray], list[dict[str, Any]]]
ProgressFn = Callable[[dict[str, Any]], None]


async def scroll(page: Page, y: int) -> str:
    await page.evaluate("y => window.scrollTo(0, y)", y)
    return f"Przewinięto widok do Y: {y}"


async def wait(page: Page, ms: int) -> str:
    await page.wait_for_timeout(ms)
    return f"Oczekiwanie {ms} ms"


async def click_random(page: Page, selector: str) -> str:
    elements = page.locator(selector)
    count = await elements.count()
    if count == 0:
        raise LookupError(f"Brak elementów pasujących do selektora: {selector!r}")
    await elements.nth(random.randrange(count)).click(timeout=CLICK_TIMEOUT_MS)
    return "Wykonano kliknięcie w losowy element interfejsu."


ACTIONS: dict[str, Callable[[Page, int | str], Awaitable[str]]] = {
    "scroll": scroll,
    "wait": wait,
    "click_random": click_random,
}


def setup_logger(timestamp: str) -> tuple[logging.Logger, Path]:
    log_path = LOGS_DIR / f"qa_session_{timestamp}.log"
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter(
            "[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
    )
    logger = logging.getLogger(f"QA_Agent_{timestamp}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return logger, log_path


async def analyse_page(
    page: Page,
    record: dict[str, Any],
    detect: DetectFn,
    audit_dir: Path,
    logger: logging.Logger,
) -> None:
    """Zrzut widoku -> detekcja modelem -> zapis zrzutu z ramkami, jeśli wykryto bugi."""
    from backend.detection import draw_detections  # import lokalny: agent działa też bez modelu

    png = await page.screenshot(full_page=False)
    frame = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    detections = await asyncio.to_thread(detect, frame)
    bugs = [d for d in detections if d.get("is_bug")]
    record["detections"] = detections
    record["bugs"] = len(bugs)
    if bugs:
        audit_dir.mkdir(parents=True, exist_ok=True)
        shot = audit_dir / f"step_{record['index']:02d}.png"
        cv2.imwrite(str(shot), draw_detections(frame, detections))
        record["screenshot"] = str(shot)
        logger.warning(
            "Krok %d: wykryto %d bug(ów): %s",
            record["index"], len(bugs), ", ".join(d["label"] for d in bugs),
        )
    else:
        logger.info("Krok %d: %d obiektów UI, brak bugów.", record["index"], len(detections))


async def run_steps(
    page: Page,
    steps: list[Step],
    logger: logging.Logger,
    on_step: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> None:
    for idx, step in enumerate(steps, start=1):
        handler = ACTIONS.get(step.action)
        if handler is None:
            logger.warning("Krok %d: Nieznana akcja %r – pominięto.", idx, step.action)
            continue
        record: dict[str, Any] = {"index": idx, "action": step.action, "ok": True}
        try:
            record["message"] = await handler(page, step.value)
            logger.info("Krok %d: %s", idx, record["message"])
        except (PlaywrightError, LookupError) as exc:
            record.update(ok=False, message=f"{step.action}: {exc}")
            logger.warning("Krok %d: Akcja %r nie powiodła się: %s", idx, step.action, exc)
        await asyncio.sleep(STEP_PAUSE_S)
        record["url"] = page.url
        if on_step and step.action not in NO_ANALYSIS_ACTIONS:
            await on_step(record)


async def save_video(page: Page, target: Path, logger: logging.Logger) -> None:
    if page.video is None:
        return
    source = Path(await page.video.path())
    if source.exists():
        shutil.move(str(source), str(target))
        logger.info("Zapisano nagranie wideo sesji: %s", target)


async def run_autonomous_qa_agent(
    target_url: str = DEFAULT_URL,
    headless: bool = True,
    detect: DetectFn | None = None,
    session_id: str | None = None,
    on_progress: ProgressFn | None = None,
) -> dict[str, Any]:
    """Uruchamia sesję QA. Z `detect` każdy krok jest analizowany modelem,
    a na końcu powstaje raport audytu (PDF ze zrzutami + CSV).

    Zwraca podsumowanie sesji (to samo, co dostaje `on_progress`).
    """
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    session_id = session_id or timestamp
    logger, log_path = setup_logger(timestamp)
    video_path = VIDEOS_DIR / f"qa_session_{timestamp}.webm"
    audit_dir = REPORTS_DIR / f"audit_{session_id}"

    summary: dict[str, Any] = {
        "session_id": session_id,
        "target_url": target_url,
        "status": "running",
        "steps": [],
        "bugs": 0,
        "log": f"/logs/{log_path.name}",
        "video": None,
        "reports": None,
        "error": None,
    }

    def publish() -> None:
        if on_progress:
            on_progress(summary)

    async def on_step(record: dict[str, Any]) -> None:
        if detect is not None:
            try:
                await analyse_page(page, record, detect, audit_dir, logger)
            except Exception as exc:  # detekcja nie może przerwać sesji
                logger.exception("Krok %d: błąd detekcji", record["index"])
                record["detection_error"] = str(exc)
        summary["steps"].append(record)
        summary["bugs"] = sum(s.get("bugs", 0) for s in summary["steps"])
        publish()

    logger.info("Rozpoczęto autonomiczną sesję testową QA dla URL: %s", target_url)
    publish()

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(
                    viewport=VIEWPORT,
                    record_video_dir=str(VIDEOS_DIR),
                    record_video_size=VIEWPORT,
                )
                page = await context.new_page()
                try:
                    logger.info("Ładowanie strony docelowej...")
                    await page.goto(target_url, wait_until="networkidle")
                    logger.info("Strona załadowana pomyślnie.")
                    await on_step({"index": 0, "action": "load", "ok": True,
                                   "message": "Strona załadowana", "url": page.url})

                    await run_steps(page, TEST_STEPS, logger, on_step)
                    logger.info("Sesja testowa zakończona.")
                except Exception as exc:
                    logger.exception("Błąd podczas wykonywania testu Playwright")
                    summary["error"] = str(exc)
                finally:
                    await context.close()
                    await save_video(page, video_path, logger)
                    if video_path.exists():
                        summary["video"] = f"/videos/{video_path.name}"
            finally:
                await browser.close()

        if detect is not None:
            from backend.reports import generate_audit_reports

            pdf, csv_file = await asyncio.to_thread(
                generate_audit_reports, session_id, target_url, summary["steps"], REPORTS_DIR
            )
            summary["reports"] = {"pdf": f"/reports/{pdf.name}", "csv": f"/reports/{csv_file.name}"}
            logger.info("Raport audytu: %s, %s (bugów: %d)", pdf.name, csv_file.name, summary["bugs"])
    except Exception as exc:
        logger.exception("Sesja QA przerwana")
        summary["error"] = str(exc)
    finally:
        summary["status"] = "failed" if summary["error"] and not summary["steps"] else "done"
        logger.info("Zapisano dziennik logów: %s", log_path)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        publish()
    return summary


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Autonomiczny agent QA (Playwright)")
    parser.add_argument("url", nargs="?", default=DEFAULT_URL, help="Adres testowanej strony")
    parser.add_argument("--headed", action="store_true", help="Uruchom z widoczną przeglądarką")
    parser.add_argument("--weights", type=Path, help="Wagi YOLO — włącza detekcję bugów i raport audytu")
    parser.add_argument("--imgsz", type=int, default=1280)
    parser.add_argument("--conf", type=float, default=0.25)
    return parser.parse_args()


def _cli_detector(weights: Path, imgsz: int, conf: float) -> DetectFn:
    from ultralytics import YOLO

    from backend.detection import to_detections

    model = YOLO(str(weights), task="detect")

    def detect(frame: np.ndarray) -> list[dict[str, Any]]:
        result = model(frame, imgsz=imgsz, conf=conf, verbose=False)[0]
        h, w = frame.shape[:2]
        return to_detections(result, model.names, w, h)

    return detect


if __name__ == "__main__":
    import json
    import sys

    sys.path.insert(0, str(BASE_DIR))
    args = parse_args()
    detector = _cli_detector(args.weights, args.imgsz, args.conf) if args.weights else None
    result = asyncio.run(run_autonomous_qa_agent(args.url, headless=not args.headed, detect=detector))
    print(json.dumps({k: v for k, v in result.items() if k != "steps"}, indent=2, ensure_ascii=False))
