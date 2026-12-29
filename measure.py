"""Measures SigLIP 2 against the expected answers (accuracy per criterion). No training: only the prompts count.

Usage:
    python measure.py --expected expected_2.json [--limit 50]
    python measure.py --expected expected_3.json=D:/folder/of/the/photos

--expected: files or globs. Each one needs its photo folder: the one of FOLDERS below, or "expected_X.json=FOLDER".
--limit N: N photos per expected file, drawn with a fixed seed so that every run measures the same photos.
Writes results_measure/<--output-name>/results.csv (";" separator, UTF-8 with BOM).

The photos of expected_3, expected_4 and expected_A95 were deleted in December 2026: tune_siglip2.py still measures
them, from their cached image embeddings.
"""

import argparse
import csv
import glob
import json
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageOps

from analyzer import UNDETERMINED, apply_rules, crop, load_criteria, masked

HERE = Path(__file__).parent
OUTPUT = HERE / "results_measure"
URBEX = Path("D:/_Urbex")

# expected file stem -> photo folder
FOLDERS = {"expected_2": URBEX / "Urbex_Site" / "assets" / "imgs"}
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
EXCLUDED = {"expected_4": HERE / "duplicates_4.json"}  # copies of photos of folders 2 and 3

SIGLIP_MODEL = "google/siglip2-base-patch16-224"
SIGLIP_REVISION = "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2"  # pinned: an upstream change must not move the results
TEXT_LENGTH = 64  # SigLIP was trained with padding="max_length", max_length=64
LOAD_SIZE = 1024  # JPEG decoded at this size at least (draft mode): much faster on big photos
SEED = 0

# Extra criterion measured on the same answers as "blurry": the yes/no decided by comparing the sigmoid of
# the "yes" prompts with the one of the "no" prompts, instead of the absolute sigmoid of "yes".
ALIASES = {"blurry_rel": "blurry"}


# ---------------------------------------------------------------- photos and expected answers

def load_exclusions(path):
    """Photos to leave out (paths relative to their folder): the keys of a JSON object."""
    return set(json.loads(path.read_text(encoding="utf-8")))


def parse_expected(args):
    """[(set name, expected file, photo folder)] from files, globs and FILE=FOLDER."""
    result = []
    for arg in args:
        arg, _, folder = arg.partition("=")
        files = sorted(glob.glob(arg)) or [arg]
        for f in files:
            path = Path(f)
            if path.stem not in FOLDERS and not folder:
                print(f"ignored: {path.name} (no photo folder known, use {path.name}=FOLDER)")
                continue
            result.append((path.stem, path, Path(folder) if folder else FOLDERS[path.stem]))
    if not result:
        sys.exit("No usable expected file.")
    return result


def select_photos(sources, limit):
    """[(set, relative file, path, expected answers)]: duplicates left out, same random subset for every run."""
    photos = []
    for name, expected_path, folder in sources:
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        excluded = load_exclusions(EXCLUDED[name]) if name in EXCLUDED else set()
        files = sorted(f for f in expected if f not in excluded and Path(f).suffix.lower() in EXTENSIONS
                       and (folder / f).exists())
        if len(files) < len(expected) - len(excluded):
            print(f"{name}: {len(expected) - len(excluded) - len(files)} photos not found in {folder}")
        if limit and len(files) > limit:
            shuffled = random.Random(SEED).sample(files, len(files))
            files = sorted(shuffled[:limit])  # prefix of one fixed shuffle: a smaller limit is a subset of a larger one
        photos += [(name, f, folder / f, expected[f]) for f in files]
    return photos


def load_image(path):
    image = Image.open(path)
    if image.format == "JPEG":
        image.draft("RGB", (LOAD_SIZE, LOAD_SIZE))  # the decoder halves the size while it stays >= LOAD_SIZE
    return ImageOps.exif_transpose(image).convert("RGB")


# ---------------------------------------------------------------- SigLIP 2

class SigLip:
    def __init__(self, criteria_path):
        import torch
        from transformers import AutoModel, AutoProcessor

        torch.set_num_threads(4)  # 4 physical cores: more threads is slower
        self.torch = torch
        self.yes_no, self.choices, self.rules = load_criteria(criteria_path)
        self.model = AutoModel.from_pretrained(SIGLIP_MODEL, revision=SIGLIP_REVISION).eval()
        self.processor = AutoProcessor.from_pretrained(SIGLIP_MODEL, revision=SIGLIP_REVISION)
        self.scale = self.model.logit_scale.exp().item()
        self.bias = self.model.logit_bias.item()
        self.emb_yes = [(self.prompts(c["yes"]), self.prompts(c["no"])) for c in self.yes_no]
        self.emb_choices = [torch.cat([self.prompts(v) for v in c["options"].values()]) if c["options"] else None
                            for c in self.choices]

    def normalize(self, output):
        emb = output if isinstance(output, self.torch.Tensor) else output.pooler_output
        return emb / emb.norm(dim=-1, keepdim=True)

    def prompts(self, texts):
        # Prompts of one option: embeddings averaged. SigLIP 2 expects lowercase text.
        texts = [texts] if isinstance(texts, str) else texts
        inputs = self.processor(text=[t.lower() for t in texts], return_tensors="pt", padding="max_length",
                                max_length=TEXT_LENGTH, truncation=True)
        with self.torch.inference_mode():
            emb = self.normalize(self.model.get_text_features(**inputs)).mean(dim=0, keepdim=True)
        return emb / emb.norm(dim=-1, keepdim=True)

    def encode(self, image):
        inputs = self.processor(images=image, return_tensors="pt")
        with self.torch.inference_mode():
            return self.normalize(self.model.get_image_features(**inputs))

    def logits(self, emb_image, emb_prompts):
        return self.scale * emb_image @ emb_prompts.T + self.bias

    def analyse(self, image):
        """(predicted values, scores): the logic of Analyzer.analyse, with SigLIP logits."""
        emb_image = self.encode(image)
        crops = {}
        predicted, scores = {}, {}
        for c, emb in zip(self.choices, self.emb_choices):
            if emb is None or masked(c, predicted):
                continue
            if "crop" in c:
                key = str(c["crop"])
                if key not in crops:
                    crops[key] = self.encode(crop(image, c["crop"]))
                logits = self.logits(crops[key], emb)
                if c.get("with_full_image"):  # average of the crop and of the whole image
                    logits = (logits + self.logits(emb_image, emb)) / 2
            else:
                logits = self.logits(emb_image, emb)
            probas = logits.softmax(dim=-1)[0].tolist()
            detail = dict(zip(c["options"], probas))
            winner = max(detail, key=detail.get)
            score = detail[winner]
            if score < c.get("threshold", 0):
                winner = c.get("default", UNDETERMINED)
                score = detail.get(winner, score)
            predicted[c["name"]], scores[c["name"]] = winner, score
        for c, (yes, no) in zip(self.yes_no, self.emb_yes):
            if masked(c, predicted):
                continue
            logit_yes, logit_no = self.logits(emb_image, yes)[0, 0], self.logits(emb_image, no)[0, 0]
            p = self.torch.sigmoid(logit_yes).item()  # absolute probability of "yes"
            low, high = c.get("uncertainty", [0.5, 0.5])
            predicted[c["name"]] = "yes" if p >= high else "no" if p <= low else UNDETERMINED
            scores[c["name"]] = p
            for alias, name in ALIASES.items():
                if name == c["name"]:
                    p_rel = (self.torch.sigmoid(logit_yes) / (self.torch.sigmoid(logit_yes)
                                                              + self.torch.sigmoid(logit_no))).item()
                    predicted[alias] = "yes" if p_rel >= high else "no"
                    scores[alias] = p_rel
        apply_rules(self.rules, predicted)
        return predicted, scores


# ---------------------------------------------------------------- scores

def score_rows(rows, expected_by_photo, criteria_names):
    """{criterion: {n, ok, undetermined, n_applicable, ok_applicable}} (a criterion hidden
    by except / only_if has the expected answer null, so predicting nothing is right)."""
    table = {}
    for key, predicted in rows.items():
        for name in criteria_names:
            source = ALIASES.get(name, name)
            expected = expected_by_photo.get(key, {})
            if source not in expected or name not in predicted:  # CSV rows: a missing column is not measured
                continue
            t = table.setdefault(name, dict(n=0, ok=0, undetermined=0, n_applicable=0, ok_applicable=0))
            value, wanted = predicted.get(name), expected[source]
            t["n"] += 1
            t["ok"] += value == wanted
            t["undetermined"] += value == UNDETERMINED and wanted != UNDETERMINED
            if wanted is not None:
                t["n_applicable"] += 1
                t["ok_applicable"] += value == wanted
    return table


def pct(a, b):
    return f"{100 * a / b:5.1f}%" if b else "    -"


def print_table(title, table, order):
    print(f"\n{title}")
    print(f"{'criterion':<16}{'n':>6}{'accuracy':>10}{'undet.':>9}{'n appl.':>9}{'acc appl.':>11}")
    for name in order:
        if name in table:
            t = table[name]
            print(f"{name:<16}{t['n']:>6}{pct(t['ok'], t['n']):>10}{pct(t['undetermined'], t['n']):>9}"
                  f"{t['n_applicable']:>9}{pct(t['ok_applicable'], t['n_applicable']):>11}")


def criteria_order(criteria_path):
    yes_no, choices, _ = load_criteria(criteria_path)
    return [c["name"] for c in choices + yes_no] + list(ALIASES)


def read_measure(output_name):
    path = OUTPUT / output_name / "results.csv"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        return {(r["set"], r["file"]): {k: (v or None) for k, v in r.items()
                                        if k not in ("set", "file", "time_ms") and not k.endswith("_score")}
                for r in csv.DictReader(f, delimiter=";")}


def expected_of(photos):
    return {(s, f): e for s, f, _, e in photos}


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description="Accuracy per criterion of SigLIP 2.")
    parser.add_argument("--expected", nargs="+", default=["expected_*.json"], help="files or globs")
    parser.add_argument("--criteria", type=Path, default=HERE / "criteria_siglip2.json")
    parser.add_argument("--output-name", default="siglip2", help="results folder name under results_measure/")
    parser.add_argument("--limit", type=int, default=0, help="photos per expected file (0 = all)")
    parser.add_argument("--resume", action="store_true", help="keep the photos already in the CSV, do the others")
    parser.add_argument("--stop-after", type=int, default=0, help="total number of photos in the CSV to stop at")
    args = parser.parse_args()

    sources = parse_expected(args.expected)
    photos = select_photos(sources, args.limit)
    expected = expected_of(photos)
    order = criteria_order(args.criteria)
    print(f"{len(photos)} photos")

    name_out = args.output_name
    out = OUTPUT / name_out
    out.mkdir(parents=True, exist_ok=True)
    times = []
    engine = SigLip(args.criteria)
    print(f"{SIGLIP_MODEL}, revision {SIGLIP_REVISION}")
    path = out / "results.csv"
    if args.resume and path.exists():
        # Photos already in the file are kept and not redone; --stop-after counts them in the total.
        done = set(read_measure(name_out))
        photos = [p for p in photos if (p[0], p[1]) not in done]
        if args.stop_after:
            photos = photos[:max(0, args.stop_after - len(done))]
        print(f"{len(done)} photos already measured, {len(photos)} to do")
        csv_file = open(path, "a", newline="", encoding="utf-8-sig")
        writer = csv.writer(csv_file, delimiter=";")
    else:
        if args.stop_after:
            photos = photos[:args.stop_after]
        csv_file = open(path, "w", newline="", encoding="utf-8-sig")
        writer = csv.writer(csv_file, delimiter=";")
        writer.writerow(["set", "file", "time_ms"] + [x for n in order for x in (n, n + "_score")])
    start_all = time.perf_counter()
    with ThreadPoolExecutor(2) as pool:  # the next photos are decoded while the current one is analysed
        images = pool.map(lambda p: load_image(p[2]), photos)
        for i, ((s, f, _, _), image) in enumerate(zip(photos, images), 1):
            t0 = time.perf_counter()
            predicted, scores = engine.analyse(image)
            ms = (time.perf_counter() - t0) * 1000
            times.append(ms)
            writer.writerow([s, f, f"{ms:.0f}"] + [x for n in order
                             for x in (predicted.get(n) or "", f"{scores[n]:.3f}" if n in scores else "")])
            csv_file.flush()
            if i % 50 == 0 or i == len(photos):
                print(f"[{i}/{len(photos)}] {ms:.0f} ms, elapsed {time.perf_counter() - start_all:.0f} s",
                      flush=True)
    csv_file.close()
    warm = times[1:] or times
    print(f"\nAnalysis time per photo: {sum(warm) / len(warm):.0f} ms (first photo excluded, loading excluded)")
    print(f"Wall time per photo: {(time.perf_counter() - start_all) / len(photos) * 1000:.0f} ms")

    rows = read_measure(name_out)  # scored from the file: --resume may have kept earlier photos
    print_table(f"{name_out}: all photos", score_rows(rows, expected, order), order)
    for s in sorted({s for s, _ in rows}):
        part = {k: v for k, v in rows.items() if k[0] == s}
        print_table(f"{name_out}: {s} ({len(part)} photos)", score_rows(part, expected, order), order)
    print(f"\nResults: {out / 'results.csv'}")


if __name__ == "__main__":
    main()
