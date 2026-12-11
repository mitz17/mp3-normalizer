"""Read-only loudness analysis; writes BOM CSVs and reproducibility metadata."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import subprocess

from utils import SUPPORTED_EXTENSIONS

SUMMARY_FIELDS = (
    "filename,duration_sec,integrated_lufs,lra_lu,true_peak_dbtp,"
    "short_term_mode_lufs,short_term_median_lufs,short_term_p60_lufs,"
    "short_term_p10_lufs,short_term_p90_lufs,short_term_mean_lufs,"
    "short_term_std_lu,mode_minus_integrated_lu,valid_samples,excluded_samples"
).split(",")
SAMPLE_RATE = 48000
FRAME_SAMPLES = 4800
WINDOW_SAMPLES = 144000


def run(command: list[str]) -> subprocess.CompletedProcess:
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {command!r}\n{result.stderr[-4000:]}")
    return result


def percentile(ordered: list[float], p: float) -> float:
    """Linear interpolation at index (N-1)*p (Excel PERCENTILE.INC)."""
    index = (len(ordered) - 1) * p
    lower = math.floor(index)
    upper = math.ceil(index)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def analyze(path: Path, name: str, threshold: float, ffmpeg: str):
    base = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-i", str(path),
            "-map", "0:a:0", "-map_metadata", "-1"]
    whole_command = base + ["-af", "loudnorm=I=-18:TP=-1.5:LRA=16:print_format=json",
                            "-f", "null", "-"]
    whole = run(whole_command)
    matches = re.findall(r'\{\s*"input_i".*?\}', whole.stderr, re.S)
    if not matches:
        raise RuntimeError(f"No loudnorm measurement: {name}")
    measured = json.loads(matches[-1])
    # Only input_* measurements are used; the filtered audio is discarded.
    integrated = float(measured["input_i"])
    lra = float(measured["input_lra"])
    peak = float(measured["input_tp"])

    short_command = base + [
        "-af", "asetpts=N/SR/TB,aresample=48000,asetpts=N/SR/TB,"
        "ebur128=metadata=1,ashowinfo,ametadata=mode=print:key=lavfi.r128.S:file=-",
        "-f", "null", "-",
    ]
    short = run(short_command)
    # ashowinfo supplies exact integer PTS and sample count, including the final
    # partial output frame. Metadata timestamps are frame starts, not window ends.
    frames = {}
    for line in short.stderr.splitlines():
        if "Parsed_ashowinfo_" not in line:
            continue
        match = re.search(r"\bn:(\d+)\s+pts:(\d+).*?\brate:(\d+)\s+nb_samples:(\d+)", line)
        if match:
            number, pts, rate, size = map(int, match.groups())
            if rate != SAMPLE_RATE:
                raise RuntimeError(f"Unexpected analysis sample rate: {rate}")
            frames[number] = (pts, size)
    if not frames:
        raise RuntimeError(f"No decoded audio frames: {name}")
    samples = {}
    current = None
    for line in short.stdout.splitlines():
        header = re.match(r"frame:(\d+)\s", line)
        if header:
            current = int(header.group(1))
        elif line.startswith("lavfi.r128.S=") and current is not None:
            try:
                samples[current] = float(line.split("=", 1)[1])
            except ValueError:
                samples[current] = math.nan
    if not samples:
        raise RuntimeError(f"No short-term metadata: {name}")

    excluded = Counter({"incomplete_initial_window": 0, "partial_final_frame": 0,
                        "nonfinite_or_missing": 0, "silence": 0})
    valid = []
    for number, (pts, size) in sorted(frames.items()):
        end = pts + size
        value = samples.get(number, math.nan)
        # Reasons are exclusive, in this order, so their sum equals excluded_samples.
        if end < WINDOW_SAMPLES:
            excluded["incomplete_initial_window"] += 1
        elif size != FRAME_SAMPLES:
            # ebur128 does not compute a fresh S value for a final frame <100ms.
            excluded["partial_final_frame"] += 1
        elif not math.isfinite(value):
            excluded["nonfinite_or_missing"] += 1
        elif value <= threshold:
            excluded["silence"] += 1
        else:
            valid.append((end / SAMPLE_RATE, value))

    ordered = sorted(value for _, value in valid)
    bins = Counter(int((Decimal(str(value)) / Decimal("0.5")).to_integral_value(
        rounding=ROUND_FLOOR)) for value in ordered)
    tied = []
    mode = None
    if bins:
        max_count = max(bins.values())
        tied = sorted(k for k, count in bins.items() if count == max_count)
        mode = tied[0] * 0.5 + 0.25
    duration = max(pts + size for pts, size in frames.values()) / SAMPLE_RATE
    summary = dict(zip(SUMMARY_FIELDS, [
        name, duration, integrated, lra, peak, mode,
        percentile(ordered, 0.5) if ordered else None,
        percentile(ordered, 0.6) if ordered else None,
        percentile(ordered, 0.1) if ordered else None,
        percentile(ordered, 0.9) if ordered else None,
        statistics.fmean(ordered) if ordered else None,
        statistics.pstdev(ordered) if ordered else None,
        mode - integrated if mode is not None and math.isfinite(integrated) else None,
        len(valid), sum(excluded.values()),
    ]))
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    details = {
        "filename": name, "sha256": digest,
        "duration_sec": duration, "total_frames": len(frames),
        "valid_samples": len(valid), "excluded_samples": sum(excluded.values()),
        "excluded_by_reason": dict(excluded), "whole_file_measurements": measured,
        "nonfinite_whole_file_fields": [key for key, value in
            (("integrated_lufs", integrated), ("lra_lu", lra), ("true_peak_dbtp", peak))
            if not math.isfinite(value)],
        "mode_tied_bins_lower_edges_lufs": [k * 0.5 for k in tied],
        "histogram": [{"lower_inclusive_lufs": k * 0.5,
                       "upper_exclusive_lufs": (k + 1) * 0.5, "count": bins[k]}
                      for k in sorted(bins)],
        "commands": {"whole_file": whole_command, "short_term": short_command},
    }
    return summary, valid, details


def cell(value):
    if value is None or isinstance(value, float) and not math.isfinite(value):
        return ""
    return f"{value:.6f}" if isinstance(value, float) else value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("sample"))
    parser.add_argument("--output", type=Path, default=Path("analysis"))
    parser.add_argument("--silence-threshold-lufs", type=float, default=-70.0,
                        help="Exclude short-term LUFS <= this value (default: -70)")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()
    if not math.isfinite(args.silence_threshold_lufs):
        parser.error("Silence threshold must be finite")
    input_dir = args.input.resolve()
    if not input_dir.is_dir():
        parser.error(f"Input directory does not exist: {input_dir}")
    paths = sorted((p for p in input_dir.rglob("*") if p.is_file()
                    and p.suffix.lower() in SUPPORTED_EXTENSIONS),
                   key=lambda p: p.relative_to(input_dir).as_posix())
    if not paths:
        parser.error("No audio files found")
    summaries, timeseries, files = [], [], []
    for path in paths:
        name = path.relative_to(input_dir).as_posix()
        print(f"Analyzing: {name}", flush=True)
        summary, valid, details = analyze(path, name, args.silence_threshold_lufs, args.ffmpeg)
        summaries.append(summary)
        timeseries.extend((name, time, value) for time, value in valid)
        files.append(details)
        print(f"  valid={len(valid)}, excluded={summary['excluded_samples']}", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "lufs_summary.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SUMMARY_FIELDS)
        writer.writeheader()
        writer.writerows({key: cell(value) for key, value in row.items()} for row in summaries)
    with (args.output / "lufs_timeseries.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["filename", "time_sec", "short_term_lufs"])
        writer.writerows([cell(value) for value in row] for row in timeseries)
    metadata = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "input_directory": str(input_dir),
        "ffmpeg_version": run([args.ffmpeg, "-version"]).stdout,
        "silence_threshold_lufs": args.silence_threshold_lufs,
        "silence_rule": "short_term_lufs <= threshold; measured on the full trailing 3s window",
        "whole_file_method": "loudnorm input_i/input_lra/input_tp on original decoded audio; "
                             "standard gating, unaffected by the configurable short-term threshold",
        "short_term_method": "ebur128 metadata S after resampling to 48000 Hz; precision 0.001 LU",
        "interval_sec": 0.1, "window_sec": 3.0,
        "timestamp_rule": "decoded audio starts at zero; time_sec is the window end; "
                          "frame 29 is the first full window, at 3.0s",
        "timeseries_rule": "Only valid samples, exactly the same population used for summary statistics; "
                           "excluded intervals appear as gaps; no padding at end of audio",
        "exclusion_priority": ["incomplete_initial_window", "partial_final_frame",
                               "nonfinite_or_missing", "silence"],
        "histogram_rule": "For every integer k: [0.5*k, 0.5*(k+1)); left inclusive, right exclusive; "
                          "bin index floor(S/0.5) using decimal arithmetic",
        "mode_rule": "Center of most populated bin: 0.5*k+0.25; ties select smallest k "
                     "(quietest bin); all ties and histogram counts recorded per file",
        "percentile_rule": "Sort ascending; linearly interpolate at index (N-1)*p; "
                           "same definition as Excel PERCENTILE.INC",
        "mean_rule": "Arithmetic mean of LUFS values, not energy-domain mean",
        "std_rule": "Population standard deviation (ddof=0), equivalent to Excel STDEV.P",
        "no_valid_samples_rule": "Statistics and mode_minus_integrated_lu are empty CSV cells",
        "nonfinite_whole_file_rule": "Nonfinite values are empty CSV cells, recorded per file",
        "csv_encoding": "UTF-8 BOM", "csv_decimal_places": 6,
        "replaygain_rule": "ReplayGain tags are not applied; decoded audio samples are measured",
        "files": files,
    }
    (args.output / "lufs_analysis_metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Saved {len(summaries)} files / {len(timeseries)} samples to {args.output}")


if __name__ == "__main__":
    main()
