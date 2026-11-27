"""Ewaluacja wag YOLO na stałym zbiorze testowym, z historią wyników w runs/eval.csv.

Po co: jedna liczba mAP z walidacji mieszanej (0.90) ukrywała, że model nie widzi bugów na
prawdziwych stronach. Tu liczymy P / R / mAP OSOBNO dla każdej klasy, porównujemy kilka wag
obok siebie i dopisujemy wynik do CSV, żeby v5 dało się uczciwie porównać z v4.

Zbiór testowy z bugami na prawdziwych stronach (domeny z urls.txt, nie uczymy na nich):
    python collect_real.py --urls urls.txt --root dataset_real_bugs --inject 4 --scrolls 2

Użycie:
    python eval.py                                           # v4 na dataset_real_bugs (lub dataset_real)
    python eval.py --weights yolov8_ui_bugs_v3.pt yolov8_ui_bugs_v4.pt
    python eval.py --data dataset_real/dataset_real.yaml dataset_real_bugs/dataset_real.yaml
"""

from __future__ import annotations

import argparse
import csv
import logging
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = [ROOT / "dataset_real_bugs" / "dataset_real.yaml", ROOT / "dataset_real" / "dataset_real.yaml"]
DEFAULT_WEIGHTS = ROOT / "yolov8_ui_bugs_v4.pt"
CSV_PATH = ROOT / "runs" / "eval.csv"
CSV_HEADER = ["timestamp", "weights", "weights_modified", "data", "imgsz", "class",
              "images", "instances", "precision", "recall", "f1", "map50", "map50_95"]
BUG_CLASSES = ("bug_clipping", "bug_text_overflow", "bug_overlap")
METRICS = (("Box-P", "P"), ("Box-R", "R"), ("mAP50", "mAP50"), ("mAP50-95", "mAP50-95"))


def evaluate(weights: Path, data: Path, imgsz: int, device: str) -> list[dict]:
    from ultralytics import YOLO

    model = YOLO(str(weights), task="detect")
    with tempfile.TemporaryDirectory() as tmp:
        # batch=1: eksport ONNX ma stały rozmiar wejścia.
        metrics = model.val(data=str(data), imgsz=imgsz, batch=1, device=device, plots=False,
                            verbose=False, project=tmp, name="val")
    rows = [dict(r) for r in metrics.summary()]
    names = metrics.names
    present = {r["Class"] for r in rows}
    # Klasy bez instancji w zbiorze (Ultralytics je pomija) — dopisujemy, żeby było widać lukę.
    for i, name in names.items():
        if name not in present:
            rows.append({"Class": name, "Images": 0, "Instances": 0, "Box-P": None, "Box-R": None,
                         "Box-F1": None, "mAP50": None, "mAP50-95": None})
    order = {name: i for i, name in names.items()}
    rows.sort(key=lambda r: order.get(r["Class"], 99))

    def mean(subset: list[dict], key: str) -> float | None:
        vals = [float(r[key]) for r in subset if r["Instances"] and r[key] is not None]
        return sum(vals) / len(vals) if vals else None

    bugs = [r for r in rows if r["Class"] in BUG_CLASSES]
    scored = [r for r in rows if r["Instances"]]
    for label, subset in (("[bugi]", bugs), ("[wszystkie]", scored)):
        rows.append({
            "Class": label,
            "Images": max((int(r["Images"]) for r in subset), default=0),
            "Instances": sum(int(r["Instances"]) for r in subset),
            **{key: mean(subset, key) for key in ("Box-P", "Box-R", "Box-F1", "mAP50", "mAP50-95")},
        })
    return rows


def fmt(value: float | None) -> str:
    return "   –  " if value is None else f"{value:6.3f}"


def print_comparison(data: Path, results: dict[str, list[dict]]) -> None:
    labels = list(results)
    print(f"\n=== {data} ===")
    head = f"{'klasa':<20}{'inst.':>6}  " + "  ".join(f"{w[:34]:^{9 * len(METRICS)}}" for w in labels)
    sub = f"{'':<28}" + "  ".join("".join(f"{short:>9}" for _, short in METRICS) for _ in labels)
    print(head)
    print(sub)
    first = results[labels[0]]
    for i, row in enumerate(first):
        if row["Class"] == "[bugi]":
            print("-" * len(sub))
        line = f"{row['Class']:<20}{int(row['Instances']):>6}  "
        line += "  ".join("".join(f"{fmt(results[w][i][key]):>9}" for key, _ in METRICS) for w in labels)
        print(line)
    missing = [r["Class"] for r in first if not r["Instances"] and not r["Class"].startswith("[")]
    if missing:
        print(f"Uwaga: brak instancji w zbiorze dla: {', '.join(missing)} (tych klas ten zbiór nie ocenia).")


def append_csv(path: Path, weights: Path, data: Path, imgsz: int, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    stamp = datetime.now().isoformat(timespec="seconds")
    modified = datetime.fromtimestamp(weights.stat().st_mtime).isoformat(timespec="seconds")
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if new:
            writer.writerow(CSV_HEADER)
        for r in rows:
            writer.writerow([
                stamp, weights.name, modified, str(data), imgsz, r["Class"], r["Images"], r["Instances"],
                *("" if r[k] is None else round(float(r[k]), 4)
                  for k in ("Box-P", "Box-R", "Box-F1", "mAP50", "mAP50-95")),
            ])


def main() -> None:
    ap = argparse.ArgumentParser(description="Ewaluacja wag per klasa + historia w runs/eval.csv")
    ap.add_argument("--weights", type=Path, nargs="+", default=[DEFAULT_WEIGHTS])
    ap.add_argument("--data", type=Path, nargs="+",
                    help="YAML zbioru testowego (domyślnie dataset_real_bugs, a gdy go brak — dataset_real)")
    ap.add_argument("--imgsz", type=int, default=1280)
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--csv", type=Path, default=CSV_PATH)
    ap.add_argument("--no-csv", action="store_true", help="nie dopisuj wyników do CSV")
    args = ap.parse_args()

    logging.getLogger("ultralytics").setLevel(logging.WARNING)
    datasets = args.data or [next((d for d in DEFAULT_DATA if d.exists()), DEFAULT_DATA[-1])]
    for data in datasets:
        if not data.exists():
            raise SystemExit(f"Brak zbioru {data}. Utwórz go: python collect_real.py --urls urls.txt "
                             f"--root {data.parent.name} --inject 4")
        results: dict[str, list[dict]] = {}
        for weights in args.weights:
            if not weights.exists():
                raise SystemExit(f"Brak wag: {weights}")
            print(f"[EVAL] {weights.name} na {data} (imgsz={args.imgsz})")
            rows = evaluate(weights, data, args.imgsz, args.device)
            results[weights.name] = rows
            if not args.no_csv:
                append_csv(args.csv, weights, data, args.imgsz, rows)
        print_comparison(data, results)
    if not args.no_csv:
        print(f"\nHistoria wyników: {args.csv}")


if __name__ == "__main__":
    main()
